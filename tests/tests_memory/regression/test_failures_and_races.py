"""Controlled interleavings and fault injection without sleeps or live providers."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import pytest
from memory import (ControlRequest, ExtractionProposal, MemoryService, ProposedAssertion,
                    ProposedForget, ReconcileOutput, RetrievalRequest)


def test_extraction_outage_is_not_acknowledged_as_saved(h):
    class BrokenModel:
        def extract_proposals(self, *args):
            raise RuntimeError("synthetic model outage")
    h.service.llm = BrokenModel()
    request = h.request().model_copy(update={"precomputed_proposal": None})
    receipt = h.service.capture(request)
    assert receipt.status == "unavailable" and not receipt.saved_ids
    assert h.items() == []


@pytest.mark.parametrize("generation", ["mutation", "deletion"])
def test_stale_generation_rejects_write(h, generation):
    scope = h.service.store.ensure_scope("alice", "work")
    expected = getattr(scope, f"{generation}_generation")
    request = h.request("stale-value", conversation_id="stale-pending", **{f"expected_{generation}_generation": expected})
    h.save("English", predicate="preference.language")
    if generation == "deletion":
        h.service.process_controls(ControlRequest(principal=h.principal, conversation_id="forget", control_kind="forget",
            forget_selector=ProposedForget(scope_kind="predicate", target_predicates=["preference.language"])))
    receipt = h.service.capture(request)
    assert receipt.status == "stale_rejected"
    assert not any(x.display_value == "stale-value" for x in h.items())


def test_slow_extraction_cannot_restore_fact_after_forget(h):
    h.save()
    entered, release = Event(), Event()
    class PausedModel:
        def extract_proposals(self, *args):
            entered.set()
            assert release.wait(10), "test failed to release model"
            return ExtractionProposal(proposed_assertions=[ProposedAssertion(
                subject_ref="self", predicate="preference.response_style", value_text="concise", capture_mode="explicit")]), 1
        def reconcile(self, *args):
            return ReconcileOutput(), 0
    h.service.llm = PausedModel()
    request = h.request(conversation_id="in-flight").model_copy(update={"precomputed_proposal": None})
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(h.service.capture, request)
        try:
            assert entered.wait(5), "model never entered"
            h.service.process_controls(ControlRequest(principal=h.principal, conversation_id="delete", control_kind="forget",
                forget_selector=ProposedForget(scope_kind="predicate", target_predicates=["preference.response_style"])))
        finally:
            release.set()
        receipt = future.result(timeout=10)
    assert not receipt.saved_ids
    assert not any(x.predicate == "preference.response_style" for x in h.items())


def test_database_unavailable_does_not_claim_empty_success(h):
    bad = h.root / "not-a-directory"
    bad.write_text("file", encoding="utf-8")
    h.service.store.db_path = bad / "memory.sqlite3"
    bundle = h.service.retrieve(RetrievalRequest(principal=h.principal, topic_query="my boss"))
    assert bundle.unavailable and "memory_db_unavailable" in bundle.missing_information
