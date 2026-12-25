"""Task grants must enforce identity, exact fields, account, origin and lifetime."""
import pytest
from memory import (ControlRequest, ExecutionGrantScope, GrantRevokedError, MemorySettingsUpdate,
                    ProposedForget, ScopeViolationError, StepMemoryRequest)


def issue(h, **overrides):
    item = h.contact()
    args = dict(principal=h.principal, task_id="draft-task", step_id="draft-step", plan_generation=2,
        purpose="draft_email", memory_refs=[(item.memory_id, item.revision)], allowed_fields=["contact.email"],
        target_account="work@example.com", target_origin="https://mail.example.com", ttl_seconds=30)
    args.update(overrides)
    return h.service.issue_grant(StepMemoryRequest(**args)), item


def execution(**overrides):
    args = dict(owner_id="alice", workspace_id="work", task_id="draft-task", step_id="draft-step",
        plan_generation=2, current_account="work@example.com", current_origin="https://mail.example.com")
    args.update(overrides)
    return ExecutionGrantScope(**args)


def test_authorized_grant_materializes_exact_contact(h):
    grant, _ = issue(h)
    context = h.service.resolve_grant(grant.grant_id, execution())
    assert context.nonpersistent
    assert [x["value"] for x in context.contact_values] == ["priya.synthetic@example.com"]
    assert "priya.synthetic@example.com" not in grant.model_dump_json()


@pytest.mark.parametrize("field,value", [
    ("owner_id", "bob"), ("workspace_id", "personal"), ("task_id", "another-task"),
    ("step_id", "another-step"), ("plan_generation", 3),
    ("current_account", "personal@example.com"), ("current_origin", "https://evil.example.com"),
    ("current_origin", "http://mail.example.com"), ("current_origin", "https://mail.example.com.evil.test"),
    ("current_origin", "https://mail.example.com:8443"),
])
def test_execution_scope_mismatch_rejected(h, field, value):
    grant, _ = issue(h)
    with pytest.raises((ScopeViolationError, GrantRevokedError)):
        h.service.resolve_grant(grant.grant_id, execution(**{field: value}))


@pytest.mark.parametrize("field", ["current_account", "current_origin"])
def test_bound_destination_requires_observed_identity(h, field):
    grant, _ = issue(h)
    with pytest.raises(ScopeViolationError):
        h.service.resolve_grant(grant.grant_id, execution(**{field: None}))


@pytest.mark.parametrize("purpose,fields", [("weather", []), ("planning", []), ("draft_email", ["contact.phone"])])
def test_grant_cannot_disclose_unallowed_contact_field(h, purpose, fields):
    with pytest.raises(ScopeViolationError):
        grant, _ = issue(h, purpose=purpose, allowed_fields=fields)
        h.service.resolve_grant(grant.grant_id, execution())


@pytest.mark.parametrize("action", ["expiry", "revoke", "delete", "edit", "disable"])
def test_grant_invalidated_before_reuse(h, action):
    grant, item = issue(h)
    if action == "expiry":
        h.clock.advance(31)
    elif action == "revoke":
        h.service.revoke_grants(owner_id="alice", workspace_id="work", task_id="draft-task")
    elif action == "delete":
        h.service.process_controls(ControlRequest(principal=h.principal, conversation_id="delete", control_kind="forget",
            forget_selector=ProposedForget(scope_kind="item", target_memory_ids=[item.memory_id])))
    elif action == "edit":
        h.service.process_controls(ControlRequest(principal=h.principal, conversation_id="edit", control_kind="edit",
            memory_id=item.memory_id, expected_revision=item.revision, new_value_text="updated@example.com"))
    else:
        h.service.update_settings(h.principal, MemorySettingsUpdate(retrieval_enabled=False))
    with pytest.raises(GrantRevokedError):
        h.service.resolve_grant(grant.grant_id, execution())
