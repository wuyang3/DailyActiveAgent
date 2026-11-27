"""Request-local elapsed times, propagated to asyncio worker threads.

Durations use a monotonic clock. Nested spans overlap; their durations should
be compared at the same level rather than added to the request total.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock

_recorder: ContextVar[TimingRecorder | None] = ContextVar("phone_agent_timing", default=None)
_parent: ContextVar[int | None] = ContextVar("phone_agent_timing_parent", default=None)


class TimingRecorder:
    def __init__(self):
        self.started_at = time.time()
        self.start = time.perf_counter()
        self._lock = Lock()
        self._sequence = 0
        self._spans: list[dict] = []

    @contextmanager
    def activate(self):
        token = _recorder.set(self)
        parent_token = _parent.set(None)
        try:
            yield self
        finally:
            _parent.reset(parent_token)
            _recorder.reset(token)

    def _reserve(self) -> int:
        with self._lock:
            self._sequence += 1
            return self._sequence

    def _append(self, span: dict):
        with self._lock:
            self._spans.append(span)

    def snapshot(self) -> dict:
        end = time.perf_counter()
        with self._lock:
            spans = sorted((dict(span) for span in self._spans), key=lambda span: span["id"])
        return {
            "schema_version": "1.0",
            "clock": "perf_counter",
            "unit": "ms",
            "started_at": self.started_at,
            "total_ms": round((end - self.start) * 1000, 3),
            "spans": spans,
        }


@contextmanager
def timed(name: str, *, measurements: dict | None = None):
    """Yield this call's mutable span, or None; preserve failure propagation."""
    recorder = _recorder.get()
    if recorder is None and measurements is None:
        yield
        return
    start = time.perf_counter()
    span = None
    token = None
    if recorder is not None:
        span = {
            "id": recorder._reserve(),
            "parent_id": _parent.get(),
            "name": name,
            "offset_ms": round((start - recorder.start) * 1000, 3),
            "status": "ok",
        }
        token = _parent.set(span["id"])
    try:
        yield span
    except BaseException as exc:
        if span is not None:
            span.update(status="error", error_type=type(exc).__name__)
            if getattr(exc, "code", None):
                span["error_code"] = exc.code
        raise
    finally:
        duration = (time.perf_counter() - start) * 1000
        if measurements is not None:
            measurements[name] = round(measurements.get(name, 0) + duration, 3)
        if recorder is not None and span is not None:
            span["duration_ms"] = round(duration, 3)
            recorder._append(span)
            _parent.reset(token)
