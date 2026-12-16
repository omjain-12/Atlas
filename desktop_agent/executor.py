from datetime import datetime, timezone
from time import monotonic
import os

from .models import (
    ActionRecord,
    AgentStatus,
    DesktopAgentState,
    ObservationScope,
    ToolCall,
    ToolResult,
)
from .observer import ObservationManager
from .context import ContextManager
from .llm import LLMEngine, LLMResponseType
from .recovery import LoopGuard
from .recovery import RecoveryManager
from .planner import LocalPlanner
from .tools.registry import ToolRegistry
from .verifier import VerificationManager
from .tracer import record_event


class ToolExecutor:
    registry = ToolRegistry()

    @classmethod
    def execute(cls, tool_call: ToolCall) -> ToolResult:
        record_event(
            "TOOL",
            "tool_call_started",
            tool_name=tool_call.tool_name,
            arguments=tool_call.arguments,
            call_id=tool_call.call_id,
        )
        started = monotonic()
        result = cls.registry.execute(tool_call)
        elapsed = monotonic() - started
        result.metadata["elapsed_seconds"] = elapsed
        record_event(
            "TOOL",
            "tool_call_completed",
            tool_name=tool_call.tool_name,
            call_id=tool_call.call_id,
            success=result.success,
            status=result.status,
            elapsed_seconds=elapsed,
            output=result.output,
            error=result.error,
        )
        return result


class ExecutionController:
    @staticmethod
    def run(state: DesktopAgentState):
        obs_manager = ObservationManager()

        while state.status == AgentStatus.EXECUTING:
            elapsed = (datetime.now(timezone.utc) - state.start_time).total_seconds()
            if elapsed >= state.task.budget.max_time_seconds:
                ExecutionController._fail(state, "time_budget_exhausted")
                break

            if state.llm_calls >= state.task.budget.max_llm_calls:
                ExecutionController._fail(state, "llm_budget_exhausted")
                break

            scope = obs_manager.determine_required_scope(state)
            obs_manager.refresh_if_stale(state, scope)

            current_milestone = LocalPlanner.get_current_milestone(state)
            if not current_milestone:
                VerificationManager.check_completion(state)
                continue

            stagnation = LoopGuard.detect_no_progress(state)
            if stagnation:
                state.status = AgentStatus.RECOVERING
                record_event(
                    "STATE",
                    "status_changed",
                    status=state.status,
                    reason=stagnation,
                )
                RecoveryManager.attempt_recovery(state, stagnation)
                continue

            context_prompt = ContextManager.build(state, ToolExecutor.registry)
            image_path = (
                state.current_observation.screenshot_path
                if state.vision_active and state.current_observation and os.environ.get("DESKTOP_AGENT_VISION_MODEL")
                else None
            )
            response = LLMEngine.decide(context_prompt, image_path) if image_path else LLMEngine.decide(context_prompt)
            state.llm_calls += 1

            if response.type == LLMResponseType.TOOL_CALL:
                ExecutionController._execute_calls(
                    state,
                    obs_manager,
                    current_milestone,
                    [response.tool_call],
                    response.intent,
                )

            elif response.type == LLMResponseType.TOOL_SEQUENCE:
                ExecutionController._execute_calls(
                    state,
                    obs_manager,
                    current_milestone,
                    response.tool_calls,
                    response.intent,
                )

            elif response.type == LLMResponseType.MILESTONE_SATISFIED:
                record_event(
                    "MILESTONE",
                    "milestone_satisfied",
                    milestone=current_milestone,
                    evidence=response.evidence,
                    source="llm_decision",
                )
                LocalPlanner.advance_milestone(state, response.evidence)

            elif response.type == LLMResponseType.TASK_COMPLETE:
                record_event(
                    "TASK",
                    "task_completion_requested",
                    answer=response.answer,
                    evidence=response.evidence,
                )
                VerificationManager.check_completion(state, response.answer, response.evidence)

            elif response.type == LLMResponseType.NEEDS_HUMAN:
                state.status = AgentStatus.WAITING_FOR_HUMAN
                record_event(
                    "STATE",
                    "status_changed",
                    status=state.status,
                    reason=response.reason,
                )
                break

            elif response.type == LLMResponseType.MILESTONE_NOT_SATISFIED:
                record_event(
                    "MILESTONE",
                    "milestone_not_satisfied",
                    milestone=current_milestone,
                    evidence=response.evidence,
                )
                state.consecutive_failures += 1

            else:
                state.verification_feedback = f"Decision response could not be parsed: {response.reason or 'Invalid response format'}"
                state.consecutive_failures += 1
                if state.consecutive_failures > 3:
                    ExecutionController._fail(state, "repeated_llm_parse_errors")
                    break

    @staticmethod
    def _execute_calls(state, obs_manager, milestone, tool_calls, intent):
        if len(tool_calls) > 1 and any(
            c.tool_name not in {"click_element", "keyboard_type", "keyboard_shortcut", "mouse_scroll", "type_in_element"}
            for c in tool_calls
        ):
            state.verification_feedback = "Batch only input actions. Use a single call for other tools."
            return
        initial_window = (
            state.current_observation.active_window.hwnd
            if state.current_observation and state.current_observation.active_window
            else None
        )
        for tool_call in tool_calls:
            if (
                tool_call.tool_name == "get_screenshot"
                and not os.environ.get("DESKTOP_AGENT_VISION_MODEL")
                and state.action_history
                and state.action_history[-1].tool_call.tool_name == "get_screenshot"
            ):
                state.verification_feedback = "Repeated screenshots provide no visual evidence without DESKTOP_AGENT_VISION_MODEL. Use UI tools or report the limitation."
                return
            elapsed = (datetime.now(timezone.utc) - state.start_time).total_seconds()
            if elapsed >= state.task.budget.max_time_seconds:
                ExecutionController._fail(state, "time_budget_exhausted")
                return
            if state.total_actions >= state.task.budget.max_actions:
                ExecutionController._fail(state, "action_budget_exhausted")
                return

            result = ToolExecutor.execute(tool_call)
            LoopGuard.record_tool_progress(state, tool_call, result)
            if tool_call.tool_name == "get_screenshot" and tool_call.arguments.get("analyze") is True and result.success:
                state.vision_active = bool(os.environ.get("DESKTOP_AGENT_VISION_MODEL"))
            state.action_history.append(
                ActionRecord(
                    milestone_id=milestone.milestone_id,
                    observation=state.current_observation,
                    llm_intent=intent or "No intent provided",
                    tool_call=tool_call,
                    tool_result=result,
                )
            )
            state.total_actions += 1
            obs_manager.mark_stale()

            loop_warning = LoopGuard.detect_loop(state.action_history)
            if loop_warning:
                state.status = AgentStatus.RECOVERING
                record_event(
                    "STATE",
                    "status_changed",
                    status=state.status,
                    reason=loop_warning,
                )
                RecoveryManager.attempt_recovery(state, loop_warning)
                return

            if not result.success:
                state.consecutive_failures += 1
                if state.consecutive_failures > state.task.budget.max_consecutive_failures:
                    state.status = AgentStatus.RECOVERING
                    record_event(
                        "STATE",
                        "status_changed",
                        status=state.status,
                        reason="repeated_tool_failures",
                    )
                    RecoveryManager.attempt_recovery(state, "Repeated tool failures")
                    return
                return
            else:
                state.consecutive_failures = 0

            if len(tool_calls) > 1 and tool_call is not tool_calls[-1]:
                obs_manager.refresh_if_stale(state, obs_manager.determine_required_scope(state))
                current_window = (
                    state.current_observation.active_window.hwnd
                    if state.current_observation and state.current_observation.active_window
                    else None
                )
                if initial_window is not None and current_window != initial_window:
                    record_event(
                        "TOOL",
                        "tool_sequence_stopped",
                        reason="active_window_changed",
                    )
                    return

    @staticmethod
    def _fail(state, reason):
        state.status = AgentStatus.FAILED
        if not state.verification_feedback:
            state.verification_feedback = reason
        record_event("STATE", "status_changed", status=state.status, reason=reason)
