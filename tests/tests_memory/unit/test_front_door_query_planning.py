"""Unit and parity tests for extracted memory/query_planning.py and WorkerAdapter wrapper."""

from __future__ import annotations

from agent.agent_state import AgentState, AgentStatus
from agent.worker_adapter import WorkerAdapter
from memory import (
    MemoryQueryPlan,
    MemoryTurnRequest,
    PrincipalScope,
    build_memory_query_plan,
    infer_memory_intent,
    validate_query_plan,
)
from memory.models import RequiredSlot


def _principal(**kw) -> PrincipalScope:
    return PrincipalScope(owner_id="owner_qp", workspace_id="default", **kw)


def test_infer_memory_intent_distinguishes_contact_lookup_vs_draft_vs_role_only() -> None:
    who_boss = infer_memory_intent("Who is my boss?")
    assert who_boss.contact_access_intent == "none"
    assert "relationship.reports_to" in who_boss.target_predicates
    assert who_boss.is_memory_question is True

    mgr_email = infer_memory_intent("What is my manager's email?")
    assert mgr_email.contact_access_intent == "lookup"
    assert "relationship.reports_to" in mgr_email.target_predicates
    assert "contact.email" in mgr_email.target_predicates
    assert any(
        s.slot_name == "recipient_contact" and s.contact_field == "contact.email"
        for s in mgr_email.required_slots
    )

    draft_email = infer_memory_intent("Draft an email to my boss")
    assert draft_email.contact_access_intent == "draft_handoff"
    assert draft_email.is_draft_request is True

    own_name = infer_memory_intent("What is my name?")
    assert "person.name" in own_name.target_predicates
    assert any(s.predicate == "person.name" and s.entity_ref == "self" for s in own_name.required_slots)

    city = infer_memory_intent("What city do I live in?")
    assert "location.residence_city" in city.target_predicates


def test_worker_adapter_wrapper_parity_new_clarification_and_replan() -> None:
    p = _principal()
    st = AgentState(memory_principal=p, session_id="sess_qp")
    st.task.objective = "Draft an email to my boss"

    wa_plan = WorkerAdapter.build_query_plan_for_turn(st, "Draft an email to my boss")
    direct_plan = build_memory_query_plan(
        MemoryTurnRequest(
            principal=p,
            task_id="sess_qp",
            turn_id="0",
            raw_user_text="Draft an email to my boss",
        )
    )
    assert wa_plan == direct_plan
    assert wa_plan.contact_access_intent == "draft_handoff"

    # Clarification append path
    st.active_memory_query_plan = wa_plan
    st.status = AgentStatus.WAITING_FOR_HUMAN
    clar_plan = WorkerAdapter.build_query_plan_for_turn(st, "Acme")
    assert clar_plan is not None
    assert "Clarification: Acme" in clar_plan.raw_user_query
    assert clar_plan.contact_access_intent == "draft_handoff"

    # Replan preservation path
    st.active_memory_query_plan = clar_plan
    replan = WorkerAdapter.build_query_plan_for_turn(st, None, include_history=True)
    assert replan is not None
    assert replan.history_requested is True
    assert replan.raw_user_query == clar_plan.raw_user_query


def test_validate_query_plan_enforces_host_scope_aliases_and_budget() -> None:
    p = _principal(temporary_session=True)
    raw_plan = MemoryQueryPlan(
        principal=_principal(temporary_session=False),
        readable_workspaces=["secret_ws"],
        target_predicates=["school", "works_at", "school"],
        target_entities=["  IIT Kharagpur ", "IIT Kharagpur"],
        token_budget=999999,
        allowed_context_kinds=["fictional_project", "fictional_project"],
    )
    validated = validate_query_plan(raw_plan, p)
    assert validated.principal.temporary_session is True
    assert validated.readable_workspaces == []
    assert validated.target_predicates == ["education.institution", "employment.organization"]
    assert validated.target_entities == ["IIT Kharagpur"]
    assert validated.token_budget == 8000
    assert validated.allowed_context_kinds == ["fictional_project"]
