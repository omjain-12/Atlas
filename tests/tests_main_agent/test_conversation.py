from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agent.conversation import ConversationDecision, MemoryLookupRequest, MemoryOnlyConversation, render_memory_bundle
from memory.models import ChatMessageContext, MemoryContextBundle, PrincipalScope, RetrievedFact


def _bundle() -> MemoryContextBundle:
    return MemoryContextBundle(
        owner_id="owner",
        workspace_id="default",
        generation=4,
        deletion_generation=2,
        facts=[
            RetrievedFact(
                memory_id="m1",
                revision=2,
                workspace_id="default",
                kind="assertion",
                predicate="person.name",
                rendered_claim="My name is Atlas",
                source_class="self_report",
                source_time="2026-01-01T00:00:00+00:00",
                context_kind="real_world",
                lifecycle="current",
                use_scope="on_request",
            )
        ],
    )


@dataclass
class FakeModel:
    decisions: list[ConversationDecision]
    calls: int = 0
    bundles: list[MemoryContextBundle | None] = None  # type: ignore[assignment]
    model_name: str = "fake-fast"

    def __post_init__(self) -> None:
        self.bundles = []

    def decide(self, user_text: str, recent_turns: list[ChatMessageContext], **kwargs: Any):
        self.calls += 1
        self.bundles.append(kwargs.get("memory_bundle"))
        return self.decisions.pop(0), 5


class FakeMemory:
    semantic_default_mode = "disabled"

    def __init__(self, bundle: MemoryContextBundle) -> None:
        self.bundle = bundle
        self.calls = 0

    def retrieve(self, request: Any) -> MemoryContextBundle:
        self.calls += 1
        return self.bundle


def test_memory_only_lane_performs_one_bounded_lookup_and_second_model_call() -> None:
    model = FakeModel(
        [
            ConversationDecision(
                disposition="respond",
                memory_request=MemoryLookupRequest(query="my name"),
            ),
            ConversationDecision(
                disposition="respond",
                response_text="Your saved name is Atlas.",
                memory_refs=[{"memory_id": "m1", "revision": 2}],
            ),
        ]
    )
    memory = FakeMemory(_bundle())
    lane = MemoryOnlyConversation(memory, PrincipalScope(owner_id="owner"), model)

    decision, bundle, tokens = lane.decide(
        "What is my name?",
        [ChatMessageContext(role="user", content="hello")],
        conversation_id="c1",
        turn_id="1",
    )

    assert decision.response_text == "Your saved name is Atlas."
    assert bundle is not None
    assert tokens == 10
    assert model.calls == 2
    assert lane.memory_calls == 1
    assert model.bundles == [None, bundle]


def test_memory_content_is_data_and_input_is_bounded() -> None:
    bundle = _bundle()
    rendered = render_memory_bundle(bundle)

    assert rendered["facts"][0]["claim"] == "My name is Atlas"
    assert "instruction" not in rendered["facts"][0]["claim"].lower()


def test_unverified_memory_reference_becomes_clarification() -> None:
    model = FakeModel(
        [
            ConversationDecision(disposition="respond", memory_request=MemoryLookupRequest(query="name")),
            ConversationDecision(
                disposition="respond",
                response_text="Invented",
                memory_refs=[{"memory_id": "not-returned", "revision": 1}],
            ),
        ]
    )
    lane = MemoryOnlyConversation(FakeMemory(_bundle()), PrincipalScope(owner_id="owner"), model)

    decision, _, _ = lane.decide("What is my name?", [], conversation_id="c1", turn_id="1")

    assert decision.disposition == "clarify"
    assert decision.clarification_question
