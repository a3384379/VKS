"""Bounded, opt-in per-route samples. Never retain SQL text, payloads, IDs or URL parameters."""
import os
from collections import Counter, deque
from contextvars import ContextVar
from time import monotonic, perf_counter, process_time

from sqlalchemy import event

current = ContextVar("vks_request_metrics", default=None)


def observe(name, amount=1):
    sample = current.get()
    if sample is not None:
        sample[name] += amount


class ReadMetrics:
    def __init__(self, service):
        self.cache = service.projections
        self.samples = deque(maxlen=512)
        self.enabled = os.getenv("VKS_READ_METRICS") == "1"
        if self.enabled:
            event.listen(service.engine, "before_cursor_execute", self.start_sql)
            event.listen(service.engine, "after_cursor_execute", self.finish_sql)

    @staticmethod
    def start_sql(conn, cursor, statement, parameters, context, many):
        context.vks_start = perf_counter()
        observe("sql")

    @staticmethod
    def finish_sql(conn, cursor, statement, parameters, context, many):
        sample = current.get()
        if sample is not None:
            ms = (perf_counter() - context.vks_start) * 1000
            sample["sql_ms"] += ms
            sample["max_sql_ms"] = max(ms, sample["max_sql_ms"])

    def begin(self):
        with self.cache.lock:
            self.cache.running += 1
        if self.enabled:
            return current.set(Counter()), perf_counter(), process_time()

    def end(self, request, start, response):
        with self.cache.lock:
            self.cache.running -= 1
            self.cache.last_request = monotonic()
        if start:
            token, wall, cpu = start
            counters = current.get()
            current.reset(token)
            self.samples.append(dict(
                counters, route=getattr(request.scope.get("route"), "path", "unknown"),
                elapsed_ms=(perf_counter() - wall) * 1000, process_cpu_ms=(process_time() - cpu) * 1000,
                status=getattr(response, "status_code", 500),
                response_bytes=int(response.headers.get("content-length", 0)) if response else 0,
            ))
