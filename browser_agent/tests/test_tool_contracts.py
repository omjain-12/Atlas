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
