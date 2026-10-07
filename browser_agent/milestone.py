from typing import Tuple
from .models import Milestone, BrowserObservation, BrowserAgentState, MilestoneStatus
from .llm import LLMEngine, LLMResponseType


class MilestoneEvaluator:
    @staticmethod
    def is_satisfied(
        milestone: Milestone, observation: BrowserObservation
    ) -> Tuple[bool, str]:
        # We no longer use a separate LLM call here because it wastes API quota 
        # and doubles the wait time. The main execution loop's LLM call already 
        # has the ability to return {"milestone_satisfied": true}.
        return False, ""

    @staticmethod
    def scan_and_skip_satisfied_milestones(state: BrowserAgentState):
        if not state.trajectory or not state.current_observation:
            return

        for milestone in state.trajectory.milestones:
            if milestone.status == MilestoneStatus.PENDING:
                satisfied, evidence = MilestoneEvaluator.is_satisfied(
                    milestone, state.current_observation
                )
                if satisfied:
                    milestone.status = MilestoneStatus.SKIPPED
                    milestone.satisfaction_evidence = evidence
                else:
                    break
