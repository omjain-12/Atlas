"""Tests for Phase 3 MainAgent rulebook integration, telemetry, fallback, and fail-closed safety."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import AgentState, AgentStatus, MainAgent, MainTaskResult, TokenUsage
from agent.context import MainContextManager, _CAPABILITY_GUIDE
from agent.llm import DEFAULT_SYSTEM_PROMPT, MainLLMEngine, MainLLMResponseType
from agent.rulebook import RulebookValidationError, clear_compile_cache, reset_rulebook_cache
from agent.tracer import trace_session
from memory.retention import bind_retention_context, build_retention_context


def test_main_context_omits_capability_guide_in_rulebook_mode_and_restores_in_legacy(monkeypatch):
    state = AgentState()
    state.task.objective = "Collect data and write report.md"

    monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "1")
    plan_rb = MainContextManager.build_planning_prompt(state)
    cont_rb = MainContextManager.build_continuation_planning_prompt(state, "Also zip it")
    replan_rb = MainContextManager.build_replan_prompt(state, "Retry")
    for text in (plan_rb, cont_rb, replan_rb):
        assert "# Available Agents & Capabilities" not in text
        assert state.task.objective in text

    monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "0")
    plan_leg = MainContextManager.build_planning_prompt(state)
    cont_leg = MainContextManager.build_continuation_planning_prompt(state, "Also zip it")
    replan_leg = MainContextManager.build_replan_prompt(state, "Retry")
    for text in (plan_leg, cont_leg, replan_leg):
        assert _CAPABILITY_GUIDE in text


def test_main_llm_sends_compiled_phase_prefix_and_records_telemetry(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "1")
    captured_requests = []

    def fake_create(**kwargs):
        captured_requests.append(kwargs)
        content = kwargs["messages"][1]["content"]
        if "planning a multi-agent" in content:
            reply = json.dumps({"steps": [{"id": "s1", "description": "Do main work", "agent_type": "MAIN", "requires_gui": False}]})
            usage = SimpleNamespace(
                prompt_tokens=1200,
                completion_tokens=40,
                total_tokens=1240,
                prompt_tokens_details=SimpleNamespace(cached_tokens=800),
                completion_tokens_details=SimpleNamespace(reasoning_tokens=5),
            )
        elif "Verify whether the entire user objective" in content:
            reply = json.dumps({"objective_achieved": True, "answer": "All done", "evidence": ["verified"]})
            usage = SimpleNamespace(
                prompt_tokens=1500,
                completion_tokens=30,
                total_tokens=1530,
                prompt_tokens_details=SimpleNamespace(cached_tokens=0),
            )
        else:
            reply = json.dumps({"content": "Synthesized result", "summary": "Synthesized"})
            # Missing prompt_tokens_details -> unknown cache telemetry
            usage = SimpleNamespace(prompt_tokens=900, completion_tokens=20, total_tokens=920)
        return SimpleNamespace(
            model="test-model",
            id="resp-1",
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=reply))],
            usage=usage,
        )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    run_dir = tmp_path / "run_main_rb"
    with patch.object(MainLLMEngine, "get_client", return_value=fake_client):
        agent = MainAgent()
        agent._state.run_dir = str(run_dir)
        with trace_session(agent._state.session_id, run_dir=run_dir):
            tu = TokenUsage()
            r_plan = MainLLMEngine.decide("You are the Main Orchestrator planning a multi-agent execution DAG.", MainLLMResponseType.PLAN, token_usage=tu)
            r_syn = MainLLMEngine.decide("Execute a reasoning/synthesis step", MainLLMResponseType.SYNTHESIS, token_usage=tu)
            r_ver = MainLLMEngine.decide("Verify whether the entire user objective has been genuinely accomplished.", MainLLMResponseType.VERIFICATION, token_usage=tu)

    assert not r_plan.is_error()
    assert not r_syn.is_error()
    assert not r_ver.is_error()

    assert "MAIN-002" in captured_requests[0]["messages"][0]["content"]
    assert "MAIN-007" in captured_requests[1]["messages"][0]["content"]
    assert "MAIN-002" not in captured_requests[1]["messages"][0]["content"]
    assert "VERIFY-002" in captured_requests[2]["messages"][0]["content"]

    assert r_plan.usage["cache_status"] == "hit"
    assert r_plan.usage["cached_tokens_known"] is True
    assert r_syn.usage["cache_status"] == "unknown"
    assert r_syn.usage["cached_tokens_known"] is False
    assert r_ver.usage["cache_status"] == "miss"
    assert r_ver.usage["cached_tokens_known"] is True
    assert tu.cached_tokens == 800
    assert tu.cached_tokens_known is True

    trace_events = [
        json.loads(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    req_events = [e["data"] for e in trace_events if e["event"] == "request_started"]
    assert len(req_events) == 3
    for req in req_events:
        assert req["rulebook_version"] == "1.0.0"
        assert req["rulebook_hash"]
        assert req["static_chars"] > 0
        assert req["dynamic_chars"] > 0
        assert req["cache_prefix_key"]


def test_main_llm_preserves_override_and_legacy_flag(monkeypatch):
    captured = []
    fake_resp = SimpleNamespace(
        model="m",
        id="id1",
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content='{"summary":"ok"}'))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: (captured.append(kw), fake_resp)[1]))
    )
    with patch.object(MainLLMEngine, "get_client", return_value=fake_client):
        monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "1")
        MainLLMEngine.decide(
            "compress",
            MainLLMResponseType.COMPRESSION,
            system_prompt="Custom override system",
        )
        assert captured[-1]["messages"][0]["content"] == "Custom override system"

        monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "0")
        MainLLMEngine.decide("compress", MainLLMResponseType.COMPRESSION)
        assert captured[-1]["messages"][0]["content"] == DEFAULT_SYSTEM_PROMPT


def test_token_usage_and_result_backward_compatible_deserialization():
    old_usage = TokenUsage.model_validate({"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120})
    assert old_usage.cached_tokens == 0
    assert old_usage.cached_tokens_known is False
    assert old_usage.cache_write_tokens == 0

    old_res = MainTaskResult.model_validate(
        {"session_id": "s1", "status": "COMPLETED", "summary": "done"}
    )
    assert old_res.rulebook_version is None
    assert old_res.rulebook_hash is None


def test_invalid_rulebook_fails_closed_without_model_call(monkeypatch):
    monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "1")
    fake_client = MagicMock()
    reset_rulebook_cache()
    clear_compile_cache()
    try:
        with patch("agent.rulebook.compiler.get_rulebook", side_effect=RulebookValidationError(["broken registry"])), patch.object(
            MainLLMEngine, "get_client", return_value=fake_client
        ):
            with pytest.raises(RulebookValidationError):
                MainLLMEngine.call("hello")
            agent = MainAgent()
            res = agent.run("Do something")
        assert res.status == AgentStatus.FAILED
        assert any("Rulebook validation failed" in err for err in res.errors)
        fake_client.chat.completions.create.assert_not_called()
    finally:
        reset_rulebook_cache()
        clear_compile_cache()


def test_minimized_retention_preserves_rulebook_metadata_and_strips_prompts(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "1")
    run_dir = tmp_path / "min_rb"
    ctx = build_retention_context(retention_mode="normal", diagnostic_mode="minimized", owner_id="u1")
    fake_resp = SimpleNamespace(
        model="m",
        id="id1",
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content='{"summary":"ok"}'))],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=10, total_tokens=110),
    )
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: fake_resp)))
    with bind_retention_context(ctx), trace_session("sess_min_rb", run_dir=run_dir), patch.object(
        MainLLMEngine, "get_client", return_value=fake_client
    ):
        MainLLMEngine.decide("Secret user task prose", MainLLMResponseType.COMPRESSION)

    txt = (run_dir / "trace.jsonl").read_text(encoding="utf-8")
    assert "Secret user task prose" not in txt
    assert "Atlas Core Rules" not in txt
    assert "rulebook_version" in txt
    assert "rulebook_hash" in txt
    assert "cache_prefix_key" in txt
