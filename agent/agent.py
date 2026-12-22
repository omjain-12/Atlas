from datetime import datetime, timezone
from pathlib import Path
import threading
from typing import Optional, Union

from capabilities.cancellation import RunCancelledError, bind_cancel_event

from .agent_state import (
    AgentState,
    AgentStatus,
    Artifact,
    HumanDecision,
    HumanDecisionAction,
    MainTaskResult,
    MessageIntent,
    OutcomeEvaluation,
    TaskState,
    TaskStepStatus,
    UserMessage,
)
from .execution import HumanHandler, MainExecutionController
from .planner import MainPlanner
from .task_interpreter import TaskInterpreter
from .tracer import ensure_session_run_dir, record_event, trace_session


class MainAgent:
    """Central orchestrator managing user interaction, BrowserAgent, and DesktopAgent."""

    def __init__(
        self,
        browser_agent=None,
        desktop_agent=None,
        human_handler: Optional[HumanHandler] = None,
    ):
        self._browser_agent = browser_agent
        self._desktop_agent = desktop_agent
        self._human_handler = human_handler
        self._state = AgentState()
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        """Signal cooperative cancellation to the active run and its workers."""
        self._cancel_event.set()

    def reset_cancel(self) -> None:
        """Clear cancellation state before starting a fresh run."""
        self._cancel_event.clear()

    def run(self, user_message: str) -> MainTaskResult:
        with bind_cancel_event(self._cancel_event):
            return self._run_with_cancel(user_message)

    def _run_with_cancel(self, user_message: str) -> MainTaskResult:
        message = UserMessage(content=user_message)
        self._state.chat_history.append(message)

        run_dir = ensure_session_run_dir(self._state.session_id)
        self._state.run_dir = str(run_dir)

        with trace_session(self._state.session_id, run_dir=run_dir) as recorder:
            if recorder.path is not None:
                self._state.trace_path = str(recorder.path)
            record_event("SESSION", "message_received", content=user_message)

            if (
                self._state.status == AgentStatus.WAITING_FOR_HUMAN
                and self._state.pending_human_request is not None
            ):
                intent, decision = TaskInterpreter.interpret_human_reply(
                    self._state, self._state.pending_human_request, user_message
                )
                message.intent = intent
                record_event("SESSION", "intent_classified", intent=intent)

                if intent == MessageIntent.PROGRESS_QUERY:
                    return self._build_progress_result()
                if intent == MessageIntent.NEW_TASK:
                    self._start_new_task(user_message)
                elif decision is not None:
                    MainExecutionController.apply_human_decision(self._state, decision)
            else:
                intent = TaskInterpreter.interpret(self._state, user_message)
                message.intent = intent
                record_event("SESSION", "intent_classified", intent=intent)

                if intent == MessageIntent.PROGRESS_QUERY:
                    return self._build_progress_result()
                if intent == MessageIntent.CANCEL:
                    self._state.status = AgentStatus.CANCELLED
                    result = self._build_result()
                    recorder.write_result(result)
                    return result
                if intent == MessageIntent.NEW_TASK:
                    self._start_new_task(user_message)
                elif intent == MessageIntent.MODIFICATION:
                    self._reset_turn_budget()
                    if self._state.plan:
                        new_plan = MainPlanner.replan(self._state, f"User modified task: {user_message}")
                        self._state.plan = new_plan if new_plan is not None else []
                    self._state.status = AgentStatus.PLANNING
                elif intent == MessageIntent.CONTINUATION:
                    if self._state.status in {
                        AgentStatus.COMPLETED,
                        AgentStatus.FAILED,
                        AgentStatus.CANCELLED,
                    }:
                        if user_message.strip() and user_message.strip() not in self._state.task.requirements:
                            self._state.task.requirements.append(f"Follow-up: {user_message.strip()}")
                        self._reset_turn_budget()
                        self._state.plan = MainPlanner.plan_continuation(self._state, user_message)
                        self._state.status = AgentStatus.DELEGATING if self._state.plan else AgentStatus.PLANNING
                    elif self._state.status == AgentStatus.WAITING_FOR_HUMAN:
                        self._state.status = AgentStatus.DELEGATING

            if self._state.status not in {
                AgentStatus.CANCELLED,
                AgentStatus.COMPLETED,
                AgentStatus.FAILED,
            }:
                record_event(
                    "SESSION",
                    "task_started",
                    objective=self._state.task.objective,
                    requirements=self._state.task.requirements,
                    constraints=self._state.task.constraints,
                    status=self._state.status,
                )
                try:
                    MainExecutionController.run(
                        self._state,
                        browser_agent=self._browser_agent,
                        desktop_agent=self._desktop_agent,
                        human_handler=self._human_handler,
                    )
                except RunCancelledError:
                    self._state.status = AgentStatus.CANCELLED
                    for step in self._state.plan:
                        if step.status in {TaskStepStatus.PENDING, TaskStepStatus.RUNNING}:
                            step.status = TaskStepStatus.CANCELLED
                            step.result_summary = step.result_summary or "Cancelled by user."

            result = self._build_result()
            record_event("RESULT", "task_finished", status=result.status, summary=result.summary, result=result)
            recorder.write_result(result)
            return result

    def respond_to_human(self, decision: Union[HumanDecision, str, bool]) -> MainTaskResult:
        with bind_cancel_event(self._cancel_event):
            return self._respond_to_human_with_cancel(decision)

    def _respond_to_human_with_cancel(self, decision: Union[HumanDecision, str, bool]) -> MainTaskResult:
        if isinstance(decision, str):
            return self.run(decision)
        if isinstance(decision, bool):
            decision = HumanDecision(
                approved=decision,
                action=HumanDecisionAction.APPROVE if decision else HumanDecisionAction.DENY,
                message="Approved" if decision else "Denied",
            )
        if self._state.status != AgentStatus.WAITING_FOR_HUMAN:
            return self._build_result()

        self._state.chat_history.append(
            UserMessage(content=decision.message or decision.action.value, intent=MessageIntent.HUMAN_RESPONSE)
        )
        run_dir = ensure_session_run_dir(self._state.session_id)
        self._state.run_dir = str(run_dir)

        with trace_session(self._state.session_id, run_dir=run_dir) as recorder:
            if recorder.path is not None:
                self._state.trace_path = str(recorder.path)
            MainExecutionController.apply_human_decision(self._state, decision)
            if self._state.status not in {AgentStatus.CANCELLED, AgentStatus.COMPLETED, AgentStatus.FAILED}:
                try:
                    MainExecutionController.run(
                        self._state,
                        browser_agent=self._browser_agent,
                        desktop_agent=self._desktop_agent,
                        human_handler=self._human_handler,
                    )
                except RunCancelledError:
                    self._state.status = AgentStatus.CANCELLED
                    for step in self._state.plan:
                        if step.status in {TaskStepStatus.PENDING, TaskStepStatus.RUNNING}:
                            step.status = TaskStepStatus.CANCELLED
                            step.result_summary = step.result_summary or "Cancelled by user."
            result = self._build_result()
            record_event("RESULT", "task_finished", status=result.status, summary=result.summary, result=result)
            recorder.write_result(result)
            return result

    def get_state(self) -> AgentState:
        return self._state

    def _reset_turn_budget(self) -> None:
        """Reset wall-clock budget, replan counter, and prior errors for a new follow-up turn."""
        self._state.start_time = datetime.now(timezone.utc)
        self._state.human_wait_started_at = None
        self._state.human_wait_seconds = 0.0
        self._state.replan_count = 0
        self._state.errors = []

    def _start_new_task(self, objective: str) -> None:
        session_id = self._state.session_id
        chat_history = self._state.chat_history
        run_dir = self._state.run_dir
        trace_path = self._state.trace_path

        self._state = AgentState(
            session_id=session_id,
            chat_history=chat_history,
            run_dir=run_dir,
            trace_path=trace_path,
        )
        self._state.task = TaskState(objective=objective)

    def _build_result(self) -> MainTaskResult:
        steps_completed = sum(1 for s in self._state.plan if s.status == TaskStepStatus.COMPLETED)
        steps_failed = sum(1 for s in self._state.plan if s.status == TaskStepStatus.FAILED)

        outcome = None
        if self._state.status == AgentStatus.COMPLETED:
            evidence = [
                f"{s.id}: {s.result_summary}"
                for s in self._state.plan
                if s.status == TaskStepStatus.COMPLETED and s.result_summary
            ]
            outcome = OutcomeEvaluation(objective_achieved=True, evidence=evidence)
        elif self._state.status in {AgentStatus.FAILED, AgentStatus.CANCELLED}:
            unmet = [
                s.description
                for s in self._state.plan
                if s.status not in {TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED}
            ]
            outcome = OutcomeEvaluation(objective_achieved=False, unmet_conditions=unmet)

        artifacts = [
            Artifact(alias=alias, path=path)
            for alias, path in self._state.artifact_registry.items()
        ]
        trace_html_path = (
            str(Path(self._state.run_dir) / "trace.html")
            if self._state.run_dir and self._state.trace_path
            else None
        )

        return MainTaskResult(
            session_id=self._state.session_id,
            status=self._state.status,
            summary=self._build_summary(),
            answer=self._state.final_answer,
            objective=self._state.task.objective,
            outcome=outcome,
            artifacts=artifacts,
            human_intervention=self._state.pending_human_request,
            errors=list(self._state.errors),
            trace_path=self._state.trace_path,
            trace_html_path=trace_html_path,
            token_usage=self._state.token_usage.model_copy(),
            steps_completed=steps_completed,
            steps_failed=steps_failed,
            steps_total=len(self._state.plan),
        )

    def _build_progress_result(self) -> MainTaskResult:
        steps_completed = sum(1 for s in self._state.plan if s.status == TaskStepStatus.COMPLETED)
        total = len(self._state.plan)

        summary_parts = [
            f"Task: {self._state.task.objective}",
            f"Status: {self._state.status.value}",
            f"Progress: {steps_completed}/{total} steps completed",
        ]
        if self._state.pending_human_request:
            summary_parts.append(f"Waiting for human: {self._state.pending_human_request.prompt}")
        if self._state.completed_steps_log:
            summary_parts.append("Recent completions:")
            summary_parts.extend(f"  - {entry}" for entry in self._state.completed_steps_log[-3:])

        trace_html_path = (
            str(Path(self._state.run_dir) / "trace.html")
            if self._state.run_dir and self._state.trace_path
            else None
        )

        return MainTaskResult(
            session_id=self._state.session_id,
            status=self._state.status,
            summary="\n".join(summary_parts),
            objective=self._state.task.objective,
            human_intervention=self._state.pending_human_request,
            trace_path=self._state.trace_path,
            trace_html_path=trace_html_path,
            token_usage=self._state.token_usage.model_copy(),
            steps_completed=steps_completed,
            steps_total=total,
        )

    def _build_summary(self) -> str:
        objective = self._state.task.objective
        if self._state.status == AgentStatus.COMPLETED:
            return f"Task completed: {objective}"
        if self._state.status == AgentStatus.FAILED:
            tail = f" ({self._state.errors[-1]})" if self._state.errors else ""
            return f"Task failed: {objective}{tail}"
        if self._state.status == AgentStatus.CANCELLED:
            return f"Task cancelled: {objective}"
        if self._state.status == AgentStatus.WAITING_FOR_HUMAN:
            reason = self._state.human_intervention_reason or "Human input required."
            return f"Waiting for user input: {reason}"
        return f"Task {self._state.status.value.lower()}: {objective}"
