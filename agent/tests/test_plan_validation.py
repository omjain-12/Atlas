import unittest
from unittest.mock import patch

from concurrent.futures import Future
import threading

from agent.agent_state import AgentState, AgentStatus, AgentType, TaskStep, TaskStepStatus, WorkerReport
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

    def test_retry_budget_follows_operation_across_recreated_steps(self):
        state = AgentState()
        for index in range(3):
            step = TaskStep(id=f"s{index}", description="same operation", agent_type=AgentType.DESKTOP)
            state.plan = [step]
            MainExecutionController._evaluate_result(
                step,
                WorkerReport(status="FAILED", objective_achieved=False, summary="temporary failure"),
                state,
            )
        self.assertEqual(state.retry_ledger[step.operation_key], 3)
        self.assertEqual(step.status, TaskStepStatus.FAILED)

        replacement = TaskStep(id="replacement", description="same operation", agent_type=AgentType.DESKTOP)
        state.plan = [replacement]
        MainExecutionController._evaluate_result(
            replacement,
            WorkerReport(status="FAILED", objective_achieved=False, summary="same failure"),
            state,
        )
        self.assertEqual(replacement.status, TaskStepStatus.FAILED)
        self.assertEqual(state.retry_ledger[replacement.operation_key], 4)

    def test_stale_worker_report_is_recorded_but_not_applied(self):
        state = AgentState(plan_generation=2)
        step = TaskStep(id="s1", description="old", plan_generation=1, attempt_id=1)
        state.plan = [step]
        future = Future()
        future.set_result(WorkerReport(status="COMPLETED", summary="old result"))
        MainExecutionController._drain_futures(
            {future: (step, 1, 1)}, state, threading.Lock()
        )
        self.assertEqual(step.status, TaskStepStatus.PENDING)
        self.assertEqual(len(state.obsolete_reports), 1)

    def test_drain_futures_is_deadline_bounded(self):
        state = AgentState()
        step = TaskStep(id="s1", description="slow", plan_generation=1, attempt_id=1)
        future = Future()
        remaining = MainExecutionController._drain_futures(
            {future: (step, 1, 1)}, state, threading.Lock(), timeout=0.01
        )
        self.assertEqual(remaining, 1)
        future.cancel()

    def test_scheduler_reports_stall_instead_of_looping(self):
        state = AgentState(status=AgentStatus.PLANNING)
        state.plan = [
            TaskStep(id="s1", description="failed source", status=TaskStepStatus.FAILED),
            TaskStep(id="s2", description="blocked output", dependencies=["s1"]),
        ]
        MainExecutionController._run_loop(state)
        self.assertEqual(state.status, AgentStatus.FAILED)
        self.assertTrue(any("Scheduler stalled" in error for error in state.errors))
        self.assertFalse(any("maximum orchestration iterations" in error for error in state.errors))


if __name__ == "__main__":
    unittest.main()
