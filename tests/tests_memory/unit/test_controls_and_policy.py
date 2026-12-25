"""Tests for policy, typed dates vs phone numbers, controls, forget, no-save reversion, and races."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import time
import pytest

from memory import (
    CaptureRequest,
    ControlRequest,
    ExtractionProposal,
    InspectRequest,
    MemoryService,
    MemorySettingsUpdate,
    PrincipalScope,
    ProposedAssertion,
    ProposedEntity,
    ProposedForget,
    ProposedLearningRule,
    ProposedNote,
    Qualifiers,
    ReconcileOutput,
    ReconciliationDecision,
    RetrievalRequest,
    StaleRevisionError,
)
from memory.policy import contains_contact_literal, validate_proposed_assertion


def _setup(tmp_path: Path, name: str = "mem.sqlite3") -> tuple[MemoryService, PrincipalScope]:
    svc = MemoryService(db_path=tmp_path / name, owner_id="owner_1")
    p = PrincipalScope(owner_id="owner_1", workspace_id="default", active_session=True)
    svc.update_settings(
        p,
        MemorySettingsUpdate(memory_enabled=True, capture_enabled=True, retrieval_enabled=True),
    )
    return svc, p


def test_case_5_negation_draft_aspiration_fiction_rejected(tmp_path: Path) -> None:
    svc, p = _setup(tmp_path)
    text = (
        "Draft an email to Alice saying my favorite language is Rust. "
        "My boss is NOT Bob. In my novel, Heroine Lyra works at Starforge. "
        "Actually I aspire to be a pilot someday."
    )
    prop = ExtractionProposal(
        proposed_entities=[
            ProposedEntity(temp_ref="bob", entity_type="person", display_name="Bob"),
            ProposedEntity(temp_ref="lyra", entity_type="character", display_name="Lyra"),
        ],
        proposed_assertions=[
            ProposedAssertion(
                subject_ref="self",
                predicate="preference.language",
                value_text="Rust",
                is_hypothetical_or_draft=True,
                source_start=0,
                source_end=45,
                source_quote="Draft an email to Alice saying my favorite language is Rust",
                evidence_kind="self_report",
            ),
            ProposedAssertion(
                subject_ref="self",
                predicate="relationship.reports_to",
                object_ref="bob",
                is_negated=True,
                source_start=60,
                source_end=78,
                source_quote="My boss is NOT Bob",
                evidence_kind="self_report",
            ),
            ProposedAssertion(
                subject_ref="lyra",
                predicate="fiction.condition",
                value_text="works at Starforge",
                context_kind="fictional_project",
                evidence_kind="authored_fiction",
            ),
            ProposedAssertion(
                subject_ref="self",
                predicate="activity.target_role",
                value_text="pilot",
                is_hypothetical_or_draft=True,
                evidence_kind="self_report",
            ),
        ],
    )
    rcpt = svc.capture(
        CaptureRequest(
            principal=p,
            conversation_id="conv_filter",
            message_pos=1,
            source_text=text,
            precomputed_proposal=prop,
        )
    )
    # Only the fictional assertion in its fictional_project context may be admitted (if real_world=0),
    # ZERO real-world assertions or facts may be persisted from negation/draft/aspiration.
    page = svc.inspect(InspectRequest(principal=p, context_kind="real_world"))
    assert page.total_count == 0
    assert any(
        c in rcpt.rejected_codes
        for c in ("ineligible_ephemeral_or_draft", "negated_claim_not_saved")
    )


def test_case_9_typed_dates_not_misclassified_as_phone_numbers(tmp_path: Path) -> None:
    # Directly verify Harmony's historical ISO-date vs _PHONE_SEARCH_RE bug is fixed in Atlas.
    assert contains_contact_literal("2027-03-17") is False
    assert contains_contact_literal("Event occurs on 2026-12-24 and 03/17/2027") is False
    assert contains_contact_literal("Call me at +1 415-555-0192") is True
    assert contains_contact_literal("Reach me at maya.lin@example.com") is True

    svc, p = _setup(tmp_path)
    prop = ExtractionProposal(
        proposed_entities=[ProposedEntity(temp_ref="ev1", entity_type="event", display_name="Q3 Launch")],
        proposed_assertions=[
            ProposedAssertion(
                subject_ref="ev1",
                predicate="event.occurs_on",
                value_text="2027-03-17",
                capture_mode="explicit",
                evidence_kind="self_report",
            ),
            ProposedAssertion(
                subject_ref="ev1",
                predicate="project.deadline",
                value_text="2027-03-17",
                capture_mode="explicit",
                evidence_kind="self_report",
            ),
        ],
    )
    rcpt = svc.capture(
        CaptureRequest(
            principal=p,
            conversation_id="conv_dates",
            message_pos=1,
            source_text="Q3 Launch occurs on 2027-03-17",
            precomputed_proposal=prop,
        )
    )
    assert rcpt.status == "committed"
    date_items = [
        i
        for i in svc.inspect(InspectRequest(principal=p)).items
        if i.predicate in {"event.occurs_on", "project.deadline"}
    ]
    assert len(date_items) == 2
    assert all(i.display_value == "2027-03-17" for i in date_items)
    assert rcpt.rejected_codes == []


def test_case_6_7_8_idempotency_transitions_and_preferences(tmp_path: Path) -> None:
    svc, p = _setup(tmp_path)
    prop = ExtractionProposal(
        proposed_entities=[ProposedEntity(temp_ref="m1", entity_type="person", display_name="Marcus Lee")],
        proposed_assertions=[
            ProposedAssertion(
                subject_ref="self",
                predicate="relationship.reports_to",
                object_ref="m1",
                capture_mode="explicit",
                evidence_kind="self_report",
            ),
            ProposedAssertion(
                subject_ref="self",
                predicate="preference.units",
                value_text="imperial",
                capture_mode="automatic",
                evidence_kind="self_report",
            ),
            ProposedAssertion(
                subject_ref="self",
                predicate="preference.format",
                value_text="table",
                qualifiers=Qualifiers(domain_scope="reports"),
                capture_mode="automatic",
                evidence_kind="self_report",
            ),
        ],
    )
    r1 = svc.capture(
        CaptureRequest(
            principal=p,
            source_event_id="evt_same_1",
            operation_id="op_same_1",
            conversation_id="c1",
            message_pos=1,
            source_text="My boss is Marcus Lee. Use imperial units. Format reports as JSON tables.",
            precomputed_proposal=prop,
        )
    )
    # Replay exact same event -> idempotent receipt, zero duplicate writes.
    r1_dup = svc.capture(
        CaptureRequest(
            principal=p,
            source_event_id="evt_same_1",
            operation_id="op_same_1",
            conversation_id="c1",
            message_pos=1,
            source_text="My boss is Marcus Lee. Use imperial units. Format reports as JSON tables.",
            precomputed_proposal=prop,
        )
    )
    assert r1_dup.replayed_receipt is True

    # Different event corroborates same facts -> zero duplicate rows.
    r2 = svc.capture(
        CaptureRequest(
            principal=p,
            source_event_id="evt_corr_2",
            operation_id="op_corr_2",
            conversation_id="c1",
            message_pos=2,
            source_text="Remember my boss is Marcus Lee.",
            precomputed_proposal=ExtractionProposal(
                proposed_entities=[ProposedEntity(temp_ref="m1", entity_type="person", display_name="Marcus Lee")],
                proposed_assertions=[
                    ProposedAssertion(
                        subject_ref="self",
                        predicate="relationship.reports_to",
                        object_ref="m1",
                        capture_mode="explicit",
                        evidence_kind="self_report",
                    )
                ],
            ),
        )
    )
    assert len(r2.saved_ids) == 0
    assert any(i.predicate == "relationship.reports_to" for i in svc.inspect(InspectRequest(principal=p)).items)

    # Case 8: Replace ordinary preference (imperial -> metric) while scoped format stays coexisting.
    svc.capture(
        CaptureRequest(
            principal=p,
            conversation_id="c1",
            message_pos=3,
            source_text="Actually use metric units from now on. Also format code reviews as short bullets.",
            precomputed_proposal=ExtractionProposal(
                proposed_assertions=[
                    ProposedAssertion(
                        subject_ref="self",
                        predicate="preference.units",
                        value_text="metric",
                        capture_mode="automatic",
                        evidence_kind="self_report",
                    ),
                    ProposedAssertion(
                        subject_ref="self",
                        predicate="preference.format",
                        value_text="bullet_options",
                        qualifiers=Qualifiers(domain_scope="code_reviews"),
                        capture_mode="automatic",
                        evidence_kind="self_report",
                    ),
                ]
            ),
        )
    )
    page_cur = svc.inspect(InspectRequest(principal=p, lifecycle="current"))
    vals = {it.predicate: it.display_value for it in page_cur.items if it.predicate == "preference.units"}
    assert vals["preference.units"] == "metric"
    formats = [it.display_value for it in page_cur.items if it.predicate == "preference.format"]
    assert sorted(formats) == ["bullet_options", "table"]

    # Case 7: Transition old boss -> historical (when real manager change) & exclude history from default recall.
    svc.capture(
        CaptureRequest(
            principal=p,
            conversation_id="c2",
            message_pos=1,
            source_text="Yesterday I transferred teams and now report to Nina Patel instead of Marcus Lee.",
            precomputed_proposal=ExtractionProposal(
                proposed_entities=[ProposedEntity(temp_ref="n1", entity_type="person", display_name="Nina Patel")],
                proposed_assertions=[
                    ProposedAssertion(
                        subject_ref="self",
                        predicate="relationship.reports_to",
                        object_ref="n1",
                        change_intent="life_transition",
                        capture_mode="explicit",
                        evidence_kind="self_report",
                    )
                ],
            ),
        )
    )
    bundle_default = svc.retrieve(
        RetrievalRequest(principal=p, purpose="planning", topic_query="Who is my boss?")
    )
    claims_default = " ".join(f.rendered_claim for f in bundle_default.facts)
    assert "Nina Patel" in claims_default
    assert "Marcus Lee" not in claims_default

    bundle_hist = svc.retrieve(
        RetrievalRequest(principal=p, purpose="planning", topic_query="Who was my former boss?", include_history=True)
    )
    claims_hist = " ".join(f.rendered_claim for f in bundle_hist.facts)
    assert "Marcus Lee" in claims_hist

    # Correction of a FALSE boss in place -> replaces without keeping false claim as valid history.
    nina_item = next(it for it in svc.inspect(InspectRequest(principal=p, lifecycle="current")).items if "Nina Patel" in it.display_value)
    svc.process_controls(
        ControlRequest(
            principal=p,
            conversation_id="c2",
            control_kind="edit",
            memory_id=nina_item.memory_id,
            expected_revision=nina_item.revision,
            new_value_text="Rohan Mehta",
        )
    )
    bundle_after_corr = svc.retrieve(
        RetrievalRequest(principal=p, purpose="planning", topic_query="Who is my boss?", include_history=True)
    )
    assert "Nina Patel" not in " ".join(f.rendered_claim for f in bundle_after_corr.facts)
    assert "Rohan Mehta" in " ".join(f.rendered_claim for f in bundle_after_corr.facts)


def test_case_10_11_12_deletes_barriers_and_no_resurrection(tmp_path: Path) -> None:
    svc, p = _setup(tmp_path)
    svc.save_explicit_contact(p, person_name="Maya", predicate="contact.email", value="maya@old.com", contact_label="work")
    svc.save_explicit_contact(p, person_name="Maya", predicate="contact.phone", value="+14155550101", contact_label="mobile")
    svc.save_explicit_contact(p, person_name="Leo", predicate="contact.email", value="leo@acme.com")

    # Add a note mentioning a topic at a known historical event timestamp.
    old_event_time = "2026-01-10T10:00:00+00:00"
    svc.capture(
        CaptureRequest(
            principal=p,
            source_event_id="evt_gardening_1",
            conversation_id="c_garden",
            message_pos=1,
            source_time=old_event_time,
            source_text="I love weekend gardening with heirloom tomatoes.",
            precomputed_proposal=ExtractionProposal(
                proposed_notes=[ProposedNote(subject_ref="self", note_text="Enjoys weekend gardening with heirloom tomatoes")]
            ),
        )
    )

    page1 = svc.inspect(InspectRequest(principal=p))
    maya_email = next(i for i in page1.items if i.subject_name == "Maya" and i.predicate == "contact.email")

    # Case 10a: Delete one email -> phone, Leo, and gardening note survive.
    svc.process_controls(
        ControlRequest(
            principal=p,
            conversation_id="ctrl",
            control_kind="forget",
            forget_selector=ProposedForget(scope_kind="item", target_memory_ids=[maya_email.memory_id]),
        )
    )
    # Case 11: Repeat forget -> noop & cannot touch extra items; model-selected unrelated delete_id in capture cannot delete.
    repeat_rcpt = svc.process_controls(
        ControlRequest(
            principal=p,
            conversation_id="ctrl",
            control_kind="forget",
            forget_selector=ProposedForget(scope_kind="item", target_memory_ids=[maya_email.memory_id]),
        )
    )
    assert repeat_rcpt.deleted_count == 0
    items_after_10a = svc.inspect(InspectRequest(principal=p)).items
    assert any(i.subject_name == "Maya" and i.predicate == "contact.phone" for i in items_after_10a)
    assert any(i.subject_name == "Leo" and i.predicate == "contact.email" for i in items_after_10a)
    assert any(i.kind == "note" for i in items_after_10a)

    # Case 10b: Delete Maya (person) -> Maya's phone deleted, Leo & gardening note survive.
    svc.process_controls(
        ControlRequest(
            principal=p,
            conversation_id="ctrl",
            control_kind="forget",
            forget_selector=ProposedForget(scope_kind="entity", target_entity_names=["Maya"]),
        )
    )
    names_left = {i.subject_name for i in svc.inspect(InspectRequest(principal=p)).items}
    assert "Maya" not in names_left
    assert "Leo" in names_left

    # Case 10c: Delete topic ("gardening") -> Leo survives, note deleted.
    svc.process_controls(
        ControlRequest(
            principal=p,
            conversation_id="ctrl",
            control_kind="forget",
            forget_selector=ProposedForget(scope_kind="topic", target_description="gardening"),
        )
    )
    items_after_10c = svc.inspect(InspectRequest(principal=p)).items
    assert all(i.kind != "note" for i in items_after_10c)
    assert any(i.subject_name == "Leo" and i.predicate == "contact.email" for i in items_after_10c)

    # Case 12: Rebuild indexes, replay old deleted event & backfill, restart -> deleted items NEVER reappear.
    svc.store.rebuild_scope_index("owner_1", "default")
    replay_exact = svc.capture(
        CaptureRequest(
            principal=p,
            source_event_id="evt_gardening_1",
            conversation_id="c_garden",
            message_pos=1,
            source_time=old_event_time,
            source_text="I love weekend gardening with heirloom tomatoes.",
            precomputed_proposal=ExtractionProposal(
                proposed_notes=[ProposedNote(subject_ref="self", note_text="Enjoys weekend gardening with heirloom tomatoes")]
            ),
            is_backfill=True,
        )
    )
    assert replay_exact.status in {"skipped", "noop"}
    replay_rcpt = svc.capture(
        CaptureRequest(
            principal=p,
            source_event_id="evt_gardening_replay",
            conversation_id="c_garden",
            message_pos=2,
            source_time=old_event_time,
            source_text="I love weekend gardening with heirloom tomatoes.",
            precomputed_proposal=ExtractionProposal(
                proposed_notes=[ProposedNote(subject_ref="self", note_text="Enjoys weekend gardening with heirloom tomatoes")]
            ),
            is_backfill=True,
        )
    )
    assert replay_rcpt.status == "skipped"
    svc_restarted = MemoryService(db_path=tmp_path / "mem.sqlite3", owner_id="owner_1")
    restarted_items = svc_restarted.inspect(InspectRequest(principal=p)).items
    assert all(i.kind != "note" for i in restarted_items)
    assert any(i.subject_name == "Leo" and i.predicate == "contact.email" for i in restarted_items)

    # Case 10d: Full scope delete.
    svc_restarted.process_controls(
        ControlRequest(
            principal=p,
            conversation_id="ctrl",
            control_kind="forget",
            forget_selector=ProposedForget(scope_kind="full_scope", explicit_broad_confirm=True),
        )
    )
    assert svc_restarted.inspect(InspectRequest(principal=p)).total_count == 0


def test_case_13_14_15_no_save_retraction_temporary_guest_and_stale_race(tmp_path: Path) -> None:
    svc, p = _setup(tmp_path)
    # Turn 1 (conv_A): established boss = Alice
    svc.capture(
        CaptureRequest(
            principal=p,
            source_event_id="e_convA_1",
            conversation_id="conv_A",
            message_pos=1,
            source_text="My boss is Alice.",
            precomputed_proposal=ExtractionProposal(
                proposed_entities=[ProposedEntity(temp_ref="a", entity_type="person", display_name="Alice")],
                proposed_assertions=[
                    ProposedAssertion(subject_ref="self", predicate="relationship.reports_to", object_ref="a", capture_mode="explicit", evidence_kind="self_report")
                ],
            ),
        )
    )
    # Turn 1 (conv_B): transitions boss from Alice -> Bob in conv_B
    svc.capture(
        CaptureRequest(
            principal=p,
            source_event_id="e_convB_1",
            conversation_id="conv_B",
            message_pos=1,
            source_text="I switched teams; my new boss is Bob.",
            precomputed_proposal=ExtractionProposal(
                proposed_entities=[ProposedEntity(temp_ref="b", entity_type="person", display_name="Bob")],
                proposed_assertions=[
                    ProposedAssertion(subject_ref="self", predicate="relationship.reports_to", object_ref="b", change_intent="life_transition", capture_mode="explicit", evidence_kind="self_report")
                ],
            ),
        )
    )
    # Case 13: Late "don't save this conversation" on conv_B retracts Bob AND reverts Alice transition back to current!
    ns_rcpt = svc.process_controls(
        ControlRequest(principal=p, conversation_id="conv_B", control_kind="no_save")
    )
    assert ns_rcpt.status == "committed"
    cur_after = [
        i for i in svc.inspect(InspectRequest(principal=p, lifecycle="current")).items
        if i.predicate == "relationship.reports_to"
    ]
    assert len(cur_after) == 1
    assert "Alice" in cur_after[0].display_value

    # Case 14: Guest & temporary session cannot read or write owner data.
    guest_p = PrincipalScope(owner_id="owner_1", workspace_id="default", is_guest=True)
    assert svc.capture(CaptureRequest(principal=guest_p, conversation_id="cg", message_pos=1, source_text="test")).status == "skipped"
    assert svc.retrieve(RetrievalRequest(principal=guest_p, purpose="p", topic_query="Alice")).facts == []

    temp_p = PrincipalScope(owner_id="owner_1", workspace_id="default", temporary_session=True)
    assert svc.retrieve(RetrievalRequest(principal=temp_p, purpose="p", topic_query="Alice")).retrieval_mode == "disabled"
    assert svc.capture(CaptureRequest(principal=temp_p, conversation_id="ct", message_pos=1, source_text="test")).status == "skipped"

    # Case 15: Slow extraction races with forget -> expected_mutation_generation check rejects stale commit!
    scope_before = svc.store.ensure_scope("owner_1", "default")
    svc.process_controls(
        ControlRequest(
            principal=p,
            conversation_id="conv_race",
            control_kind="forget",
            forget_selector=ProposedForget(scope_kind="entity", target_entity_names=["Alice"]),
        )
    )
    stale_cap = svc.capture(
        CaptureRequest(
            principal=p,
            conversation_id="conv_slow",
            message_pos=1,
            source_text="My boss is Alice",
            expected_mutation_generation=scope_before.mutation_generation,
            precomputed_proposal=ExtractionProposal(
                proposed_assertions=[
                    ProposedAssertion(subject_ref="self", predicate="preference.units", value_text="metric")
                ]
            ),
        )
    )
    assert stale_cap.status == "stale_rejected"

    # Optimistic concurrency on UI edit: wrong expected_revision raises StaleRevisionError.
    svc.capture(
        CaptureRequest(
            principal=p,
            conversation_id="conv_rev",
            message_pos=1,
            source_text="Metric units",
            precomputed_proposal=ExtractionProposal(
                proposed_assertions=[
                    ProposedAssertion(subject_ref="self", predicate="preference.units", value_text="metric", capture_mode="explicit")
                ]
            ),
        )
    )
    item = svc.inspect(InspectRequest(principal=p)).items[0]
    with pytest.raises(StaleRevisionError):
        svc.process_controls(
            ControlRequest(
                principal=p,
                conversation_id="ctrl",
                control_kind="edit",
                memory_id=item.memory_id,
                expected_revision=item.revision + 5,
                new_value_text="imperial",
            )
        )
