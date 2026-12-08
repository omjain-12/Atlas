from .models import DesktopTask, DesktopTaskResult, DesktopAgentState, AgentStatus
from .planner import LocalPlanner
from .observation import ObservationManager
from .milestone import MilestoneEvaluator
from .execution import ExecutionController
from .result import ResultManager
from .observability import record_event, trace_task


class TaskManager:
    @staticmethod
    def run(task: DesktopTask) -> DesktopTaskResult:
        if not task.objective:
            raise ValueError("Task objective cannot be empty")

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
            )

            try:
                state.status = AgentStatus.PLANNING
                recorder.emit("PLANNING", "planning_started")
                trajectory = LocalPlanner.create_trajectory(task)
                state.trajectory = trajectory
                recorder.emit(
                    "PLANNING",
                    "planning_completed",
                    trajectory=trajectory,
                )

                obs_manager = ObservationManager()
                state.current_observation = obs_manager.acquire()
                MilestoneEvaluator.scan_and_skip_satisfied_milestones(state)
                recorder.emit(
                    "OBSERVATION",
                    "initial_environment_scan_completed",
                    observation=state.current_observation,
                    trajectory=state.trajectory,
                )

                state.status = AgentStatus.EXECUTING
                recorder.emit("STATE", "status_changed", status=state.status)
                ExecutionController.run(state)

                result = ResultManager.build(state)
                recorder.emit(
                    "TASK",
                    "task_finished",
                    status=result.status,
                    summary=result.summary,
                    outcome=result.outcome,
                    total_actions=state.total_actions,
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
