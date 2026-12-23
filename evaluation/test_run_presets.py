from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import AgentStatus
from agent.benchmark_presets import catalog
from evaluation.run_presets import (
    REGRESSION_IDS,
    extract_scripted_reply,
    main,
    normalize_task_id,
    resolve_selection,
    run_single_preset,
)


def test_task_selection_and_scripted_reply_extraction():
    all_entries = catalog()
    assert [e["id"] for e in resolve_selection(all_entries, regression=True)] == REGRESSION_IDS
    assert [e["id"] for e in resolve_selection(all_entries, tasks=["4", "t13"])] == ["T04", "T13"]

    t17 = next(e for e in all_entries if e["id"] == "T17")
    reply_17 = extract_scripted_reply(t17["follow_up"])
    assert "omjain-12" in reply_17
    assert "Clarification" not in reply_17

    t19 = next(e for e in all_entries if e["id"] == "T19")
    assert extract_scripted_reply(t19["follow_up"]) == "Cancel the cleanup. Keep Drive unchanged."
    assert normalize_task_id("7") == "T07"


def test_dry_run_preset_runner(tmp_path, monkeypatch):
    monkeypatch.setattr("agent.benchmark_presets.RUNS", tmp_path / "runs")
    all_entries = catalog()[:2]
    res = run_single_preset(all_entries[0], dry_run=True)
    assert res["status"] == "DRY_RUN"
    assert res["success"] is True
    assert Path(res["root"]).is_dir()


def test_preset_runner_handles_scripted_followup_and_writes_report(tmp_path, monkeypatch):
    monkeypatch.setattr("evaluation.run_presets.ROOT_DIR", tmp_path)
    monkeypatch.setattr("agent.benchmark_presets.RUNS", tmp_path / "runs")
    seen_runs = []

    class FakeAgent:
        def __init__(self, browser_agent=None, desktop_agent=None, human_handler=None):
            self._state = SimpleNamespace(
                session_id="sess-1",
                plan=[],
                action_outcomes=[{"status": "confirmed"}],
            )
            self.calls = 0

        def run(self, message: str):
            self.calls += 1
            seen_runs.append(message)
            if self.calls == 1:
                return SimpleNamespace(
                    status=AgentStatus.WAITING_FOR_HUMAN,
                    steps_completed=0,
                    steps_total=1,
                    steps_failed=0,
                    errors=[],
                    trace_path=None,
                    trace_html_path=None,
                )
            return SimpleNamespace(
                status=AgentStatus.COMPLETED,
                steps_completed=1,
                steps_total=1,
                steps_failed=0,
                errors=[],
                trace_path=None,
                trace_html_path=None,
            )

    with patch("evaluation.run_presets.MainAgent", FakeAgent):
        rc = main(["--tasks", "T17", "--non-interactive", "--label", "test-ab"])

    assert rc == 0
    assert len(seen_runs) == 2
    assert "omjain-12" in seen_runs[1]
    json_files = list((tmp_path / "logs").glob("presets_test-ab_*.json"))
    md_files = list((tmp_path / "logs").glob("presets_test-ab_*.md"))
    assert len(json_files) == 1 and len(md_files) == 1
    payload = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert payload["label"] == "test-ab"
    assert payload["records"][0]["action_outcomes_confirmed"] == 1
