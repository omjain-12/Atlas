import os
from contextlib import ExitStack, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from loguru import logger

from capabilities.cancellation import is_cancelled

from .context import ContextManager
from .llm import LLMEngine, LLMResponseType
from .loop_guard import LoopGuard
from .message_manager import MessageManager
from .models import (
    ActionRecord,
    AgentStatus,
    BrowserAgentState,
    ErrorType,
    ExecutionError,
    HumanInterventionState,
    PageCapability,
    ScreenshotRef,
    ToolCall,
    ToolResult,
    VerificationLevel,
)
from .observation import BrowserObservationManager
from .planner import LocalPlanner
from .recovery import RecoveryManager
from .tools.registry import BrowserToolRegistry
from .verification import assess_verification_level, verify_completion


def _trace_mod():
    try:
        from . import trace_viewer

        return trace_viewer
    except ImportError:
        return None


def get_active_recorder():
    mod = _trace_mod()
    return mod.get_active_recorder() if mod is not None else None


def record_event(*args, **kwargs):
    mod = _trace_mod()
    if mod is not None:
        mod.record_event(*args, **kwargs)


def set_trace_step(*args, **kwargs):
    mod = _trace_mod()
    if mod is not None:
        mod.set_trace_step(*args, **kwargs)


def trace_run(*args, **kwargs):
    mod = _trace_mod()
    return mod.trace_run(*args, **kwargs) if mod is not None else nullcontext(None)

VISUAL_CAPABILITIES = {
    PageCapability.CANVAS_APPLICATION,
    PageCapability.VISUAL_ONLY,
}


class ToolExecutor:
    @staticmethod
    def execute(
        registry: BrowserToolRegistry,
        tool_call: ToolCall,
        step_number: int = 0,
        milestone_id: str = "",
    ) -> ToolResult:
        logger.info(
            "Executing browser tool={} arguments={}",
            tool_call.tool_name,
            tool_call.arguments,
        )
        record_event(
            "TOOL",
            "tool_call_started",
            step=step_number,
            milestone_id=milestone_id,
            call_id=tool_call.call_id,
            tool_name=tool_call.tool_name,
            arguments=tool_call.arguments,
        )
        result = registry.execute(tool_call)
        evidence_ids = []
        if isinstance(result.output, dict):
            for key in ("evidence_id", "source_evidence_id"):
                if result.output.get(key):
                    evidence_ids.append(str(result.output[key]))
        registry.runtime.trace(
            tool_call,
            result,
            step_number=step_number,
            milestone_id=milestone_id,
            duration_ms=float(result.metadata.get("duration_ms", 0.0)),
            evidence_ids=evidence_ids,
        )
        record_event(
            "TOOL",
            "tool_call_completed",
            step=step_number,
            milestone_id=milestone_id,
            call_id=tool_call.call_id,
            tool_name=tool_call.tool_name,
            arguments=tool_call.arguments,
            success=result.success,
            output=result.output,
            error=result.error,
            verification_level=result.verification_level,
            interaction_method=result.interaction_method,
            evidence_ids=evidence_ids,
            duration_ms=float(result.metadata.get("duration_ms", 0.0)),
            ends_batch=bool(result.metadata.get("ends_batch", False)),
        )
        if result.success:
            logger.debug("Browser tool succeeded: {}", tool_call.tool_name)
        else:
            logger.error(
                "Browser tool failed: {}",
                result.error.message if result.error else "unknown error",
            )
        return result


class BrowserExecutionController:
    @staticmethod
    def _vision_model() -> str:
        return os.environ.get("ATLAS_VISION_MODEL", "").strip()

    @staticmethod
    def _maybe_capture_screenshot(
        obs_manager: BrowserObservationManager,
        registry: BrowserToolRegistry,
        state: BrowserAgentState,
        last_semantic_failed: bool,
    ) -> None:
        obs = state.current_observation
        if obs is None or registry.runtime.pending_image is not None:
            return
        should_capture = (
            getattr(obs_manager, "_screenshots_enabled", False)
            or obs.page_capability in VISUAL_CAPABILITIES
            or last_semantic_failed
        )
        if not should_capture:
            return
        if not BrowserExecutionController._vision_model():
            logger.warning(
                "Skipping automatic screenshot: ATLAS_VISION_MODEL is not configured."
            )
            return
        try:
            shot = registry.runtime.capture()
            obs.screenshot_ref = ScreenshotRef(**shot)
            obs.screenshot_path = shot.get("artifact_path")
        except Exception as exc:
            logger.debug("Automatic screenshot skipped: {}", exc)

    @staticmethod
    def _sync_browser_downloads(
        state: BrowserAgentState, registry: Any
    ) -> None:
        get_records = getattr(registry.session, "get_download_records", None)
        records = get_records() if callable(get_records) else None
        if not isinstance(records, (list, tuple)):
            get_dl = getattr(registry.session, "get_downloads", None)
            if not callable(get_dl):
                return
            raw_list = get_dl()
            if not isinstance(raw_list, (list, tuple)):
                return
            records = [{"path": str(item), "completed": True} for item in raw_list]

        known_paths = set(str(p) for p in registry.runtime.artifacts)
        for rec in records:
            if not isinstance(rec, dict) or rec.get("completed") is False:
                continue
            p_str = str(rec.get("path") or "")
            if not p_str or p_str in known_paths:
                continue
            path = Path(p_str)
            if not path.is_file():
                continue
            registry.runtime._register_artifact(path)
            known_paths.add(p_str)
            ev_payload = {
                "file_name": path.name,
                "path": str(path),
                "bytes": rec.get("bytes") if rec.get("bytes") is not None else path.stat().st_size,
            }
            if rec.get("suggested_filename"):
                ev_payload["suggested_filename"] = str(rec["suggested_filename"])
            if rec.get("sha256"):
                ev_payload["sha256"] = str(rec["sha256"])
            if rec.get("url"):
                ev_payload["source_url"] = str(rec["url"])
            registry.runtime.remember_evidence(
                "browser_download",
                ev_payload,
                verification_level=VerificationLevel.OBSERVED,
            )
        state.artifact_paths = registry.runtime.artifacts[:]

    @staticmethod
    def _compose_final_answer(completion: dict) -> str:
        answer = str(completion.get("answer") or "").strip()
        report_content = str(completion.get("report_content") or "").strip()
        report_file = str(completion.get("report_file") or "").strip()
        if not report_content:
            return answer
        if not answer:
            return report_content
        if report_content in answer:
            return answer
        header = f"Saved report ({report_file}):\n\n" if report_file else ""
        return f"{answer}\n\n---\n{header}{report_content}"

    @staticmethod
    def run(
        state: BrowserAgentState,
        obs_manager: BrowserObservationManager,
        registry: BrowserToolRegistry,
        message_manager: MessageManager,
    ) -> None:
        with ExitStack() as stack:
            if get_active_recorder() is None:
                stack.enter_context(
                    trace_run(
                        state.task.task_id,
                        state.task.objective,
                        registry.runtime.directory,
                        task=state.task,
                    )
                )
            BrowserExecutionController._run_loop(
                state, obs_manager, registry, message_manager
            )

    @staticmethod
    def _run_loop(
        state: BrowserAgentState,
        obs_manager: BrowserObservationManager,
        registry: BrowserToolRegistry,
        message_manager: MessageManager,
    ) -> None:
        loop_warnings = 0
        last_semantic_failed = False
        prev_coord_click_fp: Optional[str] = None
        prev_coord_click_tool: Optional[str] = None
        state.status = AgentStatus.EXECUTING
        record_event("STATE", "status_changed", step=0, status=state.status)

        while state.status == AgentStatus.EXECUTING:
            if is_cancelled():
                state.status = AgentStatus.CANCELLED
                record_event(
                    "STATE",
                    "status_changed",
                    step=state.step_number,
                    status=state.status,
                    reason="cancelled",
                )
                break
            elapsed = (datetime.now(timezone.utc) - state.start_time).total_seconds()
            if state.total_actions >= state.task.budget.max_actions:
                state.status = AgentStatus.FAILED
                state.errors.append(
                    ExecutionError(
                        type=ErrorType.SYSTEM_ERROR,
                        message="Maximum action budget reached.",
                        is_retriable=False,
                    )
                )
                record_event(
                    "STATE",
                    "budget_exhausted",
                    status=state.status,
                    reason="Maximum action budget reached.",
                )
                break
            if elapsed >= state.task.budget.max_time_seconds:
                state.status = AgentStatus.FAILED
                state.errors.append(
                    ExecutionError(
                        type=ErrorType.SYSTEM_ERROR,
                        message="Maximum task time reached.",
                        is_retriable=False,
                    )
                )
                record_event(
                    "STATE",
                    "budget_exhausted",
                    status=state.status,
                    reason="Maximum task time reached.",
                )
                break

            state.current_observation = obs_manager.observe()
            registry.bind(state.current_observation)
            BrowserExecutionController._sync_browser_downloads(state, registry)
            if prev_coord_click_fp is not None:
                if state.current_observation.page_fingerprint == prev_coord_click_fp:
                    if prev_coord_click_tool == "right_click":
                        message_manager.add(
                            "user",
                            "Note: previous right_click did not change the page. Native browser context menus "
                            "('Save image as') cannot be seen or clicked by Playwright — use download_url, "
                            "find_elements/evaluate, or DOM links instead.",
                        )
                    else:
                        message_manager.add(
                            "user",
                            "Note: previous coordinate click did not visibly change the page state. "
                            "Check for a blocking modal/overlay (try send_keys 'Escape') or use a DOM/JS tool instead of repeating the same click.",
                        )
                last_semantic_failed = False
                prev_coord_click_fp = None
                prev_coord_click_tool = None
            BrowserExecutionController._maybe_capture_screenshot(
                obs_manager, registry, state, last_semantic_failed
            )
            registry.runtime.trace_observation(state.current_observation)
            LocalPlanner.active_milestone(state)
            state.step_number += 1
            set_trace_step(state.step_number)
            record_event(
                "OBSERVATION",
                "observation_captured",
                step=state.step_number,
                **state.current_observation.model_dump(mode="json"),
            )

            prompt_messages = ContextManager.build_messages(
                state, registry, message_manager
            )
            model_name = os.environ.get(
                "EXECUTION_MODELS_FULL", "openai/qwen.qwen3-235b-a22b-2507"
            )
            if isinstance(prompt_messages[-1]["content"], list):
                model_name = BrowserExecutionController._vision_model()
                if not model_name:
                    registry.runtime.pending_image = None
                    message_manager.add(
                        "user",
                        "Screenshot was captured but ATLAS_VISION_MODEL is not configured. "
                        "Continue with DOM/accessibility tools or request human help.",
                    )
                    model_name = os.environ.get(
                        "EXECUTION_MODELS_FULL", "openai/qwen.qwen3-235b-a22b-2507"
                    )
            response = LLMEngine.decide(prompt_messages, model_name=model_name)
            state.last_model_output = response.output
            decision_text = response.raw or "{}"
            if response.type == LLMResponseType.PARSE_ERROR and len(decision_text) > 600:
                decision_text = (
                    decision_text[:600] + "\n...[truncated invalid JSON omitted]"
                )
            message_manager.record_decision(decision_text)
            record_event(
                "LLM",
                "decision_parsed",
                step=state.step_number,
                model=model_name,
                response_type=response.type,
                parse_error=response.parse_error,
                truncated=response.truncated,
                evaluation=response.output.evaluation,
                memory=response.output.memory,
                next_goal=response.output.next_goal,
                plan=response.output.plan,
                actions=response.output.actions,
                done=response.output.done,
                needs_human=response.output.needs_human,
                human_reason=response.output.human_reason,
                replan=response.output.replan,
                replan_reason=response.output.replan_reason,
            )

            if response.output.memory:
                note = response.output.memory.strip()
                if note and note not in state.memory_notes:
                    state.memory_notes.append(note[:400])
                    if len(state.memory_notes) > 20:
                        state.memory_notes = state.memory_notes[-20:]

            logger.info(
                "Agent step={} capability={} response={} actions={}",
                state.step_number,
                state.current_observation.page_capability.value,
                response.type.value,
                len(response.tool_calls),
            )

            existing_plan = [item.description for item in state.plan_items]
            if response.output.plan and response.output.plan != existing_plan:
                LocalPlanner.apply_plan(state, response.output.plan)
                LocalPlanner.active_milestone(state)

            if response.type == LLMResponseType.NEEDS_HUMAN:
                shot_info = {}
                if state.current_observation.screenshot_ref is None:
                    try:
                        shot = registry.runtime.capture()
                        state.current_observation.screenshot_ref = ScreenshotRef(**shot)
                        state.current_observation.screenshot_path = shot.get("artifact_path")
                        shot_info = {
                            "screenshot_id": shot.get("screenshot_id"),
                            "screenshot_path": shot.get("artifact_path"),
                        }
                    except Exception:
                        pass
                else:
                    shot_info = {
                        "screenshot_id": state.current_observation.screenshot_ref.screenshot_id,
                        "screenshot_path": state.current_observation.screenshot_path,
                    }
                state.status = AgentStatus.WAITING_FOR_HUMAN
                state.human_intervention_count += 1
                state.human_intervention = HumanInterventionState(
                    reason=response.output.human_reason
                    or "Agent requested human help.",
                    prompt=response.output.human_reason
                    or "Complete the requested browser step.",
                    context={
                        "url": state.current_observation.url,
                        "capability": state.current_observation.page_capability.value,
                        **shot_info,
                    },
                )
                record_event(
                    "STATE",
                    "human_intervention",
                    step=state.step_number,
                    status=state.status,
                    human_intervention=state.human_intervention,
                )
                break

            if response.type == LLMResponseType.NEEDS_REPLANNING:
                reason = (
                    response.output.replan_reason
                    or "The model requested a strategy change."
                )
                record_event(
                    "STATE",
                    "replan_triggered",
                    step=state.step_number,
                    reason=reason,
                )
                if not RecoveryManager.attempt_recovery(state, reason):
                    break
                continue

            if response.output.actions:
                for tool_call in response.output.actions[
                    : state.task.budget.max_actions_per_step
                ]:
                    if is_cancelled():
                        state.status = AgentStatus.CANCELLED
                        record_event(
                            "STATE",
                            "status_changed",
                            step=state.step_number,
                            status=state.status,
                            reason="cancelled",
                        )
                        break
                    if state.total_actions >= state.task.budget.max_actions:
                        break
                    if (
                        datetime.now(timezone.utc) - state.start_time
                    ).total_seconds() >= state.task.budget.max_time_seconds:
                        break

                    milestone = LocalPlanner.active_milestone(state)
                    milestone_id = milestone.milestone_id if milestone else ""
                    result = ToolExecutor.execute(
                        registry,
                        tool_call,
                        step_number=state.step_number,
                        milestone_id=milestone_id,
                    )
                    evidence_ids = []
                    if isinstance(result.output, dict):
                        for key in ("evidence_id", "source_evidence_id"):
                            if result.output.get(key):
                                evidence_ids.append(str(result.output[key]))

                    record = ActionRecord(
                        milestone_id=milestone_id,
                        step_number=state.step_number,
                        observation=state.current_observation,
                        llm_intent=response.output.next_goal
                        or response.output.evaluation,
                        tool_call=tool_call,
                        tool_result=result,
                        page_fingerprint=state.current_observation.page_fingerprint,
                        interaction_method=result.interaction_method,
                        evidence_ids=evidence_ids,
                        duration_ms=float(result.metadata.get("duration_ms", 0.0)),
                        ended_batch=bool(result.metadata.get("ends_batch", False)),
                    )
                    state.action_history.append(record)
                    state.total_actions += 1
                    BrowserExecutionController._sync_browser_downloads(state, registry)
                    state.artifact_paths = registry.runtime.artifacts[:]
                    message_manager.record_tool_result(
                        tool_call.tool_name,
                        str(result.output if result.success else result.error),
                    )

                    if not result.success:
                        last_semantic_failed = bool(
                            result.metadata.get("mutating", True)
                        ) or tool_call.tool_name in {
                            "focus",
                            "click",
                            "double_click",
                            "right_click",
                            "input",
                            "insert_text",
                            "select_dropdown",
                            "upload_file",
                        }
                        state.consecutive_failures += 1
                        if result.error:
                            state.errors.append(result.error)
                        warning = LoopGuard.detect_loop(
                            state.action_history, state.current_observation
                        )
                        if warning:
                            prev_warning = state.last_loop_warning
                            state.last_loop_warning = warning
                            loop_warnings += 1
                            logger.warning("Loop warning {} (on failure): {}", loop_warnings, warning)
                            record_event(
                                "STATE",
                                "loop_warning",
                                step=state.step_number,
                                count=loop_warnings,
                                warning=warning,
                            )
                            if warning != prev_warning:
                                message_manager.add("user", warning)
                        repeat_fail_count = LoopGuard.repeated_failure_count(
                            state.action_history
                        )
                        if repeat_fail_count >= 4:
                            state.status = AgentStatus.FAILED
                            state.errors.append(
                                ExecutionError(
                                    type=ErrorType.SYSTEM_ERROR,
                                    message=(
                                        f"Aborted after the same action ({tool_call.tool_name}) "
                                        f"failed {repeat_fail_count} times with identical parameters."
                                    ),
                                    is_retriable=False,
                                )
                            )
                        elif (
                            state.consecutive_failures
                            > state.task.budget.max_consecutive_failures
                        ):
                            RecoveryManager.attempt_recovery(
                                state,
                                warning or "Repeated browser tool failures.",
                            )
                        break

                    if (
                        tool_call.tool_name in {"click", "double_click", "right_click"}
                        and isinstance(result.output, dict)
                        and result.output.get("visual_action")
                    ):
                        prev_coord_click_fp = state.current_observation.page_fingerprint
                        prev_coord_click_tool = tool_call.tool_name
                    else:
                        last_semantic_failed = False

                    if tool_call.tool_name == "done":
                        try:
                            verified, reason = verify_completion(
                                state, registry.runtime.completion
                            )
                        except Exception as exc:
                            verified, reason = False, str(exc)
                        state.verification_level = assess_verification_level(
                            state, verified
                        )
                        record_event(
                            "VERIFICATION",
                            "completion_checked",
                            step=state.step_number,
                            verified=verified,
                            reason=reason,
                            verification_level=state.verification_level,
                            answer=registry.runtime.completion.get("answer", ""),
                            report_file=registry.runtime.completion.get("report_file"),
                            evidence_ids=registry.runtime.completion.get("evidence_ids", []),
                        )
                        if verified:
                            state.final_answer = BrowserExecutionController._compose_final_answer(
                                registry.runtime.completion
                            )
                            state.verified_evidence = [reason]
                            state.done_rejections = 0
                            state.status = AgentStatus.COMPLETED
                        elif not registry.runtime.completion["success"]:
                            state.status = AgentStatus.FAILED
                            state.final_answer = BrowserExecutionController._compose_final_answer(
                                registry.runtime.completion
                            )
                        else:
                            state.done_rejections += 1
                            state.consecutive_failures += 1
                            if state.done_rejections >= 4 or (
                                state.consecutive_failures
                                >= state.task.budget.max_consecutive_failures
                            ):
                                state.status = AgentStatus.FAILED
                                state.errors.append(
                                    ExecutionError(
                                        type=ErrorType.VALIDATION_ERROR,
                                        message=f"Completion rejected {state.done_rejections} times: {reason}",
                                        is_retriable=True,
                                    )
                                )
                            elif state.done_rejections == 2:
                                guidance = (
                                    f"Completion verification rejected twice ({reason}). "
                                    "Do NOT ping-pong switch_tab; use search_page(pattern=...) or "
                                    "read_page_content(section=...) for missing details and pass full UUIDs from evidence_ids."
                                )
                                message_manager.add("user", guidance)
                                RecoveryManager.attempt_recovery(state, guidance)
                            else:
                                message_manager.add(
                                    "user", "Completion verification rejected: " + reason
                                )
                        break

                    state.consecutive_failures = 0
                    warning = LoopGuard.detect_loop(
                        state.action_history, state.current_observation
                    )
                    state.last_loop_warning = warning
                    if warning:
                        loop_warnings += 1
                        logger.warning("Loop warning {}: {}", loop_warnings, warning)
                        record_event(
                            "STATE",
                            "loop_warning",
                            step=state.step_number,
                            count=loop_warnings,
                            warning=warning,
                        )
                        if loop_warnings >= 2:
                            RecoveryManager.attempt_recovery(state, warning)
                            break
                    else:
                        loop_warnings = 0
                    if result.metadata.get("ends_batch"):
                        break

                continue

            if response.output.done:
                message_manager.add(
                    "user",
                    "Use the done tool with observed evidence_ids. Completion needs verification.",
                )
                state.consecutive_failures += 1
                if (
                    state.consecutive_failures
                    >= state.task.budget.max_consecutive_failures
                ):
                    state.status = AgentStatus.FAILED
                continue

            state.consecutive_failures += 1
            if response.truncated:
                retry_prompt = (
                    "Your previous JSON response was cut off at the output token limit "
                    "and could not be parsed. Keep evaluation and memory very brief "
                    "(1-2 short sentences; do not dump full item lists into memory), "
                    "save long details or comparison tables with write_file first, "
                    "and finish with a short answer plus report_file in done."
                )
                error_message = "Model response truncated before valid JSON completed."
            elif response.parse_error:
                retry_prompt = (
                    f"Your previous response was not valid executable JSON ({response.parse_error}). "
                    "Return strictly valid JSON with a registered tool in actions, or call done with evidence_ids."
                )
                error_message = f"Invalid model response: {response.parse_error}"
            else:
                retry_prompt = (
                    "No executable action was returned. Choose a registered tool, or call done with evidence_ids."
                )
                error_message = "The model returned no action or completion signal."

            message_manager.add("user", retry_prompt)
            state.errors.append(
                ExecutionError(
                    type=ErrorType.LLM_ERROR,
                    message=error_message,
                    is_retriable=True,
                )
            )
            if state.consecutive_failures > 3:
                state.status = AgentStatus.FAILED
