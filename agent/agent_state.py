from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple
import uuid

from pydantic import BaseModel, Field


class AgentStatus(str, Enum):
    IDLE = "IDLE"
    INTERPRETING = "INTERPRETING"
    PLANNING = "PLANNING"
    DELEGATING = "DELEGATING"
    WAITING_FOR_WORKERS = "WAITING_FOR_WORKERS"
    EVALUATING = "EVALUATING"
    ERROR_RECOVERY = "ERROR_RECOVERY"
    WAITING_FOR_HUMAN = "WAITING_FOR_HUMAN"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class TaskStepStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    WAITING_FOR_HUMAN = "WAITING_FOR_HUMAN"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    SKIPPED = "SKIPPED"
    CANCELLED = "CANCELLED"


class AgentType(str, Enum):
    BROWSER = "BROWSER"
    DESKTOP = "DESKTOP"
    MAIN = "MAIN"
    FRONT_DOOR = "FRONT_DOOR"


class MessageIntent(str, Enum):
    NEW_TASK = "NEW_TASK"
    CONTINUATION = "CONTINUATION"
    MODIFICATION = "MODIFICATION"
    PROGRESS_QUERY = "PROGRESS_QUERY"
    HUMAN_RESPONSE = "HUMAN_RESPONSE"
    CANCEL = "CANCEL"


class HumanInterventionKind(str, Enum):
    APPROVAL = "APPROVAL"
    ACTION_REQUIRED = "ACTION_REQUIRED"
    INPUT_REQUIRED = "INPUT_REQUIRED"
    RECOVERY = "RECOVERY"


class HumanDecisionAction(str, Enum):
    APPROVE = "APPROVE"
    DENY = "DENY"
    PROVIDE_INPUT = "PROVIDE_INPUT"
    MODIFY = "MODIFY"
    CANCEL = "CANCEL"


class HumanInterventionRequest(BaseModel):
    request_id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    step_id: Optional[str] = None
    source_agent: AgentType = AgentType.MAIN
    kind: HumanInterventionKind = HumanInterventionKind.APPROVAL
    reason: str
    prompt: str
    context: Dict[str, Any] = Field(default_factory=dict)
    options: List[str] = Field(default_factory=lambda: ["Approve", "Deny", "Cancel"])


class HumanDecision(BaseModel):
    approved: bool = True
    action: HumanDecisionAction = HumanDecisionAction.APPROVE
    message: str = ""
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class WorkerReport(BaseModel):
    status: str
    objective_achieved: Optional[bool] = None
    verification_level: Optional[str] = None
    summary: str = ""
    answer: str = ""
    evidence: List[str] = Field(default_factory=list)
    unmet_conditions: List[str] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)
    retriable: bool = True
    artifacts: Dict[str, str] = Field(default_factory=dict)
    deliverable_contents: Dict[str, str] = Field(default_factory=dict)
    trace_path: Optional[str] = None
    human_reason: str = ""
    human_prompt: str = ""
    human_context: Dict[str, Any] = Field(default_factory=dict)
    metadata: Dict[str, Any] = Field(default_factory=dict)


class StepBudget(BaseModel):
    max_wall_seconds: float = 120.0
    max_model_calls: int = 30
    max_recovery_attempts: int = 2


class ExecutionContract(BaseModel):
    objective: str
    required_fields: List[str] = Field(default_factory=list)
    optional_fields: List[str] = Field(default_factory=list)
    target_scope: Dict[str, Any] = Field(default_factory=dict)
    permitted_changes: List[str] = Field(default_factory=list)
    mutating_operations: List[str] = Field(default_factory=list)
    completion_condition: str = ""
    verification_rule: str = ""
    budget: StepBudget = Field(default_factory=StepBudget)
    partial_result_policy: str = "preserve_valid"
    missing_essential_details: List[str] = Field(default_factory=list)


class TaskStep(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    description: str
    agent_type: AgentType = AgentType.BROWSER
    dependencies: List[str] = Field(default_factory=list)
    instructions: List[str] = Field(default_factory=list)
    constraints: List[str] = Field(default_factory=list)
    expected_outcome: str = ""
    status: TaskStepStatus = TaskStepStatus.PENDING
    requires_gui: bool = True
    requires_human_approval: bool = False
    approval_prompt: Optional[str] = None
    human_approvals: List[Dict[str, Any]] = Field(default_factory=list)
    retry_count: int = 0
    max_retries: int = 2
    retry_feedback: List[str] = Field(default_factory=list)
    result_summary: str = ""
    answer: str = ""
    produced_artifacts: Dict[str, str] = Field(default_factory=dict)
    worker_report: Optional[WorkerReport] = None
    trace_path: Optional[str] = None
    operation_key: str = ""
    contract: Optional[ExecutionContract] = None
    plan_generation: int = 0
    attempt_id: int = 0
    attempt_dir: Optional[str] = None
    consumed_grants: List[str] = Field(default_factory=list)
    produced_artifact_ids: List[str] = Field(default_factory=list)
    requested_memory_refs: List[Tuple[str, int]] = Field(default_factory=list)
    memory_purpose: str = ""
    allowed_memory_fields: List[str] = Field(default_factory=list)
    target_account: Optional[str] = None
    target_origin: Optional[str] = None
    memory_grant_id: Optional[str] = None


class UserMessage(BaseModel):
    content: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    intent: Optional[MessageIntent] = None


class TaskState(BaseModel):
    objective: str = ""
    requirements: List[str] = Field(default_factory=list)
    constraints: List[str] = Field(default_factory=list)


class TokenUsage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    cached_tokens_known: bool = False
    cache_write_tokens: int = 0


class Artifact(BaseModel):
    alias: str
    path: str
    description: str = ""
    produced_by_step: Optional[str] = None


class OutcomeEvaluation(BaseModel):
    objective_achieved: bool
    evidence: List[str] = Field(default_factory=list)
    unmet_conditions: List[str] = Field(default_factory=list)


class MainTaskResult(BaseModel):
    session_id: str
    status: AgentStatus
    summary: str
    answer: str = ""
    objective: str = ""
    outcome: Optional[OutcomeEvaluation] = None
    artifacts: List[Artifact] = Field(default_factory=list)
    human_intervention: Optional[HumanInterventionRequest] = None
    errors: List[str] = Field(default_factory=list)
    trace_path: Optional[str] = None
    trace_html_path: Optional[str] = None
    token_usage: TokenUsage = Field(default_factory=TokenUsage)
    steps_completed: int = 0
    steps_failed: int = 0
    steps_total: int = 0
    memory_receipts: List[Dict[str, Any]] = Field(default_factory=list)
    rulebook_version: Optional[str] = None
    rulebook_hash: Optional[str] = None


class AgentState(BaseModel):
    session_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    start_time: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    status: AgentStatus = AgentStatus.IDLE

    task: TaskState = Field(default_factory=TaskState)
    plan: List[TaskStep] = Field(default_factory=list)
    chat_history: List[UserMessage] = Field(default_factory=list)

    artifact_registry: Dict[str, str] = Field(default_factory=dict)
    artifact_metadata: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
    run_manifest_path: Optional[str] = None
    artifact_versions: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
    input_grants: Dict[str, List[Dict[str, Any]]] = Field(default_factory=dict)
    evidence_candidates: List[Dict[str, Any]] = Field(default_factory=list)

    completed_steps_log: List[str] = Field(default_factory=list)
    compressed_summary: str = ""
    compressed_summary_tainted: bool = False

    memory_bundle_id: Optional[str] = None
    memory_generation: int = 0
    memory_deletion_generation: int = 0
    memory_dependencies: List[str] = Field(default_factory=list)
    memory_receipts: List[Dict[str, Any]] = Field(default_factory=list)
    next_message_pos: int = 0
    temporary_session: bool = False
    retention_mode: str = "normal"
    ephemeral_memory_bundle: Any = Field(default=None, exclude=True)
    active_memory_query_plan: Any = Field(default=None, exclude=True)
    ephemeral_step_contexts: Dict[str, Any] = Field(default_factory=dict, exclude=True)
    memory_service: Any = Field(default=None, exclude=True)
    memory_principal: Any = Field(default=None, exclude=True)
    retention_context: Any = Field(default=None, exclude=True)
    front_door_decision: Any = Field(default=None, exclude=True)
    front_door_handoff: Any = Field(default=None, exclude=True)
    front_door_attempted: bool = Field(default=False, exclude=True)

    gui_locked_by: Optional[str] = None
    browser_locked_by: Optional[str] = None
    active_browser_readers: List[str] = Field(default_factory=list)
    desktop_locked_by: Optional[str] = None

    replan_count: int = 0
    plan_generation: int = 0
    retry_ledger: Dict[str, int] = Field(default_factory=dict)
    action_outcomes: List[Dict[str, Any]] = Field(default_factory=list)
    recovery_state: Dict[str, Any] = Field(default_factory=dict)
    obsolete_reports: List[Dict[str, Any]] = Field(default_factory=list)
    max_replans: int = 3
    max_time_seconds: int = 900
    human_wait_started_at: Optional[datetime] = None
    human_wait_seconds: float = 0.0

    shared_workspace: Dict[str, Any] = Field(default_factory=dict)
    token_usage: TokenUsage = Field(default_factory=TokenUsage)

    human_intervention_reason: Optional[str] = None
    pending_human_request: Optional[HumanInterventionRequest] = None
    human_history: List[Dict[str, Any]] = Field(default_factory=list)

    final_answer: str = ""
    errors: List[str] = Field(default_factory=list)
    run_dir: str = ""
    trace_path: Optional[str] = None

    def allocate_message_pos(self) -> int:
        """Return a strictly monotonic 1-based message position across turns and HITL replies."""
        pos = max(len(self.chat_history), int(self.next_message_pos) + 1)
        self.next_message_pos = pos
        return pos

    def reset_for_new_task(self, objective: str) -> None:
        """Reset per-task state in-place while preserving session identity and logs."""
        fresh = AgentState(
            session_id=self.session_id,
            chat_history=self.chat_history,
            next_message_pos=self.next_message_pos,
            run_dir=self.run_dir,
            trace_path=self.trace_path,
            temporary_session=self.temporary_session,
            retention_mode="temporary" if self.temporary_session else "normal",
            memory_service=self.memory_service,
            memory_principal=self.memory_principal,
            retention_context=self.retention_context,
        )
        fresh.task = TaskState(objective=objective)
        for name in type(self).model_fields:
            setattr(self, name, getattr(fresh, name))

    def active_elapsed_seconds(self) -> float:
        """Elapsed execution time excluding paused WAITING_FOR_HUMAN intervals."""
        now = datetime.now(timezone.utc)
        total = (now - self.start_time).total_seconds()
        ongoing = (
            max(0.0, (now - self.human_wait_started_at).total_seconds())
            if self.human_wait_started_at is not None
            else 0.0
        )
        return max(0.0, total - self.human_wait_seconds - ongoing)
