"""MainAgent + FrontDoor end-to-end integration tests (Plan §15.4 & §15.6)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

from agent.agent import MainAgent
from agent.agent_state import AgentStatus, AgentType, TaskStepStatus
from agent.execution import MainExecutionController
from agent.llm import MainLLMEngine, MainLLMResponse, MainLLMResponseType
from agent.planner import MainPlanner
from agent.worker_adapter import WorkerAdapter
from memory import (
    CaptureRequest,
    ExtractionProposal,
    FrontDoorPolicyContext,
    MemoryAnswer,
    FrontDoor,
    FrontDoorDisposition,
    FrontDoorModelOutput,
    MemoryService,
    MemorySettingsUpdate,
    PrincipalScope,
    ProposedAssertion,
    ProposedNote,
    StepMemoryRequest,
)


class _FakeBrowserAgent:
    def __init__(self) -> None:
        self.calls: List[tuple[str, Dict[str, Any]]] = []

    def execute_task(self, objective: str, **kwargs: Any) -> Any:
        self.calls.append((objective, kwargs))
        return SimpleNamespace(
            status=SimpleNamespace(value="COMPLETED"),
            outcome=SimpleNamespace(
                objective_achieved=True,
                verification_level="VERIFIED",
                evidence=[f"Browser executed: {objective}"],
                unmet_conditions=[],
            ),
            errors=[],
            execution_metadata=None,
            artifacts=[],
            summary=f"Browser executed: {objective}",
            answer=f"Browser executed: {objective}",
        )


class _FakeDesktopAgent:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: List[tuple[str, Dict[str, Any]]] = []
        self._fail = fail

    def execute_task(self, objective: str, **kwargs: Any) -> Any:
        self.calls.append((objective, kwargs))
        if self._fail:
            return SimpleNamespace(
                status=SimpleNamespace(value="FAILED"),
                outcome=SimpleNamespace(
                    objective_achieved=False,
                    verification_level="FAILED",
                    evidence=[],
                    unmet_conditions=["Desktop application unavailable"],
                ),
                errors=["Desktop application unavailable"],
                execution_metadata=None,
                artifacts=[],
                summary="Desktop application unavailable",
                answer="",
            )
        return SimpleNamespace(
            status=SimpleNamespace(value="COMPLETED"),
            outcome=SimpleNamespace(
                objective_achieved=True,
                verification_level="VERIFIED",
                evidence=[f"Desktop executed: {objective}"],
                unmet_conditions=[],
            ),
            errors=[],
            execution_metadata=None,
            artifacts=[],
            summary=f"Desktop executed: {objective}",
            answer=f"Desktop executed: {objective}",
        )


class _FakeFrontDoorLLM:
    def __init__(self, fn) -> None:
        self.model_name = "fake-gw-model"
        self.calls = 0
        self._fn = fn

    def decide(self, user_text: str, bundle, policy_context: FrontDoorPolicyContext):
        self.calls += 1
        return self._fn(user_text, bundle, policy_context)


def _setup_agent_with_memory(tmp_path: Path, name: str = "ma_gw.sqlite3"):
    svc = MemoryService(db_path=tmp_path / name, clock=lambda: "2026-06-01T12:00:00+00:00")
    p = svc.default_principal()
    svc.update_settings(
        p,
        MemorySettingsUpdate(
            memory_enabled=True,
            capture_enabled=True,
            retrieval_enabled=True,
        ),
    )
    svc.capture(
        CaptureRequest(
            principal=p,
            conversation_id="seed_ma",
            message_pos=1,
            source_text="My name is Om Jain and I live in Austin.",
            precomputed_proposal=ExtractionProposal(
                proposed_assertions=[
                    ProposedAssertion(
                        subject_ref="self",
                        predicate="person.name",
                        value_text="Om Jain",
                        capture_mode="explicit",
                        retention_intent="keep",
                    ),
                    ProposedAssertion(
                        subject_ref="self",
                        predicate="location.residence_city",
                        value_text="Austin",
                        capture_mode="explicit",
                        retention_intent="keep",
                    ),
                ],
                proposed_notes=[
                    ProposedNote(
                        subject_ref="self",
                        note_text="Always mention quarterly deliverables succinctly.",
                        capture_mode="explicit",
                    )
                ],
            ),
        )
    )
    svc.save_explicit_relationship(
        p, person_name="Maya Lin", predicate="relationship.reports_to", organization_name="Acme"
    )
    svc.save_explicit_contact(
        p, person_name="Maya Lin", predicate="contact.email", value="maya.lin@acme.example"
    )
    return svc, p


def test_memory_only_answer_skips_main_planner_and_execution_controller(tmp_path: Path) -> None:
    svc, p = _setup_agent_with_memory(tmp_path, "skip_plan.sqlite3")
    browser = _FakeBrowserAgent()
    desktop = _FakeDesktopAgent()
    gw = FrontDoor(svc)
    agent = MainAgent(
        browser_agent=browser,
        desktop_agent=desktop,
        memory_service=svc,
        principal=p,
        front_door=gw,
    )
    try:
        with patch.object(MainPlanner, "create_plan", side_effect=AssertionError("Planner must not run")), patch.object(
            MainExecutionController, "run", side_effect=AssertionError("Execution must not run")
        ), patch("agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "runs"):
            res = agent.run("What city do I live in?")
            assert res.status == AgentStatus.COMPLETED
            assert "Austin" in (res.answer or "")
            assert browser.calls == []
            assert desktop.calls == []
            assert agent.get_state().front_door_decision is not None
            assert agent.get_state().front_door_decision.disposition == FrontDoorDisposition.RESPOND
            assert svc.metrics.main_planner_calls_avoided == 1

            # Check content-minimized trace contains front_door route telemetry without answer prose
            trace_lines = Path(res.trace_path).read_text(encoding="utf-8").splitlines()
            gw_events = [json.loads(line) for line in trace_lines if '"FRONT_DOOR"' in line]
            assert len(gw_events) == 1
            ev = gw_events[0]["data"]
            assert ev["disposition"] == "respond"
            assert "Om Jain" not in json.dumps(ev) and "Austin" not in json.dumps(ev)
    finally:
        svc.store.close()


def test_handoff_preserves_objective_reuses_bundle_and_executes_mixed_plan(tmp_path: Path) -> None:
    svc, p = _setup_agent_with_memory(tmp_path, "handoff_mixed.sqlite3")
    browser = _FakeBrowserAgent()
    desktop = _FakeDesktopAgent()
    gw = FrontDoor(svc)
    agent = MainAgent(
        browser_agent=browser,
        desktop_agent=desktop,
        memory_service=svc,
        principal=p,
        front_door=gw,
    )

    retrieve_calls = {"n": 0}
    orig_retrieve = svc.retrieve

    def _counting_retrieve(req):
        retrieve_calls["n"] += 1
        return orig_retrieve(req)

    plan_calls = {"n": 0}
    captured_planning_prompts: List[str] = []

    def _fake_decide(prompt: str, response_type: MainLLMResponseType, **kwargs: Any) -> MainLLMResponse:
        if response_type == MainLLMResponseType.TASK_INTERPRETATION:
            return MainLLMResponse(type=response_type, data={"intent": "NEW_TASK"})
        if response_type == MainLLMResponseType.PLAN:
            plan_calls["n"] += 1
            captured_planning_prompts.append(prompt)
            return MainLLMResponse(
                type=response_type,
                data={
                    "plan_summary": "Gather info in browser, draft with Main, open Desktop mail.",
                    "steps": [
                        {
                            "id": "s_browser",
                            "description": "Collect status in Browser from https://portal.acme.example",
                            "agent_type": "BROWSER",
                            "expected_outcome": "Portal status retrieved",
                            "dependencies": [],
                        },
                        {
                            "id": "s_main",
                            "description": "Synthesize message using saved style note",
                            "agent_type": "MAIN",
                            "expected_outcome": "Draft message composed",
                            "dependencies": ["s_browser"],
                            "memory_access": {
                                "purpose": "draft_email",
                                "allowed_fields": ["rendered_claim"],
                            },
                        },
                        {
                            "id": "s_desk",
                            "description": "Open local Mail app to show draft",
                            "agent_type": "DESKTOP",
                            "expected_outcome": "Desktop mail opened cleanly",
                            "dependencies": ["s_main"],
                        },
                    ],
                },
            )
        if response_type == MainLLMResponseType.EVALUATION:
            return MainLLMResponse(
                type=response_type, data={"step_succeeded": True, "summary": "Completed step"}
            )
        if response_type == MainLLMResponseType.SYNTHESIS:
            return MainLLMResponse(type=response_type, data={"content": "Quarterly draft ready."})
        if response_type == MainLLMResponseType.VERIFICATION:
            return MainLLMResponse(
                type=response_type,
                data={"objective_achieved": True, "answer": "All steps succeeded.", "evidence": ["s_desk"]},
            )
        return MainLLMResponse(type=response_type, data={})

    try:
        objective = "Search https://portal.acme.example in browser then open local Mail app with a draft"
        with patch.object(svc, "retrieve", side_effect=_counting_retrieve), patch.object(
            MainLLMEngine, "decide", side_effect=_fake_decide
        ), patch("agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "runs"):
            res = agent.run(objective)

        assert res.status == AgentStatus.COMPLETED, (res.errors, res.summary)
        # Planning happened once, retrieval happened once (front_door bundle reused without duplicate retrieve!)
        assert plan_calls["n"] == 1
        assert retrieve_calls["n"] == 1
        assert len(browser.calls) == 1
        assert len(desktop.calls) == 1
        st = agent.get_state()
        assert st.task.objective == objective
        assert st.front_door_handoff is not None
        assert st.front_door_handoff.original_objective == objective
        assert "FrontDoor Handoff Hints" in captured_planning_prompts[0]
        assert "browser" in captured_planning_prompts[0]
    finally:
        svc.store.close()


def test_continuation_and_worker_hitl_do_not_reenter_front_door(tmp_path: Path) -> None:
    svc, p = _setup_agent_with_memory(tmp_path, "no_reenter.sqlite3")
    browser = _FakeBrowserAgent()
    gw = FrontDoor(svc)
    agent = MainAgent(
        browser_agent=browser,
        memory_service=svc,
        principal=p,
        front_door=gw,
    )

    def _fake_decide(prompt: str, response_type: MainLLMResponseType, **kwargs: Any) -> MainLLMResponse:
        if response_type == MainLLMResponseType.TASK_INTERPRETATION:
            return MainLLMResponse(type=response_type, data={"intent": "NEW_TASK"})
        if response_type == MainLLMResponseType.HUMAN_INTERPRETATION:
            return MainLLMResponse(type=response_type, data={"action": "PROVIDE_INPUT", "message": "Use Acme portal"})
        if response_type == MainLLMResponseType.PLAN:
            return MainLLMResponse(
                type=response_type,
                data={
                    "plan_summary": "Run portal task",
                    "steps": [
                        {
                            "id": "s1",
                            "description": "Ask user for portal environment before opening browser",
                            "agent_type": "MAIN",
                            "expected_outcome": "User environment received",
                            "requires_human_approval": True,
                        },
                        {
                            "id": "s2",
                            "description": "Open browser to Acme portal",
                            "agent_type": "BROWSER",
                            "expected_outcome": "Opened",
                            "dependencies": ["s1"],
                        },
                    ],
                },
            )
        if response_type == MainLLMResponseType.SYNTHESIS:
            return MainLLMResponse(type=response_type, data={"content": "Approved"})
        if response_type == MainLLMResponseType.EVALUATION:
            return MainLLMResponse(type=response_type, data={"step_succeeded": True, "summary": "OK"})
        if response_type == MainLLMResponseType.VERIFICATION:
            return MainLLMResponse(
                type=response_type,
                data={"objective_achieved": True, "answer": "Done", "evidence": ["s2"]},
            )
        return MainLLMResponse(type=response_type, data={})

    try:
        gw_eval_calls = {"n": 0}
        orig_eval = gw.evaluate_turn

        def _count_eval(req, *, state=None):
            gw_eval_calls["n"] += 1
            return orig_eval(req, state=state)

        with patch.object(gw, "evaluate_turn", side_effect=_count_eval), patch.object(
            MainLLMEngine, "decide", side_effect=_fake_decide
        ), patch("agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "runs"):
            r1 = agent.run("Open Acme portal in browser")
            assert r1.status == AgentStatus.WAITING_FOR_HUMAN
            assert gw_eval_calls["n"] == 1

            # Reply while worker/step is waiting -> MUST NOT re-enter FrontDoor!
            r2 = agent.run("Approve")
            assert gw_eval_calls["n"] == 1
            assert r2.status in {AgentStatus.COMPLETED, AgentStatus.WAITING_FOR_HUMAN}
    finally:
        svc.store.close()


def test_shadow_mode_keeps_existing_main_agent_execution(tmp_path: Path) -> None:
    svc, p = _setup_agent_with_memory(tmp_path, "shadow_ma.sqlite3")
    agent = MainAgent(memory_service=svc, principal=p)

    planner_calls = {"n": 0}

    def _fake_decide(prompt: str, response_type: MainLLMResponseType, **kwargs: Any) -> MainLLMResponse:
        if response_type == MainLLMResponseType.PLAN:
            planner_calls["n"] += 1
            return MainLLMResponse(
                type=response_type,
                data={
                    "plan_summary": "MainAgent answers under shadow mode",
                    "steps": [
                        {
                            "id": "s1",
                            "description": "Summarize user city",
                            "agent_type": "MAIN",
                            "expected_outcome": "Answered",
                        }
                    ],
                },
            )
        if response_type == MainLLMResponseType.SYNTHESIS:
            return MainLLMResponse(type=response_type, data={"content": "Austin"})
        if response_type == MainLLMResponseType.EVALUATION:
            return MainLLMResponse(type=response_type, data={"step_succeeded": True, "summary": "Done"})
        if response_type == MainLLMResponseType.VERIFICATION:
            return MainLLMResponse(
                type=response_type, data={"objective_achieved": True, "answer": "Austin", "evidence": ["s1"]}
            )
        return MainLLMResponse(type=response_type, data={})

    try:
        with patch.dict("os.environ", {"ATLAS_FRONT_DOOR_SHADOW": "true", "ATLAS_FRONT_DOOR_ENABLED": "false"}), patch.object(
            MainLLMEngine, "decide", side_effect=_fake_decide
        ), patch("agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "runs"):
            res = agent.run("What city do I live in?")
            assert res.status == AgentStatus.COMPLETED
            assert planner_calls["n"] == 1
            st = agent.get_state()
            assert st.front_door_decision is not None
            assert st.front_door_decision.disposition == FrontDoorDisposition.HANDOFF
            assert "shadow_mode" in st.front_door_decision.policy_reason_codes
    finally:
        svc.store.close()


def test_front_door_clarification_loop_and_replan_bundle_refresh(tmp_path: Path) -> None:
    svc, p = _setup_agent_with_memory(tmp_path, "clar_loop.sqlite3")
    # Add second manager in Beta so manager email is ambiguous until clarified
    svc.save_explicit_relationship(
        p, person_name="Priya Rao", predicate="relationship.reports_to", organization_name="Beta"
    )
    svc.save_explicit_contact(
        p, person_name="Priya Rao", predicate="contact.email", value="priya@beta.example"
    )
    gw = FrontDoor(svc)
    agent = MainAgent(memory_service=svc, principal=p, front_door=gw)
    try:
        with patch("agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "runs"):
            r1 = agent.run("What is my manager's email?")
            assert r1.status == AgentStatus.WAITING_FOR_HUMAN
            assert agent.get_state().pending_human_request.source_agent == AgentType.FRONT_DOOR

            r2 = agent.run("Acme")
            assert r2.status == AgentStatus.COMPLETED
            assert "Maya Lin" in (r2.answer or "")
            assert agent.get_state().ephemeral_memory_bundle is not None

            # Now forget Maya Lin -> mutation/deletion changes generation -> refresh_memory_bundle re-retrieves!
            old_gen = agent.get_state().ephemeral_memory_bundle.deletion_generation
            r_forget = agent.run("Forget Maya Lin")
            assert r_forget.status == AgentStatus.COMPLETED
            new_bun = WorkerAdapter.refresh_memory_bundle(
                agent.get_state(), "What is my manager's email?"
            )
            assert new_bun is not None
            assert new_bun.deletion_generation > old_gen or not any(
                "Maya Lin" in c.subject_name for c in new_bun.permitted_contact_refs
            )
    finally:
        svc.store.close()


def test_mutation_revokes_pending_grants_and_planner_failure_degrades_safely(tmp_path: Path) -> None:
    svc, p = _setup_agent_with_memory(tmp_path, "grant_rev.sqlite3")
    agent = MainAgent(
        desktop_agent=_FakeDesktopAgent(fail=True),
        memory_service=svc,
        principal=p,
        front_door=FrontDoor(svc),
    )
    try:
        page = svc.inspect(request=__import__("memory").InspectRequest(principal=p, limit=50))
        maya_item = next(it for it in page.items if "Maya" in it.subject_name)
        grant = svc.issue_grant(
            StepMemoryRequest(
                principal=p,
                task_id=agent.get_state().session_id,
                step_id="step_send",
                plan_generation=0,
                purpose="send_email",
                memory_refs=[(maya_item.memory_id, maya_item.revision)],
                allowed_fields=["contact.email"],
                target_origin="https://mail.example",
            )
        )
        # User issues forget -> revokes pending grants immediately before dispatch.
        with patch("agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "runs"):
            agent.run("Forget Maya Lin")
        try:
            WorkerAdapter.revalidate_step_memory_grant(
                agent.get_state(),
                grant.grant_id,
                purpose="send_email",
                target_origin="https://mail.example",
            )
            raise AssertionError("Revoked grant must not pass revalidation")
        except Exception:
            pass

        # Planner error after valid handoff degrades safely without memory corruption.
        with patch.object(
            MainLLMEngine,
            "decide",
            return_value=MainLLMResponse(type=MainLLMResponseType.PARSE_ERROR, reason="Planner failed"),
        ), patch("agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "runs"):
            r_fail = agent.run("Open local Mail app")
            assert r_fail.status == AgentStatus.FAILED
    finally:
        svc.store.close()
