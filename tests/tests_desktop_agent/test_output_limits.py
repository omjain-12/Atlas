from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from desktop_agent.executor import ExecutionController
from desktop_agent.llm import (
    DEFAULT_CODE_MAX_TOKENS,
    DEFAULT_MAX_TOKENS,
    LLMEngine,
    LLMResponse,
    LLMResponseType,
    get_code_max_tokens,
    get_max_tokens,
)
from desktop_agent.models import (
    AgentStatus,
    DesktopAgentState,
    DesktopTask,
    LocalTrajectory,
    Milestone,
    Observation,
    ObservationScope,
    ToolCall,
)
from desktop_agent.tools.registry import ToolRegistry


def test_max_tokens_defaults_and_env_overrides(monkeypatch):
    monkeypatch.delenv("DESKTOP_LLM_MAX_TOKENS", raising=False)
    monkeypatch.delenv("DESKTOP_LLM_CODE_MAX_TOKENS", raising=False)
    assert get_max_tokens() == DEFAULT_MAX_TOKENS == 4096
    assert get_code_max_tokens() == DEFAULT_CODE_MAX_TOKENS == 12288

    monkeypatch.setenv("DESKTOP_LLM_MAX_TOKENS", "5000")
    monkeypatch.setenv("DESKTOP_LLM_CODE_MAX_TOKENS", "3000")
    assert get_max_tokens() == 5000
    assert get_code_max_tokens() == 5000  # never below normal cap

    monkeypatch.setenv("DESKTOP_LLM_CODE_MAX_TOKENS", "16384")
    assert get_code_max_tokens() == 16384


def test_parse_response_detects_truncation():
    raw_cut = '{\n  "tool_call": {\n    "tool_name": "create_pdf_from_html",\n    "arguments": {\n      "html": "<html><p>hi'
    resp_api = LLMEngine.parse_response(raw_cut, finish_reason="length")
    assert resp_api.type == LLMResponseType.PARSE_ERROR
    assert resp_api.truncated is True
    assert resp_api.finish_reason == "length"

    resp_heuristic = LLMEngine.parse_response(raw_cut, finish_reason=None)
    assert resp_heuristic.type == LLMResponseType.PARSE_ERROR
    assert resp_heuristic.truncated is True

    resp_bad_json = LLMEngine.parse_response('{"foo": "bar"}', finish_reason="stop")
    assert resp_bad_json.type == LLMResponseType.PARSE_ERROR
    assert resp_bad_json.truncated is False


def test_call_with_meta_falls_back_when_max_tokens_rejected():
    captured = []

    def fake_create(**kwargs):
        captured.append(kwargs["max_tokens"])
        if kwargs["max_tokens"] > 8192:
            raise ValueError("max_tokens exceeds maximum limit of 8192")
        return SimpleNamespace(
            model="test-model",
            id="resp-1",
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content='{"milestone_satisfied": true, "evidence": "ok"}'),
                )
            ],
        )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    with patch.object(LLMEngine, "get_client", return_value=fake_client):
        raw, finish_reason = LLMEngine._call_with_meta("hello", max_tokens=12288)

    assert captured == [12288, 8192]
    assert finish_reason == "stop"
    assert '"milestone_satisfied": true' in raw


def test_needs_code_max_tokens_classification():
    state_simple = DesktopAgentState(
        task=DesktopTask(objective="Open Notepad and check active windows"),
        trajectory=LocalTrajectory(
            objective="Open Notepad",
            milestones=[Milestone(description="Launch Notepad window", completion_condition="Notepad window is visible")],
        ),
    )
    assert ExecutionController._needs_code_max_tokens(state_simple, state_simple.trajectory.milestones[0]) is False

    state_pdf = DesktopAgentState(
        task=DesktopTask(objective="Create shareable PDF itinerary"),
        trajectory=LocalTrajectory(
            objective="Create PDF",
            milestones=[Milestone(description="Render itinerary using create_pdf_from_html", completion_condition="PDF file created")],
        ),
    )
    assert ExecutionController._needs_code_max_tokens(state_pdf, state_pdf.trajectory.milestones[0]) is True


def test_executor_escalates_once_then_suggests_chunked_write_file(monkeypatch):
    monkeypatch.setenv("DESKTOP_LLM_MAX_TOKENS", "4096")
    monkeypatch.setenv("DESKTOP_LLM_CODE_MAX_TOKENS", "12288")

    milestone = Milestone(description="Confirm window is open", completion_condition="Window visible")
    state = DesktopAgentState(
        task=DesktopTask(objective="Open settings window"),
        trajectory=LocalTrajectory(objective="Open settings", milestones=[milestone]),
        current_observation=Observation(scope=ObservationScope.WINDOW_LIST, active_window_title="Desktop"),
        status=AgentStatus.EXECUTING,
    )

    seen_caps = []
    seen_feedback = []
    responses = [
        LLMResponse(type=LLMResponseType.PARSE_ERROR, reason="Unterminated string", truncated=True, finish_reason="length"),
        LLMResponse(type=LLMResponseType.PARSE_ERROR, reason="Unterminated string", truncated=True, finish_reason="length"),
        LLMResponse(type=LLMResponseType.PARSE_ERROR, reason="Unterminated string", truncated=True, finish_reason="length"),
        LLMResponse(type=LLMResponseType.PARSE_ERROR, reason="Unterminated string", truncated=True, finish_reason="length"),
        LLMResponse(type=LLMResponseType.PARSE_ERROR, reason="Unterminated string", truncated=True, finish_reason="length"),
    ]

    def fake_decide(context, image_path=None, timeout=None, max_tokens=None):
        seen_caps.append(max_tokens)
        seen_feedback.append(state.verification_feedback)
        return responses[len(seen_caps) - 1]

    fake_obs = Mock()
    fake_obs.determine_required_scope.return_value = ObservationScope.WINDOW_LIST
    fake_obs.refresh_if_stale.return_value = None

    with patch("desktop_agent.executor.ObservationManager", return_value=fake_obs), patch.object(
        LLMEngine, "decide", side_effect=fake_decide
    ):
        ExecutionController.run(state)

    assert seen_caps[0] == 4096
    assert seen_caps[1] == 12288  # escalated automatically after first truncation
    assert "higher output limit (12288)" in seen_feedback[1]
    assert "write_file" in seen_feedback[2]
    assert "append=true" in seen_feedback[2]
    assert "source_html_path" in seen_feedback[2]
    assert state.status == AgentStatus.FAILED
    assert state.terminal_reason == "repeated_llm_parse_errors"


def test_write_file_append_and_create_pdf_from_source_html(tmp_path):
    reg = ToolRegistry()
    html_file = tmp_path / "itinerary.html"
    pdf_file = tmp_path / "itinerary.pdf"

    r1 = reg.execute(
        ToolCall(
            tool_name="write_file",
            arguments={"path": str(html_file), "content": "<!DOCTYPE html><html><head><meta charset='utf-8'></head><body><h1>Puri Trip</h1>", "append": False},
        )
    )
    r2 = reg.execute(
        ToolCall(
            tool_name="write_file",
            arguments={"path": str(html_file), "content": "<p>Total budget: ₹12,000</p></body></html>", "append": True},
        )
    )
    assert r1.success and r2.success
    combined = html_file.read_text(encoding="utf-8")
    assert "<h1>Puri Trip</h1>" in combined
    assert "₹12,000" in combined

    r_pdf = reg.execute(
        ToolCall(
            tool_name="create_pdf_from_html",
            arguments={"path": str(pdf_file), "source_html_path": str(html_file)},
        )
    )
    assert r_pdf.success
    pdf_bytes = pdf_file.read_bytes()
    assert pdf_bytes.startswith(b"%PDF-")
    assert len(pdf_bytes) > 500
