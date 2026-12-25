from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import patch

from agent import (
    AgentState,
    AgentStatus,
    AgentType,
    HumanDecision,
    HumanDecisionAction,
    HumanInterventionKind,
    HumanInterventionRequest,
    MainAgent,
    TaskStep,
    TaskStepStatus,
)
from agent.context import MainContextManager, _CAPABILITY_GUIDE
from agent.execution import MainExecutionController
from agent.llm import MainLLMEngine
from agent.planner import MainPlanner
from agent.worker_adapter import _build_worker_budget
from browser_agent.message_manager import MessageManager
from browser_agent.models import BrowserTask
from desktop_agent.models import (
    ActionRecord,
    AgentStatus as DesktopAgentStatus,
    DesktopAgentState,
    DesktopTask,
    ExecutionError,
    ErrorType,
    LocalTrajectory,
    Milestone,
    Observation,
    ObservationScope,
    ToolCall,
    ToolResult,
    ToolStatus,
)
from desktop_agent.prompts import DEFAULT_INSTRUCTIONS, SYSTEM_PROMPT
from desktop_agent.verifier import VerificationManager


def test_replan_and_continuation_prompts_include_step_schema():
    state = AgentState()
    state.task.objective = "Find 3 images and save them"
    state.plan = [
        TaskStep(
            id="s1",
            description="Create desktop folder",
            agent_type=AgentType.DESKTOP,
            status=TaskStepStatus.COMPLETED,
            result_summary="Created C:\\Users\\test\\Desktop\\Places",
        ),
        TaskStep(
            id="s2",
            description="Find images",
            agent_type=AgentType.BROWSER,
            status=TaskStepStatus.COMPLETED,
            result_summary="Found URLs",
        ),
    ]

    replan_prompt = MainContextManager.build_replan_prompt(state, "Download failed")
    cont_prompt = MainContextManager.build_continuation_planning_prompt(state, "Also zip the folder")

    for prompt in (replan_prompt, cont_prompt):
        assert '"id"' in prompt
        assert '"dependencies"' in prompt
        assert '"requires_gui"' in prompt
        assert '"expected_outcome"' in prompt
        assert 'not "depends_on"' in prompt


def test_parse_steps_handles_aliases_string_bool_collision_and_bad_deps():
    # Regression guard: reserved_ids with gaps ({"s2"}) must not infinite-loop,
    # dependencies on valid external IDs must not be remapped if a colliding step
    # mistakenly reuses an external ID, and string "false" must parse as False.
    data = {
        "steps": [
            {
                "step_id": "s2",  # collides with preserved completed s2
                "description": "Extra preparation step",
                "agent_type": "DESKTOP",
                "requires_gui": "false",
                "depends_on": ["s1"],
            },
            {
                "step_id": "s3",
                "description": "Download images using s2 links and s4 prep",
                "agent_type": "BROWSER",
                "requires_gui": "true",
                "depends_on": ["s2", "s4", "s3", "s99", "s2"],  # s4 forward ref, s3 self, s99 missing, s2 dup
            },
            {
                "id": "s4",
                "description": "Verify destination folder",
                "agent_type": "DESKTOP",
                "requires_gui": "0",
                "dependencies": "s1",
            },
        ]
    }

    steps = MainPlanner._parse_steps(
        data,
        reserved_ids={"s1", "s2"},
        valid_external_ids={"s1", "s2"},
    )
    assert [s.id for s in steps] == ["s3", "s4", "s5"]
    # Colliding step renamed cleanly away from used_ids without infinite loop
    assert steps[0].requires_gui is False
    assert steps[0].dependencies == ["s1"]

    # s2 dependency points to completed external s2 (not renamed colliding step),
    # forward dependency to renamed s4->s5 is preserved, self-loop and "s99" dropped, duplicates removed.
    dl_step = steps[1]
    assert dl_step.dependencies == ["s2", "s5"]
    assert dl_step.requires_gui is True

    verify_step = steps[2]
    assert verify_step.requires_gui is False
    assert verify_step.dependencies == ["s1"]


def test_hitl_clock_freeze_preserves_budget_across_pause_and_resume():
    now = datetime.now(timezone.utc)
    state = AgentState(max_time_seconds=900)
    state.start_time = now - timedelta(seconds=600)
    state.human_wait_seconds = 330.0  # 330s spent waiting for human -> 270s active elapsed

    active = state.active_elapsed_seconds()
    assert 268.0 <= active <= 275.0

    fake_browser = SimpleNamespace(__module__="browser_agent.agent")
    budget = _build_worker_budget(AgentType.BROWSER, state, fake_browser)
    # 900 - 270 = 630 remaining -> clamped to browser max 600
    assert budget.max_time_seconds == 600

    # Simulate ongoing wait in WAITING_FOR_HUMAN
    state.human_wait_started_at = now - timedelta(seconds=200)
    assert 68.0 <= state.active_elapsed_seconds() <= 75.0

    # apply_human_decision closes out human_wait_started_at even on CANCEL
    MainExecutionController.apply_human_decision(
        state,
        HumanDecision(approved=False, action=HumanDecisionAction.CANCEL, message="Stop"),
    )
    assert state.human_wait_started_at is None
    assert state.human_wait_seconds >= 529.0
    assert state.status == AgentStatus.CANCELLED


def test_main_agent_hitl_pause_does_not_timeout_after_long_human_wait():
    observed_budgets = []

    class RecordingBrowser:
        __module__ = "browser_agent.agent"

        def __init__(self):
            self.calls = 0

        def execute_task(self, objective, **kwargs):
            self.calls += 1
            observed_budgets.append(kwargs["budget"].max_time_seconds)
            res = SimpleNamespace(
                outcome=SimpleNamespace(objective_achieved=True, verification_level=None, evidence=["ok"], unmet_conditions=[]),
                errors=[],
                execution_metadata=None,
                artifacts=[],
                answer="Collected all 3 image files",
                summary="Done",
            )
            if self.calls == 1:
                res.status = SimpleNamespace(value="WAITING_FOR_HUMAN")
                res.summary = "Need login"
            else:
                res.status = SimpleNamespace(value="COMPLETED")
            return res

    class DummyDesktop:
        __module__ = "desktop_agent.agent"

    def fake_llm(prompt: str) -> str:
        if "planning a multi-agent execution DAG" in prompt:
            return json.dumps({
                "steps": [{
                    "id": "s1",
                    "description": "Find and download images",
                    "agent_type": "BROWSER",
                    "dependencies": [],
                }]
            })
        if "Interpret the user's reply" in prompt:
            return json.dumps({"action": "APPROVE", "message": "Logged in"})
        if "Audit whether the delegated sub-task" in prompt:
            return json.dumps({"step_succeeded": True, "summary": "Images downloaded"})
        if "Verify whether the entire user objective" in prompt:
            return json.dumps({"objective_achieved": True, "final_answer": "All 3 saved"})
        return "{}"

    original_call = MainLLMEngine.call
    MainLLMEngine.call = fake_llm
    try:
        agent = MainAgent(browser_agent=RecordingBrowser(), desktop_agent=DummyDesktop())
        agent._state.max_time_seconds = 400
        first = agent.run("Find and download 3 images")
        assert first.status == AgentStatus.WAITING_FOR_HUMAN
        assert agent._state.human_wait_started_at is not None

        # Simulate 500s wall-clock wait during HITL (> 400s max_time_seconds!)
        agent._state.start_time = datetime.now(timezone.utc) - timedelta(seconds=510)
        agent._state.human_wait_started_at = datetime.now(timezone.utc) - timedelta(seconds=500)

        resumed = agent.run("Continue, logged in")
        assert resumed.status == AgentStatus.COMPLETED
        assert agent._state.human_wait_started_at is None
        assert agent._state.human_wait_seconds >= 499.0
        # Active time before resume was ~10s, so 400 - 10 = ~390s budget remained!
        assert observed_budgets[-1] >= 370
    finally:
        MainLLMEngine.call = original_call


def test_capability_guide_and_browser_system_prompt_route_downloads():
    # Existing Batch 1 assertions must still hold
    assert "CANNOT see or click Chrome native OS right-click" in _CAPABILITY_GUIDE
    assert "requires_gui=false" in _CAPABILITY_GUIDE
    assert "download_url" in _CAPABILITY_GUIDE

    # New Batch 2.3 guarantees
    assert "NEVER forbid BROWSER from downloading" in _CAPABILITY_GUIDE
    assert "Invoke-WebRequest" in _CAPABILITY_GUIDE
    assert "ONE BROWSER step" in _CAPABILITY_GUIDE

    mm = MessageManager(BrowserTask(objective="Download 3 tourist photos"))
    sys_text = mm.system_message["content"]
    assert "download_url(url, filename)" in sys_text
    assert "encrypted-tbn0.gstatic.com" in sys_text


def test_desktop_verifier_names_rejected_call_id_and_recovers():
    obs = Observation(scope=ObservationScope.UI_TREE)
    step = Milestone(
        description="Create desktop folder",
        completion_condition="Folder exists",
        requires_action=True,
    )
    state = DesktopAgentState(
        task=DesktopTask(objective="Create folder C:\\Users\\test\\Desktop\\Places"),
        trajectory=LocalTrajectory(objective="Create folder", milestones=[step]),
        current_observation=obs,
        initial_observation=obs,
        status=DesktopAgentStatus.EXECUTING,
    )
    failed_call = ToolCall(tool_name="run_powershell", arguments={"command": "New-Item ..."})
    state.action_history.append(
        ActionRecord(
            milestone_id=step.milestone_id,
            observation=obs,
            llm_intent="Create folder",
            tool_call=failed_call,
            tool_result=ToolResult(
                success=False,
                status=ToolStatus.FAILED,
                error=ExecutionError(type=ErrorType.SYSTEM_ERROR, message="ItemExists"),
            ),
        )
    )

    with patch(
        "desktop_agent.verifier.LLMEngine.call",
        return_value=json.dumps({
            "task_complete": True,
            "answer": "Created folder",
            "evidence": "Folder exists",
            "action_ids": [failed_call.call_id],
            "observation_ids": [],
        }),
    ):
        VerificationManager.check_completion(state)

    assert state.status == DesktopAgentStatus.EXECUTING
    assert state.verification_failures == 1
    assert failed_call.call_id in state.verification_feedback
    assert "Test-Path" in state.verification_feedback
    assert "New-Item -Force" in state.verification_feedback

    # Following the guidance and running an idempotent check resets failures and passes
    ok_call = ToolCall(tool_name="run_powershell", arguments={"command": "Test-Path ..."})
    state.action_history.append(
        ActionRecord(
            milestone_id=step.milestone_id,
            observation=obs,
            llm_intent="Verify existing folder",
            tool_call=ok_call,
            tool_result=ToolResult(success=True, status=ToolStatus.SUCCEEDED, output="True"),
        )
    )
    with patch(
        "desktop_agent.verifier.LLMEngine.call",
        return_value=json.dumps({
            "task_complete": True,
            "answer": "Folder verified",
            "evidence": "Test-Path returned True",
            "action_ids": [ok_call.call_id],
            "observation_ids": [],
        }),
    ):
        VerificationManager.check_completion(state)

    assert state.status == DesktopAgentStatus.COMPLETED
    assert any("New-Item -ItemType Directory -Force" in item for item in DEFAULT_INSTRUCTIONS)
    assert "New-Item -ItemType Directory -Force" in SYSTEM_PROMPT


def test_replan_end_to_end_and_inline_hitl_clock_freeze():
    # 1. Verify MainPlanner.replan passes step schema and parses step_id/depends_on/"false"
    state = AgentState()
    state.task.objective = "Find 3 images and save them"
    state.plan = [
        TaskStep(
            id="s1",
            description="Create folder",
            agent_type=AgentType.DESKTOP,
            status=TaskStepStatus.COMPLETED,
            result_summary="Created folder",
        ),
        TaskStep(
            id="s2",
            description="Find & download 3 images",
            agent_type=AgentType.BROWSER,
            status=TaskStepStatus.COMPLETED,
            result_summary="Downloaded 3 images",
        ),
    ]
    captured_prompts = []

    def replan_llm(prompt: str) -> str:
        captured_prompts.append(prompt)
        return json.dumps({
            "steps": [{
                "step_id": "s3",
                "description": "Move downloaded images and write info.txt",
                "agent_type": "DESKTOP",
                "depends_on": ["s1", "s2"],
                "requires_gui": "false",
            }]
        })

    original_call = MainLLMEngine.call
    MainLLMEngine.call = replan_llm
    try:
        new_plan = MainPlanner.replan(state, "Retry downstream desktop organization")
    finally:
        MainLLMEngine.call = original_call

    assert len(captured_prompts) == 1
    assert '"dependencies"' in captured_prompts[0]
    assert new_plan is not None and [s.id for s in new_plan] == ["s1", "s2", "s3"]
    assert new_plan[2].dependencies == ["s1", "s2"]
    assert new_plan[2].requires_gui is False

    # 2. Verify inline human_handler path also records human_wait_seconds cleanly
    inline_state = AgentState(max_time_seconds=300)
    inline_state.status = AgentStatus.WAITING_FOR_HUMAN
    inline_state.pending_human_request = HumanInterventionRequest(
        step_id=None,
        source_agent=AgentType.MAIN,
        kind=HumanInterventionKind.INPUT_REQUIRED,
        reason="Need clarification",
        prompt="Which city?",
    )

    def handler(req):
        # Wait timestamp must already be stamped BEFORE human_handler is invoked
        assert inline_state.human_wait_started_at is not None
        inline_state.human_wait_started_at = datetime.now(timezone.utc) - timedelta(seconds=120)
        return HumanDecision(approved=False, action=HumanDecisionAction.CANCEL, message="Cancel")

    MainExecutionController.run(inline_state, human_handler=handler)
    assert inline_state.status == AgentStatus.CANCELLED
    assert inline_state.human_wait_started_at is None
    assert inline_state.human_wait_seconds >= 119.0

