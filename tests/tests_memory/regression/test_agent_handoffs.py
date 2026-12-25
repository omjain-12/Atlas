"""Exercise real Atlas context and worker adapters; no desktop/browser execution."""
import pytest
from agent.agent_state import AgentState, AgentType, TaskStep
from agent.context import MainContextManager
from agent.worker_adapter import WorkerAdapter
from memory import ControlRequest, GrantRevokedError, ProposedForget, RetrievalRequest


def state_and_step(h):
    contact = h.contact()
    state = AgentState(memory_service=h.service, memory_principal=h.principal)
    state.task.objective = "Draft an email to Priya Rao without sending"
    state.ephemeral_memory_bundle = h.service.retrieve(RetrievalRequest(
        principal=h.principal, topic_query="Draft email to Priya Rao", purpose="draft_email", contact_access_intent="draft_handoff"))
    step = TaskStep(id="draft", description="Compose an unsent draft", agent_type=AgentType.BROWSER,
        requested_memory_refs=[(contact.memory_id, contact.revision)], memory_purpose="draft_email",
        allowed_memory_fields=["contact.email"], target_account="work@example.com", target_origin="https://mail.example.com")
    state.plan = [step]
    return state, step, contact


def test_planning_prompt_masks_contact(h):
    state, _, _ = state_and_step(h)
    prompt = MainContextManager.build_planning_prompt(state)
    assert "priya.synthetic@example.com" not in prompt
    assert "retrieved_memory_evidence" in prompt


def test_only_authorized_worker_receives_contact(h):
    state, step, _ = state_and_step(h)
    context = WorkerAdapter.prepare_step_memory_grant(step, state)
    assert context.contact_values[0]["value"] == "priya.synthetic@example.com"
    unrelated = TaskStep(id="weather", description="Check weather", agent_type=AgentType.BROWSER)
    assert WorkerAdapter.prepare_step_memory_grant(unrelated, state) is None
    assert "priya.synthetic@example.com" not in state.model_dump_json()


def test_prepared_worker_context_rechecks_after_deletion(h):
    state, step, contact = state_and_step(h)
    WorkerAdapter.prepare_step_memory_grant(step, state)
    kwargs = WorkerAdapter.build_task_kwargs(step, step.description, state, None)
    checker = kwargs["context"]["memory_grant_recheck"]
    h.service.process_controls(ControlRequest(principal=h.principal, conversation_id="delete", control_kind="forget",
        forget_selector=ProposedForget(scope_kind="item", target_memory_ids=[contact.memory_id])))
    with pytest.raises(GrantRevokedError):
        checker(operation="input", target_url="https://mail.example.com", target_account="work@example.com")


def test_new_task_clears_ephemeral_memory_without_losing_service(h):
    state, step, _ = state_and_step(h)
    WorkerAdapter.prepare_step_memory_grant(step, state)
    state.reset_for_new_task("New unrelated task")
    assert state.ephemeral_memory_bundle is None and state.ephemeral_step_contexts == {}
    assert state.memory_service is h.service
    assert state.memory_principal == h.principal
