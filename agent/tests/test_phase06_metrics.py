import json
from pathlib import Path
from types import SimpleNamespace

from agent.benchmark_suite import BENCHMARK_TASKS, extract_run_metrics


def _write(path: Path, events):
    path.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")


def test_metrics_classify_scheduler_stalls_and_trace_quality(tmp_path):
    trace = tmp_path / "main.jsonl"
    _write(trace, [
        {"timestamp": "2026-01-01T00:00:00+00:00", "phase": "SCHEDULER", "event": "stalled", "data": {}},
        {"timestamp": "2026-01-01T00:00:01+00:00", "phase": "RESULT", "event": "task_finished", "data": {}},
        {"timestamp": "bad", "phase": "TRACE", "event": "ignored", "data": {}},
    ])
    result = SimpleNamespace(
        status=SimpleNamespace(value="FAILED"),
        steps_completed=0,
        steps_total=2,
        steps_failed=1,
        trace_path=str(trace),
        trace_html_path=None,
        errors=["Scheduler stalled: no executable steps remain"],
    )
    metrics = extract_run_metrics(BENCHMARK_TASKS[1], result, 3.0)
    assert metrics["failure_class"] == "scheduler_stall"
    assert metrics["scheduler_stalls"] == 1
    assert metrics["trace_quality"] == "complete"
    assert metrics["main_trace_span_s"] == 1.0


def test_metrics_mark_malformed_trace_lines(tmp_path):
    trace = tmp_path / "main.jsonl"
    trace.write_text("not-json\n", encoding="utf-8")
    result = SimpleNamespace(
        status=SimpleNamespace(value="COMPLETED"),
        steps_completed=1,
        steps_total=1,
        steps_failed=0,
        trace_path=str(trace),
        trace_html_path=None,
        errors=[],
    )
    metrics = extract_run_metrics(BENCHMARK_TASKS[1], result, 1.0)
    assert metrics["trace_quality"] == "malformed_main_trace"
    assert metrics["main_trace_malformed_lines"] == 1
