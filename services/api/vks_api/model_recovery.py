"""Bounded setup retries. Never replay a possibly delivered model request."""

import errno
import hashlib
import math
import random
import ssl
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass

from .service import DomainError

BACKOFF = (1, 3, 8)
COOLDOWN = 30
WINDOW = 24
# Only opted-in calls have a setup deadline. The normal response timeout is separate.
setup_deadline = ContextVar("model_setup_deadline", default=None)


def connection_failure(exc):
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "tls_certificate", False
    if isinstance(exc, ssl.SSLError):
        return "tls_handshake", isinstance(exc, (ssl.SSLEOFError, ssl.SSLZeroReturnError))
    if isinstance(exc, TimeoutError):
        return "connect_timeout", True
    transient = isinstance(exc, ConnectionError) or exc.errno in {
        errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ETIMEDOUT, errno.ENETDOWN,
    }
    return "connection_error", transient


@dataclass
class Circuit:
    until: float = 0
    probing: bool = False
    failures: int = 0
    last: float = 0


class Breakers:
    """One half-open caller per project and model connection in this process."""

    def __init__(self):
        self.lock = threading.Lock()
        self.states = {}

    def enter(self, key):
        from .ai_gateway import ModelNotSent

        with self.lock:
            now = time.monotonic()
            if len(self.states) >= 256:
                self.states = {k: v for k, v in self.states.items() if v.probing or now - v.last < 300}
            state = self.states.setdefault(key, Circuit())
            if state.probing or now < state.until:
                raise ModelNotSent("VKS_DEPENDENCY_UNAVAILABLE", "模型连接冷却中，尚未发送。", 503,
                                   details={"failure_class": "circuit_open", "connection_attempts": 0,
                                            "retry_after_seconds": max(1, math.ceil(state.until - now))},
                                   retryable=True)
            if state.until:
                state.probing = True
            elif now - state.last > COOLDOWN:
                state.failures = 0
            state.last = now
            return state, state.probing

    def finish(self, key, state, probe, *, failed=False):
        with self.lock:
            if self.states.get(key) is not state or (state.until and not probe):
                return
            if not failed:
                self.states.pop(key, None)
                return
            state.failures += 1
            state.last = time.monotonic()
            if probe or state.failures >= 4:
                state.probing = False
                state.until = state.last + COOLDOWN


BREAKERS = Breakers()


def request_with_recovery(pid, config, body, revalidate):
    from .ai_gateway import ModelNotSent, request_model

    identity = tuple(config.get(k) for k in ("endpoint", "protocol", "model_id", "secret_ref", "_chatgpt_plan"))
    key = pid, hashlib.sha256(repr(identity).encode()).digest()
    deadline = time.monotonic() + WINDOW
    last = None
    for attempt in range(len(BACKOFF) + 1):
        if last is not None:
            try:
                revalidate()
            except DomainError as exc:
                raise ModelNotSent(exc.code, exc.message, exc.status, details=exc.details) from exc
            if time.monotonic() >= deadline:
                raise last
        try:
            state, probe = BREAKERS.enter(key)
        except ModelNotSent as exc:
            exc.details["connection_attempts"] = attempt
            raise
        token = setup_deadline.set(deadline)
        transient = False
        try:
            return request_model(config, body)
        except ModelNotSent as exc:
            exc.details["connection_attempts"] = attempt + 1
            transient = exc.retryable and exc.details.get("failure_class") in {
                "connection_error", "connect_timeout", "tls_handshake", "dns_temporary",
            }
            if not transient:
                raise
            last = exc
        except DomainError as exc:
            # A failed response can open the circuit for subsequent requests.
            # It never authorizes replay of this one.
            transient = exc.code == "VKS_DEPENDENCY_UNAVAILABLE" and (
                exc.details.get("upstream_status") in (429, 500, 502, 503, 504)
                or exc.details.get("failure_class") in ("timeout", "connection_closed", "connection_error")
            )
            raise
        finally:
            setup_deadline.reset(token)
            BREAKERS.finish(key, state, probe, failed=transient)
        if probe or attempt == len(BACKOFF) or state.until:
            last.details["retry_after_seconds"] = COOLDOWN
            raise last
        delay = random.uniform(0.75, 1.0) * BACKOFF[attempt]
        if time.monotonic() + delay >= deadline:
            raise last
        time.sleep(delay)
