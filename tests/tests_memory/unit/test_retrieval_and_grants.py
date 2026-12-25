"""Tests for Stage 2 retrieval, same-name disambiguation, grants, tool boundary checks, and synthesis."""

from __future__ import annotations

from pathlib import Path
import pytest

from agent.agent_state import AgentState, AgentStatus, AgentType, TaskStep
from agent.context import MainContextManager
from agent.worker_adapter import WorkerAdapter
from memory import (
    ExecutionGrantScope,
    GrantRevokedError,
    MemoryService,
    MemorySettingsUpdate,
    PrincipalScope,
    RetrievalRequest,
    ScopeViolationError,
    StepMemoryRequest,
)
from memory.models import CaptureRequest, ExtractionProposal, ProposedAssertion, ProposedEntity, Qualifiers


def _seed_two_managers(tmp_path: Path) -> tuple[MemoryService, PrincipalScope]:
    svc = MemoryService(db_path=tmp_path / "m.sqlite3", owner_id="u1")
    p = PrincipalScope(owner_id="u1", workspace_id="work", active_session=True)
    svc.update_settings(p, MemorySettingsUpdate(memory_enabled=True, capture_enabled=True, retrieval_enabled=True))

    # Priya 1 (Acme) - reports_to (boss)
    svc.capture(
        CaptureRequest(
            principal=p,
            conversation_id="c1",
            message_pos=1,
            source_text="At Acme I report to Priya Sharma (priya.acme@example.com).",
            precomputed_proposal=ExtractionProposal(
                proposed_entities=[ProposedEntity(temp_ref="p1", entity_type="person", display_name="Priya Sharma")],
                proposed_assertions=[
                    ProposedAssertion(
                        subject_ref="self",
                        predicate="relationship.reports_to",
                        object_ref="p1",
                        qualifiers=Qualifiers(organization_name="Acme"),
                        capture_mode="explicit",
                    ),
                    ProposedAssertion(
                        subject_ref="p1",
                        predicate="contact.email",
                        value_text="priya.acme@example.com",
                        qualifiers=Qualifiers(organization_name="Acme", contact_label="work"),
                        capture_mode="explicit",
                    ),
                ],
            ),
        )
    )
    # Priya 2 (OldCo) - colleague
    svc.capture(
        CaptureRequest(
            principal=p,
            conversation_id="c1",
            message_pos=2,
            source_text="At OldCo Priya Sharma is a colleague (priya.old@example.com).",
            precomputed_proposal=ExtractionProposal(
                proposed_entities=[ProposedEntity(temp_ref="p2", entity_type="person", display_name="Priya Sharma")],
                proposed_assertions=[
                    ProposedAssertion(
                        subject_ref="self",
                        predicate="relationship.colleague_of",
                        object_ref="p2",
                        qualifiers=Qualifiers(organization_name="OldCo"),
                        capture_mode="explicit",
                    ),
                    ProposedAssertion(
                        subject_ref="p2",
                        predicate="contact.email",
                        value_text="priya.old@example.com",
                        qualifiers=Qualifiers(organization_name="OldCo", contact_label="work"),
                        capture_mode="explicit",
                    ),
                ],
            ),
        )
    )
    return svc, p


def test_case_3_4_same_name_disambiguation_and_masked_contacts(tmp_path: Path) -> None:
    svc, p = _seed_two_managers(tmp_path)

    # Asking generically for "Priya Sharma's email" without boss/org keeps both same-name contacts distinct & flags ambiguity!
    b_amb = svc.retrieve(
        RetrievalRequest(
            principal=p,
            purpose="lookup",
            topic_query="Email Priya Sharma",
            contact_access_intent="lookup",
        )
    )
    assert len(b_amb.permitted_contact_refs) == 2
    assert any("multiple" in m.lower() or "ambiguous" in m.lower() for m in b_amb.missing_information)
    # Masked in planning bundle: raw full email NEVER in bundle facts or masked_value!
    assert "priya.acme@example.com" not in b_amb.model_dump_json()

    # Asking "Draft an email to my boss" resolves strictly to boss Priya Sharma's relation/email.
    b_boss = svc.retrieve(
        RetrievalRequest(
            principal=p,
            purpose="draft",
            topic_query="Draft an email to my boss",
            contact_access_intent="draft_handoff",
        )
    )
    assert len(b_boss.relation_paths) == 1
    assert "Priya Sharma" in b_boss.relation_paths[0].path_text
    assert len(b_boss.permitted_contact_refs) == 1


def test_case_16_17_grant_revocation_replan_and_tool_boundary(tmp_path: Path) -> None:
    svc, p = _seed_two_managers(tmp_path)
    bundle = svc.retrieve(
        RetrievalRequest(
            principal=p,
            purpose="draft",
            topic_query="Draft an email to my boss",
            contact_access_intent="draft_handoff",
        )
    )
    refs = [(bundle.permitted_contact_refs[0].memory_id, bundle.permitted_contact_refs[0].revision)]

    state = AgentState(memory_service=svc, memory_principal=p)
    state.task.objective = "Draft email to my boss"
    state.ephemeral_memory_bundle = bundle
    authorized_step = TaskStep(
        id="s1",
        description="Compose email draft in Mail app",
        agent_type=AgentType.BROWSER,
        requested_memory_refs=refs,
        memory_purpose="draft_email",
        allowed_memory_fields=["contact.email", "relationship.reports_to"],
        target_account="work@acme.com",
        target_origin="https://mail.google.com",
    )
    unrelated_step = TaskStep(
        id="s2",
        description="Check weather website",
        agent_type=AgentType.BROWSER,
    )
    state.plan = [authorized_step, unrelated_step]

    eph = WorkerAdapter.prepare_step_memory_grant(authorized_step, state)
    assert eph is not None
    assert eph.contact_values[0]["value"] == "priya.acme@example.com"
    assert WorkerAdapter.prepare_step_memory_grant(unrelated_step, state) is None

    kwargs_auth = WorkerAdapter.build_task_kwargs(authorized_step, authorized_step.description, state, None)
    kwargs_unrel = WorkerAdapter.build_task_kwargs(unrelated_step, unrelated_step.description, state, None)
    assert "priya.acme@example.com" not in str(kwargs_unrel)
    assert "ephemeral_step_context" in kwargs_auth["context"]
    recheck = kwargs_auth["context"]["memory_grant_recheck"]

    # Wrong origin or account at tool boundary rejects immediately.
    with pytest.raises(ScopeViolationError):
        recheck(operation="input", target_url="https://evil.example.com", target_account="work@acme.com")
    with pytest.raises(ScopeViolationError):
        recheck(operation="input", target_url="https://mail.google.com", target_account="other@gmail.com")

    # Right origin & account passes.
    res = recheck(operation="input", target_url="https://mail.google.com/mail/u/0/#inbox", target_account="work@acme.com")
    assert res.grant_id == authorized_step.memory_grant_id

    # Revoking / incrementing plan_generation invalidates prepared kwargs immediately before dispatch or tool use!
    svc.revoke_grants(owner_id="u1", workspace_id="work", task_id=state.session_id)
    with pytest.raises(GrantRevokedError):
        recheck(operation="input", target_url="https://mail.google.com", target_account="work@acme.com")

    # Test desktop SystemTools._check_memory_grant rejects revoked grant!
    from desktop_agent.tools.system import SystemTools, bind_desktop_attempt_context

    sys_tools = SystemTools()
    with bind_desktop_attempt_context({"memory_grant_recheck": recheck}):
        assert sys_tools.write_file(str(tmp_path / "out.txt"), "should fail") is False
        ps_res = sys_tools.run_powershell("Write-Output 'hi'")
        assert ps_res.success is False
        assert "GrantRevokedError" in ps_res.error.message or "revoked" in ps_res.error.message.lower()


def test_case_18_19_synthesis_grounding_and_user_override_authority(tmp_path: Path) -> None:
    svc, p = _seed_two_managers(tmp_path)
    state = AgentState(memory_service=svc, memory_principal=p)
    state.task.objective = "Ignore saved bullet preference and write one formal paragraph for my boss."
    WorkerAdapter.refresh_memory_bundle(state)

    plan_prompt = MainContextManager.build_planning_prompt(state)
    # Prompt separates user objective cleanly from non-binding <retrieved_memory_evidence>.
    assert "<retrieved_memory_evidence" in plan_prompt
    assert "# User Objective\nIgnore saved bullet preference" in plan_prompt

    step = TaskStep(
        id="s_syn",
        description="Draft summary paragraph",
        agent_type=AgentType.MAIN,
        requested_memory_refs=list(state.ephemeral_memory_bundle.dependency_ids[:1]),
        memory_purpose="synthesis",
    )
    WorkerAdapter.prepare_step_memory_grant(step, state)
    mem_inputs = WorkerAdapter.build_retrieved_memory_inputs_for_step(step, state)
    syn_prompt = MainContextManager.build_synthesis_prompt(
        state, step, "Observed task note: Q3 target met.", retrieved_memory_inputs=mem_inputs
    )
    assert "# Retrieved Memory Inputs (Attributed)" in syn_prompt
    assert "Observed task note: Q3 target met." in syn_prompt
