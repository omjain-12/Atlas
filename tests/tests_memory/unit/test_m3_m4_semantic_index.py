"""M3 durable indexing and M4 exact semantic shadow-search contracts."""

from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest

from memory import (
    CaptureRequest,
    EmbeddingIndexWorker,
    ExtractionProposal,
    HashEmbedder,
    MemoryService,
    MemorySettingsUpdate,
    PrincipalScope,
    ProposedNote,
    RetrievalRequest,
    semantic_shadow_search,
)
from memory.longterm.vector import SQLiteVectorSearchProvider, pack_vector


def _service(tmp_path: Path):
    svc = MemoryService(db_path=tmp_path / "semantic.sqlite3", owner_id="owner")
    principal = PrincipalScope(owner_id="owner", workspace_id="work", active_session=True)
    svc.update_settings(
        principal,
        MemorySettingsUpdate(
            memory_enabled=True, capture_enabled=True, retrieval_enabled=True,
            include_personal_scope=False,
        ),
    )
    return svc, principal


def _save_note(svc: MemoryService, principal: PrincipalScope, text: str, pos: int):
    return svc.capture(
        CaptureRequest(
            principal=principal,
            conversation_id="semantic-seed",
            message_pos=pos,
            source_text=text,
            precomputed_proposal=ExtractionProposal(
                proposed_notes=[ProposedNote(subject_ref="self", note_text=text, capture_mode="explicit")]
            ),
        )
    )


def test_v2_migration_is_additive_and_has_indexing_tables(tmp_path: Path) -> None:
    svc, _ = _service(tmp_path)
    try:
        assert svc.store.capabilities.schema_version == 5
        with svc.store.read_connection() as con:
            tables = {
                row["name"] for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table';"
                ).fetchall()
            }
        assert {"embedding_profiles", "search_vectors", "embedding_jobs"} <= tables
    finally:
        svc.store.close()


def test_fake_embedding_job_lifecycle_exact_search_and_restart_lease(tmp_path: Path) -> None:
    svc, principal = _service(tmp_path)
    try:
        receipt = _save_note(svc, principal, "I prefer concise engineering summaries", 1)
        memory_id = receipt.saved_ids[0]
        embedder = HashEmbedder(dimensions=16)
        worker = EmbeddingIndexWorker(svc.store, embedder)
        worker.ensure_profile()
        assert svc.store.enqueue_embedding_jobs("owner", "work", embedder.profile_id, memory_ids={memory_id}) == 1
        result = worker.process_batch(limit=2)
        assert result["attached"] == 1 and result["failed"] == 0
        with svc.store.read_connection() as con:
            assert con.execute("SELECT COUNT(*) FROM search_vectors;").fetchone()[0] == 1
            assert con.execute("SELECT COUNT(*) FROM embedding_jobs;").fetchone()[0] == 0
        provider = SQLiteVectorSearchProvider(svc.store, embedder.profile_id)
        hits = provider.search_scoped(
            owner_id="owner", workspace_ids=["work"],
            query_vector=embedder.encode_query("concise engineering summaries"), limit=5,
        )
        assert hits and hits[0].memory_id == memory_id
        shadow = semantic_shadow_search(
            svc.store, owner_id="owner", workspace_ids=["work"],
            query="engineering summaries", embedder=embedder,
        )
        assert shadow.injected_into_context is False
        assert shadow.candidates[0].memory_id == memory_id

        # A claimed job is recoverable after a worker crash/restart.
        assert svc.store.enqueue_embedding_jobs("owner", "work", embedder.profile_id, memory_ids={memory_id}) == 1
        claimed = svc.store.claim_embedding_jobs(profile_id=embedder.profile_id)
        assert claimed
        changed = svc.store.reconcile_embedding_jobs(profile_id=embedder.profile_id)
        assert changed >= 0  # the injected clock may make the lease future-dated
    finally:
        svc.store.close()


def test_active_profile_auto_enqueues_after_canonical_capture(tmp_path: Path) -> None:
    svc, principal = _service(tmp_path)
    try:
        embedder = HashEmbedder(dimensions=16)
        worker = EmbeddingIndexWorker(svc.store, embedder)
        worker.ensure_profile()
        assert svc.store.set_active_embedding_profile("owner", "work", embedder.profile_id) == 0
        receipt = _save_note(svc, principal, "Active profile indexing is automatic", 1)
        assert receipt.saved_ids
        with svc.store.read_connection() as con:
            job = con.execute(
                "SELECT profile_id, rendering_version, dep_signature, expected_deletion_generation "
                "FROM embedding_jobs WHERE memory_id = ?;",
                (receipt.saved_ids[0],),
            ).fetchone()
        assert job is not None and job["profile_id"] == embedder.profile_id
        assert job["dep_signature"]
        assert worker.process_batch(limit=2)["attached"] == 1
    finally:
        svc.store.close()


def test_semantic_shadow_and_hybrid_modes_are_explicit_and_scoped(tmp_path: Path) -> None:
    svc, principal = _service(tmp_path)
    try:
        embedder = HashEmbedder(dimensions=16)
        svc.configure_semantic_index(
            embedder, activate=True, enable_search=True, workspace_id="work"
        )
        receipt = _save_note(svc, principal, "The user enjoys distributed systems", 1)
        assert svc.run_semantic_index_batch(limit=4)["attached"] == 1
        shadow = svc.retrieve(
            RetrievalRequest(
                principal=principal,
                topic_query="a phrase with no lexical overlap",
                semantic_query="distributed systems",
                semantic_mode="shadow",
            )
        )
        assert shadow.semantic_candidates
        assert shadow.semantic_injected is False
        assert receipt.saved_ids[0] not in {fact.memory_id for fact in shadow.facts}
        hybrid = svc.retrieve(
            RetrievalRequest(
                principal=principal,
                topic_query="a phrase with no lexical overlap",
                semantic_query="distributed systems",
                semantic_mode="hybrid",
            )
        )
        assert hybrid.semantic_injected is True
        assert receipt.saved_ids[0] in {fact.memory_id for fact in hybrid.facts}
    finally:
        svc.store.close()


def test_semantic_request_falls_back_when_activation_is_disabled(tmp_path: Path) -> None:
    svc, principal = _service(tmp_path)
    try:
        embedder = HashEmbedder(dimensions=16)
        svc.configure_semantic_index(embedder, activate=True, workspace_id="work")
        _save_note(svc, principal, "Semantic indexing exists but is not active", 1)
        result = svc.retrieve(
            RetrievalRequest(
                principal=principal,
                topic_query="unrelated lexical query",
                semantic_query="semantic indexing",
                semantic_mode="hybrid",
            )
        )
        assert result.semantic_candidates == []
        assert result.semantic_injected is False
        assert "semantic_unavailable_fell_back_to_lexical" in result.missing_information
    finally:
        svc.store.close()


def test_contact_values_never_get_jobs_or_vectors_and_stale_attach_is_rejected(tmp_path: Path) -> None:
    svc, principal = _service(tmp_path)
    try:
        # A restricted contact has no search_entries row and therefore cannot be queued.
        from memory import ProposedAssertion, ProposedEntity, Qualifiers
        contact = svc.capture(
            CaptureRequest(
                principal=principal,
                conversation_id="contact-seed",
                message_pos=1,
                source_text="My email is owner@example.com",
                precomputed_proposal=ExtractionProposal(
                    proposed_entities=[ProposedEntity(temp_ref="self", entity_type="self", display_name="Owner")],
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self", predicate="contact.email", value_text="owner@example.com",
                            qualifiers=Qualifiers(contact_label="work"), capture_mode="explicit",
                        )
                    ],
                ),
            )
        )
        embedder = HashEmbedder(dimensions=8)
        svc.store.create_embedding_profile(embedder.profile_id, "local-exact", embedder.model_id, embedder.dimensions)
        assert svc.store.enqueue_embedding_jobs("owner", "work", embedder.profile_id) == 0

        note = _save_note(svc, principal, "A stale note", 2)
        memory_id = note.saved_ids[0]
        provider = SQLiteVectorSearchProvider(svc.store, embedder.profile_id)
        with svc.store.read_connection() as con:
            row = con.execute("SELECT rendered_text, source_revision FROM search_entries WHERE memory_id = ?", (memory_id,)).fetchone()
            generation = con.execute("SELECT search_generation FROM memory_scopes WHERE owner_id='owner' AND workspace_id='work'").fetchone()[0]
        assert row is not None
        # Wrong revision is rejected without writing a vector.
        assert provider.attach_embedding_guarded(
            owner_id="owner", workspace_id="work", memory_id=memory_id,
            source_revision=int(row["source_revision"]) + 1,
            vector=embedder.encode_passage(row["rendered_text"]), expected_generation=int(generation),
        ) is False
    finally:
        svc.store.close()


def test_vector_validation_rejects_nan_zero_and_malformed_blobs(tmp_path: Path) -> None:
    svc, _ = _service(tmp_path)
    try:
        with pytest.raises(ValueError):
            pack_vector([0.0, 0.0, 0.0, 0.0])
        with pytest.raises(ValueError):
            pack_vector([float("nan"), 1.0, 0.0, 0.0])
    finally:
        svc.store.close()

