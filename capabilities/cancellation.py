"""Cooperative run cancellation shared across MainAgent, BrowserAgent, and DesktopAgent.

Stores an optional threading.Event in a ContextVar so it propagates cleanly across
contextvars.copy_context() worker threads without polluting Pydantic models or traces.
"""

from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FuturesTimeoutError
from contextlib import contextmanager
import contextvars
import threading
import time
from typing import Any, Iterator, Optional


class RunCancelledError(Exception):
    """Raised when the user cancels an active run."""


_cancel_event_var: contextvars.ContextVar[Optional[threading.Event]] = contextvars.ContextVar(
    "atlas_cancel_event",
    default=None,
)


@contextmanager
def bind_cancel_event(event: Optional[threading.Event]) -> Iterator[None]:
    token = _cancel_event_var.set(event)
    try:
        yield
    finally:
        _cancel_event_var.reset(token)


def get_cancel_event() -> Optional[threading.Event]:
    return _cancel_event_var.get()


def is_cancelled() -> bool:
    event = _cancel_event_var.get()
    return bool(event is not None and event.is_set())


def raise_if_cancelled(message: str = "Task cancelled by user.") -> None:
    if is_cancelled():
        raise RunCancelledError(message)


def wait_future_cancellable(
    future: Future[Any],
    timeout: Optional[float] = None,
    poll_interval: float = 0.25,
) -> Any:
    """Wait for a concurrent.futures.Future while waking up promptly on cancellation."""
    deadline = (time.monotonic() + timeout) if timeout is not None else None
    while True:
        raise_if_cancelled()
        wait_for = poll_interval
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FuturesTimeoutError()
            wait_for = min(poll_interval, remaining)
        attempt_started = time.monotonic()
        try:
            result = future.result(timeout=wait_for)
        except FuturesTimeoutError:
            elapsed = time.monotonic() - attempt_started
            if wait_for >= 0.05 and elapsed < wait_for * 0.5:
                raise
            if deadline is not None and time.monotonic() >= deadline:
                raise
            continue
        raise_if_cancelled()
        return result
