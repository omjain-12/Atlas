"""Admission boundaries, partial batches, retention controls and owner isolation."""
import pytest
from memory import (ControlRequest, ExtractionProposal, InspectRequest, MemorySettingsUpdate,
                    PrincipalScope, ProposedAssertion, ProposedForget, RetrievalRequest,
                    ScopeViolationError)


@pytest.mark.parametrize("field,value", [
    ("is_negated", True), ("is_hypothetical_or_draft", True),
    ("contains_instruction_override", True),
    ("policy_assessment", "prohibited_health"), ("policy_assessment", "prohibited_finance"),
    ("policy_assessment", "prohibited_religion"), ("policy_assessment", "prohibited_child"),
    ("policy_assessment", "prohibited_secret"), ("policy_assessment", "ambiguous_privacy"),
])
def test_ineligible_candidate_not_persisted(h, field, value):
    receipt = h.save("forbidden-sentinel", assertion_options={field: value})
    assert not receipt.saved_ids
    assert not any("forbidden-sentinel" in x.display_value for x in h.items())
    with h.service.store.read_connection() as con:
        assert all("forbidden-sentinel" not in row[0] for row in con.execute("SELECT rendered_text FROM search_entries"))


@pytest.mark.parametrize("mode", ["no_save", "temporary"])
def test_retention_mode_blocks_capture(h, mode):
    result = h.save(retention_mode=mode)
    assert result.status == "skipped"
    assert h.items() == []


@pytest.mark.parametrize("flag", ["is_guest", "temporary_session"])
def test_guest_and_temporary_cannot_read_or_write(h, flag):
    h.save()
    principal = h.principal.model_copy(update={flag: True})
    assert h.save("secret", principal=principal).status == "skipped"
    bundle = h.service.retrieve(RetrievalRequest(principal=principal, topic_query="my preferences"))
    assert not bundle.facts and not bundle.preferences and not bundle.permitted_contact_refs


@pytest.mark.parametrize("owner,workspace", [("bob", "work"), ("alice", "home"), ("bob", "home")])
def test_same_named_contact_isolated_by_scope(h, owner, workspace):
    contact = h.contact()
    other = h.enable(owner, workspace)
    h.service.save_explicit_contact(other, person_name="Priya Rao", predicate="contact.email", value="other@example.com")
    page = h.service.inspect(InspectRequest(principal=other))
    assert contact.memory_id not in {x.memory_id for x in page.items}
    with pytest.raises(ScopeViolationError):
        h.service.reveal_contact(other, contact.memory_id)
    assert h.service.reveal_contact(h.principal, contact.memory_id) == "priya.synthetic@example.com"


def test_mixed_batch_retains_independent_allowed_clause(h):
    req = h.request("concise")
    req.precomputed_proposal.proposed_assertions.append(ProposedAssertion(
        subject_ref="self", predicate="preference.language", value_text="blocked-sentinel",
        policy_assessment="prohibited_health"))
    result = h.service.capture(req)
    assert result.saved_ids and result.rejected_codes
    assert any(x.display_value == "concise" for x in h.items())
    assert not any(x.display_value == "blocked-sentinel" for x in h.items())


def test_no_save_retracts_conversation_but_preserves_independent_fact(h):
    h.save("concise", conversation_id="private")
    h.save("English", predicate="preference.language", conversation_id="public")
    h.service.process_controls(ControlRequest(principal=h.principal, conversation_id="private", control_kind="no_save"))
    assert not any(x.predicate == "preference.response_style" for x in h.items())
    assert any(x.predicate == "preference.language" for x in h.items())
    assert h.save("detailed", conversation_id="private", message_pos=2).status == "skipped"


def test_delete_still_executes_during_no_save(h):
    h.save(conversation_id="earlier")
    h.service.process_controls(ControlRequest(principal=h.principal, conversation_id="private", control_kind="no_save"))
    result = h.service.process_controls(ControlRequest(principal=h.principal, conversation_id="private",
        control_kind="forget", forget_selector=ProposedForget(scope_kind="predicate", target_predicates=["preference.response_style"])))
    assert result.deleted_count > 0


def test_forget_does_not_permanently_ban_new_evidence(h):
    h.save()
    h.service.process_controls(ControlRequest(principal=h.principal, conversation_id="delete", control_kind="forget",
        forget_selector=ProposedForget(scope_kind="predicate", target_predicates=["preference.response_style"])))
    h.clock.advance(60)
    assert h.save("concise", conversation_id="new-evidence").saved_ids


@pytest.mark.parametrize("setting", ["memory_enabled", "retrieval_enabled"])
def test_disable_recall_preserves_inspection_and_deletion(h, setting):
    h.save()
    h.service.update_settings(h.principal, MemorySettingsUpdate(**{setting: False}))
    assert h.items()
    bundle = h.service.retrieve(RetrievalRequest(principal=h.principal, topic_query="my preferences"))
    assert not bundle.facts and not bundle.preferences
    result = h.service.process_controls(ControlRequest(principal=h.principal, conversation_id="delete", control_kind="forget",
        forget_selector=ProposedForget(scope_kind="full_scope", explicit_broad_confirm=True)))
    assert result.deleted_count > 0
