"""Shared monotonic execution deadline and verification-tail budget context."""

from __future__ import annotations

from contextlib import contextmanager
import contextvars
from dataclasses import dataclass
import time
from typing import Iterator, Optional


@dataclass
class BudgetSnapshot:
    deadline_monotonic: Optional[float]
    reserved_tail_seconds: float = 0.0

    def remaining_seconds(self, *, reserve_tail: bool = False) -> Optional[float]:
        if self.deadline_monotonic is None:
            return None
        tail = self.reserved_tail_seconds if reserve_tail else 0.0
        return max(0.0, self.deadline_monotonic - tail - time.monotonic())


_budget_var: contextvars.ContextVar[Optional[BudgetSnapshot]] = contextvars.ContextVar(
    "atlas_execution_budget",
    default=None,
)


def compute_reserved_tail(total_seconds: float) -> float:
    if total_seconds < 60.0:
        return 0.0
    return min(30.0, max(10.0, round(total_seconds * 0.1, 2)))


@contextmanager
def bind_budget(
    deadline_monotonic: Optional[float],
    reserved_tail_seconds: float = 0.0,
) -> Iterator[BudgetSnapshot]:
    snapshot = BudgetSnapshot(
        deadline_monotonic=deadline_monotonic,
        reserved_tail_seconds=max(0.0, float(reserved_tail_seconds)),
    )
    token = _budget_var.set(snapshot)
    try:
        yield snapshot
    finally:
        _budget_var.reset(token)


def get_budget() -> Optional[BudgetSnapshot]:
    return _budget_var.get()


def extend_active_deadline(paused_seconds: float) -> None:
    snap = _budget_var.get()
    if snap is not None and snap.deadline_monotonic is not None and paused_seconds > 0:
        snap.deadline_monotonic += paused_seconds


def remaining_seconds(*, reserve_tail: bool = False) -> Optional[float]:
    snap = _budget_var.get()
    if snap is None:
        return None
    return snap.remaining_seconds(reserve_tail=reserve_tail)


def clamp_timeout(
    requested_seconds: float,
    *,
    minimum_seconds: float = 0.5,
    reserve_tail: bool = False,
) -> float:
    rem = remaining_seconds(reserve_tail=reserve_tail)
    if rem is None:
        return requested_seconds
    return min(requested_seconds, max(minimum_seconds, rem))


def clamp_timeout_ms(
    requested_ms: int,
    *,
    minimum_ms: int = 500,
    reserve_tail: bool = False,
) -> int:
    rem = remaining_seconds(reserve_tail=reserve_tail)
    if rem is None:
        return requested_ms
    rem_ms = int(rem * 1000.0)
    return min(requested_ms, max(minimum_ms, rem_ms))
