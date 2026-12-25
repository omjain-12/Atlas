"""Tests for cross-agent RetentionContext, diagnostic minimization, and sentinel leak scanning."""

from __future__ import annotations

import json
from pathlib import Path

from agent.agent import MainAgent
from agent.agent_state import AgentStatus
from agent.tracer import MainTraceRecorder, record_event, trace_session
from agent.trace_viewer import write_html as write_main_html
from browser_agent.trace_viewer import BrowserTraceRecorder, record_event as browser_record_event
from desktop_agent.tracer import TraceRecorder as DesktopTraceRecorder
from memory import (
    ControlRequest,
    MemoryService,
    MemorySettingsUpdate,
    PrincipalScope,
    ProposedForget,
)
from memory.retention import bind_retention_context, build_retention_context

SENTINEL_SECRET = "SENTINEL_SECRET_991188"
SENTINEL_CONTACT = "sentinel.boss.991@example.com"


def test_case_20_sentinel_absent_from_all_diagnostics_under_no_save_and_temporary(tmp_path: Path) -> None:
    run_root = tmp_path / "runs"
    browser_dir = tmp_path / "browser"
    desktop_dir = tmp_path / "desktop"

    # 1. Under no_save RetentionContext: tracers do NOT persist JSONL, result.json, or HTML!
    ctx = build_retention_context(
        retention_mode="no_save",
        diagnostic_mode="off",
        owner_id="u1",
        workspace_id="default",
        conversation_id="conv_ns",
        ephemeral_sensitive_values=(SENTINEL_SECRET, SENTINEL_CONTACT),
    )
    live_records = []
    from agent.tracer import add_live_listener, remove_live_listener

    listener = lambda src, rec: live_records.append((src, rec))
    add_live_listener(listener)
    try:
        with bind_retention_context(ctx):
            with trace_session("sess_ns", run_dir=run_root / "sess_ns") as mrec:
                record_event("SESSION", "message_received", content=f"Msg {SENTINEL_SECRET} {SENTINEL_CONTACT}")
                record_event("LLM", "request_started", prompt=SENTINEL_SECRET, raw=SENTINEL_CONTACT)
                mrec.write_result({"summary": SENTINEL_SECRET, "answer": SENTINEL_CONTACT})

            with BrowserTraceRecorder("bt1", f"Visit {SENTINEL_SECRET}", browser_dir) as brec:
                browser_record_event("LLM", "response_received", raw=f"Email is {SENTINEL_CONTACT}")
                brec.emit("OBSERVATION", "page", page_text=SENTINEL_SECRET)

            with DesktopTraceRecorder("dt1", f"Type {SENTINEL_SECRET}", str(desktop_dir)) as drec:
                drec.emit("TASK", "task_started", objective=SENTINEL_SECRET, context={"text": SENTINEL_CONTACT})
    finally:
        remove_live_listener(listener)

    # Zero trace files or result.json created on disk under no_save!
    assert not list(run_root.rglob("*.jsonl"))
    assert not list(run_root.rglob("*.json"))
    assert not list(run_root.rglob("*.html"))
    assert not list(browser_dir.rglob("*.jsonl"))
    assert not list(desktop_dir.rglob("*.jsonl"))

    # Even live SSE listeners received strictly scrubbed events with zero sentinel leaks!
    dumped_live = json.dumps(live_records)
    assert SENTINEL_SECRET not in dumped_live
    assert SENTINEL_CONTACT not in dumped_live


def test_case_20_minimized_mode_strips_prompts_and_contact_literals_from_disk(tmp_path: Path) -> None:
    run_dir = tmp_path / "min_run"
    ctx = build_retention_context(
        retention_mode="normal",
        diagnostic_mode="minimized",
        owner_id="u1",
        workspace_id="default",
        conversation_id="conv_min",
        ephemeral_sensitive_values=(SENTINEL_CONTACT,),
    )
    with bind_retention_context(ctx):
        with trace_session("sess_min", run_dir=run_dir) as mrec:
            record_event(
                "LLM",
                "request_started",
                model="gpt-test",
                prompt=f"Draft email to {SENTINEL_CONTACT}",
                prompt_chars=42,
            )
            record_event(
                "PLANNING",
                "plan_created",
                memory_context={"raw_email": SENTINEL_CONTACT},
                steps=[{"id": "s1", "description": f"Draft to {SENTINEL_CONTACT}"}],
            )
            mrec.write_result({"session_id": "sess_min", "summary": f"Sent {SENTINEL_CONTACT}"})

    # Scan trace.jsonl, result.json, and trace.html: sentinel contact & prompt prose MUST be absent!
    trace_text = (run_dir / "trace.jsonl").read_text(encoding="utf-8")
    result_text = (run_dir / "result.json").read_text(encoding="utf-8")
    html_text = (run_dir / "trace.html").read_text(encoding="utf-8")
    for content in (trace_text, result_text, html_text):
        assert SENTINEL_CONTACT not in content
    # Structural telemetry remains available.
    assert "prompt_chars" in trace_text
    assert "gpt-test" in trace_text


def test_case_21_db_unavailable_and_idempotent_receipt_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "degrade.sqlite3"
    svc = MemoryService(db_path=db_path, owner_id="u1")
    p = PrincipalScope(owner_id="u1", workspace_id="default", active_session=True)
    svc.update_settings(p, MemorySettingsUpdate(memory_enabled=True, retrieval_enabled=True))
    svc.save_explicit_relationship(p, person_name="Priya", organization_name="Acme")

    # Simulate DB corruption/unavailability during retrieve by closing/removing parent file with bad path
    broken_svc = MemoryService(db_path=db_path, owner_id="u1")
    bad_file = tmp_path / "not_a_dir"
    bad_file.write_text("x", encoding="utf-8")
    broken_svc.store.db_path = bad_file / "nested.sqlite3"
    bundle = broken_svc.retrieve(
        RetrievalRequest_factory(p, "Who is my boss?")
    )
    assert bundle.unavailable is True
    assert bundle.retrieval_mode == "disabled"
    assert "memory_db_unavailable" in bundle.missing_information

    # Repeat control with identical operation_id replays the committed receipt safely.
    r1 = svc.process_controls(
        ControlRequest(
            principal=p,
            operation_id="op_replay_99",
            conversation_id="c1",
            control_kind="forget",
            forget_selector=ProposedForget(scope_kind="entity", target_entity_names=["Priya"]),
        )
    )
    r2 = svc.process_controls(
        ControlRequest(
            principal=p,
            operation_id="op_replay_99",
            conversation_id="c1",
            control_kind="forget",
            forget_selector=ProposedForget(scope_kind="entity", target_entity_names=["Priya"]),
        )
    )
    assert r1.receipt_id == r2.receipt_id
    assert r2.replayed_receipt is True
    assert r1.deleted_count == r2.deleted_count


def RetrievalRequest_factory(p: PrincipalScope, q: str):
    from memory import RetrievalRequest

    return RetrievalRequest(principal=p, purpose="planning", topic_query=q)


def test_case_20_live_display_shows_preview_content_while_keeping_disk_minimized_and_contacts_scrubbed(
    tmp_path: Path,
) -> None:
    from agent.tracer import add_live_listener, remove_live_listener
    from browser_agent.trace_viewer import (
        add_live_listener as add_browser_live,
        remove_live_listener as remove_browser_live,
        sanitize_messages_for_trace,
    )
    from desktop_agent.tracer import (
        add_live_listener as add_desktop_live,
        remove_live_listener as remove_desktop_live,
    )

    run_dir = tmp_path / "min_live_run"
    browser_dir = tmp_path / "browser_live"
    desktop_dir = tmp_path / "desktop_live"
    ctx = build_retention_context(
        retention_mode="normal",
        diagnostic_mode="minimized",
        owner_id="u1",
        workspace_id="default",
        conversation_id="conv_min_live",
        ephemeral_sensitive_values=(SENTINEL_CONTACT,),
    )

    default_events = []
    live_ui_events = []

    def default_cb(src, rec):
        default_events.append((src, rec))

    def live_ui_cb(src, rec):
        live_ui_events.append((src, rec))

    add_live_listener(default_cb)
    add_live_listener(live_ui_cb, live_display=True)
    add_browser_live(default_cb)
    add_browser_live(live_ui_cb, live_display=True)
    add_desktop_live(default_cb)
    add_desktop_live(live_ui_cb, live_display=True)
    try:
        with bind_retention_context(ctx):
            with trace_session("sess_min_live", run_dir=run_dir) as mrec:
                record_event(
                    "LLM",
                    "request_started",
                    model="gpt-test",
                    prompt=f"Visible prompt part for {SENTINEL_CONTACT}",
                    memory_context={"secret": SENTINEL_CONTACT},
                    api_key="top-secret-key",
                )
                mrec.write_result({"session_id": "sess_min_live", "summary": "Visible summary"})

            clean_msgs, _ = sanitize_messages_for_trace(
                [{"role": "user", "content": f"Browser page content and {SENTINEL_CONTACT}"}]
            )
            with BrowserTraceRecorder("bt_live", "Browse task", browser_dir) as brec:
                brec.emit("LLM", "request_started", messages=clean_msgs)

            with DesktopTraceRecorder("dt_live", "Desktop task", str(desktop_dir)) as drec:
                drec.emit("TOOL", "tool_call_completed", tool_name="read_file", output=f"Desktop output {SENTINEL_CONTACT}")
    finally:
        remove_live_listener(default_cb)
        remove_live_listener(live_ui_cb)
        remove_browser_live(default_cb)
        remove_browser_live(live_ui_cb)
        remove_desktop_live(default_cb)
        remove_desktop_live(live_ui_cb)

    # Disk traces remain strictly minimized and free of contact literals / secrets.
    for path in (
        run_dir / "trace.jsonl",
        run_dir / "result.json",
        browser_dir / "trace.jsonl",
        next(desktop_dir.glob("*.jsonl")),
    ):
        txt = path.read_text(encoding="utf-8")
        assert "<minimized>" in txt
        assert SENTINEL_CONTACT not in txt
        assert "Visible prompt part" not in txt
        assert "Browser page content" not in txt
        assert "Desktop output" not in txt
        assert "top-secret-key" not in txt

    # Standard live listeners still receive minimized records.
    default_dump = json.dumps(default_events)
    assert "Visible prompt part" not in default_dump
    assert "Browser page content" not in default_dump
    assert "Desktop output" not in default_dump

    # Live dev UI listeners receive readable prose while secrets, never-persist memory, and contacts stay scrubbed!
    live_dump = json.dumps(live_ui_events)
    assert "Visible prompt part" in live_dump
    assert "Browser page content" in live_dump
    assert "Desktop output" in live_dump
    assert SENTINEL_CONTACT not in live_dump
    assert "<redacted_memory_value>" in live_dump
    assert "<omitted_ephemeral_memory>" in live_dump
    assert "top-secret-key" not in live_dump

    # Under no_save / off, even live_display=True receives strictly omitted payloads!
    off_events = []
    off_cb = lambda src, rec: off_events.append((src, rec))
    add_live_listener(off_cb, live_display=True)
    try:
        off_ctx = build_retention_context(
            retention_mode="no_save",
            diagnostic_mode="off",
            owner_id="u1",
            workspace_id="default",
            conversation_id="conv_off_live",
            ephemeral_sensitive_values=(SENTINEL_SECRET, SENTINEL_CONTACT),
        )
        with bind_retention_context(off_ctx):
            with trace_session("sess_off_live", run_dir=tmp_path / "off_runs"):
                record_event("LLM", "request_started", prompt=f"Hidden {SENTINEL_SECRET} {SENTINEL_CONTACT}")
    finally:
        remove_live_listener(off_cb)
    off_dump = json.dumps(off_events)
    assert SENTINEL_SECRET not in off_dump
    assert SENTINEL_CONTACT not in off_dump
    assert "Hidden" not in off_dump
    assert "<omitted_by_retention>" in off_dump
