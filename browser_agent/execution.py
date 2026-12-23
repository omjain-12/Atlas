import os
import re
from contextlib import ExitStack, nullcontext
from datetime import datetime, timezone
from pathlib import Path
import time
from typing import Any, Optional

from loguru import logger

from capabilities.action_ledger import ActionOutcomeStatus
from capabilities.budget import remaining_seconds
from capabilities.cancellation import is_cancelled
from capabilities.runtime_flags import flag_enabled, float_flag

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
_CONSEQUENTIAL_CLICK_RE = re.compile(
    r"\b(save|submit|create|confirm|draft|send|publish|delete|remove|apply|upload|import|post|finish)\b",
    re.IGNORECASE,
)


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
    def _sync_collection_state(
        state: BrowserAgentState, registry: Any
    ) -> None:
        collection_set = getattr(registry.runtime, "collection_set", None)
        if not collection_set or not collection_set.insertion_order:
            return
        contract = getattr(registry.runtime, "execution_contract", None) or {}
        req = list(contract.get("required_fields") or [])
        state.collection_state = collection_set.to_artifact_payload(req)
        state.coverage_summary = collection_set.to_compact_report(req)

    @staticmethod
    def _page_has_blocking_dialog(page: Any) -> bool:
        try:
            res = page.evaluate(
                """() => {
                    const nodes = document.querySelectorAll('[role="dialog"], [role="alertdialog"], dialog[open]');
                    for (const el of nodes) {
                        const r = el.getBoundingClientRect();
                        const st = window.getComputedStyle(el);
                        if (r.width > 40 && r.height > 40 && st.display !== 'none' && st.visibility !== 'hidden') {
                            return true;
                        }
                    }
                    return false;
                }"""
            )
            return res is True
        except Exception:
            return False

    @staticmethod
    def _check_batch_assumptions(
        *,
        registry: Any,
        tool_call: ToolCall,
        result: ToolResult,
        pre_batch_page: Any,
        pre_batch_url: str,
        pre_batch_has_dialog: bool,
        completed_in_batch: list[str],
    ) -> Optional[str]:
        if not flag_enabled("ATLAS_ACTION_BATCHING_ENABLED", True):
            return None
        done_summary = ", ".join(completed_in_batch)
        if (
            tool_call.tool_name in {"input", "select_dropdown"}
            and isinstance(result.output, dict)
            and result.output.get("verified") is False
        ):
            return (
                f"Batch stopped after {len(completed_in_batch)} action(s) ({done_summary}): "
                f"{tool_call.tool_name} read-back could not verify the change; remaining queued actions skipped."
            )
        try:
            active_page = registry.runtime.session.get_active_page()
        except Exception:
            return None
        if pre_batch_page is not None and active_page != pre_batch_page:
            return (
                f"Batch stopped after {len(completed_in_batch)} action(s) ({done_summary}): "
                "active tab changed; remaining queued actions skipped pending observation."
            )
        current_url = str(getattr(active_page, "url", "") or "")
        if pre_batch_url and current_url and current_url != pre_batch_url:
            return (
                f"Batch stopped after {len(completed_in_batch)} action(s) ({done_summary}): "
                f"page navigated to {current_url}; remaining queued actions skipped pending observation."
            )
        if not pre_batch_has_dialog and BrowserExecutionController._page_has_blocking_dialog(active_page):
            return (
                f"Batch stopped after {len(completed_in_batch)} action(s) ({done_summary}): "
                "unexpected dialog appeared; remaining queued actions skipped pending observation."
            )
        return None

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
    def _init_recovery_and_reconciliation(
        state: BrowserAgentState,
        registry: BrowserToolRegistry,
        message_manager: MessageManager,
    ) -> None:
        ctx = state.task.context if isinstance(state.task.context, dict) else {}
        if flag_enabled("ATLAS_PERSISTENT_RECOVERY_ENABLED", True):
            prior = ctx.get("prior_recovery_state")
            if isinstance(prior, dict) and prior:
                state.recovery_state.target_attempts = {
                    str(k): int(v) for k, v in (prior.get("target_attempts") or {}).items()
                }
                state.recovery_state.target_diagnostics = {
                    str(k): str(v) for k, v in (prior.get("target_diagnostics") or {}).items()
                }
                state.recovery_state.no_progress_streak = int(prior.get("no_progress_streak") or 0)
                state.recovery_state.no_progress_seconds = float(prior.get("no_progress_seconds") or 0.0)

        if flag_enabled("ATLAS_RECONCILE_WRITES_ENABLED", True):
            ledger = getattr(registry.runtime, "action_ledger", None)
            if ledger is not None:
                pending = ledger.pending_reconciliations()
                if pending:
                    summary = "; ".join(
                        f"{rec.tool_name} on {rec.target_url or rec.object_key or 'target'} ({rec.unresolved_condition[:120]})"
                        for rec in pending[:3]
                    )
                    message_manager.add(
                        "user",
                        "RECONCILIATION MODE: Previous mutation outcome(s) are UNCERTAIN: "
                        f"{summary}. Inspect or reopen the target object first to verify whether "
                        "the change already persisted before performing any retry.",
                    )
                state.action_outcomes = ledger.serialize()

    @staticmethod
    def _target_identity_key(tool_call: ToolCall, obs: Optional[Any]) -> str:
        args = tool_call.arguments or {}
        if "element_ref" in args and obs is not None:
            ref = args.get("element_ref")
            node = next((el for el in obs.dom_elements if el.element_ref == ref), None)
            if node is not None:
                ident = node.attributes.get("id") or node.attributes.get("name") or node.href or node.label or node.text or str(ref)
                return f"el:{obs.url}:{node.frame_id}:{node.tag_name}:{ident[:80]}"
        if "x" in args and "y" in args and obs is not None:
            return f"coord:{obs.url}:{int(round(float(args['x']) / 20.0))}:{int(round(float(args['y']) / 20.0))}"
        if "url" in args:
            return f"url:{str(args['url'])[:120]}"
        return f"tool:{obs.url if obs else ''}:{tool_call.tool_name}"

    @staticmethod
    def _diagnostic_signature(obs: Optional[Any]) -> str:
        if obs is None:
            return ""
        return f"{obs.url}|{obs.has_blocking_overlay}|{len(obs.frames)}|{len(obs.dom_elements)}|{obs.page_capability.value}"

    @staticmethod
    def _is_consequential_mutation(
        tool_call: ToolCall,
        intent: str,
        state: BrowserAgentState,
        obs: Optional[Any],
    ) -> bool:
        if tool_call.tool_name in {"upload_file", "insert_text"}:
            return True
        if tool_call.tool_name in {"click", "double_click"}:
            target_label = ""
            if obs is not None and "element_ref" in (tool_call.arguments or {}):
                ref = tool_call.arguments.get("element_ref")
                node = next((el for el in obs.dom_elements if el.element_ref == ref), None)
                if node is not None:
                    target_label = f"{node.label} {node.text}"
            return bool(_CONSEQUENTIAL_CLICK_RE.search(f"{intent} {target_label}"))
        return False

    @staticmethod
    def _mark_incomplete_mutations_uncertain(registry: Any, state: BrowserAgentState, reason: str) -> None:
        ledger = getattr(registry.runtime, "action_ledger", None)
        if ledger is None:
            return
        for rec in ledger.serialize():
            if rec.get("status") == ActionOutcomeStatus.ATTEMPTED.value:
                ledger.mark_uncertain(rec["action_id"], reason, target_url=rec.get("target_url", ""))
        state.action_outcomes = ledger.serialize()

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
        last_loop_fp: Optional[str] = None
        last_loop_ts = time.monotonic()
        no_progress_limit = float_flag("ATLAS_NO_PROGRESS_SECONDS", 25.0, 5.0)
        BrowserExecutionController._init_recovery_and_reconciliation(
            state, registry, message_manager
        )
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
            parent_rem = remaining_seconds(reserve_tail=False)
            if state.total_actions >= state.task.budget.max_actions:
                BrowserExecutionController._mark_incomplete_mutations_uncertain(
                    registry, state, "Maximum action budget reached while mutation was unconfirmed."
                )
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
            if elapsed >= state.task.budget.max_time_seconds or (parent_rem is not None and parent_rem <= 0.5):
                BrowserExecutionController._mark_incomplete_mutations_uncertain(
                    registry, state, "Task time budget reached while mutation was unconfirmed."
                )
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

            after_mut = bool(
                state.action_history
                and state.action_history[-1].tool_result.metadata.get("mutating")
            )
            try:
                state.current_observation = obs_manager.observe(after_mutation=after_mut)
            except TypeError:
                state.current_observation = obs_manager.observe()
            registry.bind(state.current_observation)
            BrowserExecutionController._sync_browser_downloads(state, registry)
            now_mono = time.monotonic()
            curr_fp = state.current_observation.page_fingerprint
            if last_loop_fp is not None and state.action_history:
                if curr_fp == last_loop_fp and not state.action_history[-1].tool_result.success:
                    state.recovery_state.no_progress_streak += 1
                    state.recovery_state.no_progress_seconds += max(0.0, now_mono - last_loop_ts)
                elif curr_fp != last_loop_fp:
                    state.recovery_state.no_progress_streak = 0
                    state.recovery_state.no_progress_seconds = 0.0
            last_loop_fp = curr_fp
            last_loop_ts = now_mono

            if (
                flag_enabled("ATLAS_PERSISTENT_RECOVERY_ENABLED", True)
                and state.recovery_state.no_progress_streak >= 3
                and state.recovery_state.no_progress_seconds >= no_progress_limit
            ):
                state.status = AgentStatus.FAILED
                state.errors.append(
                    ExecutionError(
                        type=ErrorType.SYSTEM_ERROR,
                        message=(
                            f"Stopped after {state.recovery_state.no_progress_seconds:.1f}s "
                            "with no progress on current target."
                        ),
                        is_retriable=False,
                    )
                )
                break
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
                batch_actions = response.output.actions[
                    : state.task.budget.max_actions_per_step
                ]
                pre_batch_page = None
                pre_batch_url = state.current_observation.url if state.current_observation else ""
                pre_batch_has_dialog = bool(
                    getattr(state.current_observation, "active_dialog", None)
                )
                try:
                    pre_batch_page = registry.runtime.session.get_active_page()
                    if getattr(pre_batch_page, "url", None):
                        pre_batch_url = pre_batch_page.url
                except Exception:
                    pre_batch_page = None
                completed_in_batch: list[str] = []

                for action_idx, tool_call in enumerate(batch_actions):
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
                    intent_text = response.output.next_goal or response.output.evaluation
                    ledger = getattr(registry.runtime, "action_ledger", None)
                    active_action_id: Optional[str] = None
                    is_conseq = (
                        flag_enabled("ATLAS_RECONCILE_WRITES_ENABLED", True)
                        and ledger is not None
                        and BrowserExecutionController._is_consequential_mutation(
                            tool_call, intent_text, state, state.current_observation
                        )
                    )
                    if is_conseq and ledger is not None:
                        ctx_dict = state.task.context if isinstance(state.task.context, dict) else {}
                        action_rec = ledger.prepare(
                            step_id=str(state.step_number),
                            operation_key=str(ctx_dict.get("operation_key") or ""),
                            tool_name=tool_call.tool_name,
                            object_key=state.current_observation.url,
                            target_url=state.current_observation.url,
                            starting_state={"page_fingerprint": state.current_observation.page_fingerprint},
                            intended_change={"intent": intent_text, "arguments": tool_call.arguments},
                        )
                        active_action_id = action_rec.action_id
                        ledger.mark_attempted(active_action_id)

                    result = ToolExecutor.execute(
                        registry,
                        tool_call,
                        step_number=state.step_number,
                        milestone_id=milestone_id,
                    )
                    if is_conseq and ledger is not None and active_action_id is not None:
                        if result.success and result.verification_level == VerificationLevel.VERIFIED:
                            ledger.mark_confirmed(active_action_id, evidence=str(result.output)[:240])
                        elif not result.success:
                            err_text = result.error.message if result.error else "Mutation failed"
                            if "timeout" in err_text.lower() or "timed out" in err_text.lower():
                                ledger.mark_uncertain(
                                    active_action_id,
                                    err_text[:240],
                                    target_url=state.current_observation.url,
                                )
                            else:
                                ledger.reconcile(active_action_id, present=False, evidence=err_text[:240])
                        state.action_outcomes = ledger.serialize()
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
                    completed_in_batch.append(tool_call.tool_name)
                    BrowserExecutionController._sync_browser_downloads(state, registry)
                    BrowserExecutionController._sync_collection_state(state, registry)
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
                        elif flag_enabled("ATLAS_PERSISTENT_RECOVERY_ENABLED", True):
                            t_key = BrowserExecutionController._target_identity_key(
                                tool_call, state.current_observation
                            )
                            diag_sig = BrowserExecutionController._diagnostic_signature(
                                state.current_observation
                            )
                            prev_diag = state.recovery_state.target_diagnostics.get(t_key)
                            attempts = state.recovery_state.target_attempts.get(t_key, 0) + 1
                            state.recovery_state.target_attempts[t_key] = attempts
                            state.recovery_state.target_diagnostics[t_key] = diag_sig
                            if attempts >= 4 and prev_diag == diag_sig:
                                state.status = AgentStatus.FAILED
                                state.errors.append(
                                    ExecutionError(
                                        type=ErrorType.SYSTEM_ERROR,
                                        message=(
                                            f"Target recovery budget exhausted ({attempts} attempts without new diagnostic information) "
                                            f"for {t_key}."
                                        ),
                                        is_retriable=False,
                                    )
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
                            ledger = getattr(registry.runtime, "action_ledger", None)
                            if ledger is not None:
                                for rec in ledger.serialize():
                                    if rec.get("status") == ActionOutcomeStatus.ATTEMPTED.value:
                                        ledger.mark_confirmed(rec["action_id"], evidence=reason[:240])
                                state.action_outcomes = ledger.serialize()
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
                    if not flag_enabled("ATLAS_ACTION_BATCHING_ENABLED", True) and tool_call.tool_name in {
                        "input",
                        "select_dropdown",
                    }:
                        break
                    if result.metadata.get("ends_batch"):
                        break
                    if action_idx + 1 < len(batch_actions) and tool_call.tool_name != "done":
                        batch_stop_reason = BrowserExecutionController._check_batch_assumptions(
                            registry=registry,
                            tool_call=tool_call,
                            result=result,
                            pre_batch_page=pre_batch_page,
                            pre_batch_url=pre_batch_url,
                            pre_batch_has_dialog=pre_batch_has_dialog,
                            completed_in_batch=completed_in_batch,
                        )
                        if batch_stop_reason:
                            message_manager.add("user", batch_stop_reason)
                            record_event(
                                "STATE",
                                "batch_stopped_early",
                                step=state.step_number,
                                reason=batch_stop_reason,
                                completed=completed_in_batch,
                            )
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
