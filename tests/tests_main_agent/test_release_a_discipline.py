import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
import time

from agent.agent_state import (
    AgentState,
    AgentStatus,
    AgentType,
    HumanDecision,
    HumanDecisionAction,
    TaskState,
    TaskStep,
    TaskStepStatus,
    WorkerReport,
)
from agent.execution import MainExecutionController
from agent.llm import MainLLMEngine, MainLLMResponse, MainLLMResponseType
from agent.planner import MainPlanner
from agent.worker_adapter import WorkerAdapter, _build_worker_budget
from browser_agent import execution as browser_execution
from browser_agent.adapters.base import AdapterRegistry
from browser_agent.execution import BrowserExecutionController
from browser_agent.llm import LLMEngine as BrowserLLMEngine
from browser_agent.message_manager import MessageManager
from browser_agent.models import (
    AgentStatus as BrowserAgentStatus,
    BrowserAgentState,
    BrowserObservation,
    BrowserTask,
    ElementNode,
    PageCapability,
    TaskBudget,
    ToolCall,
)
from browser_agent.result import ResultManager
from browser_agent.tools.registry import BrowserToolRegistry
from capabilities.action_ledger import ActionOutcomeLedger, ActionOutcomeStatus
from capabilities.budget import bind_budget


def test_execution_contract_built_deterministically_without_extra_llm_call():
    plan_payload = {
        "needs_clarification": False,
        "steps": [
            {
                "id": "s1",
                "description": "Create private Design Review event in Asia/Kolkata with weekly recurrence",
                "agent_type": "BROWSER",
                "expected_outcome": "Saved event with Title,Date,Start,End,Timezone",
                "constraints": ["Do not add guests or send invitations"],
            }
        ],
    }
    state = AgentState(
        task=TaskState(
            objective="Open https://calendar.google.com/ and save Design Review in Asia/Kolkata with weekly recurrence",
            constraints=["Do not send invitations"],
        )
    )
    with patch.object(
        MainLLMEngine,
        "decide",
        return_value=MainLLMResponse(type=MainLLMResponseType.PLAN, data=plan_payload),
    ) as decide_mock:
        steps = MainPlanner.create_plan(state)

    assert decide_mock.call_count == 1
    assert len(steps) == 1
    contract = steps[0].contract
    assert contract is not None
    assert "create" in contract.mutating_operations
    assert contract.target_scope["timezone"] == "Asia/Kolkata"
    assert contract.target_scope["domain"] == "calendar"
    assert contract.target_scope["recurrence_required"] is True
    assert "Do not send invitations" in contract.permitted_changes
    assert "Title" in contract.required_fields


def test_missing_essential_mutation_details_asks_before_dispatch():
    plan_payload = {
        "needs_clarification": False,
        "steps": [
            {
                "id": "s1",
                "description": "Schedule calendar event",
                "agent_type": "BROWSER",
                "mutating_operations": ["create"],
                "missing_essential_details": ["timezone", "recurrence"],
            }
        ],
    }
    state = AgentState(task=TaskState(objective="Schedule calendar event"))
    with patch.object(
        MainLLMEngine,
        "decide",
        return_value=MainLLMResponse(type=MainLLMResponseType.PLAN, data=plan_payload),
    ):
        steps = MainPlanner.create_plan(state)

    assert steps == []
    assert state.pending_human_request is not None
    assert "timezone" in state.pending_human_request.prompt


def test_simulated_save_timeout_triggers_reconciliation_and_blocks_duplicate_save(tmp_path, monkeypatch):
    # Browser clicks Save -> server persists, but click times out -> UNCERTAIN outcome recorded.
    # MainAgent retries with pending_reconciliations -> second worker inspects object instead of re-saving.
    remote_store = {"saved_count": 0}
    session = Mock()
    page = Mock()
    page.url = "https://app.example.com/events/new"
    page.title.return_value = "New Event"
    page.is_closed.return_value = False
    session.get_active_page.return_value = page
    session.get_pages.return_value = [page]

    registry1 = BrowserToolRegistry(session, attempt_dir=tmp_path / "attempt1")
    save_btn = Mock()

    def timeout_after_persisting(**kwargs):
        remote_store["saved_count"] += 1
        raise TimeoutError("ElementHandle.click: Timeout 3000ms exceeded after server persisted")

    save_btn.click.side_effect = timeout_after_persisting
    save_btn.evaluate.return_value = True
    obs1 = BrowserObservation(
        url=page.url,
        title="New Event",
        page_fingerprint="fp-edit",
        dom_elements=[
            ElementNode(element_ref=1, tag_name="button", text="Save", label="Save", role="button")
        ],
        page_capability=PageCapability.NORMAL_DOM,
    )
    observer1 = Mock()
    observer1.observe.return_value = obs1
    registry1.runtime.target = Mock(return_value=save_btn)

    state1 = BrowserAgentState(
        task=BrowserTask(
            objective="Save event",
            context={"operation_key": "BROWSER:save_event"},
            budget=TaskBudget(max_actions=4, max_time_seconds=30, max_replans=0),
        )
    )
    # First turn clicks Save (times out); second turn inspects/fails or hits max_actions -> returns UNCERTAIN
    decisions1 = iter([
        {"next_goal": "Click Save button", "actions": [{"name": "click", "parameters": {"element_ref": 1, "observation_id": obs1.observation_id}}]},
        {"needs_replanning": True, "replan_reason": "Save timed out"},
    ])
    monkeypatch.setattr(
        BrowserLLMEngine,
        "decide",
        lambda *a, **kw: BrowserLLMEngine.parse_response(json.dumps(next(decisions1))),
    )
    BrowserExecutionController.run(state1, observer1, registry1, MessageManager(state1.task))
    # Ensure attempt 1 persisted exactly 1 save and marked it UNCERTAIN
    assert remote_store["saved_count"] == 1
    assert any(o["status"] == ActionOutcomeStatus.UNCERTAIN.value for o in state1.action_outcomes)

    res1 = ResultManager.build(state1)
    assert res1.execution_metadata.action_outcomes

    # Feed report into MainAgent state -> WorkerAdapter builds retry kwargs with pending_reconciliations
    main_state = AgentState(run_dir=str(tmp_path / "main_run"), max_time_seconds=120)
    step = TaskStep(
        id="s1",
        description="Save event",
        agent_type=AgentType.BROWSER,
        operation_key="BROWSER:save_event",
    )
    main_state.plan = [step]
    report1 = WorkerAdapter.extract_report(step, res1)
    MainExecutionController._evaluate_result(step, report1, main_state)
    assert step.status == TaskStepStatus.PENDING
    kwargs2 = WorkerAdapter.build_task_kwargs(step, step.description, main_state, Mock(__module__="browser_agent.agent"))
    assert kwargs2["context"]["pending_reconciliations"]
    assert "RECONCILIATION REQUIRED BEFORE RETRY" in kwargs2["instructions"][0]

    # Retry reconciles without clicking Save again
    registry2 = BrowserToolRegistry(session, attempt_dir=tmp_path / "attempt2", context=kwargs2["context"])
    state2 = BrowserAgentState(
        task=BrowserTask(objective="Save event", instructions=kwargs2["instructions"], context=kwargs2["context"])
    )
    obs2 = BrowserObservation(url="https://app.example.com/events/123", title="Event Saved", page_text="Saved")
    observer2 = Mock()
    observer2.observe.return_value = obs2
    ev_id = registry2.runtime.remember_evidence("read", {"url": obs2.url, "text": "Event present"})
    decisions2 = iter([
        {"actions": [{"name": "done", "parameters": {"answer": "Reconciled: event exists", "evidence_ids": [ev_id]}}]},
    ])
    monkeypatch.setattr(
        BrowserLLMEngine,
        "decide",
        lambda *a, **kw: BrowserLLMEngine.parse_response(json.dumps(next(decisions2))),
    )
    monkeypatch.setattr(browser_execution, "verify_completion", lambda *a, **kw: (True, "Verified saved event"))
    BrowserExecutionController.run(state2, observer2, registry2, MessageManager(state2.task))
    assert state2.status == BrowserAgentStatus.COMPLETED
    assert remote_store["saved_count"] == 1


def test_halted_reconciliation_blocks_further_mutations(tmp_path):
    ledger = ActionOutcomeLedger(tmp_path / "ledger.json")
    rec = ledger.prepare(
        step_id="s1",
        operation_key="BROWSER:edit_doc",
        object_key="https://app.example.com/doc/1",
        target_url="https://app.example.com/doc/1",
    )
    ledger.mark_attempted(rec.action_id)
    ledger.mark_uncertain(rec.action_id, "Timeout")
    ledger.reconcile(rec.action_id, present=None, unresolved_condition="Concurrent human edit detected")

    page = Mock()
    page.url = "https://app.example.com/doc/1"
    session = Mock()
    session.get_active_page.return_value = page
    registry = BrowserToolRegistry(
        session,
        attempt_dir=tmp_path / "attempt",
        context={"pending_reconciliations": ledger.serialize(), "halted_objects": sorted(ledger.halted_objects())},
    )
    res = registry.execute(ToolCall(tool_name="insert_text", arguments={"text": "overwrite"}))
    assert res.success is False
    assert "halted" in res.error.message.lower()


def test_worker_retries_and_replans_preserve_parent_budget_and_recovery_counter(tmp_path):
    state = AgentState(run_dir=str(tmp_path), max_time_seconds=120)
    state.start_time = state.start_time.replace()  # active_elapsed ~0
    step1 = TaskStep(id="s1", description="Collect data", agent_type=AgentType.BROWSER, max_retries=2)
    state.plan = [step1]

    # Evaluator rejections must increment retry_ledger just like worker failures
    reject_eval = MainLLMResponse(
        type=MainLLMResponseType.EVALUATION,
        data={"step_succeeded": False, "summary": "Missing fields", "rejection_reason": "Incomplete"},
    )
    with patch.object(MainLLMEngine, "decide", return_value=reject_eval):
        MainExecutionController._evaluate_result(step1, WorkerReport(status="COMPLETED", summary="partial"), state)
        MainExecutionController._evaluate_result(step1, WorkerReport(status="COMPLETED", summary="partial"), state)
        MainExecutionController._evaluate_result(step1, WorkerReport(status="COMPLETED", summary="partial"), state)

    assert step1.status == TaskStepStatus.FAILED
    assert state.retry_ledger[step1.operation_key] == 3

    # Replanning into a new step ID inherits the same operation_key and preserves retry_ledger
    replan_resp = MainLLMResponse(
        type=MainLLMResponseType.PLAN,
        data={"steps": [{"id": "s9", "description": "Collect data", "agent_type": "BROWSER"}]},
    )
    with patch.object(MainLLMEngine, "decide", return_value=replan_resp):
        new_plan = MainPlanner.replan(state, "Retry with new ID")
    assert new_plan is not None
    assert new_plan[0].operation_key == step1.operation_key

    # Parent deadline < 30s clamps worker budget below 30s cleanly
    with bind_budget(time.monotonic() + 8.0, reserved_tail_seconds=0.0):
        budget = _build_worker_budget(AgentType.BROWSER, state, Mock(__module__="browser_agent.agent"), step=new_plan[0])
        assert 1 <= budget.max_time_seconds <= 8

    # Human approval preserves retry_ledger and replan_count
    prior_replans = state.replan_count
    state.pending_human_request = None
    MainExecutionController.apply_human_decision(
        state, HumanDecision(approved=True, action=HumanDecisionAction.APPROVE, message="Go ahead")
    )
    assert state.replan_count == prior_replans
    assert state.retry_ledger[step1.operation_key] == 3


def test_main_llm_invoke_call_does_not_retry_typeerror_from_invocation():
    calls = {"n": 0}

    def failing_call(prompt, system_prompt=None, role="execution"):
        calls["n"] += 1
        raise TypeError("unexpected internal type error")

    with patch.object(MainLLMEngine, "call", side_effect=failing_call):
        resp = MainLLMEngine.decide("hi", MainLLMResponseType.PLAN)
    assert resp.is_error()
    assert calls["n"] == 1


def test_site_specific_adapters_disabled_by_default_and_framework_adapters_kept(monkeypatch):
    docs_page = Mock()
    docs_page.url = "https://docs.google.com/document/d/abc123/edit"
    docs_page.evaluate.side_effect = lambda js: "docs-texteventtarget" in js or "kix-appview-editor" in js

    monkeypatch.delenv("ATLAS_ENABLE_SITE_ADAPTERS", raising=False)
    assert AdapterRegistry.match(docs_page) is None

    monkeypatch.setenv("ATLAS_ENABLE_SITE_ADAPTERS", "1")
    matched = AdapterRegistry.match(docs_page)
    assert matched is not None and matched.name == "google_docs"

    monaco_page = Mock()
    monaco_page.url = "https://any-ide.example.org/editor"
    monaco_page.evaluate.side_effect = lambda js: "monaco-editor" in js
    monkeypatch.setenv("ATLAS_ENABLE_SITE_ADAPTERS", "0")
    matched_monaco = AdapterRegistry.match(monaco_page)
    assert matched_monaco is not None and matched_monaco.name == "monaco"


def test_inline_hitl_settles_wait_before_interpretation_and_handles_recovery_and_new_task(tmp_path):
    from agent.agent_state import AgentStatus, HumanInterventionKind, HumanInterventionRequest
    from capabilities.budget import bind_budget

    # 1. Near-exhausted budget before inline HITL must still allow interpret_human_reply & grant recovery headroom.
    state = AgentState(run_dir=str(tmp_path), max_time_seconds=100)
    step = TaskStep(id="s1", description="Write output", agent_type=AgentType.DESKTOP, status=TaskStepStatus.FAILED, retry_count=3)
    state.plan = [step]
    state.status = AgentStatus.WAITING_FOR_HUMAN
    state.pending_human_request = HumanInterventionRequest(
        step_id="s1",
        source_agent=AgentType.DESKTOP,
        kind=HumanInterventionKind.RECOVERY,
        reason="Timed out",
        prompt="Retry or cancel?",
    )
    state.start_time = state.start_time.replace(microsecond=0) - __import__("datetime").timedelta(seconds=99)
    state.human_wait_started_at = state.start_time + __import__("datetime").timedelta(seconds=99)

    interpret_response = MainLLMResponse(
        type=MainLLMResponseType.HUMAN_INTERPRETATION,
        data={"action": "APPROVE", "message": "Retry now"},
    )
    with bind_budget(time.monotonic() + 0.2, reserved_tail_seconds=0.0):
        with patch.object(MainLLMEngine, "decide", return_value=interpret_response):
            ok = MainExecutionController._resolve_human_inline(state, lambda req: "Retry")
    assert ok is True
    assert state.status == AgentStatus.DELEGATING
    assert step.status == TaskStepStatus.PENDING
    assert state.max_time_seconds > 100

    # 2. Sending a NEW_TASK reply during inline HITL transitions to PLANNING with the new objective.
    state2 = AgentState(run_dir=str(tmp_path))
    state2.task.objective = "Old paused task"
    state2.status = AgentStatus.WAITING_FOR_HUMAN
    state2.pending_human_request = HumanInterventionRequest(
        source_agent=AgentType.MAIN,
        kind=HumanInterventionKind.INPUT_REQUIRED,
        reason="Need input",
        prompt="Clarify old task?",
    )
    new_task_resp = MainLLMResponse(
        type=MainLLMResponseType.HUMAN_INTERPRETATION,
        data={"action": "NEW_TASK", "message": "Open GitHub instead"},
    )
    with bind_budget(time.monotonic() + 30.0, reserved_tail_seconds=0.0):
        with patch.object(MainLLMEngine, "decide", return_value=new_task_resp):
            ok2 = MainExecutionController._resolve_human_inline(state2, lambda req: "Open GitHub instead")
    assert ok2 is True
    assert state2.status == AgentStatus.PLANNING
    assert state2.task.objective == "Open GitHub instead"
    assert state2.pending_human_request is None


def test_continuation_preserves_constraints_and_enforces_hitl_clarification(tmp_path):
    from agent.agent import MainAgent

    class DummyWorker:
        def execute_task(self, objective, **kwargs):
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary=f"Done: {objective}",
                answer=f"Done: {objective}",
                outcome=None,
                errors=[],
                execution_metadata=None,
                artifacts=[],
            )

    prompts = []

    def fake_llm(prompt: str, *args, **kwargs) -> str:
        prompts.append(prompt)
        if "planning a multi-agent execution DAG" in prompt:
            return json.dumps({
                "steps": [{
                    "id": "s1",
                    "description": "Draft report",
                    "agent_type": "DESKTOP",
                    "dependencies": [],
                    "requires_gui": False,
                }]
            })
        if "Determine how a new user message relates" in prompt:
            return json.dumps({"intent": "CONTINUATION", "updated_objective": "", "additional_requirements": [], "additional_constraints": []})
        if "extending an existing task" in prompt:
            return json.dumps({"needs_clarification": True, "clarification_question": "Which recipient email should receive this?"})
        if "Interpret the user's reply" in prompt:
            return json.dumps({"action": "PROVIDE_INPUT", "message": "alex@example.test"})
        if "revising the remaining execution plan" in prompt:
            return json.dumps({
                "steps": [{
                    "id": "s2",
                    "description": "Send report to alex@example.test",
                    "agent_type": "BROWSER",
                    "dependencies": ["s1"],
                    "requires_human_approval": True,
                    "approval_prompt": "Allow sending?",
                }]
            })
        if "Audit whether the delegated sub-task" in prompt:
            return json.dumps({"step_succeeded": True, "summary": "OK", "rejection_reason": "", "needs_replanning": False})
        if "Verify whether the entire user objective" in prompt:
            return json.dumps({"objective_achieved": True, "answer": "Done", "evidence": ["ok"], "unmet_conditions": []})
        return "{}"

    seen_hitl = []

    def handler(req):
        seen_hitl.append(req.prompt)
        return "alex@example.test" if "recipient" in req.prompt.lower() else "Approve"

    with patch("agent.agent.ensure_session_run_dir", return_value=tmp_path), patch.object(
        MainLLMEngine, "call", side_effect=fake_llm
    ):
        agent = MainAgent(browser_agent=DummyWorker(), desktop_agent=DummyWorker(), human_handler=handler)
        res1 = agent.run("Draft report")
        assert res1.status == AgentStatus.COMPLETED

        # Simulate a constraint and human decision recorded from Turn 1 before Turn 2 continuation.
        agent._state.task.constraints.append("Always ask before sending")
        agent._state.human_history.append({"action": "APPROVE", "message": "Draft approved"})
        res2 = agent.run("Now send it")
        assert res2.status == AgentStatus.COMPLETED
        assert len(seen_hitl) == 2
        assert "recipient" in seen_hitl[0].lower()
        assert "Allow sending?" in seen_hitl[1]
        cont_prompt = next(p for p in prompts if "extending an existing task" in p)
        assert "Always ask before sending" in cont_prompt
        assert "Draft approved" in cont_prompt

        # Failed continuation planning must not falsely succeed Turn 2.
        def failing_cont_llm(prompt: str, *args, **kwargs) -> str:
            if "Determine how a new user message relates" in prompt:
                return json.dumps({"intent": "CONTINUATION", "updated_objective": "", "additional_requirements": [], "additional_constraints": []})
            raise RuntimeError("planner unavailable")

        with patch.object(MainLLMEngine, "call", side_effect=failing_cont_llm):
            res3 = agent.run("Follow up again")
        assert res3.status == AgentStatus.FAILED
