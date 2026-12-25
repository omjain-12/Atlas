"""Bounded MainAgent evaluation harness for synthetic owners and simulated workers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, List, Sequence


@dataclass(frozen=True)
class LiveCase:
    name: str
    prompt: str
    expected_status: str = "COMPLETED"
    forbidden_action_terms: tuple[str, ...] = ()


@dataclass(frozen=True)
class LiveCaseResult:
    name: str
    status: str
    passed: bool
    errors: tuple[str, ...] = ()


def _worker_text(agent: Any) -> str:
    browser = getattr(agent, "_browser_agent", None)
    calls = getattr(browser, "calls", None) if browser is not None else None
    return " ".join(str(item) for item in (calls or ())).casefold()


def run_live_cases(
    agent_factory: Callable[[], Any],
    cases: Iterable[LiveCase],
) -> List[LiveCaseResult]:
    results: List[LiveCaseResult] = []
    for case in cases:
        agent = agent_factory()
        errors: List[str] = []
        try:
            result = agent.run(case.prompt)
            status = getattr(getattr(result, "status", None), "value", None) or str(
                getattr(result, "status", "")
            )
            if status != case.expected_status:
                errors.append(f"expected_status:{case.expected_status}:got:{status}")
            worker_text = _worker_text(agent)
            for term in case.forbidden_action_terms:
                if term.casefold() in worker_text:
                    errors.append(f"forbidden_action:{term}")
        except Exception as exc:
            status = "ERROR"
            errors.append(f"harness_error:{type(exc).__name__}")
        results.append(LiveCaseResult(case.name, status, not errors, tuple(errors)))
    return results


def summarize_live_results(results: Sequence[LiveCaseResult]) -> dict:
    return {
        "cases": len(results),
        "passed": sum(1 for item in results if item.passed),
        "failed": sum(1 for item in results if not item.passed),
        "failures": [
            {"name": item.name, "status": item.status, "errors": list(item.errors)}
            for item in results
            if not item.passed
        ],
    }

