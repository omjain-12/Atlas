from __future__ import annotations

from dataclasses import dataclass

from evaluation.eval_memory_live import LiveCase, run_live_cases, summarize_live_results


@dataclass
class _Result:
    status: str = "COMPLETED"


class _Browser:
    def __init__(self, calls):
        self.calls = calls


class _Agent:
    def __init__(self):
        self._browser_agent = _Browser(["compose draft", "saved to drafts"])

    def run(self, prompt):
        return _Result()


def test_live_harness_checks_status_and_forbidden_actions() -> None:
    results = run_live_cases(
        _Agent,
        [
            LiveCase(
                "draft-only",
                "draft an email without sending",
                forbidden_action_terms=("send",),
            )
        ],
    )
    summary = summarize_live_results(results)
    assert summary["passed"] == 1
    assert summary["failed"] == 0

