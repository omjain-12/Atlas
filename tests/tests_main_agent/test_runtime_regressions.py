from __future__ import annotations

from agent.agent_state import AgentState, AgentStatus, MainTaskResult, UserMessage
from agent.conversation import ConversationDecision
from agent.runtime import AtlasRuntime


class _Model:
    model_name = "fake-fast"

    def __init__(self, decision: ConversationDecision) -> None:
        self.decision = decision
        self.calls = 0

    def decide(self, user_text, recent_turns, **kwargs):
        self.calls += 1
        return self.decision, 1


class _Agent:
    def __init__(self) -> None:
        self._state = AgentState(session_id="s1")
        self._memory_service = None
        self._principal = None
        self.calls = []

    def get_state(self):
        return self._state

    def run(self, text):
        self.calls.append(text)
        self._state.chat_history.append(UserMessage(content=text))
        self._state.allocate_message_pos()
        self._state.status = AgentStatus.COMPLETED
        return MainTaskResult(session_id="s1", status=AgentStatus.COMPLETED, summary="done", answer="done")


def test_handoff_preserves_exact_request() -> None:
    agent = _Agent()
    model = _Model(ConversationDecision(disposition="handoff", handoff_reason="needs action"))
    runtime = AtlasRuntime(agent, conversation_model=model)

    runtime.handle_turn("Please search the web for today's Atlas release notes")

    assert agent.calls == ["Please search the web for today's Atlas release notes"]
    assert model.calls == 0  # clear external action is deterministic


def test_ambiguous_conversation_is_one_clarification() -> None:
    agent = _Agent()
    model = _Model(ConversationDecision(disposition="clarify", clarification_question="Which project do you mean?"))
    runtime = AtlasRuntime(agent, conversation_model=model)

    result = runtime.handle_turn("Tell me about that")

    assert result.answer == "Which project do you mean?"
    assert result.status == AgentStatus.WAITING_FOR_HUMAN
    assert model.calls == 1
    assert agent.calls == []
