import json
import os
from typing import Optional, List
from .models import (
    BrowserTask,
    LocalTrajectory,
    BrowserAgentState,
    Milestone,
    MilestoneStatus,
)
from .llm import LLMEngine


class LocalPlanner:
    @staticmethod
    def create_trajectory(task: BrowserTask) -> LocalTrajectory:
        planning_prompt = f"""
You are planning a browser task.

Task: {task.objective}
Constraints: {task.constraints}
Hints: {task.instructions}

Produce a list of 2-7 milestones to complete this task in the browser.
Each milestone must be an OBSERVABLE CONDITION (e.g., 'Search results for X are visible', 'URL Y is extracted'), not an action.
Also assign a 'complexity' field ('mechanical' or 'reasoning') to each milestone. Use 'mechanical' for simple navigation/waits and 'reasoning' for complex evaluations like ad detection or data verification.
Respond with JSON: {{"milestones": [{{"description": "...", "completion_condition": "...", "complexity": "mechanical|reasoning"}}]}}
"""
        try:
            planning_models = os.environ.get("PLANNING_MODELS", "openai/zai.glm-5, openai/zai.glm-4.7")
            response_raw = LLMEngine.call(planning_prompt, model_name=planning_models)
            from loguru import logger
            logger.debug(f"Raw Planner Response: {response_raw}")
            milestones = LocalPlanner._parse_milestones(response_raw)
        except Exception as e:
            from loguru import logger
            logger.error(f"Planning failed due to API error: {e}. Using fallback milestone decomposition.")
            import re
            # Smarter fallback planner: auto-decompose task objective into sentences
            sentences = [s.strip() for s in re.split(r'[.!?]\s+', task.objective) if s.strip()]
            milestones = []
            for s in sentences:
                milestones.append(Milestone(
                    description=s,
                    completion_condition=f"Successfully: {s}",
                    complexity="reasoning" 
                ))
            
            if not milestones:
                milestones = [Milestone(
                    description="Complete the objective",
                    completion_condition="The objective is achieved.",
                    complexity="reasoning"
                )]

        return LocalTrajectory(
            objective=task.objective, milestones=milestones, version=1
        )

    @staticmethod
    def replan(state: BrowserAgentState, reason: str) -> Optional[LocalTrajectory]:
        state.total_replans += 1

        if state.total_replans > state.task.budget.max_replans:
            return None

        satisfied = [
            m.description
            for m in state.trajectory.milestones
            if m.status in (MilestoneStatus.SATISFIED, MilestoneStatus.SKIPPED)
        ]

        replan_prompt = f"""
The previous browser execution trajectory has become invalid.

Task: {state.task.objective}
Reason for replanning: {reason}
Completed milestones: {satisfied}

Produce a revised list of milestones to complete the remaining objective in the browser.
Also assign a 'complexity' field ('mechanical' or 'reasoning') to each milestone. Use 'mechanical' for simple navigation/waits and 'reasoning' for complex evaluations like ad detection or data verification.
Respond with JSON: {{"milestones": [{{"description": "...", "completion_condition": "...", "complexity": "mechanical|reasoning"}}]}}
"""
        try:
            planning_models = os.environ.get("PLANNING_MODELS", "openai/zai.glm-5, openai/zai.glm-4.7")
            response_raw = LLMEngine.call(replan_prompt, model_name=planning_models)
            from loguru import logger
            logger.debug(f"Raw Replanner Response: {response_raw}")
            new_milestones = LocalPlanner._parse_milestones(response_raw)
        except Exception as e:
            from loguru import logger
            logger.error(f"Replanning failed due to API error: {e}. Using fallback milestone decomposition.")
            import re
            sentences = [s.strip() for s in re.split(r'[.!?]\s+', reason) if s.strip()]
            new_milestones = []
            for s in sentences:
                new_milestones.append(Milestone(
                    description=f"Address failure: {s}",
                    completion_condition=f"Successfully handled: {s}",
                    complexity="reasoning"
                ))
            if not new_milestones:
                new_milestones = [Milestone(
                    description="Recover from failure and complete task",
                    completion_condition="The objective is achieved.",
                    complexity="reasoning"
                )]

        old_milestones = [
            m
            for m in state.trajectory.milestones
            if m.status in (MilestoneStatus.SATISFIED, MilestoneStatus.SKIPPED)
        ]

        return LocalTrajectory(
            objective=state.task.objective,
            milestones=old_milestones + new_milestones,
            version=state.trajectory.version + 1,
        )

    @staticmethod
    def get_active_milestone(state: BrowserAgentState) -> Optional[Milestone]:
        if not state.trajectory:
            return None

        for milestone in state.trajectory.milestones:
            if milestone.status == MilestoneStatus.ACTIVE:
                return milestone
            if milestone.status == MilestoneStatus.PENDING:
                milestone.status = MilestoneStatus.ACTIVE
                state.current_milestone_id = milestone.milestone_id
                return milestone
        return None

    @staticmethod
    def advance(state: BrowserAgentState, evidence: str = ""):
        current = LocalPlanner.get_active_milestone(state)
        if current:
            current.status = MilestoneStatus.SATISFIED
            current.satisfaction_evidence = evidence
            state.current_milestone_id = None

    @staticmethod
    def _parse_milestones(raw: str) -> List[Milestone]:
        try:
            data = json.loads(raw)
            return [Milestone(**m) for m in data.get("milestones", [])]
        except Exception:
            return [
                Milestone(
                    description="Complete browser task",
                    completion_condition="Goal is achieved",
                )
            ]
