"""Tests for Stage 1 storage, migrations, schema version refusal, composite FKs, and scope isolation."""

from __future__ import annotations

import sqlite3
from pathlib import Path
import pytest

from memory import (
    CaptureRequest,
    ExtractionProposal,
    InspectRequest,
    MemoryService,
    MemorySettingsUpdate,
    PrincipalScope,
    ProposedAssertion,
    ProposedEntity,
    ProposedNote,
    Qualifiers,
    RetrievalRequest,
    SchemaVersionError,
)


def _enable_all(svc: MemoryService, owner: str, ws: str = "default") -> PrincipalScope:
    p = PrincipalScope(owner_id=owner, workspace_id=ws, active_session=True)
    svc.update_settings(
        p,
        MemorySettingsUpdate(
            memory_enabled=True,
            capture_enabled=True,
            retrieval_enabled=True,
            include_personal_scope=(ws != "personal"),
        ),
    )
    return p


def test_schema_pragmas_fts5_and_newer_version_refusal(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.sqlite3"
    svc = MemoryService(db_path=db_path, owner_id="owner_a")
    caps = svc.store.capabilities
    assert caps.schema_version == 5
    assert caps.fts5_available is True
    assert caps.foreign_keys_enabled is True
    assert caps.secure_delete_enabled is True

    # Simulate a DB from a newer incompatible Atlas release.
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            "INSERT INTO schema_migrations (version, applied_at, description) VALUES (99, '2026-01-01T00:00:00Z', 'future');"
        )
        con.commit()
    finally:
        con.close()

    with pytest.raises(SchemaVersionError):
        MemoryService(db_path=db_path, owner_id="owner_a")


def test_case_1_restart_persistence_and_scope_retrieval(tmp_path: Path) -> None:
    db_path = tmp_path / "restart.sqlite3"
    svc1 = MemoryService(db_path=db_path, owner_id="owner_1")
    p = _enable_all(svc1, "owner_1", "work")
    svc1.update_settings(
        p,
        MemorySettingsUpdate(
            memory_enabled=True,
            capture_enabled=True,
            retrieval_enabled=True,
            include_personal_scope=False,
        ),
    )
    prop = ExtractionProposal(
        proposed_entities=[ProposedEntity(temp_ref="p1", entity_type="person", display_name="Priya Nair")],
        proposed_assertions=[
            ProposedAssertion(
                subject_ref="self",
                predicate="relationship.reports_to",
                object_ref="p1",
                qualifiers=Qualifiers(organization_name="Northstar"),
                capture_mode="explicit",
                retention_intent="keep",
                evidence_kind="self_report",
            ),
            ProposedAssertion(
                subject_ref="self",
                predicate="preference.draft_tone",
                value_text="concise bullet points",
                capture_mode="explicit",
                retention_intent="keep",
                evidence_kind="self_report",
            ),
        ],
    )
    rcpt = svc1.capture(
        CaptureRequest(
            principal=p,
            conversation_id="conv_1",
            message_pos=1,
            source_text="My boss at Northstar is Priya Nair. Prefer concise bullet points.",
            precomputed_proposal=prop,
        )
    )
    assert rcpt.status == "committed"
    assert len(rcpt.saved_ids) >= 2

    # Fresh service instance against the same DB simulates app restart.
    svc2 = MemoryService(db_path=db_path, owner_id="owner_1")
    bundle = svc2.retrieve(
        RetrievalRequest(
            principal=p,
            purpose="planning",
            topic_query="Who is my boss at Northstar?",
        )
    )
    rendered = " | ".join(f.rendered_claim for f in bundle.facts + bundle.preferences)
    assert "Priya Nair" in rendered
    assert "concise bullet points" in rendered


def test_case_2_owner_and_workspace_isolation_same_names(tmp_path: Path) -> None:
    db_path = tmp_path / "iso.sqlite3"
    svc = MemoryService(db_path=db_path, owner_id="owner_1")
    p1_work = _enable_all(svc, "owner_1", "work")
    p1_home = _enable_all(svc, "owner_1", "personal")
    p2_work = _enable_all(svc, "owner_2", "work")

    svc.save_explicit_contact(
        p1_work,
        person_name="Alex Chen",
        predicate="contact.email",
        value="alex.o1.work@example.com",
        organization_name="AlphaCorp",
    )
    svc.save_explicit_contact(
        p1_home,
        person_name="Alex Chen",
        predicate="contact.email",
        value="alex.o1.home@example.com",
    )
    svc.save_explicit_contact(
        p2_work,
        person_name="Alex Chen",
        predicate="contact.email",
        value="alex.o2.work@example.com",
        organization_name="BetaCorp",
    )

    page_o2 = svc.inspect(InspectRequest(principal=p2_work))
    o2_emails = [i for i in page_o2.items if i.predicate == "contact.email"]
    assert len(o2_emails) == 1
    assert "AlphaCorp" not in str(page_o2.items)
    assert "o1" not in svc.reveal_contact(p2_work, o2_emails[0].memory_id)

    # Personal scope excluded for owner_1 work when include_personal_scope=False
    p1_work_only = PrincipalScope(
        owner_id="owner_1",
        workspace_id="work",
        active_session=True,
        include_personal_scope=False,
    )
    b1 = svc.retrieve(
        RetrievalRequest(
            principal=p1_work_only,
            purpose="draft_email",
            topic_query="Email Alex Chen",
            contact_access_intent="draft_handoff",
        )
    )
    assert len(b1.permitted_contact_refs) == 1
    assert svc.reveal_contact(p1_work_only, b1.permitted_contact_refs[0].memory_id) == "alex.o1.work@example.com"


def test_sqlite_constraints_prevent_contact_in_search_and_note_dependencies_on_notes(tmp_path: Path) -> None:
    db_path = tmp_path / "fk_checks.sqlite3"
    svc = MemoryService(db_path=db_path, owner_id="u1")
    p = _enable_all(svc, "u1", "default")
    svc.save_explicit_contact(
        p,
        person_name="Maya Lin",
        predicate="contact.email",
        value="maya.secret@example.com",
    )
    page = svc.inspect(InspectRequest(principal=p))
    contact_id = next(i.memory_id for i in page.items if i.predicate == "contact.email")

    # Verify contact literal is strictly absent from search_entries and search_fts.
    with svc.store.read_connection() as con:
        fts_hits = con.execute("SELECT rendered_text FROM search_fts;").fetchall()
        se_hits = con.execute("SELECT memory_id FROM search_entries;").fetchall()
        assert all("maya.secret@example.com" not in r[0] for r in fts_hits)
        assert contact_id not in {r[0] for r in se_hits}

        # Composite FK refuses inserting a contact (index_policy='restricted_exact') into search_entries.
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """
                INSERT INTO search_entries (
                    owner_id, workspace_id, memory_id, index_policy, source_revision,
                    context_kind, context_id, lifecycle, rendered_text, dep_signature, updated_at
                ) VALUES ('u1', 'default', ?, 'normal', 1, 'real_world', 'ctx', 'current', 'leak', '', '2026-01-01T00:00:00Z');
                """,
                (contact_id,),
            )

    # Also verify a note cannot depend on a note (only dependent_kind='note' -> required_kind='assertion').
    p_note = ExtractionProposal(
        proposed_notes=[ProposedNote(subject_ref="self", note_text="Prefers early morning syncs")]
    )
    svc.capture(
        CaptureRequest(
            principal=p,
            conversation_id="c_note",
            message_pos=1,
            source_text="Prefers early morning syncs",
            precomputed_proposal=p_note,
        )
    )
    with svc.store.read_connection() as con:
        note_id = con.execute(
            "SELECT memory_id FROM memories WHERE owner_id='u1' AND kind='note';"
        ).fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """
                INSERT INTO memory_dependencies (
                    owner_id, workspace_id, dependent_memory_id, dependent_kind, dependent_revision,
                    required_memory_id, required_kind, required_revision
                ) VALUES ('u1', 'default', ?, 'note', 1, ?, 'note', 1);
                """,
                (note_id, note_id),
            )
