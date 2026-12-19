from typing import List, Optional, Set

from .agent_state import (
    AgentState,
    AgentType,
    HumanInterventionKind,
    HumanInterventionRequest,
    TaskStep,
    TaskStepStatus,
)
from .context import MainContextManager
from .llm import MainLLMEngine, MainLLMResponseType
from .tracer import record_event

_TERMINAL_STEP_STATUSES = {
    TaskStepStatus.COMPLETED,
    TaskStepStatus.FAILED,
    TaskStepStatus.SKIPPED,
    TaskStepStatus.CANCELLED,
    TaskStepStatus.BLOCKED,
}


class MainPlanner:

    @staticmethod
    def create_plan(state: AgentState) -> List[TaskStep]:
        prompt = MainContextManager.build_planning_prompt(state)
        response = MainLLMEngine.decide(
            prompt,
            MainLLMResponseType.PLAN,
            role="planning",
            token_usage=state.token_usage,
        )

        if response.is_error() or not response.data:
            err = response.reason or response.raw or "Planning LLM call failed."
            state.errors.append(err)
            record_event("PLANNING", "plan_failed", error=err)
            return []

        if response.data.get("needs_clarification"):
            question = str(response.data.get("clarification_question") or "Please provide additional details to proceed.")
            state.pending_human_request = HumanInterventionRequest(
                source_agent=AgentType.MAIN,
                kind=HumanInterventionKind.INPUT_REQUIRED,
                reason="Clarification required before planning.",
                prompt=question,
                options=["Provide Input", "Cancel"],
            )
            state.human_intervention_reason = question
            record_event("PLANNING", "clarification_requested", question=question)
            return []

        steps = MainPlanner._parse_steps(response.data)
        record_event("PLANNING", "plan_created", steps=steps)
        return steps

    @staticmethod
    def plan_continuation(state: AgentState, follow_up: str) -> List[TaskStep]:
        preserved = [
            step for step in state.plan
            if step.status in {TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED}
        ]
        prompt = MainContextManager.build_continuation_planning_prompt(state, follow_up)
        response = MainLLMEngine.decide(
            prompt,
            MainLLMResponseType.PLAN,
            role="planning",
            token_usage=state.token_usage,
        )
        if response.is_error() or not response.data:
            err = response.reason or response.raw or "Continuation planning failed."
            state.errors.append(err)
            return preserved

        new_steps = MainPlanner._parse_steps(
            response.data,
            reserved_ids={s.id for s in preserved},
            valid_external_ids={s.id for s in preserved},
        )
        record_event("PLANNING", "continuation_planned", new_steps=new_steps)
        return preserved + new_steps

    @staticmethod
    def replan(state: AgentState, reason: str, diagnostics: str = "") -> Optional[List[TaskStep]]:
        state.replan_count += 1
        if state.replan_count > state.max_replans:
            record_event("PLANNING", "replan_budget_exhausted", reason=reason)
            return None

        preserved = [
            step for step in state.plan
            if step.status in {TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED}
        ]
        prompt = MainContextManager.build_replan_prompt(state, reason, diagnostics=diagnostics)
        response = MainLLMEngine.decide(
            prompt,
            MainLLMResponseType.PLAN,
            role="planning",
            token_usage=state.token_usage,
        )
        if response.is_error() or not response.data:
            record_event("PLANNING", "replan_failed", reason=reason, error=response.reason)
            return None

        new_steps = MainPlanner._parse_steps(
            response.data,
            reserved_ids={s.id for s in preserved},
            valid_external_ids={s.id for s in preserved},
        )
        if not new_steps:
            return None
        record_event("PLANNING", "replanned", reason=reason, new_steps=new_steps)
        return preserved + new_steps

    @staticmethod
    def get_ready_steps(state: AgentState) -> List[TaskStep]:
        completed_ids = {
            step.id for step in state.plan
            if step.status in {TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED}
        }
        return [
            step for step in state.plan
            if step.status == TaskStepStatus.PENDING
            and all(dep in completed_ids for dep in step.dependencies)
        ]

    @staticmethod
    def all_steps_terminal(state: AgentState) -> bool:
        if not state.plan:
            return False
        return all(step.status in _TERMINAL_STEP_STATUSES for step in state.plan)

    @staticmethod
    def has_failed_steps(state: AgentState) -> bool:
        return any(step.status == TaskStepStatus.FAILED for step in state.plan)

    @staticmethod
    def _parse_steps(
        data: dict,
        reserved_ids: Optional[Set[str]] = None,
        valid_external_ids: Optional[Set[str]] = None,
    ) -> List[TaskStep]:
        raw_steps = data.get("steps")
        if not isinstance(raw_steps, list):
            return []

        used_ids: Set[str] = set(reserved_ids or set())
        steps: List[TaskStep] = []
        for idx, raw in enumerate(raw_steps, start=1):
            if not isinstance(raw, dict):
                continue
            raw_agent = str(raw.get("agent_type", "BROWSER")).upper()
            agent_type = AgentType(raw_agent) if raw_agent in AgentType.__members__ else AgentType.BROWSER

            step_id = str(raw.get("id") or f"s{idx}").strip()
            while not step_id or step_id in used_ids:
                step_id = f"s{len(used_ids) + 1}"
            used_ids.add(step_id)

            default_gui = agent_type != AgentType.MAIN
            requires_gui = bool(raw.get("requires_gui", default_gui))
            if agent_type == AgentType.MAIN:
                requires_gui = False

            steps.append(
                TaskStep(
                    id=step_id,
                    description=str(raw.get("description") or "").strip(),
                    agent_type=agent_type,
                    dependencies=[str(d) for d in (raw.get("dependencies") or []) if d],
                    instructions=[str(i) for i in (raw.get("instructions") or []) if i],
                    constraints=[str(c) for c in (raw.get("constraints") or []) if c],
                    expected_outcome=str(raw.get("expected_outcome") or "").strip(),
                    requires_gui=requires_gui,
                    requires_human_approval=bool(raw.get("requires_human_approval", False)),
                    approval_prompt=raw.get("approval_prompt") or None,
                )
            )

        all_valid = used_ids | set(valid_external_ids or set())
        for step in steps:
            step.dependencies = [
                dep for dep in step.dependencies if dep in all_valid and dep != step.id
            ]
        return [s for s in steps if s.description]
