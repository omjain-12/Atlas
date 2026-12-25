from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
import contextvars
from datetime import datetime, timezone
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, Optional

from capabilities.action_ledger import ActionOutcomeLedger, ActionOutcomeStatus
from capabilities.budget import (
    bind_budget,
    compute_reserved_tail,
    extend_active_deadline,
    get_budget,
    remaining_seconds,
)
from capabilities.cancellation import RunCancelledError, is_cancelled
from capabilities.runtime_flags import flag_enabled, int_flag
from memory.retention import bind_retention_context, should_suppress_trace_persistence

from .agent_state import (
    AgentState,
    AgentStatus,
    AgentType,
    HumanDecision,
    HumanDecisionAction,
    HumanInterventionKind,
    HumanInterventionRequest,
    MessageIntent,
    TaskStep,
    TaskStepStatus,
    UserMessage,
    WorkerReport,
)
from .artifact_evidence import authorize_objective_sources, register_artifacts
from .data_contract import validate_downstream_records
from .context import MainContextManager
from .llm import MainLLMEngine, MainLLMResponseType
from .planner import MainPlanner
from .run_storage import ExecutionStatus, RunStorage
from .task_interpreter import TaskInterpreter
from .tracer import ensure_session_run_dir, record_event, trace_session, worker_step_context
from .verification import MainVerifier
from .worker_adapter import WorkerAdapter

HumanHandler = Callable[[HumanInterventionRequest], Any]


class MainExecutionController:

    MAX_ITERATIONS = 200

    @staticmethod
    def run(
        state: AgentState,
        browser_agent=None,
        desktop_agent=None,
        human_handler: Optional[HumanHandler] = None,
    ) -> None:
        suppress_disk = should_suppress_trace_persistence(getattr(state, "retention_context", None))
        if suppress_disk:
            run_dir = None
        elif not state.run_dir:
            run_dir = ensure_session_run_dir(state.session_id)
            state.run_dir = str(run_dir)
        else:
            run_dir = Path(state.run_dir)
            run_dir.mkdir(parents=True, exist_ok=True)

        use_own_trace = state.trace_path is None and not suppress_disk
        cm = trace_session(state.session_id, run_dir=run_dir) if use_own_trace else nullcontext(None)
        ret_cm = bind_retention_context(getattr(state, "retention_context", None))
        remaining_active = max(1.0, float(state.max_time_seconds) - state.active_elapsed_seconds())
        reserved_tail = (
            compute_reserved_tail(float(state.max_time_seconds))
            if flag_enabled("ATLAS_EXEC_CONTRACT_ENABLED", True)
            else 0.0
        )
        with ret_cm, cm as recorder, bind_budget(
            time.monotonic() + remaining_active,
            reserved_tail_seconds=reserved_tail,
        ):
            if recorder is not None and recorder.path is not None:
                state.trace_path = str(recorder.path)
            authorize_objective_sources(state)
            MainExecutionController._run_loop(
                state,
                browser_agent=browser_agent,
                desktop_agent=desktop_agent,
                human_handler=human_handler,
            )

    @staticmethod
    def _run_loop(
        state: AgentState,
        browser_agent=None,
        desktop_agent=None,
        human_handler: Optional[HumanHandler] = None,
    ) -> None:
        state_lock = threading.Lock()
        # This budget counts meaningful orchestration actions, not scheduler
        # wake-ups while a worker is still running.
        orchestration_steps = 0

        def note_orchestration_step() -> None:
            nonlocal orchestration_steps
            orchestration_steps += 1

        pool = ThreadPoolExecutor(max_workers=4)
        in_flight: Dict[Future, tuple[TaskStep, int, int]] = {}
        cancelled_exit = False
        deadline_exit = False
        try:
            while True:
                if is_cancelled():
                    cancelled_exit = True
                    MainExecutionController._mark_cancelled(state)
                    break

                # Check after a meaningful action has completed. This lets an
                # in-flight worker report and lets a terminal plan enter final
                # verification even when the last counted action reached the
                # boundary.
                budget_exhausted = orchestration_steps > MainExecutionController.MAX_ITERATIONS
                can_finish_or_wait = (
                    bool(in_flight)
                    or state.status == AgentStatus.WAITING_FOR_HUMAN
                    or state.status == AgentStatus.VERIFYING
                    or (
                        state.status == AgentStatus.DELEGATING
                        and not in_flight
                        and MainPlanner.all_steps_terminal(state)
                    )
                )
                if budget_exhausted and not can_finish_or_wait:
                    MainExecutionController._drain_futures(in_flight, state, state_lock)
                    state.status = AgentStatus.FAILED
                    state.errors.append("MainAgent exceeded maximum orchestration steps.")
                    break

                elapsed = state.active_elapsed_seconds()
                effective_max_time = MainExecutionController._effective_max_time_seconds(
                    state, in_flight
                )
                if elapsed > effective_max_time:
                    remaining = MainExecutionController._drain_futures(
                        in_flight, state, state_lock, timeout=0.5
                    )
                    state.status = AgentStatus.FAILED
                    state.errors.append("MainAgent exceeded time budget.")
                    if remaining:
                        state.errors.append(f"{remaining} in-flight worker(s) continued after the deadline.")
                        deadline_exit = True
                    break

                if state.status == AgentStatus.IDLE:
                    state.status = AgentStatus.PLANNING
                    note_orchestration_step()

                elif state.status == AgentStatus.PLANNING:
                    if state.plan:
                        plan_errors = MainPlanner.validate_plan(state.plan)
                        if plan_errors:
                            state.errors.append("Invalid execution plan: " + "; ".join(plan_errors))
                            record_event("PLANNING", "plan_rejected", errors=plan_errors)
                            state.status = AgentStatus.FAILED
                            note_orchestration_step()
                        else:
                            MainExecutionController._activate_plan(state)
                            state.status = AgentStatus.DELEGATING
                            note_orchestration_step()
                    else:
                        state.plan = MainPlanner.create_plan(state)
                        note_orchestration_step()
                        if state.pending_human_request is not None:
                            state.status = AgentStatus.WAITING_FOR_HUMAN
                        elif not state.plan:
                            state.status = AgentStatus.FAILED
                        else:
                            MainExecutionController._activate_plan(state)
                            state.status = AgentStatus.DELEGATING

                elif state.status == AgentStatus.DELEGATING:
                    if MainPlanner.all_steps_terminal(state) and not in_flight:
                        if MainPlanner.has_failed_steps(state):
                            state.status = AgentStatus.ERROR_RECOVERY
                            note_orchestration_step()
                        elif (
                            any(s.status == TaskStepStatus.CANCELLED for s in state.plan)
                            and not any(s.status == TaskStepStatus.COMPLETED for s in state.plan)
                        ):
                            state.status = AgentStatus.CANCELLED
                            note_orchestration_step()
                        else:
                            state.status = AgentStatus.VERIFYING
                            note_orchestration_step()
                        continue

                    ready_steps = MainPlanner.get_ready_steps(state)

                    # Pre-execution human approval gate
                    gate_step = next(
                        (
                            s for s in ready_steps
                            if s.requires_human_approval and not s.human_approvals
                        ),
                        None,
                    )
                    if gate_step is not None:
                        MainExecutionController._drain_futures(in_flight, state, state_lock)
                        if state.status != AgentStatus.DELEGATING:
                            continue
                        state.pending_human_request = HumanInterventionRequest(
                            step_id=gate_step.id,
                            source_agent=gate_step.agent_type,
                            kind=HumanInterventionKind.APPROVAL,
                            reason=gate_step.approval_prompt or f"Approval required for step: {gate_step.description}",
                            prompt=gate_step.approval_prompt or f"Approve executing step '{gate_step.description}'?",
                            context={"step_id": gate_step.id, "agent_type": gate_step.agent_type.value},
                            options=["Approve", "Deny", "Modify", "Cancel"],
                        )
                        state.human_intervention_reason = state.pending_human_request.prompt
                        state.status = AgentStatus.WAITING_FOR_HUMAN
                        record_event("HITL", "approval_requested", request=state.pending_human_request)
                        note_orchestration_step()
                        continue

                    dispatched_any = False
                    for step in ready_steps:
                        if is_cancelled():
                            cancelled_exit = True
                            MainExecutionController._mark_cancelled(state)
                            break
                        effective_max_time = MainExecutionController._effective_max_time_seconds(
                            state, in_flight
                        )
                        remaining_time = effective_max_time - state.active_elapsed_seconds()
                        tail_reserve = (
                            compute_reserved_tail(float(state.max_time_seconds))
                            if flag_enabled("ATLAS_EXEC_CONTRACT_ENABLED", True)
                            else 0.0
                        )
                        if effective_max_time > float(state.max_time_seconds):
                            min_step_margin = 5.0
                        elif float(state.max_time_seconds) <= 30.0:
                            min_step_margin = min(5.0, float(state.max_time_seconds) * 0.25)
                        else:
                            min_step_margin = max(20.0, tail_reserve)
                        if remaining_time < min_step_margin:
                            remaining = MainExecutionController._drain_futures(
                                in_flight, state, state_lock, timeout=0.5
                            )
                            state.status = AgentStatus.FAILED
                            state.errors.append("MainAgent exceeded time budget.")
                            if remaining:
                                state.errors.append(f"{remaining} in-flight worker(s) continued after the deadline.")
                                deadline_exit = True
                            break
                        if not MainExecutionController._can_acquire_locks(step, state):
                            continue
                        MainExecutionController._acquire_locks(step, state)
                        step.status = TaskStepStatus.RUNNING
                        step.plan_generation = state.plan_generation
                        step.attempt_id += 1
                        dispatch_generation = state.plan_generation
                        dispatch_attempt = step.attempt_id
                        description = MainExecutionController._inject_artifacts(
                            step.description, state.artifact_registry
                        )
                        WorkerAdapter.prepare_step_grants(step, state, dispatch_attempt)
                        try:
                            WorkerAdapter.prepare_step_memory_grant(step, state)
                            WorkerAdapter.revalidate_step_memory_grant(
                                step,
                                state,
                                operation="dispatch",
                                target_account=step.target_account,
                                target_origin=step.target_origin,
                            )
                        except Exception as grant_exc:
                            MainExecutionController._release_locks(step, state)
                            WorkerAdapter.release_step_grants(step, state)
                            step.status = TaskStepStatus.FAILED
                            step.retry_count += 1
                            step.result_summary = f"Memory grant validation failed before dispatch: {grant_exc}"
                            step.worker_report = WorkerReport(
                                status="FAILED",
                                objective_achieved=False,
                                summary=step.result_summary,
                                errors=[str(grant_exc)],
                                retriable=False,
                            )
                            record_event(
                                "SCHEDULER",
                                "step_memory_grant_denied",
                                step_id=step.id,
                                error=str(grant_exc),
                            )
                            WorkerAdapter.refresh_memory_bundle(state)
                            state.status = AgentStatus.ERROR_RECOVERY
                            note_orchestration_step()
                            break
                        prepared_kwargs = MainExecutionController._prepare_worker_kwargs(
                            step, description, browser_agent, desktop_agent, state
                        )
                        # Final immediate check right before worker submission (zero TOCTOU gap).
                        try:
                            WorkerAdapter.revalidate_step_memory_grant(
                                step,
                                state,
                                operation="pre_submit",
                                target_account=step.target_account,
                                target_origin=step.target_origin,
                            )
                        except Exception as grant_exc:
                            MainExecutionController._release_locks(step, state)
                            WorkerAdapter.release_step_grants(step, state)
                            step.status = TaskStepStatus.FAILED
                            step.retry_count += 1
                            step.result_summary = f"Memory grant revoked immediately before submit: {grant_exc}"
                            step.worker_report = WorkerReport(
                                status="FAILED",
                                objective_achieved=False,
                                summary=step.result_summary,
                                errors=[str(grant_exc)],
                                retriable=False,
                            )
                            record_event(
                                "SCHEDULER",
                                "step_memory_grant_denied",
                                step_id=step.id,
                                error=str(grant_exc),
                            )
                            WorkerAdapter.refresh_memory_bundle(state)
                            state.status = AgentStatus.ERROR_RECOVERY
                            note_orchestration_step()
                            break
                        record_event(
                            "SCHEDULER",
                            "step_dispatched",
                            step_id=step.id,
                            agent_type=step.agent_type,
                            description=description,
                            task={
                                "objective": description,
                                "instructions": (
                                    prepared_kwargs.get("instructions")
                                    if prepared_kwargs and "instructions" in prepared_kwargs
                                    else list(step.instructions)
                                ),
                                "constraints": (
                                    prepared_kwargs.get("constraints")
                                    if prepared_kwargs and "constraints" in prepared_kwargs
                                    else list(step.constraints)
                                ),
                                "expected_outcome": (
                                    prepared_kwargs.get("expected_outcome")
                                    if prepared_kwargs and "expected_outcome" in prepared_kwargs
                                    else (step.expected_outcome or description)
                                ),
                                "dependencies": list(step.dependencies),
                                "requires_gui": step.requires_gui,
                                "attempt": dispatch_attempt,
                                "plan_generation": dispatch_generation,
                            },
                            worker_kwargs=prepared_kwargs,
                        )
                        ctx = contextvars.copy_context()
                        future = pool.submit(
                            ctx.run,
                            MainExecutionController._dispatch_step,
                            step,
                            description,
                            browser_agent,
                            desktop_agent,
                            state,
                            prepared_kwargs,
                        )
                        in_flight[future] = (step, dispatch_generation, dispatch_attempt)
                        dispatched_any = True
                        note_orchestration_step()

                    if state.status != AgentStatus.DELEGATING:
                        continue

                    if in_flight:
                        done_futures, _ = wait(
                            list(in_flight.keys()),
                            timeout=0.5,
                            return_when=FIRST_COMPLETED,
                        )
                        if is_cancelled():
                            cancelled_exit = True
                            MainExecutionController._mark_cancelled(state)
                            break
                        if not done_futures:
                            continue
                        for fut in done_futures:
                            step, dispatch_generation, dispatch_attempt = in_flight.pop(fut)
                            note_orchestration_step()
                            with state_lock:
                                MainExecutionController._release_locks(step, state)
                                report = fut.result()
                                grant_invalid_exc = None
                                if step.memory_grant_id and getattr(state, "memory_service", None) is not None:
                                    try:
                                        WorkerAdapter.revalidate_step_memory_grant(
                                            step,
                                            state,
                                            operation="post_worker",
                                            target_account=step.target_account,
                                            target_origin=step.target_origin,
                                        )
                                    except Exception as exc:
                                        grant_invalid_exc = exc
                                if (
                                    dispatch_generation != state.plan_generation
                                    or step.plan_generation != dispatch_generation
                                    or step.attempt_id != dispatch_attempt
                                    or step not in state.plan
                                    or grant_invalid_exc is not None
                                ):
                                    if grant_invalid_exc is None:
                                        register_artifacts(
                                            state,
                                            step,
                                            report.artifacts,
                                            execution_status=report.status,
                                            is_active_attempt=False,
                                            attempt=dispatch_attempt,
                                            plan_generation=dispatch_generation,
                                        )
                                    WorkerAdapter.release_step_grants(step, state)
                                    state.obsolete_reports.append({
                                        "step_id": step.id,
                                        "plan_generation": dispatch_generation,
                                        "attempt_id": dispatch_attempt,
                                        "status": report.status,
                                        "summary": (
                                            "Invalidated by memory control/revocation."
                                            if grant_invalid_exc is not None
                                            else report.summary
                                        ),
                                    })
                                    record_event(
                                        "WORKER",
                                        "worker_report_invalidated"
                                        if grant_invalid_exc is not None
                                        else "worker_report_obsolete",
                                        step_id=step.id,
                                        plan_generation=dispatch_generation,
                                        attempt_id=dispatch_attempt,
                                    )
                                    if grant_invalid_exc is not None:
                                        step.status = TaskStepStatus.FAILED
                                        step.retry_count += 1
                                        step.result_summary = "Step invalidated by memory update or deletion."
                                        step.worker_report = WorkerReport(
                                            status="FAILED",
                                            objective_achieved=False,
                                            summary=step.result_summary,
                                            errors=[str(grant_invalid_exc)],
                                            retriable=False,
                                        )
                                        WorkerAdapter.refresh_memory_bundle(state)
                                        state.status = AgentStatus.ERROR_RECOVERY
                                    continue
                                MainExecutionController._evaluate_result(step, report, state)
                            if state.status != AgentStatus.DELEGATING:
                                MainExecutionController._drain_futures(in_flight, state, state_lock)
                                break
                        continue

                    if not dispatched_any:
                        waiting_step = next(
                            (s for s in state.plan if s.status == TaskStepStatus.WAITING_FOR_HUMAN),
                            None,
                        )
                        if waiting_step is not None:
                            state.status = AgentStatus.WAITING_FOR_HUMAN
                        else:
                            pending = [
                                f"{s.id}:{s.status.value} deps={','.join(s.dependencies) or '-'}"
                                for s in state.plan
                                if s.status not in {
                                    TaskStepStatus.COMPLETED,
                                    TaskStepStatus.FAILED,
                                    TaskStepStatus.SKIPPED,
                                    TaskStepStatus.CANCELLED,
                                    TaskStepStatus.BLOCKED,
                                }
                            ]
                            reason = "Scheduler stalled: no executable steps remain for the incomplete plan."
                            state.errors.append(reason + (" " + "; ".join(pending) if pending else ""))
                            record_event("SCHEDULER", "stalled", pending_steps=pending)
                            state.status = AgentStatus.FAILED
                            note_orchestration_step()

                elif state.status == AgentStatus.EVALUATING:
                    state.status = AgentStatus.DELEGATING
                    note_orchestration_step()

                elif state.status == AgentStatus.ERROR_RECOVERY:
                    MainExecutionController._handle_error_recovery(state)
                    note_orchestration_step()

                elif state.status == AgentStatus.WAITING_FOR_HUMAN:
                    if state.pending_human_request is not None and state.human_wait_started_at is None:
                        state.human_wait_started_at = datetime.now(timezone.utc)
                    if human_handler is None or state.pending_human_request is None:
                        break
                    if not MainExecutionController._resolve_human_inline(state, human_handler):
                        break
                    note_orchestration_step()

                elif state.status == AgentStatus.VERIFYING:
                    note_orchestration_step()
                    MainVerifier.verify(state)
                    if state.status in {
                        AgentStatus.COMPLETED,
                        AgentStatus.FAILED,
                        AgentStatus.CANCELLED,
                    }:
                        break

                elif state.status in {
                    AgentStatus.COMPLETED,
                    AgentStatus.FAILED,
                    AgentStatus.CANCELLED,
                }:
                    break

                else:
                    state.status = AgentStatus.FAILED
                    break
        except RunCancelledError:
            cancelled_exit = True
            MainExecutionController._mark_cancelled(state)
            raise
        finally:
            if cancelled_exit or deadline_exit:
                for fut in list(in_flight.keys()):
                    fut.cancel()
                pool.shutdown(wait=False, cancel_futures=True)
            else:
                pool.shutdown(wait=True)

    @staticmethod
    def _mark_cancelled(state: AgentState) -> None:
        state.status = AgentStatus.CANCELLED
        state.pending_human_request = None
        for step in state.plan:
            if step.status in {TaskStepStatus.PENDING, TaskStepStatus.RUNNING}:
                step.status = TaskStepStatus.CANCELLED
                step.result_summary = step.result_summary or "Cancelled by user."
        record_event("STATE", "run_cancelled", reason="Cancelled by user.")

    @staticmethod
    def _activate_plan(state: AgentState) -> None:
        state.plan_generation += 1
        for step in state.plan:
            if step.status not in {TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED}:
                step.plan_generation = state.plan_generation

    @staticmethod
    def _drain_futures(
        in_flight: Dict[Future, tuple[TaskStep, int, int]],
        state: AgentState,
        state_lock: threading.Lock,
        timeout: Optional[float] = None,
    ) -> int:
        if not in_flight:
            return 0
        done_futures, pending_futures = wait(list(in_flight.keys()), timeout=timeout)
        for fut in done_futures:
            step, dispatch_generation, dispatch_attempt = in_flight.pop(fut)
            with state_lock:
                MainExecutionController._release_locks(step, state)
                report = fut.result()
                if (
                    dispatch_generation != state.plan_generation
                    or step.plan_generation != dispatch_generation
                    or step.attempt_id != dispatch_attempt
                    or step not in state.plan
                ):
                    register_artifacts(
                        state,
                        step,
                        report.artifacts,
                        execution_status=report.status,
                        is_active_attempt=False,
                        attempt=dispatch_attempt,
                        plan_generation=dispatch_generation,
                    )
                    WorkerAdapter.release_step_grants(step, state)
                    state.obsolete_reports.append({
                        "step_id": step.id,
                        "plan_generation": dispatch_generation,
                        "attempt_id": dispatch_attempt,
                        "status": report.status,
                        "summary": report.summary,
                    })
                    record_event(
                        "WORKER",
                        "worker_report_obsolete",
                        step_id=step.id,
                        plan_generation=dispatch_generation,
                        attempt_id=dispatch_attempt,
                    )
                    continue
                MainExecutionController._evaluate_result(step, report, state)
        return len(pending_futures)

    @staticmethod
    def _effective_max_time_seconds(
        state: AgentState, in_flight: Dict[Future, TaskStep]
    ) -> float:
        """Grant +90s finish grace when only fast non-GUI local synthesis/save steps remain."""
        has_completed = any(s.status == TaskStepStatus.COMPLETED for s in state.plan)
        if not has_completed or in_flight:
            return float(state.max_time_seconds)
        remaining = [s for s in state.plan if s.status == TaskStepStatus.PENDING]
        if all(
            s.agent_type == AgentType.MAIN
            or (s.agent_type == AgentType.DESKTOP and not s.requires_gui)
            for s in remaining
        ):
            return float(state.max_time_seconds) + 90.0
        return float(state.max_time_seconds)

    @staticmethod
    def _is_concurrent_read_browser_step(step: TaskStep) -> bool:
        if not flag_enabled("ATLAS_CONCURRENT_READS_ENABLED", True):
            return False
        if int_flag("ATLAS_MAX_CONCURRENT_READS", 2, minimum=1) < 2:
            return False
        if step.agent_type != AgentType.BROWSER or step.requires_gui or step.requires_human_approval or step.dependencies:
            return False
        if step.contract is None or step.contract.mutating_operations:
            return False
        raw_scope = step.contract.target_scope
        scope = (
            raw_scope
            if isinstance(raw_scope, str)
            else " ".join(f"{k}:{v}" for k, v in (raw_scope or {}).items())
        ).casefold()
        desc = (step.description or "").casefold()
        auth_markers = ("account", "signed-in", "signed in", "login", "gmail", "calendar", "google docs", "google sheets")
        return not any(tok in scope or tok in desc for tok in auth_markers)

    @staticmethod
    def _has_concurrent_read_peers(step: TaskStep, state: AgentState) -> bool:
        if state.active_browser_readers:
            return True
        peers = [
            s
            for s in state.plan
            if s.id != step.id
            and s.status in {TaskStepStatus.PENDING, TaskStepStatus.RUNNING}
            and MainExecutionController._is_concurrent_read_browser_step(s)
        ]
        return bool(peers)

    @staticmethod
    def _can_acquire_locks(step: TaskStep, state: AgentState) -> bool:
        is_concurrent_read = (
            MainExecutionController._is_concurrent_read_browser_step(step)
            and MainExecutionController._has_concurrent_read_peers(step, state)
        )
        if is_concurrent_read:
            if state.browser_locked_by is not None:
                return False
            max_reads = int_flag("ATLAS_MAX_CONCURRENT_READS", 2, minimum=1)
            return len(state.active_browser_readers) < max_reads
        if step.requires_gui and state.gui_locked_by is not None:
            return False
        if step.agent_type == AgentType.BROWSER:
            if state.browser_locked_by is not None or state.active_browser_readers:
                return False
        if step.agent_type == AgentType.DESKTOP and state.desktop_locked_by is not None:
            return False
        return True

    @staticmethod
    def _acquire_locks(step: TaskStep, state: AgentState) -> None:
        is_concurrent_read = (
            MainExecutionController._is_concurrent_read_browser_step(step)
            and MainExecutionController._has_concurrent_read_peers(step, state)
        )
        if is_concurrent_read:
            if step.id not in state.active_browser_readers:
                state.active_browser_readers.append(step.id)
            return
        if step.requires_gui:
            state.gui_locked_by = step.id
        if step.agent_type == AgentType.BROWSER:
            state.browser_locked_by = step.id
        elif step.agent_type == AgentType.DESKTOP:
            state.desktop_locked_by = step.id

    @staticmethod
    def _release_locks(step: TaskStep, state: AgentState) -> None:
        if state.gui_locked_by == step.id:
            state.gui_locked_by = None
        if step.id in state.active_browser_readers:
            state.active_browser_readers.remove(step.id)
        if state.browser_locked_by == step.id:
            state.browser_locked_by = None
        if state.desktop_locked_by == step.id:
            state.desktop_locked_by = None

    @staticmethod
    def _prepare_worker_kwargs(
        step: TaskStep,
        description: str,
        browser_agent,
        desktop_agent,
        state: AgentState,
    ) -> Optional[Dict[str, Any]]:
        if step.agent_type == AgentType.BROWSER and browser_agent is not None:
            return WorkerAdapter.build_task_kwargs(step, description, state, browser_agent)
        if step.agent_type == AgentType.DESKTOP and desktop_agent is not None:
            return WorkerAdapter.build_task_kwargs(step, description, state, desktop_agent)
        return None

    @staticmethod
    def _dispatch_step(
        step: TaskStep,
        description: str,
        browser_agent,
        desktop_agent,
        state: AgentState,
        prepared_kwargs: Optional[Dict[str, Any]] = None,
    ) -> WorkerReport:
        try:
            with worker_step_context(state.session_id, step.id, step.agent_type.value, description[:140]):
                record_event(
                    "WORKER",
                    "worker_started",
                    step_id=step.id,
                    agent_type=step.agent_type,
                    description=description,
                    attempt=step.retry_count + 1,
                    requires_gui=step.requires_gui,
                )
                return MainExecutionController._dispatch_step_inner(
                    step,
                    description,
                    browser_agent,
                    desktop_agent,
                    state,
                    prepared_kwargs=prepared_kwargs,
                )
        except Exception as exc:
            return WorkerReport(
                status="FAILED",
                objective_achieved=False,
                summary=f"Execution error: {exc}",
                errors=[f"{type(exc).__name__}: {exc}"],
                retriable=True,
            )

    @staticmethod
    def _dispatch_step_inner(
        step: TaskStep,
        description: str,
        browser_agent,
        desktop_agent,
        state: AgentState,
        prepared_kwargs: Optional[Dict[str, Any]] = None,
    ) -> WorkerReport:
        if step.agent_type == AgentType.BROWSER:
            if browser_agent is None:
                return WorkerReport(
                    status="FAILED",
                    objective_achieved=False,
                    summary="Browser agent not available.",
                    errors=["CONFIGURATION_ERROR: BrowserAgent is not configured."],
                    retriable=False,
                )
            kwargs = (
                prepared_kwargs
                if prepared_kwargs is not None
                else WorkerAdapter.build_task_kwargs(step, description, state, browser_agent)
            )
            result = browser_agent.execute_task(description, **kwargs)
            report = WorkerAdapter.extract_report(step, result)
            return WorkerAdapter.persist_browser_result(state, step, report)

        if step.agent_type == AgentType.DESKTOP:
            if desktop_agent is None:
                return WorkerReport(
                    status="FAILED",
                    objective_achieved=False,
                    summary="Desktop agent not available.",
                    errors=["CONFIGURATION_ERROR: DesktopAgent is not configured."],
                    retriable=False,
                )
            kwargs = (
                prepared_kwargs
                if prepared_kwargs is not None
                else WorkerAdapter.build_task_kwargs(step, description, state, desktop_agent)
            )
            result = desktop_agent.execute_task(description, **kwargs)
            return WorkerAdapter.extract_report(step, result)

        if step.agent_type == AgentType.MAIN:
            return MainExecutionController._execute_main_step(step, description, state)

        return WorkerReport(
            status="FAILED",
            objective_achieved=False,
            summary=f"Unknown agent type: {step.agent_type}",
            errors=[f"UNKNOWN_AGENT: {step.agent_type}"],
            retriable=False,
        )

    @staticmethod
    def _execute_main_step(step: TaskStep, description: str, state: AgentState) -> WorkerReport:
        if step.memory_grant_id:
            WorkerAdapter.revalidate_step_memory_grant(step, state, operation="main_step")
        upstream_data = WorkerAdapter._build_upstream_handoff(step, state)
        retrieved_memory_inputs = WorkerAdapter.build_retrieved_memory_inputs_for_step(step, state)
        if upstream_data.startswith("INSUFFICIENT_UPSTREAM_DATA:") and not retrieved_memory_inputs:
            return WorkerReport(status="FAILED", objective_achieved=False,
                                summary="MAIN step needs a scoped upstream extraction.",
                                errors=[upstream_data.split("\n", 1)[0]], retriable=False)
        prompt = MainContextManager.build_synthesis_prompt(
            state, step, upstream_data, retrieved_memory_inputs=retrieved_memory_inputs
        )
        response = MainLLMEngine.decide(
            prompt,
            MainLLMResponseType.SYNTHESIS,
            role="execution",
            token_usage=state.token_usage,
        )
        if response.is_error() or not response.data:
            return WorkerReport(
                status="FAILED",
                objective_achieved=False,
                summary=f"Reasoning step failed: {response.reason or 'LLM error'}",
                errors=[response.reason or "MAIN synthesis failed"],
                retriable=True,
            )

        content = str(response.data.get("content") or "").strip()
        summary = str(response.data.get("summary") or content[:500]).strip()
        if content.upper().startswith("INSUFFICIENT_UPSTREAM_DATA:"):
            return WorkerReport(
                status="FAILED",
                objective_achieved=False,
                summary=content,
                errors=[content],
                retriable=True,
            )
        artifacts: Dict[str, str] = {}
        deliverables: Dict[str, str] = {}
        if content:
            run_dir = Path(state.run_dir) if state.run_dir else ensure_session_run_dir(state.session_id)
            out_dir = run_dir / "handoffs"
            out_dir.mkdir(parents=True, exist_ok=True)
            out_file = out_dir / f"{step.id}_synthesis.md"
            out_file.write_text(content, encoding="utf-8")
            artifacts[f"{step.id}:synthesis"] = str(out_file)
            deliverables[out_file.name] = content[:24000]

        return WorkerReport(
            status="COMPLETED",
            objective_achieved=True,
            verification_level="verified",
            summary=summary,
            answer=content,
            artifacts=artifacts,
            deliverable_contents=deliverables,
        )

    @staticmethod
    def _ingest_worker_metadata(step: TaskStep, report: WorkerReport, state: AgentState) -> tuple[bool, bool]:
        """Persist action outcomes and recovery budgets from worker reports across retries."""
        operation_key = step.operation_key or f"{step.agent_type.value}:{step.description.casefold()}"
        step.operation_key = operation_key
        meta = report.metadata or {}

        if flag_enabled("ATLAS_PERSISTENT_RECOVERY_ENABLED", True):
            rec_state = meta.get("recovery_state")
            if isinstance(rec_state, dict) and rec_state:
                existing_rec = dict(state.recovery_state.get(operation_key) or {})
                existing_rec.update(rec_state)
                state.recovery_state[operation_key] = existing_rec

        col_state = meta.get("collection_state")
        if isinstance(col_state, dict) and isinstance(col_state.get("records"), list) and col_state["records"]:
            if flag_enabled("ATLAS_PERSISTENT_RECOVERY_ENABLED", True):
                existing_rec = dict(state.recovery_state.get(operation_key) or {})
                existing_rec["collection_state"] = col_state
                state.recovery_state[operation_key] = existing_rec
            if state.run_dir:
                try:
                    storage = RunStorage(state.run_dir, run_id=state.session_id)
                    raw_recs = col_state["records"]
                    cols: list[str] = ["identity"]
                    rows: list[dict[str, Any]] = []
                    for r in raw_recs:
                        if not isinstance(r, dict):
                            continue
                        row: dict[str, Any] = {"identity": str(r.get("identity") or "")}
                        fields = r.get("fields") or {}
                        if isinstance(fields, dict):
                            for k, v in fields.items():
                                if k not in cols:
                                    cols.append(str(k))
                                row[str(k)] = "" if v is None else str(v)
                        if r.get("url") and "url" not in cols:
                            cols.append("url")
                        if "url" in cols and not row.get("url"):
                            row["url"] = str(r.get("url") or "")
                        rows.append(row)
                    if rows:
                        exec_st = (
                            ExecutionStatus.FAILED
                            if report.status in {"FAILED", "BLOCKED", "WAITING_FOR_HUMAN"}
                            else ExecutionStatus.COMPLETED
                        )
                        cur_art = storage.publish_records(
                            cols,
                            rows,
                            producer_step=step.id,
                            attempt=max(1, int(step.attempt_id or 1)),
                            plan_generation=int(step.plan_generation or 0),
                            alias=f"{step.id}:records",
                            execution_status=exec_st,
                            is_active_attempt=True,
                            required_fields=(step.contract.required_fields if step.contract else None),
                        )
                        state.artifact_registry[f"{step.id}:records"] = cur_art.storage_path
                        if step.dependencies:
                            merge_ids: list[str] = []
                            for dep_id in step.dependencies:
                                up_art = storage.resolve_active_artifact(f"{dep_id}:records")
                                if up_art is None:
                                    candidates = [
                                        art
                                        for art in storage.manifest.artifacts.values()
                                        if art.alias == f"{dep_id}:records"
                                        and art.execution_status != ExecutionStatus.CANCELLED
                                    ]
                                    if candidates:
                                        candidates.sort(key=lambda a: (a.attempt, a.version))
                                        up_art = candidates[-1]
                                if up_art is not None:
                                    merge_ids.append(up_art.artifact_id)
                            if merge_ids:
                                merge_ids.append(cur_art.artifact_id)
                                merged = storage.merge_partial_records(
                                    merge_ids,
                                    key_column="identity",
                                    producer_step=step.id,
                                    attempt=max(1, int(step.attempt_id or 1)),
                                    plan_generation=int(step.plan_generation or 0),
                                    alias=f"{step.id}:merged_records",
                                )
                                state.artifact_registry[f"{step.id}:merged_records"] = merged.storage_path
                except Exception:
                    pass

        has_uncertain = False
        has_halted = False
        if flag_enabled("ATLAS_RECONCILE_WRITES_ENABLED", True):
            ledger = ActionOutcomeLedger(
                Path(state.run_dir) / "action_ledger.json" if state.run_dir else None
            )
            if state.action_outcomes:
                ledger.upsert_many(state.action_outcomes)
            raw_outcomes = meta.get("action_outcomes")
            if isinstance(raw_outcomes, list) and raw_outcomes:
                ledger.upsert_many(raw_outcomes)
            state.action_outcomes = ledger.serialize()
            if ledger.pending_reconciliations(operation_key=operation_key):
                has_uncertain = True
            blocked = ledger.is_object_blocked(operation_key=operation_key)
            if blocked is not None and blocked.status == ActionOutcomeStatus.HALTED:
                has_halted = True
                msg = (
                    f"Halted further mutations on {blocked.object_key or blocked.target_url or operation_key}: "
                    f"{blocked.unresolved_condition}"
                )
                if msg not in state.errors:
                    state.errors.append(msg)
        return has_uncertain, has_halted

    @staticmethod
    def _evaluate_result(step: TaskStep, report: WorkerReport, state: AgentState) -> None:
        step.worker_report = report
        if report.trace_path:
            step.trace_path = report.trace_path
        has_uncertain_write, has_halted_write = MainExecutionController._ingest_worker_metadata(
            step, report, state
        )

        evidence_text = [
            state.task.objective,
            *state.task.requirements,
            *state.task.constraints,
            step.description,
            step.expected_outcome,
            *step.instructions,
            *step.constraints,
            report.summary,
            report.answer,
            *report.evidence,
        ]
        register_artifacts(
            state,
            step,
            report.artifacts,
            texts=evidence_text,
            execution_status=report.status,
            is_active_attempt=True,
            attempt=max(1, int(step.attempt_id or 1)),
            plan_generation=int(step.plan_generation or 0),
        )
        if report.status != "WAITING_FOR_HUMAN":
            WorkerAdapter.release_step_grants(step, state)

        contract_errors = validate_downstream_records(state, step)
        if contract_errors:
            for error in contract_errors:
                if error not in report.errors:
                    report.errors.append(error)
                if error not in report.unmet_conditions:
                    report.unmet_conditions.append(error)
            report.objective_achieved = False

        record_event(
            "WORKER",
            "worker_report_extracted",
            step_id=step.id,
            agent_type=step.agent_type,
            status=report.status,
            objective_achieved=report.objective_achieved,
            verification_level=report.verification_level,
            summary=report.summary,
            answer=report.answer,
            evidence=report.evidence,
            unmet_conditions=report.unmet_conditions,
            artifacts=report.artifacts,
            deliverable_contents=report.deliverable_contents,
            trace_path=report.trace_path,
            errors=report.errors,
            retriable=report.retriable,
            human_reason=report.human_reason,
            human_prompt=report.human_prompt,
            metadata=report.metadata,
        )

        if report.status == "WAITING_FOR_HUMAN":
            reason = report.human_reason or report.summary or "Worker needs human assistance."
            normalized_reason = reason.strip().lower()
            prior_same = sum(
                1 for entry in step.human_approvals
                if entry.get("reason", "").strip().lower() == normalized_reason
            )
            if prior_same >= 2:
                step.status = TaskStepStatus.FAILED
                step.retry_count = step.max_retries + 1
                step.result_summary = f"Repeated human intervention loop after prior approval: {reason}"
                state.completed_steps_log.append(f"FAILED {step.id}: {step.result_summary}")
                state.status = AgentStatus.ERROR_RECOVERY
                MainExecutionController._record_step_evaluated(
                    step,
                    step_succeeded=False,
                    summary=step.result_summary,
                    rejection_reason=step.result_summary,
                )
                return

            step.status = TaskStepStatus.WAITING_FOR_HUMAN
            request = HumanInterventionRequest(
                step_id=step.id,
                source_agent=step.agent_type,
                kind=HumanInterventionKind.ACTION_REQUIRED,
                reason=reason,
                prompt=report.human_prompt or reason,
                context={**report.human_context, "step_id": step.id, "trace_path": report.trace_path},
                options=["Done / Approve", "Provide Input", "Modify", "Cancel"],
            )
            state.pending_human_request = request
            state.human_intervention_reason = request.prompt
            state.status = AgentStatus.WAITING_FOR_HUMAN
            record_event("HITL", "approval_requested", request=request)
            MainExecutionController._record_step_evaluated(
                step,
                step_succeeded=False,
                summary=reason,
                rejection_reason=reason,
            )
            return

        if is_cancelled():
            step.status = TaskStepStatus.CANCELLED
            step.result_summary = report.summary or "Cancelled by user."
            state.status = AgentStatus.CANCELLED
            MainExecutionController._record_step_evaluated(
                step,
                step_succeeded=False,
                summary=step.result_summary,
                rejection_reason=step.result_summary,
            )
            return

        if has_halted_write:
            step.status = TaskStepStatus.FAILED
            step.retry_count = step.max_retries + 1
            step.result_summary = "Halted further mutations due to unresolved object reconciliation state."
            state.completed_steps_log.append(f"FAILED {step.id}: {step.result_summary}")
            MainExecutionController._record_step_evaluated(
                step,
                step_succeeded=False,
                summary=step.result_summary,
                rejection_reason=step.result_summary,
            )
            return

        if report.status in {"FAILED", "BLOCKED", "CANCELLED"} or report.objective_achieved is False or has_uncertain_write:
            detail_parts = [report.summary] + report.unmet_conditions + report.errors
            if has_uncertain_write:
                detail_parts.append("Uncertain write outcome requires target object reconciliation before retry.")
            detail = "; ".join(p for p in detail_parts if p).strip() or "Worker failed."
            step.retry_feedback.append(detail)
            operation_key = step.operation_key or f"{step.agent_type.value}:{step.description.casefold()}"
            step.operation_key = operation_key
            attempts = state.retry_ledger.get(operation_key, 0) + 1
            state.retry_ledger[operation_key] = attempts
            step.retry_count = max(step.retry_count + 1, attempts)
            if (not report.retriable and not has_uncertain_write) or attempts > step.max_retries:
                step.status = TaskStepStatus.FAILED
                step.result_summary = f"Failed after {attempts} operation attempt(s): {detail}"
                state.completed_steps_log.append(f"FAILED {step.id}: {step.result_summary}")
            else:
                step.status = TaskStepStatus.PENDING
            MainExecutionController._record_step_evaluated(
                step,
                step_succeeded=False,
                summary=detail,
                rejection_reason=detail,
            )
            return

        if step.agent_type == AgentType.MAIN:
            step.status = TaskStepStatus.COMPLETED
            step.result_summary = report.summary
            step.answer = report.answer or report.summary
            state.completed_steps_log.append(f"Step {step.id}: {step.result_summary}")
            MainExecutionController._record_step_evaluated(
                step,
                step_succeeded=True,
                summary=step.result_summary,
            )
            MainExecutionController._maybe_compress(state)
            return

        eval_prompt = MainContextManager.build_evaluation_prompt(state, step, report)
        eval_response = MainLLMEngine.decide(
            eval_prompt,
            MainLLMResponseType.EVALUATION,
            role="execution",
            token_usage=state.token_usage,
        )

        if eval_response.is_error() or not eval_response.data:
            step.status = TaskStepStatus.FAILED
            step.retry_count = step.max_retries + 1
            step.result_summary = f"Step evaluation unavailable: {eval_response.reason or 'invalid response'}"
            state.completed_steps_log.append(f"FAILED {step.id}: {step.result_summary}")
            MainExecutionController._record_step_evaluated(
                step,
                step_succeeded=False,
                summary=step.result_summary,
                rejection_reason=step.result_summary,
            )
            return

        step_succeeded = bool(eval_response.data.get("step_succeeded", True))
        eval_summary = str(eval_response.data.get("summary") or report.summary).strip()
        rejection_reason = str(eval_response.data.get("rejection_reason") or "").strip()
        needs_replanning = bool(eval_response.data.get("needs_replanning", False))
        needs_clarification = eval_response.data.get("needs_clarification") is True
        replan_reason = str(eval_response.data.get("replan_reason") or "Evaluation triggered replan")

        if step_succeeded:
            step.status = TaskStepStatus.COMPLETED
            step.result_summary = eval_summary
            step.answer = report.answer or MainExecutionController._best_deliverable_text(report) or eval_summary
            state.completed_steps_log.append(f"Step {step.id}: {step.result_summary}")
        else:
            operation_key = step.operation_key or f"{step.agent_type.value}:{step.description.casefold()}"
            step.operation_key = operation_key
            if flag_enabled("ATLAS_PERSISTENT_RECOVERY_ENABLED", True):
                attempts = state.retry_ledger.get(operation_key, 0) + 1
                state.retry_ledger[operation_key] = attempts
                step.retry_count = max(step.retry_count + 1, attempts)
            else:
                step.retry_count += 1
                attempts = step.retry_count
            if rejection_reason:
                step.retry_feedback.append(rejection_reason)
            if attempts > step.max_retries:
                step.status = TaskStepStatus.FAILED
                step.result_summary = f"Audit rejected step: {rejection_reason or eval_summary}"
                state.completed_steps_log.append(f"FAILED {step.id}: {step.result_summary}")
            else:
                step.status = TaskStepStatus.PENDING

        MainExecutionController._record_step_evaluated(
            step,
            step_succeeded=step_succeeded,
            summary=eval_summary,
            rejection_reason=rejection_reason,
            needs_replanning=needs_replanning,
            replan_reason=replan_reason if needs_replanning else "",
        )

        if needs_clarification:
            question = str(eval_response.data.get("clarification_question") or "").strip()
            if not question:
                step.status = TaskStepStatus.FAILED
                step.result_summary = "Evaluator requested clarification without a question."
                return
            state.pending_human_request = HumanInterventionRequest(
                source_agent=AgentType.MAIN,
                kind=HumanInterventionKind.INPUT_REQUIRED,
                reason="A required choice remains unresolved.",
                prompt=question,
                options=["Provide Input", "Cancel"],
            )
            state.human_intervention_reason = question
            state.status = AgentStatus.WAITING_FOR_HUMAN
            record_event("HITL", "clarification_requested", question=question, after_step=step.id)
            return

        if needs_replanning:
            WorkerAdapter.refresh_memory_bundle(state)
            new_plan = MainPlanner.replan(state, replan_reason)
            if state.pending_human_request is not None:
                state.plan = new_plan if new_plan is not None else state.plan
                state.status = AgentStatus.WAITING_FOR_HUMAN
            elif new_plan is not None:
                state.plan = new_plan
                state.status = AgentStatus.PLANNING
            else:
                state.pending_human_request = HumanInterventionRequest(
                    step_id=step.id,
                    source_agent=AgentType.MAIN,
                    kind=HumanInterventionKind.RECOVERY,
                    reason=f"Replanning budget exhausted: {replan_reason}",
                    prompt=f"Could not replan automatically ({replan_reason}). How would you like to proceed?",
                    options=["Approve Retry", "Modify", "Cancel"],
                )
                state.human_intervention_reason = state.pending_human_request.prompt
                state.status = AgentStatus.WAITING_FOR_HUMAN
            return

        MainExecutionController._maybe_compress(state)

    @staticmethod
    def _record_step_evaluated(
        step: TaskStep,
        *,
        step_succeeded: bool,
        summary: str,
        rejection_reason: str = "",
        needs_replanning: bool = False,
        replan_reason: str = "",
    ) -> None:
        record_event(
            "EVALUATION",
            "step_evaluated",
            step_id=step.id,
            agent_type=step.agent_type,
            status=step.status,
            step_succeeded=step_succeeded,
            summary=summary,
            rejection_reason=rejection_reason,
            needs_replanning=needs_replanning,
            replan_reason=replan_reason,
            retry_count=step.retry_count,
        )

    @staticmethod
    def _best_deliverable_text(report: WorkerReport) -> str:
        if not report.deliverable_contents:
            return ""
        if "report.md" in report.deliverable_contents:
            return report.deliverable_contents["report.md"]
        return next(iter(report.deliverable_contents.values()), "")

    @staticmethod
    def _handle_error_recovery(state: AgentState) -> None:
        failed_steps = [s for s in state.plan if s.status == TaskStepStatus.FAILED]
        if not failed_steps:
            reason = "Recovery stopped: no failed step explains the incomplete plan."
            state.errors.append(reason)
            record_event("RECOVERY", "recovery_stalled", reason=reason)
            state.status = AgentStatus.FAILED
            return

        retriable = [
            s for s in failed_steps
            if s.retry_count <= s.max_retries
            and (s.worker_report is None or s.worker_report.retriable)
        ]
        if retriable:
            for s in retriable:
                s.status = TaskStepStatus.PENDING
            state.status = AgentStatus.DELEGATING
            return

        diagnostics = "\n".join(
            f"- {s.id} ({s.agent_type.value}): {s.result_summary}"
            for s in failed_steps
        )
        reason = "Failed steps: " + "; ".join(f"{s.id}: {s.result_summary}" for s in failed_steps)
        WorkerAdapter.refresh_memory_bundle(state)
        new_plan = MainPlanner.replan(state, reason, diagnostics=diagnostics)
        if state.pending_human_request is not None:
            state.plan = new_plan if new_plan is not None else state.plan
            state.status = AgentStatus.WAITING_FOR_HUMAN
            return
        if new_plan is not None:
            state.plan = new_plan
            state.status = AgentStatus.PLANNING
            return

        state.pending_human_request = HumanInterventionRequest(
            step_id=failed_steps[0].id,
            source_agent=failed_steps[0].agent_type,
            kind=HumanInterventionKind.RECOVERY,
            reason=f"Cannot recover automatically. {reason}",
            prompt=f"Recovery failed ({reason}). Retry, adjust instructions, or cancel?",
            options=["Retry", "Modify", "Cancel"],
        )
        state.human_intervention_reason = state.pending_human_request.prompt
        state.status = AgentStatus.WAITING_FOR_HUMAN
        record_event("HITL", "recovery_escalation", request=state.pending_human_request)

    @staticmethod
    def _settle_human_wait(state: AgentState) -> None:
        if state.human_wait_started_at is not None:
            waited = max(
                0.0,
                (datetime.now(timezone.utc) - state.human_wait_started_at).total_seconds(),
            )
            state.human_wait_seconds += waited
            state.human_wait_started_at = None
            extend_active_deadline(waited)

    @staticmethod
    def _grant_recovery_headroom(state: AgentState, min_seconds: float = 120.0) -> None:
        rem_state = float(state.max_time_seconds) - state.active_elapsed_seconds()
        if rem_state < min_seconds:
            grant = min_seconds - max(0.0, rem_state)
            state.max_time_seconds = int(state.max_time_seconds + round(grant))
            extend_active_deadline(grant)
            return
        rem_ctx = remaining_seconds()
        if rem_ctx is not None and rem_ctx < min_seconds:
            extend_active_deadline(min_seconds - max(0.0, rem_ctx))

    @staticmethod
    def _interpret_reply_with_budget(
        state: AgentState,
        request: HumanInterventionRequest,
        reply_text: str,
    ) -> tuple[MessageIntent, Optional[HumanDecision]]:
        MainExecutionController._settle_human_wait(state)
        rem = remaining_seconds()
        if rem is not None and rem < 15.0:
            with bind_budget(time.monotonic() + 20.0, reserved_tail_seconds=0.0):
                return TaskInterpreter.interpret_human_reply(state, request, reply_text)
        return TaskInterpreter.interpret_human_reply(state, request, reply_text)

    @staticmethod
    def _resolve_human_inline(state: AgentState, human_handler: HumanHandler) -> bool:
        for attempt in range(5):
            request = state.pending_human_request
            if request is None:
                state.status = AgentStatus.DELEGATING
                return True
            if state.human_wait_started_at is None:
                state.human_wait_started_at = datetime.now(timezone.utc)

            raw_reply = human_handler(request)
            MainExecutionController._settle_human_wait(state)
            if is_cancelled():
                MainExecutionController._mark_cancelled(state)
                return False
            if isinstance(raw_reply, HumanDecision):
                MainExecutionController.apply_human_decision(state, raw_reply)
                return True
            if isinstance(raw_reply, bool):
                decision = HumanDecision(
                    approved=raw_reply,
                    action=HumanDecisionAction.APPROVE if raw_reply else HumanDecisionAction.DENY,
                    message="Approved by user" if raw_reply else "Denied by user",
                )
                MainExecutionController.apply_human_decision(state, decision)
                return True

            reply_text = str(raw_reply or "").strip()
            msg_pos = (
                max(len(state.chat_history) + 1, int(getattr(state, "next_message_pos", 0) or 0) + 1)
                if reply_text
                else int(getattr(state, "next_message_pos", 0) or 0)
            )
            if reply_text:
                state.next_message_pos = msg_pos
            ctrl_rcpt = None
            mem_prop = None
            cap_rcpt = None
            if (
                reply_text
                and getattr(state, "memory_service", None) is not None
                and getattr(state, "memory_principal", None) is not None
            ):
                from memory.models import CaptureRequest, ChatMessageContext

                recent_turns = [
                    ChatMessageContext(role="user", content=m.content)
                    for m in state.chat_history[-5:]
                ]
                ctrl_rcpt, mem_prop = state.memory_service.interpret_turn_controls(
                    state.memory_principal,
                    conversation_id=state.session_id,
                    message_pos=msg_pos,
                    user_message=reply_text,
                    recent_turns=recent_turns,
                )
                if ctrl_rcpt is not None:
                    state.memory_receipts.append(ctrl_rcpt.model_dump(mode="json"))
                    if ctrl_rcpt.invalidate_dependent_steps or ctrl_rcpt.control_kind in {
                        "forget",
                        "edit",
                        "no_save",
                        "temporary_session",
                    }:
                        state.memory_service.revoke_grants(
                            owner_id=state.memory_principal.owner_id,
                            workspace_id=state.memory_principal.workspace_id,
                            task_id=state.session_id,
                        )
                        state.ephemeral_step_contexts.clear()
                        state.ephemeral_memory_bundle = None
                        state.active_memory_query_plan = None
                        state.compressed_summary_tainted = True
                        state.plan_generation += 1
                settings = state.memory_service.get_settings(state.memory_principal)
                if (
                    ctrl_rcpt is None
                    and settings.memory_enabled
                    and not state.temporary_session
                    and state.retention_mode not in {"no_save", "temporary"}
                    and (mem_prop is not None or settings.capture_enabled)
                ):
                    cap_rcpt = state.memory_service.capture(
                        CaptureRequest(
                            principal=state.memory_principal,
                            conversation_id=state.session_id,
                            message_pos=msg_pos,
                            source_text=reply_text,
                            retention_mode=state.retention_mode,  # type: ignore[arg-type]
                            recent_turns=recent_turns,
                            precomputed_proposal=mem_prop,
                        )
                    )
                    state.memory_receipts.append(cap_rcpt.model_dump(mode="json"))

                if mem_prop is not None and WorkerAdapter.has_memory_task_execution_cue(reply_text):
                    mem_prop.has_task_component = True

                pre_plan_wait = request.step_id is None and not state.plan
                if (
                    pre_plan_wait
                    and ctrl_rcpt is not None
                    and (mem_prop is None or not mem_prop.has_task_component)
                    and ctrl_rcpt.status != "clarification_required"
                ):
                    state.chat_history.append(
                        UserMessage(content=reply_text, intent=MessageIntent.HUMAN_RESPONSE)
                    )
                    state.pending_human_request = None
                    state.human_intervention_reason = None
                    state.status = AgentStatus.COMPLETED
                    state.final_answer = ctrl_rcpt.reply_text
                    return False

                has_mem_payload = bool(
                    mem_prop is not None
                    and (
                        mem_prop.proposed_assertions
                        or mem_prop.proposed_notes
                        or mem_prop.proposed_entities
                    )
                )
                if (
                    pre_plan_wait
                    and cap_rcpt is not None
                    and mem_prop is not None
                    and not mem_prop.has_task_component
                    and (has_mem_payload or WorkerAdapter.has_explicit_memory_save_intent(reply_text))
                ):
                    state.chat_history.append(
                        UserMessage(content=reply_text, intent=MessageIntent.HUMAN_RESPONSE)
                    )
                    if not state.task.objective:
                        state.task.objective = reply_text
                    state.pending_human_request = None
                    state.human_intervention_reason = None
                    state.status = AgentStatus.COMPLETED
                    state.final_answer = WorkerAdapter.format_memory_capture_reply(
                        state.memory_service, state.memory_principal, cap_rcpt
                    )
                    return False

                WorkerAdapter.refresh_memory_bundle(state, reply_text, control_proposal=mem_prop)

            intent, parsed_decision = MainExecutionController._interpret_reply_with_budget(
                state, request, reply_text
            )
            if intent == MessageIntent.NEW_TASK and reply_text:
                state.chat_history.append(UserMessage(content=reply_text, intent=MessageIntent.NEW_TASK))
                state.reset_for_new_task(reply_text)
                if state.memory_service is not None:
                    WorkerAdapter.refresh_memory_bundle(
                        state,
                        reply_text,
                        control_proposal=mem_prop,
                    )
                state.status = AgentStatus.PLANNING
                snap = get_budget()
                if snap is not None:
                    snap.deadline_monotonic = time.monotonic() + float(state.max_time_seconds)
                record_event("SESSION", "intent_classified", intent=intent)
                record_event(
                    "SESSION",
                    "task_started",
                    objective=state.task.objective,
                    requirements=state.task.requirements,
                    constraints=state.task.constraints,
                    status=state.status,
                )
                return True
            if reply_text:
                state.chat_history.append(UserMessage(content=reply_text, intent=intent))
            if intent == MessageIntent.CANCEL:
                decision = parsed_decision or HumanDecision(
                    approved=False,
                    action=HumanDecisionAction.CANCEL,
                    message=reply_text,
                )
                MainExecutionController.apply_human_decision(state, decision)
                return True
            if parsed_decision is not None:
                MainExecutionController.apply_human_decision(state, parsed_decision)
                return True

            record_event(
                "HITL",
                "hitl_reprompted",
                attempt=attempt + 1,
                intent=intent.value,
                reply=reply_text,
            )
            if attempt == 0:
                state.pending_human_request = request.model_copy(
                    update={
                        "prompt": (
                            f"{request.prompt}\n"
                            "(Please approve, deny, cancel, or provide the requested details.)"
                        )
                    }
                )
        return False

    @staticmethod
    def apply_human_decision(state: AgentState, decision: HumanDecision) -> None:
        MainExecutionController._settle_human_wait(state)

        request = state.pending_human_request
        state.human_history.append(
            {
                "request_id": request.request_id if request else None,
                "step_id": request.step_id if request else None,
                "reason": request.reason if request else "",
                "action": decision.action.value,
                "approved": decision.approved,
                "message": decision.message,
            }
        )
        record_event("HITL", "human_responded", decision=decision, request=request)

        state.pending_human_request = None
        state.human_intervention_reason = None

        if decision.action == HumanDecisionAction.CANCEL:
            for s in state.plan:
                if s.status in {TaskStepStatus.WAITING_FOR_HUMAN, TaskStepStatus.RUNNING, TaskStepStatus.PENDING}:
                    s.status = TaskStepStatus.CANCELLED
            state.status = AgentStatus.CANCELLED
            return

        # Pre-planning clarification response
        if request is not None and request.step_id is None and request.kind == HumanInterventionKind.INPUT_REQUIRED:
            if decision.message:
                state.task.requirements.append(f"User clarification: {decision.message}")
            if state.plan:
                new_plan = MainPlanner.replan(state, f"User clarified an unresolved choice: {decision.message}")
                state.plan = new_plan if new_plan is not None else state.plan
                if state.pending_human_request is not None:
                    state.status = AgentStatus.WAITING_FOR_HUMAN
                else:
                    state.status = AgentStatus.PLANNING if new_plan is not None else AgentStatus.FAILED
            else:
                state.status = AgentStatus.PLANNING
            return

        target_step = (
            next((s for s in state.plan if s.id == request.step_id), None)
            if request and request.step_id
            else None
        )

        if decision.action in {HumanDecisionAction.APPROVE, HumanDecisionAction.PROVIDE_INPUT}:
            if request is not None and request.kind == HumanInterventionKind.RECOVERY:
                MainExecutionController._grant_recovery_headroom(state)
            if target_step is not None:
                target_step.human_approvals.append(
                    {
                        "reason": request.reason if request else "",
                        "decision": decision.action.value,
                        "message": decision.message or "Approved",
                    }
                )
                target_step.retry_count = min(target_step.retry_count, target_step.max_retries)
                target_step.status = TaskStepStatus.PENDING
            else:
                for s in state.plan:
                    if s.status in {TaskStepStatus.WAITING_FOR_HUMAN, TaskStepStatus.FAILED}:
                        s.status = TaskStepStatus.PENDING
                        if not flag_enabled("ATLAS_PERSISTENT_RECOVERY_ENABLED", True):
                            s.retry_count = 0
                if not flag_enabled("ATLAS_PERSISTENT_RECOVERY_ENABLED", True):
                    state.replan_count = max(0, state.replan_count - 1)
            state.status = AgentStatus.DELEGATING
            return

        if decision.action == HumanDecisionAction.DENY:
            if target_step is not None:
                target_step.status = TaskStepStatus.CANCELLED
                target_step.result_summary = f"Cancelled by user denial: {decision.message}"
                state.completed_steps_log.append(f"CANCELLED {target_step.id}: {target_step.result_summary}")
            new_plan = MainPlanner.replan(
                state,
                f"User denied step {target_step.id if target_step else ''}: {decision.message}",
            )
            if state.pending_human_request is not None:
                state.plan = new_plan if new_plan is not None else state.plan
                state.status = AgentStatus.WAITING_FOR_HUMAN
            elif new_plan:
                state.plan = new_plan
                state.status = AgentStatus.PLANNING
            elif any(s.status == TaskStepStatus.COMPLETED for s in state.plan):
                state.status = AgentStatus.VERIFYING
            else:
                state.status = AgentStatus.CANCELLED
            return

        if decision.action == HumanDecisionAction.MODIFY:
            if request is not None and request.kind == HumanInterventionKind.RECOVERY:
                MainExecutionController._grant_recovery_headroom(state)
            if target_step is not None and target_step.status == TaskStepStatus.WAITING_FOR_HUMAN:
                target_step.status = TaskStepStatus.PENDING
            if decision.message:
                state.task.constraints.append(f"User adjustment: {decision.message}")
            WorkerAdapter.refresh_memory_bundle(state, decision.message or None)
            new_plan = MainPlanner.replan(state, f"User modified instructions: {decision.message}")
            if state.pending_human_request is not None:
                state.plan = new_plan if new_plan is not None else state.plan
                state.status = AgentStatus.WAITING_FOR_HUMAN
            elif new_plan:
                state.plan = new_plan
                state.status = AgentStatus.PLANNING
            else:
                state.status = AgentStatus.DELEGATING

    @staticmethod
    def _maybe_compress(state: AgentState) -> None:
        if len(state.completed_steps_log) <= 5:
            return
        if state.temporary_session or state.retention_mode in {"no_save", "temporary"}:
            return
        prompt = MainContextManager.build_compression_prompt(state.completed_steps_log)
        response = MainLLMEngine.decide(
            prompt,
            MainLLMResponseType.COMPRESSION,
            role="execution",
            token_usage=state.token_usage,
        )
        if not response.is_error() and response.data:
            summary = str(response.data.get("summary") or "").strip()
            if summary:
                state.compressed_summary_tainted = False
                state.compressed_summary = (
                    f"{state.compressed_summary} {summary}".strip()
                    if state.compressed_summary
                    else summary
                )
                state.completed_steps_log.clear()

    @staticmethod
    def _inject_artifacts(description: str, registry: Dict[str, str]) -> str:
        result = description
        for alias, path in registry.items():
            result = result.replace(f"{{{alias}}}", path)
            result = result.replace(alias, path)
        return result
