from datetime import datetime, timezone

from .models import (
    AgentStatus,
    Artifact,
    BrowserAgentState,
    BrowserTaskResult,
    ExecutionMetadata,
    OutcomeEvaluation,
    TaskStatus,
)
from .verification import assess_verification_level


class ResultManager:
    @staticmethod
    def build(state: BrowserAgentState) -> BrowserTaskResult:
        if state.status == AgentStatus.COMPLETED:
            status = TaskStatus.COMPLETED
        elif state.status == AgentStatus.CANCELLED:
            status = TaskStatus.CANCELLED
        elif state.status == AgentStatus.WAITING_FOR_HUMAN:
            status = TaskStatus.WAITING_FOR_HUMAN
        else:
            status = TaskStatus.FAILED

        evidence = list(state.verified_evidence)
        unmet = []
        if state.trajectory:
            for milestone in state.trajectory.milestones:
                if milestone.satisfaction_evidence:
                    evidence.append(
                        f"{milestone.description}: {milestone.satisfaction_evidence}"
                    )
                if status != TaskStatus.COMPLETED and milestone.status.value not in {
                    "SATISFIED",
                    "SKIPPED",
                }:
                    unmet.append(milestone.description)

        if state.last_model_output and state.last_model_output.evidence:
            evidence.append(state.last_model_output.evidence)

        duration = (datetime.now(timezone.utc) - state.start_time).total_seconds()
        interventions = state.human_intervention_count or (
            1 if state.human_intervention else 0
        )
        rec_state = state.recovery_state.model_dump(mode="json")
        rec_state["done_rejections"] = state.done_rejections
        rec_state["total_replans"] = state.total_replans
        metadata = ExecutionMetadata(
            total_actions=state.total_actions,
            total_time_seconds=duration,
            replans=state.total_replans,
            human_interventions=interventions,
            recovery_state=rec_state,
            action_outcomes=list(state.action_outcomes),
            collection_state=dict(state.collection_state or {}),
            coverage_summary=dict(state.coverage_summary or {}),
        )
        level = assess_verification_level(
            state, verified=(status == TaskStatus.COMPLETED)
        )

        return BrowserTaskResult(
            task_id=state.task.task_id,
            status=status,
            summary=state.final_answer
            or (
                f"Task completed in {state.step_number} agent steps."
                if status == TaskStatus.COMPLETED
                else f"Task ended with status {status.value}."
            ),
            outcome=OutcomeEvaluation(
                objective_achieved=status == TaskStatus.COMPLETED,
                verification_level=level,
                evidence=evidence,
                unmet_conditions=unmet,
            ),
            errors=state.errors,
            artifacts=[
                Artifact(type="file", path=path, description="Browser run artifact")
                for path in dict.fromkeys(state.artifact_paths)
            ],
            execution_metadata=metadata,
        )
