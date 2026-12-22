import unittest
from unittest.mock import patch

from agent.agent_state import AgentState, AgentStatus, AgentType, TaskStep
from agent.execution import MainExecutionController
from agent.llm import MainLLMEngine, MainLLMResponse, MainLLMResponseType
from agent.planner import MainPlanner


class PlanValidationTests(unittest.TestCase):
    def test_rejects_unknown_dependency_and_cycle(self):
        steps = [
            TaskStep(id="s1", description="one", dependencies=["s2"]),
            TaskStep(id="s2", description="two", dependencies=["s1"]),
            TaskStep(id="s3", description="three", dependencies=["missing"]),
        ]
        errors = MainPlanner.validate_plan(steps)
        self.assertTrue(any("cycle" in error for error in errors))
        self.assertTrue(any("unknown dependency" in error for error in errors))

    def test_invalid_plan_is_not_dispatched(self):
        state = AgentState(status=AgentStatus.PLANNING)
        state.plan = [TaskStep(id="s1", description="one", dependencies=["missing"])]
        MainExecutionController._run_loop(state)
        self.assertEqual(state.status, AgentStatus.FAILED)
        self.assertTrue(any("Invalid execution plan" in error for error in state.errors))

    def test_planner_does_not_substitute_unknown_agent(self):
        response = MainLLMResponse(
            type=MainLLMResponseType.PLAN,
            data={"steps": [{"id": "s1", "description": "do work", "agent_type": "ALIEN"}]},
        )
        state = AgentState()
        with patch.object(MainLLMEngine, "decide", return_value=response):
            steps = MainPlanner.create_plan(state)
        self.assertEqual(steps, [])
        self.assertTrue(any("unknown agent type" in error for error in state.errors))

    def test_valid_graph_remains_valid(self):
        steps = [
            TaskStep(id="s1", description="browse", agent_type=AgentType.BROWSER),
            TaskStep(id="s2", description="desktop", agent_type=AgentType.DESKTOP, dependencies=["s1"]),
            TaskStep(id="s3", description="summarize", agent_type=AgentType.MAIN, dependencies=["s1", "s2"], requires_gui=False),
        ]
        self.assertEqual(MainPlanner.validate_plan(steps), [])


if __name__ == "__main__":
    unittest.main()
