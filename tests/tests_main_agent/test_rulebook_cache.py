from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import litellm
from openai import BadRequestError
import pytest

from agent.agent_state import TokenUsage
from agent.benchmark_suite import BENCHMARK_TASKS, extract_run_metrics, format_markdown_report
from agent.live_frontend import LiveRunManager
from agent.llm import MainLLMEngine, MainLLMResponseType
from agent.rulebook import (
    AgentScope,
    compile_prompt,
    extract_usage_telemetry,
    get_rulebook,
    resolve_provider_capabilities,
)
from agent.rulebook.cache_policy import (
    build_explicit_cache_key,
    build_provider_cache_request_options,
)
from agent.tracer import trace_session
from browser_agent.llm import LLMEngine as BrowserLLMEngine
from browser_agent.trace_viewer import trace_run as browser_trace_run
from desktop_agent.llm import LLMEngine as DesktopLLMEngine
from desktop_agent.tracer import trace_task as desktop_trace_task


def _make_openai_bad_request(message: str) -> BadRequestError:
    req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    resp = httpx.Response(400, request=req)
    return BadRequestError(message, response=resp, body={"error": {"message": message}})


def test_provider_capability_conservative_detection():
    caps_openai = resolve_provider_capabilities("gpt-4o", base_url=None)
    assert caps_openai.provider_name == "openai"
    assert caps_openai.prompt_cache_key_supported is True
    assert caps_openai.capability_state == "supported"

    caps_proxy = resolve_provider_capabilities(
        "gpt-4o", base_url="http://localhost:8000/v1"
    )
    assert caps_proxy.provider_name == "openai_compatible"
    assert caps_proxy.prompt_cache_key_supported is False
    assert caps_proxy.explicit_cache_breakpoint is False
    assert caps_proxy.capability_state == "unknown"

    caps_custom = resolve_provider_capabilities(
        "qwen.qwen3-235b-a22b-2507", base_url="https://proxy.example.com/v1"
    )
    assert caps_custom.provider_name == "openai_compatible"
    assert caps_custom.prompt_cache_key_supported is False
    assert caps_custom.explicit_cache_breakpoint is False

    caps_claude = resolve_provider_capabilities(
        "anthropic/claude-3-5-sonnet", client_kind="litellm"
    )
    assert caps_claude.provider_name == "anthropic"
    assert caps_claude.explicit_cache_breakpoint is True
    assert caps_claude.prompt_cache_key_supported is False

    caps_gemini = resolve_provider_capabilities("gemini/gemini-2.5-pro")
    assert caps_gemini.provider_name == "gemini"
    assert caps_gemini.automatic_prefix_caching is True
    assert caps_gemini.explicit_cache_breakpoint is False


def test_explicit_cache_key_varies_on_prefix_and_workspace_boundaries():
    rb = get_rulebook()
    c1 = compile_prompt(AgentScope.BROWSER, phase="execution", rulebook=rb, tool_schema_hash="t1")
    c2 = compile_prompt(AgentScope.BROWSER, phase="execution", rulebook=rb, tool_schema_hash="t2")

    k1 = build_explicit_cache_key(
        agent_role="browser", phase="execution", model="gpt-4o-2024-08-06", compiled=c1, workspace_id="ws-a"
    )
    k1_same_family = build_explicit_cache_key(
        agent_role="browser", phase="execution", model="gpt-4o", compiled=c1, workspace_id="ws-a"
    )
    k_tool_changed = build_explicit_cache_key(
        agent_role="browser", phase="execution", model="gpt-4o", compiled=c2, workspace_id="ws-a"
    )
    k_model_changed = build_explicit_cache_key(
        agent_role="browser", phase="execution", model="gpt-4.1", compiled=c1, workspace_id="ws-a"
    )
    k_ws_changed = build_explicit_cache_key(
        agent_role="browser", phase="execution", model="gpt-4o", compiled=c1, workspace_id="ws-b"
    )
    rb_bumped = rb.model_copy(
        update={"rulebook_version": "9.9.9", "rulebook_hash": "deadbeef" * 8}
    )
    c_bumped = compile_prompt(
        AgentScope.BROWSER, phase="execution", rulebook=rb_bumped, tool_schema_hash="t1"
    )
    k_rb_changed = build_explicit_cache_key(
        agent_role="browser", phase="execution", model="gpt-4o", compiled=c_bumped, workspace_id="ws-a"
    )

    assert len(k1) <= 64
    assert k1 == k1_same_family
    assert k1 != k_tool_changed
    assert k1 != k_model_changed
    assert k1 != k_ws_changed
    assert k1 != k_rb_changed


def test_unknown_and_proxy_providers_receive_no_extra_cache_params(monkeypatch):
    rb = get_rulebook()
    compiled = compile_prompt(AgentScope.MAIN, phase="planning", rulebook=rb)
    plain = [{"role": "system", "content": compiled.system_text}, {"role": "user", "content": "hi"}]

    caps_proxy = resolve_provider_capabilities("gpt-4o", base_url="http://127.0.0.1:4000/v1")
    kwargs, msgs, applied = build_provider_cache_request_options(
        capabilities=caps_proxy,
        compiled=compiled,
        agent_role="main",
        phase="planning",
        model="gpt-4o",
        messages=plain,
    )
    assert kwargs == {}
    assert msgs == plain
    assert applied is False

    # Anthropic breakpoints stay off unless ATLAS_PROMPT_CACHE_BREAKPOINTS_ENABLED=1
    caps_anthropic = resolve_provider_capabilities("anthropic/claude-3-5-sonnet", client_kind="litellm")
    kwargs_off, msgs_off, applied_off = build_provider_cache_request_options(
        capabilities=caps_anthropic,
        compiled=compiled,
        agent_role="browser",
        phase="execution",
        model="anthropic/claude-3-5-sonnet",
        messages=plain,
    )
    assert kwargs_off == {}
    assert isinstance(msgs_off[0]["content"], str)
    assert applied_off is False

    monkeypatch.setenv("ATLAS_PROMPT_CACHE_BREAKPOINTS_ENABLED", "1")
    kwargs_on, msgs_on, applied_on = build_provider_cache_request_options(
        capabilities=caps_anthropic,
        compiled=compiled,
        agent_role="browser",
        phase="execution",
        model="anthropic/claude-3-5-sonnet",
        messages=plain,
    )
    assert kwargs_on == {}
    assert isinstance(msgs_on[0]["content"], list)
    assert msgs_on[0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert applied_on is True


def test_main_llm_stable_prefix_with_varying_dynamic_suffix_and_cache_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("EXECUTION_MODELS_FULL", "gpt-4o")
    monkeypatch.delenv("BASE_URL", raising=False)
    monkeypatch.setenv("ATLAS_RULEBOOK_ENABLED", "1")
    monkeypatch.setenv("ATLAS_PROMPT_CACHE_ENABLED", "1")
    monkeypatch.setenv("ATLAS_PROMPT_CACHE_EXPLICIT_KEY_ENABLED", "1")

    seen_calls = []

    def fake_create(**kwargs):
        seen_calls.append(kwargs)
        if len(seen_calls) == 2 and "prompt_cache_key" in kwargs:
            raise _make_openai_bad_request("Unrecognized request argument supplied: prompt_cache_key")
        return SimpleNamespace(
            model="gpt-4o",
            id=f"resp-{len(seen_calls)}",
            system_fingerprint="fp-1",
            usage={
                "prompt_tokens": 200,
                "completion_tokens": 25,
                "total_tokens": 225,
                "prompt_tokens_details": {"cached_tokens": 128 if len(seen_calls) == 1 else 0},
            },
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content='{"steps":[]}', reasoning_content=""),
                )
            ],
        )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    trace_dir = tmp_path / "main-traces"

    with patch.object(MainLLMEngine, "get_client", return_value=fake_client):
        with trace_session("session-cache", run_dir=trace_dir) as rec:
            MainLLMEngine.call("Dynamic objective #1", role=MainLLMResponseType.PLAN)
            MainLLMEngine.call(
                "Compacted history: step 1 succeeded\nDynamic objective #2",
                role=MainLLMResponseType.PLAN,
            )
            trace_file = rec.path

    # Call 1 sent prompt_cache_key; call 2 hit rejection then retried without prompt_cache_key
    assert "prompt_cache_key" in seen_calls[0]
    assert "prompt_cache_key" in seen_calls[1]
    assert "prompt_cache_key" not in seen_calls[2]
    assert seen_calls[0]["messages"][0]["content"] == seen_calls[1]["messages"][0]["content"]
    assert seen_calls[0]["prompt_cache_key"] == seen_calls[1]["prompt_cache_key"]
    assert seen_calls[0]["messages"][1]["content"] != seen_calls[2]["messages"][1]["content"]

    events = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    started = [e for e in events if e["phase"] == "LLM" and e["event"] == "request_started"]
    fallbacks = [e for e in events if e["phase"] == "LLM" and e["event"] == "cache_param_fallback"]
    assert len(started) == 2
    assert started[0]["data"]["cache_prefix_key"] == started[1]["data"]["cache_prefix_key"]
    assert started[0]["data"]["provider"] == "openai"
    assert started[0]["data"]["cache_capability_state"] == "supported"
    assert len(fallbacks) == 1


def test_browser_and_desktop_llm_cache_key_and_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("EXECUTION_MODELS_FULL", "gpt-4o")
    monkeypatch.setenv("DESKTOP_EXECUTION_MODELS", "gpt-4o")
    monkeypatch.delenv("BASE_URL", raising=False)

    browser_calls = []

    def fake_litellm(**kwargs):
        browser_calls.append(kwargs)
        if len(browser_calls) == 1:
            raise litellm.BadRequestError(
                message="Unknown field: prompt_cache_key",
                model="gpt-4o",
                llm_provider="openai",
            )
        return SimpleNamespace(
            model="gpt-4o",
            id="b-1",
            system_fingerprint=None,
            usage={"prompt_tokens": 120, "completion_tokens": 10, "total_tokens": 130},
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content='{"actions":[{"name":"done","parameters":{"answer":"ok"}}]}', reasoning_content=""),
                )
            ],
        )

    BrowserLLMEngine.set_pending_compiled(
        compile_prompt(AgentScope.BROWSER, phase="execution"), llm_phase="execution"
    )
    sys_msg = BrowserLLMEngine._consume_pending_compiled()[0].system_text
    BrowserLLMEngine.set_pending_compiled(
        compile_prompt(AgentScope.BROWSER, phase="execution"), llm_phase="execution"
    )
    with patch("browser_agent.llm.litellm.completion", side_effect=fake_litellm):
        with browser_trace_run("b-cache", "obj", tmp_path / "b-trace"):
            out = BrowserLLMEngine.call(
                [{"role": "system", "content": sys_msg}, {"role": "user", "content": "step 1"}]
            )
    assert "done" in out
    assert "prompt_cache_key" in browser_calls[0]
    assert "prompt_cache_key" not in browser_calls[1]

    desktop_calls = []

    def fake_desktop_create(**kwargs):
        desktop_calls.append(kwargs)
        if len(desktop_calls) == 1:
            raise TypeError("create() got an unexpected keyword argument 'prompt_cache_key'")
        return SimpleNamespace(
            model="gpt-4o",
            id="d-1",
            usage={"prompt_tokens": 140, "completion_tokens": 15, "total_tokens": 155},
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content='{"action":"DONE"}', reasoning_content=""),
                )
            ],
        )

    fake_desktop_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_desktop_create))
    )
    with patch.object(DesktopLLMEngine, "get_client", return_value=fake_desktop_client):
        with desktop_trace_task("d-cache", "obj"):
            raw = DesktopLLMEngine.call("Dynamic desktop state")
    assert raw == '{"action":"DONE"}'
    assert "prompt_cache_key" in desktop_calls[0]
    assert "prompt_cache_key" not in desktop_calls[1]


def test_cache_telemetry_distinguishes_unknown_miss_and_hit(tmp_path):
    assert extract_usage_telemetry(None)["cache_status"] == "unknown"
    t_unknown = extract_usage_telemetry({"prompt_tokens": 100, "completion_tokens": 20})
    assert t_unknown["cached_tokens_known"] is False
    assert t_unknown["cache_status"] == "unknown"

    t_miss = extract_usage_telemetry(
        {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 0}}
    )
    assert t_miss["cached_tokens_known"] is True
    assert t_miss["cached_tokens"] == 0
    assert t_miss["cache_status"] == "miss"

    t_hit = extract_usage_telemetry(
        {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 64}}
    )
    assert t_hit["cached_tokens_known"] is True
    assert t_hit["cached_tokens"] == 64
    assert t_hit["cache_status"] == "hit"

    # Aggregate unknown -> miss -> hit through MainLLMEngine.decide into TokenUsage
    usages = iter([
        {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "total_tokens": 120,
            "prompt_tokens_details": {"cached_tokens": 0},
        },
        {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "total_tokens": 120,
            "prompt_tokens_details": {"cached_tokens": 64},
        },
    ])

    def fake_create_telemetry(**kwargs):
        return SimpleNamespace(
            model="gpt-4o",
            id="t-1",
            usage=next(usages),
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content='{"steps":[]}', reasoning_content=""),
                )
            ],
        )

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create_telemetry))
    )
    tu = TokenUsage()
    with patch.object(MainLLMEngine, "get_client", return_value=fake_client):
        MainLLMEngine.decide("Step 1", MainLLMResponseType.PLAN, token_usage=tu)
        assert tu.cached_tokens_known is False
        assert tu.cached_tokens == 0
        MainLLMEngine.decide("Step 2", MainLLMResponseType.PLAN, token_usage=tu)
        assert tu.cached_tokens_known is True
        assert tu.cached_tokens == 0
        MainLLMEngine.decide("Step 3", MainLLMResponseType.PLAN, token_usage=tu)
        assert tu.cached_tokens_known is True
        assert tu.cached_tokens == 64

    # Benchmark suite distinguishes unknown vs zero vs positive hits
    trace_unknown = tmp_path / "unknown.jsonl"
    trace_unknown.write_text(
        "\n".join([
            json.dumps({"phase": "LLM", "event": "request_started", "data": {"total_prompt_chars": 100}}),
            json.dumps({"phase": "LLM", "event": "response_received", "data": {"usage": t_unknown}}),
            json.dumps({"phase": "RESULT", "event": "task_finished", "data": {}}),
        ]) + "\n",
        encoding="utf-8",
    )
    res_u = SimpleNamespace(
        status=SimpleNamespace(value="COMPLETED"),
        steps_completed=1,
        steps_total=1,
        steps_failed=0,
        trace_path=str(trace_unknown),
        trace_html_path=None,
        errors=[],
    )
    m_unknown = extract_run_metrics(BENCHMARK_TASKS[1], res_u, 1.0)
    assert m_unknown["cache_telemetry_known"] is False
    assert m_unknown["cache_status"] == "unknown"
    md_unknown = format_markdown_report([m_unknown])
    assert "| unknown |" in md_unknown

    # Live frontend snapshot tracks unknown/hit/miss cleanly
    mgr = LiveRunManager()
    assert mgr.snapshot()["totals"]["cached_tokens_known"] is False
    assert mgr.snapshot()["totals"]["cache_status"] == "unknown"
