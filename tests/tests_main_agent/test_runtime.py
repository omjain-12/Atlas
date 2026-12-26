from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Optional
from unittest.mock import patch

from agent.agent_state import AgentState, AgentStatus, MainTaskResult, UserMessage
from agent.conversation import ConversationDecision, ConversationModel, MemoryLookupRequest
from agent.runtime import AtlasRuntime
from memory.extraction import deterministic_parse_controls_and_explicit_saves
from memory.models import (
    ControlReceipt,
    ExtractionProposal,
    MemoryContextBundle,
    MemorySettingsUpdate,
    MutationReceipt,
    OwnerSettings,
    PrincipalScope,
    RetrievedFact,
)


def _fact(claim: str = "My name is Atlas User") -> RetrievedFact:
    return RetrievedFact(
        memory_id="mem_1",
        revision=1,
        workspace_id="default",
        kind="assertion",
        predicate="person.name",
        rendered_claim=claim,
        source_class="self_report",
        source_time="2026-01-01T00:00:00+00:00",
        context_kind="real_world",
        lifecycle="current",
        use_scope="on_request",
    )


def _bundle(*, conflict: bool = False) -> MemoryContextBundle:
    return MemoryContextBundle(
        owner_id="owner",
        workspace_id="default",
        generation=3,
        deletion_generation=1,
        facts=[] if conflict else [_fact()],
        conflicts=[] if not conflict else [{
            "slot_key": "self.person.name",
            "predicate": "person.name",
            "description": "Two names are current.",
            "candidate_memory_ids": ["mem_1", "mem_2"],
        }],
    )


@dataclass
class FakeConversationModel:
    decisions: list[ConversationDecision]
    calls: int = 0

    model_name: str = "fake-fast"

    def decide(self, user_text: str, recent_turns: list[Any], **kwargs: Any):
        self.calls += 1
        return self.decisions.pop(0), 7


class FakeMemoryService:
    semantic_default_mode = "disabled"

    def __init__(self, bundle: Optional[MemoryContextBundle] = None) -> None:
        self.bundle = bundle or _bundle()
        self.retrieve_calls = 0
        self.capture_calls = 0
        self._principal = PrincipalScope(owner_id="owner", workspace_id="default", include_personal_scope=True)

    def default_principal(self) -> PrincipalScope:
        return self._principal

    def get_settings(self, principal: PrincipalScope) -> OwnerSettings:
        return OwnerSettings(
            owner_id=principal.owner_id,
            workspace_id=principal.workspace_id,
            memory_enabled=True,
            capture_enabled=True,
            retrieval_enabled=True,
        )

    def interpret_turn_controls(self, principal: PrincipalScope, **kwargs: Any):
        proposal = deterministic_parse_controls_and_explicit_saves(kwargs["user_message"])
        if proposal is None and "note that" in kwargs["user_message"].lower():
            proposal = ExtractionProposal(
                proposed_notes=[
                    {
                        "subject_ref": "self",
                        "note_text": kwargs["user_message"],
                        "capture_mode": "explicit",
                        "retention_intent": "keep",
                    }
                ]
            )
        if proposal is not None and proposal.control_kind != "none":
            receipt = ControlReceipt(
                receipt_id="rcpt_1",
                operation_id="op_1",
                control_kind=proposal.control_kind,
                status="committed",
                reply_text="Memory control applied.",
            )
            return receipt, proposal
        return None, proposal

    def retrieve(self, request: Any) -> MemoryContextBundle:
        self.retrieve_calls += 1
        return self.bundle

    def capture(self, request: Any) -> MutationReceipt:
        self.capture_calls += 1
        return MutationReceipt(
            receipt_id="mutation_1",
            operation_id="cap_1",
            source_event_id="evt_1",
            status="committed",
            saved_ids=["mem_saved"],
        )


class FakeMainAgent:
    def __init__(self, memory_service: Any = None) -> None:
        self._state = AgentState(session_id="session_1")
        self._memory_service = memory_service
        self._principal = memory_service.default_principal() if memory_service else None
        self.run_calls: list[str] = []

    def get_state(self) -> AgentState:
        return self._state

    def run(self, text: str) -> MainTaskResult:
        self.run_calls.append(text)
        self._state.chat_history.append(UserMessage(content=text))
        self._state.allocate_message_pos()
        self._state.status = AgentStatus.COMPLETED
        return MainTaskResult(
            session_id=self._state.session_id,
            status=AgentStatus.COMPLETED,
            summary="MainAgent handled the request.",
            answer="MainAgent handled the request.",
        )


def test_greeting_stays_in_conversation_lane() -> None:
    model = FakeConversationModel([ConversationDecision(disposition="respond", response_text="Hi there!")])
    main = FakeMainAgent()
    runtime = AtlasRuntime(main, conversation_model=model)

    result = runtime.handle_turn("hii")

    assert result.answer == "Hi there!"
    assert runtime.last_route == "conversation"
    assert model.calls == 1
    assert main.run_calls == []
    assert [m.content for m in main.get_state().chat_history] == ["hii"]
    assert main.get_state().next_message_pos == 1
    assert runtime.metrics.conversation_model_calls == 1
    assert runtime.metrics.main_agent_entries == 0


def test_clear_external_action_skips_conversation_model() -> None:
    model = FakeConversationModel([])
    main = FakeMainAgent()
    runtime = AtlasRuntime(main, conversation_model=model)

    runtime.handle_turn("open Gmail")

    assert model.calls == 0
    assert main.run_calls == ["open Gmail"]
    assert runtime.metrics.main_agent_entries == 1


def test_exact_lookup_uses_memory_without_model() -> None:
    memory = FakeMemoryService(_bundle())
    model = FakeConversationModel([])
    main = FakeMainAgent(memory)
    runtime = AtlasRuntime(main, memory_service=memory, conversation_model=model)

    result = runtime.handle_turn("What is my name?")

    assert "Atlas User" in result.answer
    assert "mem_1@1" in result.answer
    assert memory.retrieve_calls == 1
    assert model.calls == 0
    assert main.run_calls == []
    assert runtime.metrics.conversation_model_calls == 0
    assert runtime.metrics.memory_tool_calls == 1


def test_explicit_save_commits_without_conversation_model() -> None:
    memory = FakeMemoryService()
    model = FakeConversationModel([])
    main = FakeMainAgent(memory)
    runtime = AtlasRuntime(main, memory_service=memory, conversation_model=model)

    result = runtime.handle_turn("remember that my name is Atlas")

    assert result.status == AgentStatus.COMPLETED
    assert memory.capture_calls == 1
    assert model.calls == 0
    assert main.run_calls == []


def test_first_conversation_model_call_is_traced(tmp_path: Path) -> None:
    class _Completions:
        @staticmethod
        def create(**kwargs: Any) -> Any:
            class _Message:
                content = ' \n{"disposition":"respond","response_text":"Hi there"}\n '

            class _Choice:
                message = _Message()
                finish_reason = "stop"

            class _Usage:
                total_tokens = 4

            return type("Response", (), {"choices": [_Choice()], "usage": _Usage()})()

    client = type("Client", (), {"chat": type("Chat", (), {"completions": _Completions()})()})()
    main = FakeMainAgent()
    model = ConversationModel(model_name="fake-fast", client=client)

    with patch("agent.tracer.DEFAULT_RUNS_ROOT", tmp_path), patch.dict("os.environ", {"MAIN_AGENT_TRACE_ENABLED": "1"}):
        result = AtlasRuntime(main, conversation_model=model).handle_turn("hii")

    assert result.trace_path
    records = [json.loads(line) for line in Path(result.trace_path).read_text(encoding="utf-8").splitlines()]
    events = [record["event"] for record in records]
    assert "request_started" in events
    assert "response_received" in events
    request = next(record for record in records if record["event"] == "request_started")
    response = next(record for record in records if record["event"] == "response_received")
    assert request["data"]["system_prompt"].startswith("You are Atlas's conversation model.")
    assert '"current_request": "hii"' in request["data"]["prompt"]
    assert request["data"]["messages"] == [
        {"role": "system", "content": request["data"]["system_prompt"]},
        {"role": "user", "content": request["data"]["prompt"]},
    ]
    assert response["data"]["raw"] == ' \n{"disposition":"respond","response_text":"Hi there"}\n '


def test_unstructured_note_uses_memory_capture_before_conversation() -> None:
    memory = FakeMemoryService()
    model = FakeConversationModel([])
    main = FakeMainAgent(memory)
    runtime = AtlasRuntime(main, memory_service=memory, conversation_model=model)

    result = runtime.handle_turn("note that my favorite color is blue")

    assert result.answer.startswith("Saved to memory")
    assert memory.capture_calls == 1
    assert model.calls == 0
