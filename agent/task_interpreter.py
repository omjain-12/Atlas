from typing import Optional, Tuple

from .agent_state import (
    AgentState,
    HumanDecision,
    HumanDecisionAction,
    HumanInterventionRequest,
    MessageIntent,
)
from .context import MainContextManager
from .llm import MainLLMEngine, MainLLMResponseType


class TaskInterpreter:

    @staticmethod
    def interpret(state: AgentState, message: str) -> MessageIntent:
        if not state.task.objective:
            return MessageIntent.NEW_TASK

        prompt = MainContextManager.build_task_interpretation_prompt(state, message)
        response = MainLLMEngine.decide(
            prompt,
            MainLLMResponseType.TASK_INTERPRETATION,
            role="execution",
            token_usage=state.token_usage,
        )

        if response.is_error() or not response.data:
            return MessageIntent.NEW_TASK

        intent_str = str(response.data.get("intent", "NEW_TASK")).upper()
        try:
            intent = MessageIntent(intent_str)
        except ValueError:
            intent = MessageIntent.NEW_TASK

        if intent == MessageIntent.MODIFICATION:
            TaskInterpreter._apply_modification(state, response.data)

        return intent

    @staticmethod
    def interpret_human_reply(
        state: AgentState,
        request: HumanInterventionRequest,
        message: str,
    ) -> Tuple[MessageIntent, Optional[HumanDecision]]:
        prompt = MainContextManager.build_human_response_interpretation_prompt(
            state, request, message
        )
        response = MainLLMEngine.decide(
            prompt,
            MainLLMResponseType.HUMAN_INTERPRETATION,
            role="execution",
            token_usage=state.token_usage,
        )

        if response.is_error() or not response.data:
            lowered = message.strip().lower()
            if lowered in {"cancel", "stop", "abort"}:
                return MessageIntent.CANCEL, HumanDecision(
                    approved=False,
                    action=HumanDecisionAction.CANCEL,
                    message=message,
                )
            if lowered in {"no", "deny", "reject", "don't", "do not"}:
                return MessageIntent.HUMAN_RESPONSE, HumanDecision(
                    approved=False,
                    action=HumanDecisionAction.DENY,
                    message=message,
                )
            if request.kind.value == "INPUT_REQUIRED" and message.strip():
                return MessageIntent.HUMAN_RESPONSE, HumanDecision(
                    approved=True, action=HumanDecisionAction.PROVIDE_INPUT, message=message,
                )
            return MessageIntent.HUMAN_RESPONSE, None

        action_str = str(response.data.get("action", "APPROVE")).upper()
        normalized_msg = str(response.data.get("message") or message).strip()

        if action_str == "NEW_TASK":
            return MessageIntent.NEW_TASK, None
        if action_str == "PROGRESS_QUERY":
            return MessageIntent.PROGRESS_QUERY, None
        if action_str == "CANCEL":
            return MessageIntent.CANCEL, HumanDecision(
                approved=False,
                action=HumanDecisionAction.CANCEL,
                message=normalized_msg,
            )
        if action_str == "MODIFY":
            TaskInterpreter._apply_modification(state, response.data)
            return MessageIntent.HUMAN_RESPONSE, HumanDecision(
                approved=False,
                action=HumanDecisionAction.MODIFY,
                message=normalized_msg,
            )
        if action_str == "DENY":
            return MessageIntent.HUMAN_RESPONSE, HumanDecision(
                approved=False,
                action=HumanDecisionAction.DENY,
                message=normalized_msg,
            )
        if action_str == "PROVIDE_INPUT":
            return MessageIntent.HUMAN_RESPONSE, HumanDecision(
                approved=True,
                action=HumanDecisionAction.PROVIDE_INPUT,
                message=normalized_msg,
            )
        return MessageIntent.HUMAN_RESPONSE, HumanDecision(
            approved=True,
            action=HumanDecisionAction.APPROVE,
            message=normalized_msg,
        )

    @staticmethod
    def _apply_modification(state: AgentState, data: dict) -> None:
        updated_obj = data.get("updated_objective")
        if isinstance(updated_obj, str) and updated_obj.strip():
            state.task.objective = updated_obj.strip()
        for req in data.get("additional_requirements") or []:
            if isinstance(req, str) and req.strip() and req.strip() not in state.task.requirements:
                state.task.requirements.append(req.strip())
        for con in data.get("additional_constraints") or []:
            if isinstance(con, str) and con.strip() and con.strip() not in state.task.constraints:
                state.task.constraints.append(con.strip())
