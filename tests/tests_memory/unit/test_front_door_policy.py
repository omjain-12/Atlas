"""Policy unit tests for FrontDoor route hints, side-effect guards, and host enforcement."""

from __future__ import annotations

import pytest

from memory import (
    FrontDoorReasonCode,
    MemoryAnswer,
    MemoryContextBundle,
    FrontDoorDisposition,
    FrontDoorModelOutput,
    FrontDoorRequest,
    PrincipalScope,
    classify_route_hints,
    enforce_front_door_policy,
    has_external_action_cue,
)
from memory.models import ConflictNote, ContactRef, RetrievedFact


def _principal(**kw) -> PrincipalScope:
    return PrincipalScope(owner_id="owner_pol", workspace_id="default", **kw)


def _fact(mid: str = "mem_1", rev: int = 1, pred: str = "person.name", claim: str = "Name is Om") -> RetrievedFact:
    return RetrievedFact(
        memory_id=mid,
        revision=rev,
        workspace_id="default",
        kind="assertion",
        predicate=pred,
        rendered_claim=claim,
        source_class="current_user_statement",
        source_time="2026-01-01T00:00:00+00:00",
        context_kind="real_world",
        lifecycle="current",
        use_scope="topic_bound",
    )


@pytest.mark.parametrize(
    "text",
    [
        "Send an email to my manager",
        "Submit the quarterly form",
        "Purchase flight tickets for Monday",
        "Delete the report in workspace",
        "Edit the presentation file",
        "Upload the resume pdf",
        "Schedule a meeting with Maya tomorrow",
        "Open Gmail and check inbox",
        "Click the submit button",
        "Run the verification script",
        "Export the table to CSV",
    ],
)
def test_external_action_cues_detected_for_all_side_effect_verbs(text: str) -> None:
    assert has_external_action_cue(text) is True
    hints = classify_route_hints(text)
    assert hints.has_external_action is True
    assert hints.is_memory_lookup is False


@pytest.mark.parametrize(
    "text",
    [
        "What is my manager's email?",
        "What city do I live in?",
        "What are my preferred meeting hours?",
        "Who is my boss?",
        "What is my saved diet preference?",
        "What school do I attend?",
    ],
)
def test_read_only_memory_queries_have_no_external_action_cue(text: str) -> None:
    assert has_external_action_cue(text) is False
    hints = classify_route_hints(text)
    assert hints.has_external_action is False
    assert hints.is_memory_lookup is True


def test_capability_and_fresh_info_detection() -> None:
    h_fresh = classify_route_hints("Find the latest status of Atlas release")
    assert h_fresh.needs_fresh_info is True
    assert "browser" in h_fresh.required_capabilities

    h_desk = classify_route_hints("Open Gmail on my desktop window")
    assert h_desk.needs_desktop is True
    assert h_desk.has_external_action is True
    assert "desktop" in h_desk.required_capabilities

    h_draft = classify_route_hints("Draft an email to my boss", allow_drafts=False)
    assert h_draft.is_draft_request is True
    assert FrontDoorReasonCode.DRAFT_DISABLED.value in h_draft.reason_codes


def test_enforce_policy_overrides_model_answer_on_send_action() -> None:
    bundle = MemoryContextBundle(
        owner_id="owner_pol",
        workspace_id="default",
        generation=1,
        facts=[_fact("mem_1", 1, claim="Maya email is m***")],
    )
    req = FrontDoorRequest(principal=_principal(), user_text="Send an email to Maya about budget")
    prop = FrontDoorModelOutput(
        disposition=FrontDoorDisposition.RESPOND,
        response_text="Sent!", memory_refs=[("mem_1", 1)],
    )
    dec = enforce_front_door_policy(prop, bundle, req)
    assert dec.disposition == FrontDoorDisposition.HANDOFF
    assert FrontDoorReasonCode.EXTERNAL_ACTION_CUE.value in dec.policy_reason_codes
    assert dec.response_text is None


def test_enforce_policy_gates_drafts_unless_enabled() -> None:
    bundle = MemoryContextBundle(
        owner_id="owner_pol",
        workspace_id="default",
        generation=2,
        facts=[_fact("mem_bio", 1, claim="Om is a robotics engineer")],
    )
    req = FrontDoorRequest(
        principal=_principal(), user_text="Draft a short intro using my background; don't send it"
    )
    prop = FrontDoorModelOutput(
        disposition=FrontDoorDisposition.RESPOND,
        response_text="Hi, I am a robotics engineer.", memory_refs=[("mem_bio", 1)],
    )
    dec_off = enforce_front_door_policy(prop, bundle, req, allow_drafts=False)
    assert dec_off.disposition == FrontDoorDisposition.HANDOFF
    assert FrontDoorReasonCode.DRAFT_DISABLED.value in dec_off.policy_reason_codes

    dec_on = enforce_front_door_policy(prop, bundle, req, allow_drafts=True)
    assert dec_on.disposition == FrontDoorDisposition.RESPOND
    assert FrontDoorReasonCode.DRAFT_ALLOWED.value in dec_on.policy_reason_codes


def test_enforce_policy_rejects_answer_on_conflicts_or_unavailable_bundle() -> None:
    req = FrontDoorRequest(principal=_principal(), user_text="Who is my manager?")
    prop = FrontDoorModelOutput(
        disposition=FrontDoorDisposition.RESPOND,
        response_text="Maya Lin", memory_refs=[("mem_1", 1)],
    )
    conflict_bundle = MemoryContextBundle(
        owner_id="owner_pol",
        workspace_id="default",
        generation=1,
        facts=[_fact("mem_1", 1)],
        conflicts=[
            ConflictNote(
                slot_key="reports_to",
                predicate="relationship.reports_to",
                description="Two managers at Acme and Beta.",
                candidate_memory_ids=["mem_1"],
            )
        ],
    )
    dec_conf = enforce_front_door_policy(prop, conflict_bundle, req)
    assert dec_conf.disposition == FrontDoorDisposition.CLARIFY
    assert FrontDoorReasonCode.AMBIGUOUS_IDENTITY_OR_CONFLICT.value in dec_conf.policy_reason_codes

    unavail_bundle = MemoryContextBundle(
        owner_id="owner_pol",
        workspace_id="default",
        generation=0,
        unavailable=True,
    )
    dec_unavail = enforce_front_door_policy(prop, unavail_bundle, req)
    assert dec_unavail.disposition == FrontDoorDisposition.CLARIFY


def test_enforce_policy_blocks_unmasked_contact_without_disclosure() -> None:
    bundle = MemoryContextBundle(
        owner_id="owner_pol",
        workspace_id="default",
        generation=1,
        facts=[_fact("mem_rel", 1)],
        permitted_contact_refs=[
            ContactRef(
                memory_id="mem_email",
                revision=1,
                workspace_id="default",
                subject_entity_id="ent_maya",
                subject_name="Maya Lin",
                predicate="contact.email",
                masked_value="m***@acme.example",
            )
        ],
    )
    req = FrontDoorRequest(
        principal=_principal(), user_text="What is my manager's email?", allow_contact_reveal=False
    )
    prop = FrontDoorModelOutput(
        disposition=FrontDoorDisposition.RESPOND,
        response_text="Maya's email is maya.lin@acme.example.",
        memory_refs=[("mem_rel", 1)],
    )
    dec = enforce_front_door_policy(prop, bundle, req, allow_contact_reveal=False)
    assert dec.disposition == FrontDoorDisposition.CLARIFY
    assert FrontDoorReasonCode.CONTACT_DISCLOSURE_RESTRICTED.value in dec.policy_reason_codes
