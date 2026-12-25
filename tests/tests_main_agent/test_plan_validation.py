import unittest
import time
from unittest.mock import patch
from types import SimpleNamespace

from concurrent.futures import Future
import threading

from agent.agent_state import AgentState, AgentStatus, AgentType, TaskStep, TaskStepStatus, WorkerReport
from agent.execution import MainExecutionController
from agent.llm import MainLLMEngine, MainLLMResponse, MainLLMResponseType
from agent.planner import MainPlanner
from agent.verification import MainVerifier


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

    def test_slow_worker_waits_do_not_consume_orchestration_budget(self):
        class SlowDesktop:
            __module__ = "desktop_agent.agent"

            def execute_task(self, objective, **kwargs):
                time.sleep(0.65)
                return SimpleNamespace(
                    status="COMPLETED",
                    summary="Saved the requested file.",
                    answer="Saved",
                    outcome=SimpleNamespace(
                        objective_achieved=True,
                        verification_level="verified",
                        evidence=["file read back"],
                        unmet_conditions=[],
                    ),
                    errors=[],
                    artifacts=[],
                    execution_metadata=None,
                )

        state = AgentState(status=AgentStatus.PLANNING, max_time_seconds=60)
        state.plan = [
            TaskStep(
                id="s1",
                description="Write the file",
                agent_type=AgentType.DESKTOP,
                requires_gui=False,
            )
        ]

        def finish(state):
            state.status = AgentStatus.COMPLETED

        def evaluate(step, report, state):
            step.worker_report = report
            step.status = TaskStepStatus.COMPLETED
            step.result_summary = report.summary

        with patch.object(MainExecutionController, "MAX_ITERATIONS", 1), patch.object(
            MainExecutionController, "_evaluate_result", side_effect=evaluate
        ), patch.object(MainVerifier, "verify", side_effect=finish) as verify:
            MainExecutionController._run_loop(state, desktop_agent=SlowDesktop())

        self.assertEqual(state.status, AgentStatus.COMPLETED)
        self.assertEqual(verify.call_count, 1)
        self.assertFalse(any("maximum orchestration" in error for error in state.errors))


if __name__ == "__main__":
    unittest.main()
