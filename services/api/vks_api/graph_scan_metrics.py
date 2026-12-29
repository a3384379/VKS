"""Opt-in elapsed times for one scan attempt, without retaining any project data."""

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from time import perf_counter

_active = ContextVar("vks_scan_timing", default=None)


class _Timer:
    def __init__(self):
        self.started = self.last = perf_counter()
        self.phase = "other"
        self.times = Counter()

    def switch(self, phase):
        now = perf_counter()
        previous = self.phase
        self.times[previous] += (now - self.last) * 1000
        self.phase, self.last = phase, now
        return previous


@contextmanager
def scan_stage(phase):
    """Nested work belongs to the innermost phase only."""
    timer = _active.get()
    if timer is None:
        yield
        return
    previous = timer.switch(phase)
    try:
        yield
    finally:
        timer.switch(previous)


@contextmanager
def measure_scan(service, mode, attempt, *, queued=None, started=None):
    samples = service.projections.scan_samples
    if samples is None:
        yield
        return
    # Window steps are user driven. Waiting for the next click is not a queue.
    queue_ms = None
    if queued and started:
        try:
            delay = (datetime.fromisoformat(started) - datetime.fromisoformat(queued)).total_seconds()
            if delay >= 0:
                queue_ms = delay * 1000
        except (TypeError, ValueError):
            pass
    timer = _Timer()
    token = _active.set(timer)
    completed = False
    try:
        yield
        completed = True
    finally:
        _active.reset(token)
        timer.switch("other")
        samples.append(dict(
            mode=mode, attempt=attempt, queue_ms=queue_ms, completed=completed,
            elapsed_ms=(timer.last - timer.started) * 1000,
            **{phase + "_ms": timer.times[phase] for phase in ("read", "validation", "model", "write", "other")},
        ))
