from typing import List, Optional

from .models import (
    BrowserAgentState,
    BrowserTask,
    LocalTrajectory,
    Milestone,
    MilestoneStatus,
    PlanItem,
    ErrorType,
    ExecutionError,
)


class LocalPlanner:
    @staticmethod
    def initialize(task: BrowserTask) -> LocalTrajectory:
        return LocalTrajectory(
            objective=task.objective,
            milestones=[
                Milestone(
                    description="Complete the requested browser task",
                    completion_condition=task.expected_outcome or task.objective,
                    complexity="reasoning",
                )
            ],
        )

    @staticmethod
    def apply_plan(state: BrowserAgentState, descriptions: List[str]) -> None:
        if not descriptions:
            return
        state.plan_items = [PlanItem(description=description) for description in descriptions]
        state.trajectory = LocalTrajectory(
            objective=state.task.objective,
            milestones=[
                Milestone(
                    description=description,
                    completion_condition=description,
                    complexity="reasoning",
                )
                for description in descriptions
            ],
            version=(state.trajectory.version + 1 if state.trajectory else 1),
        )
        state.current_milestone_id = None

    @staticmethod
    def active_milestone(state: BrowserAgentState) -> Optional[Milestone]:
        if not state.trajectory:
            return None
        for milestone in state.trajectory.milestones:
            if milestone.status == MilestoneStatus.ACTIVE:
                return milestone
            if milestone.status == MilestoneStatus.PENDING:
                milestone.status = MilestoneStatus.ACTIVE
                state.current_milestone_id = milestone.milestone_id
                state.current_goal = milestone.description
                return milestone
        return None

    @staticmethod
    def advance(state: BrowserAgentState, evidence: str = "") -> None:
        current = LocalPlanner.active_milestone(state)
        if current is None:
            return
        current.status = MilestoneStatus.SATISFIED
        current.satisfaction_evidence = evidence
        state.current_milestone_id = None
        for item in state.plan_items:
            if item.description == current.description:
                item.status = MilestoneStatus.SATISFIED
                item.evidence = evidence
                break

    @staticmethod
    def mark_replan(state: BrowserAgentState, reason: str) -> bool:
        state.total_replans += 1
        if state.total_replans > state.task.budget.max_replans:
            return False
        state.errors.append(
            ExecutionError(
                type=ErrorType.SYSTEM_ERROR,
                message=f"Replanning requested: {reason}",
                is_retriable=True,
            )
        )
        state.current_goal = "Change strategy and continue toward the objective"
        return True
