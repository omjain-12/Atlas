import json
from openai import APIConnectionError, APITimeoutError
from datetime import datetime, timezone
from typing import Optional, List
from .models import (
    DesktopTask,
    LocalTrajectory,
    DesktopAgentState,
    Milestone,
    MilestoneStatus,
)
from .llm import LLMEngine
from .tracer import record_event
from .context import ContextManager


class PlanningError(ValueError):
    pass


class LocalPlanner:
    @staticmethod
    def requirements(task: DesktopTask) -> str:
        return f"""Task: {task.objective}
Expected outcome: {task.expected_outcome}
Constraints: {task.constraints}
Instructions: {task.instructions}
Use one milestone for a simple or single-script PowerShell/filesystem task (do NOT split create + write + verify into extra milestones). Add only meaningful intermediate outcomes.
Return at most seven milestones. Plan results, not individual clicks or tool calls.
Do not add default operating guidance as milestones or invent application workflows
when the task leaves the method open. Keep required ordering in the completion conditions.
Set requires_action=true for explicit actions such as typing, calculating,
creating/modifying/verifying files or folders, running PowerShell commands,
inspecting processes or monitoring an interval. Existing state cannot prove those
actions occurred in this run. Use false for observation and desired-state goals.
Desktop observation already inspects active and open windows, so reporting those
uses requires_action=false. Inspecting a process list still requires a tool call.
Preserve required actions, timing and constraints. Otherwise accept direct tool
results without requiring a particular interface. A supported negative finding
can answer a question. Describe observable evidence for each outcome."""

    @staticmethod
    def create_trajectory(task: DesktopTask) -> LocalTrajectory:
        planning_prompt = f"""
You are planning a desktop task.

{LocalPlanner.requirements(task)}
Respond with JSON: {{"milestones": [{{"description": "...", "completion_condition": "...", "requires_action": false}}]}}
"""
        last_error = None
        for attempt in range(2):
            prompt = planning_prompt
            if attempt:
                prompt += "\nPrevious output was invalid. Return valid JSON with non-empty milestones."
            response_raw = LLMEngine.call(
                prompt,
                timeout=max(1.0, task.budget.max_time_seconds),
            )
            try:
                milestones = LocalPlanner._parse_milestones(response_raw)
                break
            except PlanningError as error:
                last_error = error
                record_event(
                    "PLANNING",
                    "trajectory_validation_failed",
                    attempt=attempt + 1,
                    error=str(error),
                )
        else:
            raise PlanningError(str(last_error))
        trajectory = LocalTrajectory(
            objective=task.objective, milestones=milestones, version=1
        )
        record_event("PLANNING", "trajectory_created", trajectory=trajectory)
        return trajectory

    @staticmethod
    def replan(state: DesktopAgentState, reason: str) -> Optional[LocalTrajectory]:
        state.total_replans += 1

        if state.total_replans > state.task.budget.max_replans:
            record_event(
                "PLANNING",
                "replan_rejected",
                reason="replan_budget_exhausted",
                requested_reason=reason,
            )
            return None

        satisfied = [
            m.description
            for m in state.trajectory.milestones
            if m.status in (MilestoneStatus.SATISFIED, MilestoneStatus.SKIPPED)
        ]

        replan_prompt = f"""
The previous execution trajectory has become invalid.

{LocalPlanner.requirements(state.task)}
Reason for replanning: {reason}
Completed milestones: {satisfied}
Recent execution evidence:
{ContextManager.format_evidence(state)}
Current desktop state:
{ContextManager.format_observation(state.current_observation)}

Produce a revised list of milestones to complete the remaining objective.
Keep proven outcomes and task constraints. Change the failed approach using the
error and latest evidence; do not repeat completed work or add speculative setup.
Respond with JSON: {{"milestones": [{{"description": "...", "completion_condition": "...", "requires_action": false}}]}}
"""
        try:
            elapsed = (datetime.now(timezone.utc) - state.start_time).total_seconds()
            response_raw = LLMEngine.call(
                replan_prompt,
                timeout=max(1.0, state.task.budget.max_time_seconds - elapsed),
            )
            new_milestones = LocalPlanner._parse_milestones(response_raw)
        except (PlanningError, APIConnectionError, APITimeoutError) as error:
            record_event(
                "PLANNING",
                "replan_validation_failed",
                error=str(error),
            )
            return None

        old_milestones = [
            m
            for m in state.trajectory.milestones
            if m.status in (MilestoneStatus.SATISFIED, MilestoneStatus.SKIPPED)
        ]

        trajectory = LocalTrajectory(
            objective=state.task.objective,
            milestones=old_milestones + new_milestones,
            version=state.trajectory.version + 1,
        )
        record_event(
            "PLANNING",
            "trajectory_replanned",
            reason=reason,
            trajectory=trajectory,
        )
        return trajectory

    @staticmethod
    def get_current_milestone(state: DesktopAgentState) -> Optional[Milestone]:
        if not state.trajectory:
            return None

        for milestone in state.trajectory.milestones:
            if milestone.status == MilestoneStatus.ACTIVE:
                return milestone
            if milestone.status == MilestoneStatus.PENDING:
                milestone.status = MilestoneStatus.ACTIVE
                state.current_milestone_id = milestone.milestone_id
                record_event("MILESTONE", "milestone_activated", milestone=milestone)
                return milestone
        return None

    @staticmethod
    def advance_milestone(state: DesktopAgentState, evidence: str):
        current = LocalPlanner.get_current_milestone(state)
        if current:
            current.status = MilestoneStatus.SATISFIED
            current.satisfaction_evidence = evidence
            record_event(
                "MILESTONE",
                "milestone_advanced",
                milestone=current,
                evidence=evidence,
            )
            state.current_milestone_id = (
                None  # Cleared, so next get_current_milestone advances
            )

    @staticmethod
    def _parse_milestones(raw: str) -> List[Milestone]:
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as error:
            raise PlanningError(f"Invalid planner JSON: {error}") from error

        raw_milestones = data.get("milestones") if isinstance(data, dict) else None
        if not isinstance(raw_milestones, list) or not raw_milestones:
            raise PlanningError("Planner returned no milestones")
        if len(raw_milestones) > 7:
            raise PlanningError("Planner returned more than seven milestones")

        milestones = []
        try:
            for raw_milestone in raw_milestones:
                if not isinstance(raw_milestone, dict):
                    raise PlanningError("Milestone must be an object")
                normalized = {}
                for key, value in raw_milestone.items():
                    clean_key = key.strip() if isinstance(key, str) else key
                    if clean_key in normalized:
                        raise PlanningError(f"Duplicate milestone field: {clean_key}")
                    normalized[clean_key] = value
                milestones.append(Milestone(**normalized))
        except PlanningError:
            raise
        except Exception as error:
            raise PlanningError(f"Invalid milestone: {error}") from error
        return milestones
