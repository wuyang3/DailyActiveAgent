"""Propagate an optional observation budget into synchronous read workers."""

import asyncio
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Annotated

from pydantic import Field

from phone_agent.common.errors import AgentError

MAX_OBSERVATION_TIMEOUT_MS = 30_000
ObservationTimeoutMs = Annotated[int, Field(strict=True, ge=0, le=MAX_OBSERVATION_TIMEOUT_MS)]


def validate_observation_timeout_ms(timeout_ms: int, *, label: str) -> None:
    if type(timeout_ms) is not int or not 0 <= timeout_ms <= MAX_OBSERVATION_TIMEOUT_MS:
        raise AgentError(
            "E_INVALID_PARAMS", f"{label} must be an integer in [0, {MAX_OBSERVATION_TIMEOUT_MS}]"
        )


class ReadDeadlineError(TimeoutError):
    """The observation exhausted its shared read budget."""


_deadline: ContextVar[float | None] = ContextVar("read_deadline", default=None)


def read_timeout(default: float) -> float:
    deadline = _deadline.get()
    if deadline is None:
        return default
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ReadDeadlineError
    return min(default, remaining)


@asynccontextmanager
async def limit_reads(remaining: float | None):
    if remaining is None:
        yield
        return
    if remaining <= 0:
        raise ReadDeadlineError
    token = _deadline.set(time.monotonic() + remaining)
    timer = asyncio.timeout(remaining)
    try:
        async with timer:
            yield
    except TimeoutError as exc:
        if timer.expired():
            raise ReadDeadlineError from exc
        raise
    finally:
        _deadline.reset(token)
