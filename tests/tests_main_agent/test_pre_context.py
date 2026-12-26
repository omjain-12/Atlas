from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agent.agent_state import AgentState, TaskState, TaskStep
from agent.conversation import ConversationModel
from agent.pre_context import AgendaContext, PersonalizationContext, PreContextBuilder
from memory import (
    CaptureRequest,
    ExtractionProposal,
    MemoryService,
    MemorySettingsUpdate,
    PrincipalScope,
    ProposedAssertion,
)
from memory.models import ChatMessageContext


def _enabled_service(tmp_path):
    service = MemoryService(db_path=tmp_path / "memory.sqlite3", owner_id="owner_context")
    principal = PrincipalScope(owner_id="owner_context", workspace_id="default")
    service.update_settings(
        principal,
        MemorySettingsUpdate(memory_enabled=True, capture_enabled=True, retrieval_enabled=True),
    )
    return service, principal


def test_personalization_context_is_bounded_and_generation_aware(tmp_path):
    service, principal = _enabled_service(tmp_path)
    service.capture(
        CaptureRequest(
            principal=principal,
            conversation_id="seed",
            message_pos=1,
            source_text="My name is Priya and I prefer concise answers.",
            precomputed_proposal=ExtractionProposal(
                proposed_assertions=[
                    ProposedAssertion(subject_ref="self", predicate="person.name", value_text="Priya", capture_mode="explicit"),
                    ProposedAssertion(
                        subject_ref="self",
                        predicate="preference.response_style",
                        value_text="concise answers",
                        capture_mode="explicit",
                    ),
                ]
            ),
        )
    )

    builder = PreContextBuilder(service)
    first, _ = builder.build(
        principal,
        [ChatMessageContext(role="user", content="We discussed a launch plan." * 20)],
        AgentState(session_id="s1"),
    )

    assert first.status == "available"
    assert first.preferred_name is not None
    assert "Priya" in first.preferred_name.claim
    assert len(first.response_preferences) == 1
    assert len(first.recent_topics) == 1
    assert len(first.recent_topics[0]) <= 96

    service.capture(
        CaptureRequest(
            principal=principal,
            conversation_id="seed",
            message_pos=2,
            source_text="My name is Maya.",
            precomputed_proposal=ExtractionProposal(
                proposed_assertions=[
                    ProposedAssertion(subject_ref="self", predicate="person.name", value_text="Maya", capture_mode="explicit")
                ]
            ),
        )
    )
    second, _ = builder.build(principal, [], AgentState(session_id="s1"))
    assert second.preferred_name is not None
    assert "Maya" in second.preferred_name.claim
    assert first.generation != second.generation


def test_agenda_context_uses_live_tasks_without_mixing_memory():
    now = datetime.now(timezone.utc)
    source = SimpleNamespace(
        list_tasks=lambda **_: [
            {
                "id": "task_today",
                "title": "Review launch notes",
                "status": "open",
                "priority": "high",
                "due_at": now.isoformat(),
                "reminder_at": (now + timedelta(hours=2)).isoformat(),
                "reminder_status": "scheduled",
                "timezone": "UTC",
            },
            {
                "id": "task_done",
                "title": "Already finished",
                "status": "completed",
                "due_at": now.isoformat(),
                "timezone": "UTC",
            },
        ]
    )
    state = AgentState(session_id="s1", task=TaskState(objective="Continue launch review"), plan=[TaskStep(description="Review")])
    _, agenda = PreContextBuilder(agenda_source=source).build(None, [], state)

    assert agenda.status == "available"
    assert agenda.active_task is not None
    assert [item.item_id for item in agenda.tasks_due_today] == ["task_today"]
    assert [item.item_id for item in agenda.upcoming_reminders] == ["task_today"]
    assert "Already finished" not in json.dumps(agenda.payload())


def test_no_save_suppresses_personalization_but_not_live_agenda(tmp_path):
    service, principal = _enabled_service(tmp_path)
    service.capture(
        CaptureRequest(
            principal=principal,
            conversation_id="seed",
            message_pos=1,
            source_text="My name is Priya.",
            precomputed_proposal=ExtractionProposal(
                proposed_assertions=[
                    ProposedAssertion(subject_ref="self", predicate="person.name", value_text="Priya", capture_mode="explicit")
                ]
            ),
        )
    )
    personalization, agenda = PreContextBuilder(service).build(
        principal,
        [],
        AgentState(session_id="s1"),
        retention_mode="no_save",
    )

    assert personalization.status == "suppressed"
    assert personalization.preferred_name is None
    assert agenda.status == "unavailable"


def test_conversation_prompt_contains_only_bounded_context_views():
    model = ConversationModel(model_name="fake-fast")
    personalization = PersonalizationContext(
        status="available",
        preferred_name={"memory_id": "mem_name", "revision": 2, "predicate": "person.name", "claim": "Preferred name: Priya"},
        response_preferences=[
            {"memory_id": "mem_style", "revision": 1, "predicate": "preference.response_style", "claim": "The user prefers concise answers"}
        ],
        recent_topics=["launch planning"],
        generation=4,
        deletion_generation=1,
    )
    agenda = AgendaContext(
        status="available",
        date="2026-12-25",
        timezone="UTC",
        tasks_due_today=[{"item_id": "task_1", "title": "Review launch notes", "source": "task"}],
    )

    messages = model._messages(
        "hii",
        [],
        memory_bundle=None,
        current_objective="",
        retention_mode="normal",
        personalization_context=personalization,
        agenda_context=agenda,
    )
    payload = json.loads(messages[1]["content"])["request"]
    assert payload["current_request"] == "hii"
    assert payload["personalization_context"]["preferred_name"]["claim"] == "Preferred name: Priya"
    assert payload["agenda_context"]["tasks_due_today"][0]["title"] == "Review launch notes"
    assert "check and inspect the supplied personalization_context first" in messages[0]["content"]
