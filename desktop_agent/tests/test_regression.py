import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from desktop_agent.agent import ResultManager
from desktop_agent.llm import LLMEngine
from desktop_agent.models import (
    AgentStatus, DesktopAgentState, DesktopTask, LocalTrajectory, Milestone, MilestoneStatus,
)
from desktop_agent.verifier import VerificationManager
from desktop_agent.planner import LocalPlanner
from desktop_agent.context import ContextManager
from desktop_agent.tools.system import SystemTools
from desktop_agent.evaluation.evaluator import assess, evaluate_trace
from desktop_agent.executor import ExecutionController
from desktop_agent.models import Observation, ObservationScope


class EvaluationTests(unittest.TestCase):
    def test_open_clock_is_partial(self):
        obs = {"active_window": {"title": "Clock"}}
        self.assertEqual(assess("open-clock-alarm", obs, [], "")[0], "PARTIAL")

    def test_search_requires_evidence(self):
        obs = {"active_window": {"title": "Calculator"}}
        self.assertEqual(assess("calculator-search-fallback", obs, [], "")[0], "INCONCLUSIVE")
        self.assertEqual(assess("calculator-search-fallback", obs, [], "", True)[0], "PASS")

    def test_model_answer_must_match_source(self):
        read = dict(success=True, tool_name="read_file", args={"path": "desktop_agent/models.py"},
                    output="class Task(BaseModel): pass")
        self.assertEqual(assess("read-project-models", {}, [read], "Invented")[0], "FAIL")
        self.assertEqual(assess("read-project-models", {}, [read], "Task")[0], "PASS")

    def test_wait_requires_elapsed_time(self):
        args = dict(condition_type="window_appears", timeout=3,
                    target={"title": "Desktop Agent Window That Does Not Exist"})
        wait = dict(success=False, tool_name="wait_until", args=args, status="TIMED_OUT", seconds=0)
        self.assertEqual(assess("wait-for-missing-window", {}, [wait], "Timed out")[0], "FAIL")
        wait["seconds"] = 3
        self.assertEqual(assess("wait-for-missing-window", {}, [wait], "Timed out")[0], "PASS")

    def test_missing_trace_is_inconclusive(self):
        self.assertEqual(evaluate_trace("unknown", None, "COMPLETED")["classification"], "INCONCLUSIVE")

    def test_status_disagreements(self):
        obs = {"active_window": {"title": "Calculator"}}
        events = [
            {"event": "observation_acquired", "data": {"observation": obs}},
            {"event": "task_finished", "data": {"answer": "Calculator is open"}},
        ]
        trace = "\n".join(map(json.dumps, events))
        with patch("pathlib.Path.is_file", return_value=True), patch(
            "pathlib.Path.open", unittest.mock.mock_open(read_data=trace)
        ):
            success = evaluate_trace("launch-calculator", "trace", "FAILED")
            failure = evaluate_trace("wait-for-missing-window", "trace", "COMPLETED")
        self.assertEqual(success["classification"], "FALSE_FAILURE")
        self.assertEqual(failure["classification"], "FALSE_SUCCESS")


class ContextTests(unittest.TestCase):
    def test_file_offset_and_continuation(self):
        tools = SystemTools()
        self.assertEqual(tools.read_file(__file__, 7, 4), "json")
        record = SimpleNamespace(
            tool_call=SimpleNamespace(tool_name="read_file", arguments={"offset": 100}),
            tool_result=SimpleNamespace(output="x" * 17000),
        )
        self.assertIn("offset=16100", ContextManager.format_output(record))

    def test_process_filter(self):
        processes = [SimpleNamespace(info={"name": name}) for name in ("Code.exe", "other.exe")]
        with patch("desktop_agent.tools.system.psutil.process_iter", return_value=processes):
            self.assertEqual(SystemTools().list_processes("code"), [{"name": "Code.exe"}])


class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.step = Milestone(description="Calculate", completion_condition="Result visible")
        self.state = DesktopAgentState(
            task=DesktopTask(objective="Calculate 2+2"),
            trajectory=LocalTrajectory(objective="Calculate", milestones=[self.step]),
            status=AgentStatus.EXECUTING,
        )

    def check(self, **response):
        with patch.object(LLMEngine, "call", return_value=json.dumps(response)):
            VerificationManager.check_completion(self.state)

    def test_verified_answer_supersedes_pending_step(self):
        self.check(task_complete=True, answer="4", evidence="Display shows 4")
        result = ResultManager.build(self.state)
        self.assertTrue(result.outcome.objective_achieved)
        self.assertEqual(result.answer, "4")
        self.assertEqual(self.step.status, MilestoneStatus.SKIPPED)

    def test_initial_scan_rejection_continues_execution(self):
        self.step.status = MilestoneStatus.SKIPPED
        self.state.current_observation = Observation(scope=ObservationScope.UI_TREE)
        responses = [
            {"milestone_satisfied": False, "evidence": "Check the display"},
            {"task_complete": True, "answer": "4", "evidence": "Display"},
            {"task_complete": True, "answer": "2 + 2 = 4", "evidence": "Display"},
        ]
        with patch("desktop_agent.executor.ObservationManager"), patch.object(
            LLMEngine, "call", side_effect=map(json.dumps, responses)
        ) as call:
            ExecutionController.run(self.state)
        self.assertIn("Check the display", call.call_args_list[1].args[0])
        self.assertEqual(ResultManager.build(self.state).answer, "2 + 2 = 4")

    def test_missing_evidence_reopens_finished_plan(self):
        self.step.status = MilestoneStatus.SKIPPED
        self.check(task_complete=True, answer="4")
        self.assertEqual(self.step.status, MilestoneStatus.ACTIVE)
        self.assertEqual(self.state.status, AgentStatus.EXECUTING)
        self.assertFalse(ResultManager.build(self.state).outcome.objective_achieved)

    def test_single_outcome_preserves_instructions(self):
        self.state.task.instructions = ["Monitor for three seconds"]
        plan = {"milestones": [{"description": "Report absence", "completion_condition": "Timed out"}]}
        with patch.object(LLMEngine, "call", return_value=json.dumps(plan)) as call:
            trajectory = LocalPlanner.create_trajectory(self.state.task)
        self.assertEqual(len(trajectory.milestones), 1)
        self.assertIn("Monitor for three seconds", call.call_args.args[0])
