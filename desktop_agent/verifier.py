import json
from typing import Tuple

from .llm import LLMEngine, LLMResponseType
from .models import (
    DesktopAgentState,
    Milestone,
    MilestoneStatus,
    Observation,
    OutcomeEvaluation,
)
from .tracer import record_event


class MilestoneEvaluator:
    @staticmethod
    def is_satisfied(
        milestone: Milestone, observation: Observation
    ) -> Tuple[bool, str]:
        observation_data = (
            observation.model_dump()
            if hasattr(observation, "model_dump")
            else observation.dict()
        )
        eval_prompt = f"""
Milestone condition: {milestone.completion_condition}

Current desktop state:
{json.dumps(observation_data, default=str, indent=2)}

Is the milestone condition satisfied?
Judge only from the current desktop state above.
Answer with exactly {{"milestone_satisfied": true, "evidence": "..."}} only when the
observation proves the condition. Otherwise answer {{"milestone_satisfied": false,
"evidence": "..."}}.
"""
        response = LLMEngine.decide(eval_prompt)
        satisfied = response.type == LLMResponseType.MILESTONE_SATISFIED
        record_event(
            "MILESTONE",
            "milestone_evaluated",
            milestone=milestone,
            satisfied=satisfied,
            evidence=response.evidence,
        )
        if satisfied:
            return True, response.evidence or "Condition satisfied according to LLM."
        return False, response.evidence or ""

    @staticmethod
    def scan_and_skip_satisfied_milestones(state: DesktopAgentState):
        if not state.trajectory or not state.current_observation:
            return

        for milestone in state.trajectory.milestones:
            if milestone.status != MilestoneStatus.PENDING:
                continue
            satisfied, evidence = MilestoneEvaluator.is_satisfied(
                milestone, state.current_observation
            )
            if not satisfied:
                break
            milestone.status = MilestoneStatus.SKIPPED
            milestone.satisfaction_evidence = evidence


class VerificationManager:
    @staticmethod
    def verify(state: DesktopAgentState) -> OutcomeEvaluation:
        milestones = state.trajectory.milestones if state.trajectory else []
        incomplete = [
            milestone
            for milestone in milestones
            if milestone.status
            not in (MilestoneStatus.SATISFIED, MilestoneStatus.SKIPPED)
        ]
        evidence = [
            f"Completed milestone: {milestone.description}"
            for milestone in milestones
            if milestone.status
            in (MilestoneStatus.SATISFIED, MilestoneStatus.SKIPPED)
        ]
        unmet_conditions = [
            f"{milestone.description}: {milestone.completion_condition}"
            for milestone in incomplete
        ]

        if state.current_observation:
            active_window = state.current_observation.active_window
            if active_window and active_window.title:
                evidence.append(f"Final active window: {active_window.title}")
            if state.current_observation.ui_tree:
                evidence.append(
                    "Final UI tree contains "
                    f"{len(state.current_observation.ui_tree.tree)} elements."
                )

        return OutcomeEvaluation(
            objective_achieved=bool(milestones) and not incomplete,
            evidence=evidence,
            unmet_conditions=unmet_conditions,
        )
