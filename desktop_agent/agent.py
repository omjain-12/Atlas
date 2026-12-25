from datetime import datetime, timezone
from openai import APIConnectionError, APITimeoutError

from agent.rulebook import AgentScope, RulePhase, select_trusted_skills
from capabilities.cancellation import RunCancelledError

from .com_context import com_initialized
from .llm import LLMEngine
from .models import (
    AgentStatus,
    Artifact,
    DesktopAgentState,
    DesktopTask,
    DesktopTaskResult,
    ExecutionMetadata,
    ObservationScope,
    TaskBudget,
    TaskStatus,
)
from .planner import LocalPlanner
from .observer import ObservationManager
from .tools.system import bind_desktop_attempt_context
from .verifier import MilestoneEvaluator, VerificationManager
from .executor import ExecutionController
from .tracer import record_event, trace_task


class ResultManager:
    @staticmethod
    def build(state: DesktopAgentState) -> DesktopTaskResult:
        if state.status in (AgentStatus.COMPLETED, AgentStatus.VERIFYING):
            outcome = VerificationManager.verify(state)
            status = (
                TaskStatus.COMPLETED
                if outcome.objective_achieved
                else TaskStatus.FAILED
            )
        else:
            outcome = VerificationManager.verify(state)
            status = getattr(TaskStatus, state.status.value, TaskStatus.FAILED)

        execution_time = (
            datetime.now(timezone.utc) - state.start_time
        ).total_seconds()
        return DesktopTaskResult(
            task_id=state.task.task_id,
            status=status,
            answer=state.answer,
            summary=state.answer or state.terminal_reason or state.verification_feedback or f"Task ended with status {status.value}",
            outcome=outcome,
            artifacts=[
                Artifact(type="file", path=p, description="Desktop output artifact")
                for p in dict.fromkeys(state.produced_artifacts)
            ],
            errors=state.errors,
            execution_metadata=ExecutionMetadata(
                total_actions=state.total_actions,
                llm_calls=state.llm_calls,
                total_time_seconds=execution_time,
                replans=state.total_replans,
                human_interventions=1 if state.human_intervention else 0,
                trace_path=state.trace_path,
            ),
        )


class TaskManager:
    @staticmethod
    def run(task: DesktopTask) -> DesktopTaskResult:
        if not task.objective:
            raise ValueError("Task objective cannot be empty")

        with com_initialized():
            return TaskManager._run_with_com(task)

    @staticmethod
    def _run_with_com(task: DesktopTask) -> DesktopTaskResult:
        with trace_task(task.task_id, task.objective) as recorder:
            state = DesktopAgentState(
                task=task,
                trace_path=str(recorder.path) if recorder.path else None,
            )
            recorder.emit(
                "TASK",
                "task_started",
                task_id=task.task_id,
                objective=task.objective,
                constraints=task.constraints,
                instructions=task.instructions,
                context=task.context,
            )

            task_context = task.context if isinstance(task.context, dict) else {}
            selected_skills = select_trusted_skills(
                AgentScope.DESKTOP,
                RulePhase.EXECUTION,
                explicit_skill_ids=(
                    task_context.get("skill_ids")
                    if isinstance(task_context.get("skill_ids"), (list, tuple))
                    else ()
                ),
                task_text=" ".join(
                    part for part in (task.objective, getattr(task, "expected_outcome", "") or "") if part
                ),
                context=task_context,
            )

            try:
                with LLMEngine.bind_active_skills(selected_skills):
                    state.status = AgentStatus.PLANNING
                    recorder.emit("PLANNING", "planning_started")
                    state.trajectory = LocalPlanner.create_trajectory(task)
                    recorder.emit(
                        "PLANNING",
                        "planning_completed",
                        trajectory=state.trajectory,
                    )

                    observation_manager = ObservationManager()
                    req_scope = observation_manager.determine_required_scope(state)
                    state.current_observation = (
                        observation_manager.acquire()
                        if req_scope == ObservationScope.UI_TREE
                        else observation_manager.acquire(req_scope)
                    )
                    state.initial_observation = state.current_observation
                    if req_scope != ObservationScope.WINDOW_LIST:
                        MilestoneEvaluator.scan_and_skip_satisfied_milestones(state)
                    recorder.emit(
                        "OBSERVATION",
                        "initial_environment_scan_completed",
                        observation=state.current_observation,
                        trajectory=state.trajectory,
                    )

                    state.status = AgentStatus.EXECUTING
                    recorder.emit("STATE", "status_changed", status=state.status)
                    with bind_desktop_attempt_context(task.context) as attempt_ctx:
                        ExecutionController.run(state)
                        state.produced_artifacts = list(attempt_ctx["produced_files"])

                result = ResultManager.build(state)
                recorder.emit(
                    "TASK",
                    "task_finished",
                    status=result.status,
                    summary=result.summary,
                    answer=result.answer,
                    outcome=result.outcome,
                    total_actions=state.total_actions,
                )
                return result
            except RunCancelledError:
                state.status = AgentStatus.CANCELLED
                state.terminal_reason = "Task cancelled by user."
                record_event("STATE", "status_changed", status=state.status, reason="cancelled")
                result = ResultManager.build(state)
                recorder.emit(
                    "TASK", "task_finished", status=result.status,
                    summary=result.summary, answer=result.answer,
                    outcome=result.outcome, total_actions=state.total_actions,
                )
                return result
            except (APIConnectionError, APITimeoutError) as error:
                state.status = AgentStatus.FAILED
                state.terminal_reason = f"Model request failed: {type(error).__name__}: {error}"
                result = ResultManager.build(state)
                recorder.emit(
                    "TASK", "task_finished", status=result.status,
                    summary=result.summary, answer=result.answer,
                    outcome=result.outcome, total_actions=state.total_actions,
                )
                return result
            except Exception as error:
                recorder.emit(
                    "TASK",
                    "task_failed",
                    error_type=type(error).__name__,
                    error=str(error),
                )
                raise

    @staticmethod
    def cancel(state: DesktopAgentState) -> DesktopTaskResult:
        state.status = AgentStatus.CANCELLED
        record_event("STATE", "status_changed", status=state.status, reason="cancelled")
        return ResultManager.build(state)


class DesktopAgent:
    """
    Public entry point for the Desktop Agent.
    """

    @staticmethod
    def execute_task(objective: str, **kwargs) -> DesktopTaskResult:
        """
        Convenience method to create a task and run it.
        """
        budget = kwargs.pop("budget", TaskBudget())
        task = DesktopTask(objective=objective, budget=budget, **kwargs)
        return TaskManager.run(task)

    @staticmethod
    def run(task: DesktopTask) -> DesktopTaskResult:
        """
        Runs a fully formulated DesktopTask.
        """
        return TaskManager.run(task)
