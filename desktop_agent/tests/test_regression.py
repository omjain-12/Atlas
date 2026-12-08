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
