"""Answer support, reference binding, conflict blocking, and disclosure validation tests."""

from __future__ import annotations

import pytest

from memory import (
    FrontDoorAnswerValidationError,
    FrontDoorReasonCode,
    MemoryAnswer,
    MemoryContextBundle,
    validate_answer_support,
)
from memory.models import ConflictNote, ContactRef, RelationPath, RetrievedFact


def _fact(mid: str, rev: int = 1, claim: str = "User lives in Austin") -> RetrievedFact:
    return RetrievedFact(
        memory_id=mid,
        revision=rev,
        workspace_id="default",
        kind="assertion",
        predicate="location.residence_city",
        rendered_claim=claim,
        source_class="current_user_statement",
        source_time="2026-01-01T00:00:00+00:00",
        context_kind="real_world",
        lifecycle="current",
        use_scope="topic_bound",
    )


def test_validate_answer_support_accepts_exact_bundle_refs_and_paths() -> None:
    bundle = MemoryContextBundle(
        owner_id="o1",
        workspace_id="default",
        generation=2,
        facts=[_fact("m1", 2)],
        relation_paths=[
            RelationPath(
                path_text="You report to Maya Lin at Acme",
                subject_entity_id="self",
                object_entity_id="ent_maya",
                predicate="relationship.reports_to",
                memory_refs=[("m_rel", 3)],
            )
        ],
    )
    validate_answer_support(
        MemoryAnswer(text="You live in Austin and report to Maya Lin.", memory_refs=[("m1", 2), ("m_rel", 3)]),
        bundle,
    )


def test_validate_answer_support_rejects_empty_unsupported_missing_and_stale_refs() -> None:
    bundle = MemoryContextBundle(
        owner_id="o1",
        workspace_id="default",
        generation=2,
        facts=[_fact("m1", 2)],
    )

    with pytest.raises(FrontDoorAnswerValidationError) as empty_exc:
        validate_answer_support(MemoryAnswer(text="   ", memory_refs=[("m1", 2)]), bundle)
    assert empty_exc.value.reason_code == FrontDoorReasonCode.UNSUPPORTED_CLAIM.value

    with pytest.raises(FrontDoorAnswerValidationError) as unsup_exc:
        validate_answer_support(
            MemoryAnswer(text="You live in Austin.", memory_refs=[("m1", 2)], unsupported_claims=["guessed zip"]),
            bundle,
        )
    assert unsup_exc.value.reason_code == FrontDoorReasonCode.UNSUPPORTED_CLAIM.value

    with pytest.raises(FrontDoorAnswerValidationError) as noref_exc:
        validate_answer_support(MemoryAnswer(text="You live in Austin.", memory_refs=[]), bundle)
    assert noref_exc.value.reason_code == FrontDoorReasonCode.UNSUPPORTED_CLAIM.value

    with pytest.raises(FrontDoorAnswerValidationError) as bad_id_exc:
        validate_answer_support(MemoryAnswer(text="Guess.", memory_refs=[("m_other", 1)]), bundle)
    assert bad_id_exc.value.reason_code == FrontDoorReasonCode.UNVERIFIED_MEMORY_REF.value

    with pytest.raises(FrontDoorAnswerValidationError) as stale_rev_exc:
        validate_answer_support(MemoryAnswer(text="Old rev.", memory_refs=[("m1", 1)]), bundle)
    assert stale_rev_exc.value.reason_code == FrontDoorReasonCode.UNVERIFIED_MEMORY_REF.value


def test_validate_answer_support_rejects_conflicted_refs_and_unmasked_contact_leaks() -> None:
    bundle = MemoryContextBundle(
        owner_id="o1",
        workspace_id="default",
        generation=4,
        facts=[_fact("m_conf", 1, "Manager at Acme")],
        conflicts=[
            ConflictNote(
                slot_key="mgr",
                predicate="relationship.reports_to",
                description="Two managers",
                candidate_memory_ids=["m_conf"],
            )
        ],
        permitted_contact_refs=[
            ContactRef(
                memory_id="m_email",
                revision=1,
                workspace_id="default",
                subject_entity_id="ent_maya",
                subject_name="Maya Lin",
                predicate="contact.email",
                masked_value="m***@acme.example",
            )
        ],
    )

    with pytest.raises(FrontDoorAnswerValidationError) as conf_exc:
        validate_answer_support(MemoryAnswer(text="Manager is Maya.", memory_refs=[("m_conf", 1)]), bundle)
    assert conf_exc.value.reason_code == FrontDoorReasonCode.AMBIGUOUS_IDENTITY_OR_CONFLICT.value

    with pytest.raises(FrontDoorAnswerValidationError) as contact_ref_exc:
        validate_answer_support(
            MemoryAnswer(text="Masked email is m***@acme.example.", memory_refs=[("m_email", 1)]),
            bundle,
            allow_contact_reveal=False,
            contact_rendered_deterministically=False,
        )
    assert contact_ref_exc.value.reason_code == FrontDoorReasonCode.CONTACT_DISCLOSURE_RESTRICTED.value

    # Deterministic masked rendering is permitted while raw email leak is blocked.
    validate_answer_support(
        MemoryAnswer(text="Maya's email is m***@acme.example (masked).", memory_refs=[("m_email", 1)]),
        bundle,
        allow_contact_reveal=False,
        contact_rendered_deterministically=True,
    )
    with pytest.raises(FrontDoorAnswerValidationError) as raw_leak_exc:
        validate_answer_support(
            MemoryAnswer(text="Maya's email is maya.lin@acme.example.", memory_refs=[("m_email", 1)]),
            bundle,
            allow_contact_reveal=False,
            contact_rendered_deterministically=True,
        )
    assert raw_leak_exc.value.reason_code == FrontDoorReasonCode.CONTACT_DISCLOSURE_RESTRICTED.value
