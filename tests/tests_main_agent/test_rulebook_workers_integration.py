"""Tests for Phase 4 BrowserAgent and DesktopAgent rulebook integration."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from agent.rulebook import RulebookValidationError, clear_compile_cache, reset_rulebook_cache
from browser_agent import llm as browser_llm_module
from browser_agent.context import ContextManager as BrowserContextManager
from browser_agent.message_manager import LEGACY_SYSTEM_PROMPT as BROWSER_LEGACY_PROMPT, MessageManager
from browser_agent.models import BrowserAgentState, BrowserObservation, BrowserTask, ToolCall
from browser_agent.tools.registry import BrowserToolRegistry
from browser_agent.trace_viewer import BrowserTraceRecorder
from browser_agent.verification import verify_completion
from desktop_agent.context import ContextManager as DesktopContextManager
from desktop_agent.llm import LLMEngine as DesktopLLMEngine
from desktop_agent.prompts import (
    DEFAULT_CONSTRAINTS,
    DEFAULT_INSTRUCTIONS,
    LEGACY_SYSTEM_PROMPT as DESKTOP_LEGACY_PROMPT,
    SYSTEM_PROMPT as DESKTOP_SYSTEM_PROMPT,
)
from desktop_agent.tools.registry import ToolRegistry as DesktopToolRegistry
from desktop_agent.tracer import TraceRecorder as DesktopTraceRecorder


def _make_browser_registry():
    page = Mock()
    page.url = "https://example.com"
    page.title.return_value = "Example"
    page.is_closed.return_value = False
    session = Mock()
    session.get_active_page.return_value = page
    session.get_pages.return_value = [page]
    return BrowserToolRegistry(session)


def test_browser_message_manager_uses_rulebook_and_deterministic_tool_order(monkeypatch):
    monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "1")
    registry = _make_browser_registry()
    tools_spec = registry.describe_compact(include_all=True)
    tool_names = [line.split("(", 1)[0][2:] for line in tools_spec.splitlines() if line.startswith("- ")]
    assert tool_names == sorted(tool_names)

    obs = BrowserObservation(url="https://example.com/page", title="Dynamic Title")
    state = BrowserAgentState(task=BrowserTask(objective="Dynamic objective XYZ"), current_observation=obs)
    mm = MessageManager(state.task)
    messages = BrowserContextManager.build_messages(state, registry, mm)
    sys_text = messages[0]["content"]

    assert "CORE-001" in sys_text
    assert "BROWSER-001" in sys_text
    assert "DESKTOP-001" not in sys_text
    assert "Dynamic objective XYZ" not in sys_text
    assert "https://example.com/page" not in sys_text
    assert mm.last_compiled is not None
    assert mm.last_compiled.tool_schema_hash == registry.tools_schema_hash(include_all=True)

    # Tool registry change alters tool_schema_hash and cache_prefix_key
    mm_changed = MessageManager(
        state.task,
        tools_spec=tools_spec + "\n- synthetic_new_tool(): extra",
        tool_schema_hash="changed_hash_1234",
    )
    mm_changed.compile_system_message()
    assert mm_changed.last_compiled is not None
    assert mm_changed.last_compiled.cache_prefix_key != mm.last_compiled.cache_prefix_key

    # Legacy fallback flag restores pre-migration prompt
    monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "0")
    mm_legacy = MessageManager(state.task, tools_spec=tools_spec)
    assert mm_legacy.system_message["content"].startswith(BROWSER_LEGACY_PROMPT)


def test_browser_llm_and_verification_record_rulebook_metadata(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "1")
    registry = _make_browser_registry()
    obs = BrowserObservation(url="https://example.com", title="Home")
    state = BrowserAgentState(task=BrowserTask(objective="Check home"), current_observation=obs)
    mm = MessageManager(state.task)
    prompt_messages = BrowserContextManager.build_messages(state, registry, mm)

    fake_resp = SimpleNamespace(
        id="b-1",
        model="browser-model",
        system_fingerprint="fp-b",
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content='{"actions":[{"name":"done","parameters":{"answer":"ok","evidence_ids":["e1"]}}]}'),
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=2000,
            completion_tokens=50,
            total_tokens=2050,
            prompt_tokens_details=SimpleNamespace(cached_tokens=1200),
        ),
    )
    trace_dir = tmp_path / "browser_trace"
    with patch.object(browser_llm_module.litellm, "completion", return_value=fake_resp):
        with BrowserTraceRecorder("bt1", "Check home", trace_dir):
            browser_llm_module.LLMEngine.decide(prompt_messages, model_name="browser-model")

    events = [
        json.loads(line)
        for line in (trace_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    req = next(e["data"] for e in events if e["event"] == "request_started")
    rsp = next(e["data"] for e in events if e["event"] == "response_received")
    assert req["agent"] == "browser"
    assert req["llm_phase"] == "execution"
    assert req["rulebook_version"] == "1.0.0"
    assert req["pack_ids"] == ["core", "browser"]
    assert req["tool_schema_hash"] == registry.tools_schema_hash(include_all=True)
    assert req["cache_prefix_key"]
    assert rsp["usage"]["cached_tokens"] == 1200
    assert rsp["usage"]["cache_status"] == "hit"

    # verify_completion uses compiled verification pack
    captured_ver = {}

    def fake_ver_call(messages, **kwargs):
        captured_ver["messages"] = messages
        return '{"verified": true, "reason": "Observed"}'

    with patch("browser_agent.verification.LLMEngine.call", side_effect=fake_ver_call):
        ok, _ = verify_completion(state, {"success": True, "answer": "ok", "evidence": [{"id": "e1"}]})
    assert ok is True
    assert "VERIFY-003" in captured_ver["messages"][0]["content"]


def test_desktop_llm_uses_rulebook_records_metadata_and_keeps_tool_order(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "1")
    reg = DesktopToolRegistry()
    formatted = DesktopContextManager.format_tools(reg)
    names = [line.split("(", 1)[0][2:] for line in formatted.splitlines() if line.startswith("- ")]
    assert names == sorted(names)
    assert len(DesktopContextManager.tools_schema_hash(reg)) == 16

    for item in (*DEFAULT_INSTRUCTIONS, *DEFAULT_CONSTRAINTS):
        assert DESKTOP_SYSTEM_PROMPT.count(item) == 1
    assert "CORE-001" in DESKTOP_SYSTEM_PROMPT
    assert "DESKTOP-001" in DESKTOP_SYSTEM_PROMPT
    assert "BROWSER-001" not in DESKTOP_SYSTEM_PROMPT

    fake_resp = SimpleNamespace(
        model="desk-model",
        id="d-1",
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content='{"milestone_satisfied": true, "evidence": "ok"}'))],
        usage=SimpleNamespace(
            prompt_tokens=1800,
            completion_tokens=30,
            total_tokens=1830,
            prompt_tokens_details=SimpleNamespace(cached_tokens=0),
        ),
    )
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: fake_resp)))
    trace_dir = tmp_path / "desktop_trace"
    with patch.object(DesktopLLMEngine, "get_client", return_value=fake_client):
        with DesktopTraceRecorder("dt1", "Check window", str(trace_dir)) as rec:
            DesktopLLMEngine.call("Dynamic desktop observation")
            trace_file = rec.path

    events = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
    req = next(e["data"] for e in events if e["event"] == "request_started")
    rsp = next(e["data"] for e in events if e["event"] == "response_received")
    assert req["agent"] == "desktop"
    assert req["rulebook_version"] == "1.0.0"
    assert req["pack_ids"] == ["core", "desktop"]
    assert rsp["usage"]["cached_tokens"] == 0
    assert rsp["usage"]["cached_tokens_known"] is True
    assert rsp["usage"]["cache_status"] == "miss"

    # Legacy fallback flag restores pre-migration Desktop system prompt
    monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "0")
    captured_legacy = []
    fake_client2 = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: (captured_legacy.append(kw), fake_resp)[1]))
    )
    with patch.object(DesktopLLMEngine, "get_client", return_value=fake_client2):
        DesktopLLMEngine.call("Dynamic desktop observation")
    assert captured_legacy[0]["messages"][0]["content"] == DESKTOP_LEGACY_PROMPT


def test_desktop_and_browser_fail_closed_when_rulebook_invalid(monkeypatch):
    monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "1")
    reset_rulebook_cache()
    clear_compile_cache()
    try:
        with patch("agent.rulebook.compiler.get_rulebook", side_effect=RulebookValidationError(["corrupt"])):
            with pytest.raises(RulebookValidationError):
                MessageManager(BrowserTask(objective="Browse")).system_message
            with pytest.raises(RulebookValidationError):
                DesktopLLMEngine.call("Ping")
    finally:
        reset_rulebook_cache()
        clear_compile_cache()
