from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from browser_agent.models import ToolCall, BrowserTask, BrowserAgentState
from browser_agent.tools.base import ToolRuntime
from browser_agent.tools.registry import BrowserToolRegistry
from browser_agent.context import ContextManager


@pytest.fixture
def registry(tmp_path, monkeypatch):
    original = ToolRuntime.__init__

    def initialize(self, session):
        original(self, session)
        self.directory = tmp_path

    monkeypatch.setattr(ToolRuntime, "__init__", initialize)
    page = Mock()
    page.url = "https://example.com"
    session = Mock()
    session.get_active_page.return_value = page
    return BrowserToolRegistry(session)


def test_keys_reject_sentences_before_browser_call(registry):
    result = registry.execute(
        ToolCall(tool_name="send_keys", arguments={"keys": "What is deep learning?"})
    )
    assert not result.success
    registry.session.get_active_page().keyboard.press.assert_not_called()


def test_unknown_arguments_rejected(registry):
    result = registry.execute(
        ToolCall(tool_name="reload", arguments={"invented": True})
    )
    assert not result.success


def test_stale_reference_rejected(registry):
    registry.runtime.observation = SimpleNamespace(observation_id="new")
    result = registry.execute(
        ToolCall(
            tool_name="focus", arguments={"element_ref": 2, "observation_id": "old"}
        )
    )
    assert not result.success
    assert "Stale" in result.error.message


def test_domain_filter(registry):
    assert "focus_document_editor" not in {item["name"] for item in registry.describe()}


def test_empty_done_evidence_rejected(registry):
    result = registry.execute(
        ToolCall(tool_name="done", arguments={"answer": "Finished", "evidence_ids": []})
    )
    assert not result.success


def test_artifacts_cannot_escape_run(registry):
    result = registry.execute(
        ToolCall(
            tool_name="write_file",
            arguments={"file_name": "../outside.txt", "content": "x"},
        )
    )
    assert not result.success


def test_content_pagination_is_lossless(registry):
    registry.runtime.file("notes.txt").write_text("abcdefghij", encoding="utf-8")
    first = registry.tools["read_file"]("notes.txt", max_chars=4)
    second = registry.tools["read_file"](
        "notes.txt", start=first["next_start"], max_chars=6
    )
    assert first["text"] + second["text"] == "abcdefghij"


def test_prompt_budget_terminates_and_preserves_json(registry):
    state = BrowserAgentState(task=BrowserTask(objective="Inspect the page"))
    registry.describe = lambda: [{"name": "big", "description": "x" * 81000}]
    with pytest.raises(ValueError):
        ContextManager.build(state, registry)


def test_navigation_discards_remaining_batch_and_completion_is_verified(
    registry, monkeypatch
):
    from browser_agent.execution import BrowserExecutionController
    from browser_agent.llm import LLMEngine
    from browser_agent.message_manager import MessageManager
    from browser_agent.models import BrowserObservation, AgentStatus
    from browser_agent import execution

    page = registry.session.get_active_page()
    page.is_closed.return_value = False
    page.title.return_value = "Example"
    registry.session.get_pages.return_value = [page]
    registry.session.navigate.return_value = page
    observation = BrowserObservation(url=page.url)
    observer = Mock()
    observer.observe.return_value = observation
    calls = []

    def decide(*args, **kwargs):
        import json

        if not calls:
            calls.append("navigate")
            return LLMEngine.parse_response(
                json.dumps(
                    {
                        "actions": [
                            {"name": "navigate", "parameters": {"url": page.url}},
                            {"name": "send_keys", "parameters": {"keys": "Enter"}},
                        ]
                    }
                )
            )
        return LLMEngine.parse_response(
            json.dumps(
                {
                    "actions": [
                        {
                            "name": "done",
                            "parameters": {
                                "answer": "Page opened",
                                "evidence_ids": list(registry.runtime.evidence),
                            },
                        }
                    ]
                }
            )
        )

    monkeypatch.setattr(LLMEngine, "decide", decide)
    verifier = Mock(return_value=(True, "Observed requested page."))
    monkeypatch.setattr(execution, "verify_completion", verifier)
    state = BrowserAgentState(task=BrowserTask(objective="Open example.com"))
    BrowserExecutionController.run(
        state, observer, registry, MessageManager(state.task)
    )
    assert state.status == AgentStatus.COMPLETED
    assert [record.tool_call.tool_name for record in state.action_history] == [
        "navigate",
        "done",
    ]
    page.keyboard.press.assert_not_called()
    verifier.assert_called_once()
    assert registry.runtime.file("actions.jsonl").is_file()


def test_llm_max_tokens_and_truncation_detection(monkeypatch):
    from types import SimpleNamespace
    from browser_agent import llm as llm_module
    from browser_agent.llm import LLMEngine, LLMResponseType

    captured = []

    def fake_completion(**kwargs):
        captured.append(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="length",
                    message=SimpleNamespace(
                        content='{"actions": [{"name": "done", "parameters": {"answer": "cut off'
                    ),
                )
            ]
        )

    monkeypatch.delenv("BROWSER_LLM_MAX_TOKENS", raising=False)
    monkeypatch.setattr(llm_module.litellm, "completion", fake_completion)

    resp = LLMEngine.decide([{"role": "user", "content": "hi"}], model_name="test-model")
    assert captured[0]["max_tokens"] == 8192
    assert resp.type == LLMResponseType.PARSE_ERROR
    assert resp.truncated is True
    assert resp.parse_error

    monkeypatch.setenv("BROWSER_LLM_MAX_TOKENS", "4096")
    LLMEngine.call("hello", model_name="test-model")
    assert captured[1]["max_tokens"] == 4096

    prose = LLMEngine.parse_response("Sorry, I cannot do that.")
    assert prose.type == LLMResponseType.PARSE_ERROR
    assert prose.truncated is False
    assert prose.parse_error


def test_truncated_response_triggers_targeted_retry_hint(registry, monkeypatch):
    import json
    from browser_agent.execution import BrowserExecutionController
    from browser_agent.llm import LLMEngine
    from browser_agent.message_manager import MessageManager
    from browser_agent.models import AgentStatus, BrowserObservation
    from browser_agent import execution

    page = registry.session.get_active_page()
    page.is_closed.return_value = False
    page.title.return_value = "Example"
    registry.session.get_pages.return_value = [page]

    observer = Mock()
    observer.observe.return_value = BrowserObservation(url=page.url)
    seen_prompts = []
    long_truncated = '{"evaluation": "ok", "actions": [{"name": "done", "parameters": {"answer": "' + ("x" * 700)

    def decide(messages, **kwargs):
        seen_prompts.append(messages)
        if len(seen_prompts) == 1:
            return LLMEngine.parse_response(long_truncated, finish_reason="length")
        state_json = json.loads(messages[-1]["content"])
        return LLMEngine.parse_response(
            json.dumps(
                {
                    "actions": [
                        {
                            "name": "write_file",
                            "parameters": {
                                "file_name": "report.md",
                                "content": "Full report body",
                            },
                        },
                        {
                            "name": "done",
                            "parameters": {
                                "answer": "Short summary",
                                "report_file": "report.md",
                                "evidence_ids": [state_json.get("evidence_ids") and next(iter(state_json["evidence_ids"])) or ""],
                            },
                        },
                    ]
                }
            )
            if len(seen_prompts) > 2
            else json.dumps(
                {
                    "actions": [
                        {
                            "name": "write_file",
                            "parameters": {
                                "file_name": "report.md",
                                "content": "Full report body",
                            },
                        }
                    ]
                }
            )
        )

    monkeypatch.setattr(LLMEngine, "decide", decide)
    monkeypatch.setattr(execution, "verify_completion", lambda s, c: (True, "Verified."))

    state = BrowserAgentState(task=BrowserTask(objective="Compile report"))
    BrowserExecutionController.run(
        state, observer, registry, MessageManager(state.task)
    )

    assert state.status == AgentStatus.COMPLETED
    assert "[truncated invalid JSON omitted]" in seen_prompts[1][1]["content"]
    assert "cut off at the output token limit" in seen_prompts[1][2]["content"]
    assert "Short summary" in state.final_answer
    assert "Full report body" in state.final_answer


def test_scratch_workspace_safety_evidence_and_state_listing(registry):
    import json

    res = registry.execute(
        ToolCall(
            tool_name="write_file",
            arguments={
                "file_name": "scratch/phones.md",
                "content": "- Phone A: 11999\n",
                "append": True,
            },
        )
    )
    assert res.success
    assert (registry.runtime.scratch_dir / "phones.md").is_file()
    assert res.output["evidence_id"] in registry.runtime.evidence
    assert res.output["file_name"] == "scratch/phones.md"

    read_direct = registry.execute(
        ToolCall(tool_name="read_file", arguments={"file_name": "scratch/phones.md"})
    )
    read_short = registry.execute(
        ToolCall(tool_name="read_file", arguments={"file_name": "phones.md"})
    )
    assert read_direct.success and read_short.success
    assert read_direct.output["text"] == read_short.output["text"] == "- Phone A: 11999\n"

    escape = registry.execute(
        ToolCall(
            tool_name="write_file",
            arguments={"file_name": "scratch/../../outside.txt", "content": "bad"},
        )
    )
    assert not escape.success

    dot_escape = registry.execute(
        ToolCall(
            tool_name="write_file",
            arguments={"file_name": "scratch/.", "content": "bad"},
        )
    )
    assert not dot_escape.success

    state = BrowserAgentState(task=BrowserTask(objective="Compare phones"))
    prompt_data = json.loads(ContextManager.build(state, registry))
    assert any(
        item["name"] == "scratch/phones.md" and item["scope"] == "scratch"
        for item in prompt_data["workspace_files"]
    )


def test_verify_completion_reads_report_file(registry, monkeypatch):
    import json
    from browser_agent.llm import LLMEngine
    from browser_agent.verification import verify_completion

    write_res = registry.execute(
        ToolCall(
            tool_name="write_file",
            arguments={
                "file_name": "report.md",
                "content": "| Phone | Price |\n|---|---|\n| Galaxy M07 | 11999 |",
            },
        )
    )
    done_res = registry.execute(
        ToolCall(
            tool_name="done",
            arguments={
                "answer": "Compiled comparison report.",
                "report_file": "report.md",
                "evidence_ids": [write_res.output["evidence_id"]],
            },
        )
    )
    assert done_res.success

    captured = {}

    def fake_verify_call(messages):
        captured["payload"] = json.loads(messages[-1]["content"])
        return json.dumps({"verified": True, "reason": "Report file covers items."})

    monkeypatch.setattr(LLMEngine, "call", fake_verify_call)
    state = BrowserAgentState(task=BrowserTask(objective="Compare phones"))
    verified, reason = verify_completion(state, registry.runtime.completion)

    assert verified is True
    assert captured["payload"]["report_file"] == "artifacts/report.md"
    assert "Galaxy M07" in captured["payload"]["report_content"]
