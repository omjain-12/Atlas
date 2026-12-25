from __future__ import annotations

from pathlib import Path

import pytest

from memory import (
    ControlRequest,
    ProposedForget,
    MemoryService,
    MemorySettingsUpdate,
    PrincipalScope,
    ProcedureCandidate,
    RetrievalRequest,
    normalize_site_origin,
    propose_failure_playbook,
)


def _service(tmp_path: Path):
    service = MemoryService(db_path=tmp_path / "procedures.sqlite3", owner_id="owner")
    principal = PrincipalScope(owner_id="owner", workspace_id="work")
    service.update_settings(
        principal,
        MemorySettingsUpdate(memory_enabled=True, capture_enabled=True, retrieval_enabled=True),
    )
    return service, principal


def test_website_guide_requires_explicit_approval_and_is_searchable(tmp_path: Path) -> None:
    service, principal = _service(tmp_path)
    try:
        candidate = propose_failure_playbook(
            "Recover a stuck draft",
            "The mail draft editor stays loading",
            ["Refresh the page", "Open Drafts", "Reopen the unsent draft"],
            site_origin="HTTPS://Mail.Example.test/settings?tab=drafts",
        )
        record = service.save_procedure(
            principal, candidate, conversation_id="conv-1"
        )
        assert record is not None
        assert record.site_origin == "https://mail.example.test"
        found = service.search_procedures(principal, "stuck draft", site_origin="https://mail.example.test")
        assert [item.procedure_id for item in found] == [record.procedure_id]
    finally:
        service.store.close()


def test_failure_candidate_is_not_persisted_until_approved(tmp_path: Path) -> None:
    service, principal = _service(tmp_path)
    try:
        candidate = propose_failure_playbook(
            "Retry a report export", "Export timed out", ["Wait", "Retry once"]
        )
        assert service.search_procedures(principal, "report export") == []
        saved = service.save_procedure(principal, candidate, retention_mode="no_save")
        assert saved is None
        assert service.search_procedures(principal, "report export") == []
        saved = service.save_procedure(principal, candidate)
        assert saved is not None
        assert service.forget_procedure(principal, saved.procedure_id) is True
        assert service.search_procedures(principal, "report export") == []
    finally:
        service.store.close()


@pytest.mark.parametrize(
    "value",
    [
        "https://mail.example.test",
        "https://mail.example.test/path?x=1",
    ],
)
def test_site_origin_normalization(value: str) -> None:
    assert normalize_site_origin(value) == "https://mail.example.test"


def test_procedure_rejects_secrets_contacts_and_invalid_sites(tmp_path: Path) -> None:
    service, principal = _service(tmp_path)
    try:
        with pytest.raises(ValueError):
            service.save_procedure(
                principal,
                ProcedureCandidate(
                    procedure_kind="website_guide",
                    title="Unsafe guide",
                    trigger_text="When the export fails",
                    steps=("Use owner@example.com",),
                    site_origin="https://mail.example.test",
                ),
            )
        with pytest.raises(ValueError):
            propose_failure_playbook(
                "Bad site", "Trigger", ["Open it"], site_origin="javascript:alert(1)"
            )
    finally:
        service.store.close()


def test_no_save_retracts_procedures_from_that_conversation(tmp_path: Path) -> None:
    service, principal = _service(tmp_path)
    try:
        record = service.save_procedure(
            principal,
            propose_failure_playbook("Retry upload", "Upload stalls", ["Retry once"]),
            conversation_id="private-conv",
        )
        assert record is not None
        receipt = service.apply_no_save(
            ControlRequest(
                principal=principal,
                conversation_id="private-conv",
                message_pos=2,
                control_kind="no_save",
            )
        )
        assert receipt.status == "committed"
        assert service.search_procedures(principal, "upload") == []
    finally:
        service.store.close()


def test_full_scope_forget_retracts_procedures(tmp_path: Path) -> None:
    service, principal = _service(tmp_path)
    try:
        record = service.save_procedure(
            principal,
            propose_failure_playbook("Retry export", "Export stalls", ["Retry once"]),
        )
        assert record is not None
        receipt = service.forget(
            ControlRequest(
                principal=principal,
                conversation_id="forget-conv",
                message_pos=1,
                control_kind="forget",
                forget_selector=ProposedForget(
                    scope_kind="full_scope", explicit_broad_confirm=True,
                ),
            )
        )
        assert receipt.status == "committed"
        assert record.procedure_id in receipt.affected_ids
        assert service.search_procedures(principal, "export") == []
    finally:
        service.store.close()


def test_approved_procedure_can_be_requested_as_bounded_context(tmp_path: Path) -> None:
    service, principal = _service(tmp_path)
    try:
        saved = service.save_procedure(
            principal,
            propose_failure_playbook("Recover an export", "Export stalls", ["Retry once"]),
        )
        assert saved is not None
        bundle = service.retrieve(
            RetrievalRequest(
                principal=principal,
                topic_query="unrelated personal fact",
                include_procedures=True,
                procedure_query="export",
            )
        )
        assert [item["procedure_id"] for item in bundle.procedures] == [saved.procedure_id]
        assert bundle.procedures[0]["steps"] == ["Retry once"]
    finally:
        service.store.close()

