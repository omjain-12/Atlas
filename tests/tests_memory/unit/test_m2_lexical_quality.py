"""M2 lexical retrieval and explicit no-answer behavior."""

from __future__ import annotations

from pathlib import Path

from memory import (
    CaptureRequest,
    ExtractionProposal,
    MemoryService,
    MemorySettingsUpdate,
    PrincipalScope,
    ProposedNote,
    RetrievalRequest,
)
from memory.retrieval_policy import rewrite_lexical_query
from evaluation.eval_memory_retrieval import RetrievalCase, evaluate_cases


def _service(tmp_path: Path):
    service = MemoryService(db_path=tmp_path / "m2.sqlite3", owner_id="owner")
    principal = PrincipalScope(owner_id="owner", workspace_id="work", active_session=True)
    service.update_settings(
        principal,
        MemorySettingsUpdate(memory_enabled=True, capture_enabled=True, retrieval_enabled=True),
    )
    return service, principal


def test_lexical_rewrite_is_bounded_and_does_not_invent_entities() -> None:
    assert rewrite_lexical_query("Who was my supervisor?") == "Who was my supervisor? boss"
    assert rewrite_lexical_query("Who was my boss?") == "Who was my boss?"
    assert rewrite_lexical_query("Alice's email address") == "Alice's email address"
    assert rewrite_lexical_query("") == ""


def test_unknown_search_returns_explicit_no_match(tmp_path: Path) -> None:
    service, principal = _service(tmp_path)
    try:
        result = service.retrieve(
            RetrievalRequest(principal=principal, topic_query="a subject that was never saved")
        )
        assert result.facts == []
        assert "no_matching_memory" in result.missing_information
    finally:
        service.store.close()


def test_alias_rewrite_still_retrieves_saved_manager_fact(tmp_path: Path) -> None:
    service, principal = _service(tmp_path)
    try:
        receipt = service.capture(
            CaptureRequest(
                principal=principal,
                conversation_id="seed",
                message_pos=1,
                source_text="My boss is Maya.",
                precomputed_proposal=ExtractionProposal(
                    proposed_notes=[
                        ProposedNote(
                            subject_ref="self",
                            note_text="My boss is Maya.",
                            capture_mode="explicit",
                            source_quote="My boss is Maya.",
                        )
                    ]
                ),
            )
        )
        assert receipt.saved_ids
        result = service.retrieve(
            RetrievalRequest(principal=principal, topic_query="Who was my supervisor?")
        )
        assert any("Maya" in fact.rendered_claim for fact in result.facts)
    finally:
        service.store.close()


def test_labeled_evaluator_reports_recall_precision_and_false_recall() -> None:
    cases = [
        RetrievalCase("known", frozenset({"a"})),
        RetrievalCase("unknown", frozenset(), frozenset({"b"})),
    ]
    result = evaluate_cases(cases, lambda q: ["a"] if q == "known" else ["b"], limit=10)
    assert result["recall_at_limit"] == 1.0
    assert result["precision_at_limit"] == 1.0
    assert result["no_answer_accuracy"] == 0.0
    assert result["false_recall_rate"] == 0.5

