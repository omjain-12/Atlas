from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional
import uuid

from pydantic import BaseModel, Field


class MilestoneStatus(str, Enum):
    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    SATISFIED = "SATISFIED"
    SKIPPED = "SKIPPED"
    BLOCKED = "BLOCKED"


class AgentStatus(str, Enum):
    INITIALIZING = "INITIALIZING"
    PLANNING = "PLANNING"
    EXECUTING = "EXECUTING"
    EVALUATING_MILESTONE = "EVALUATING_MILESTONE"
    RECOVERING = "RECOVERING"
    REPLANNING = "REPLANNING"
    WAITING_FOR_HUMAN = "WAITING_FOR_HUMAN"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class TaskStatus(str, Enum):
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    WAITING_FOR_HUMAN = "WAITING_FOR_HUMAN"
    CANCELLED = "CANCELLED"


class ErrorType(str, Enum):
    VALIDATION_ERROR = "VALIDATION_ERROR"
    ELEMENT_RESOLUTION_ERROR = "ELEMENT_RESOLUTION_ERROR"
    POLICY_DENIAL = "POLICY_DENIAL"
    SYSTEM_ERROR = "SYSTEM_ERROR"
    LLM_ERROR = "LLM_ERROR"


class PageCapability(str, Enum):
    NORMAL_DOM = "normal_dom"
    IFRAME_APPLICATION = "iframe_application"
    ACCESSIBILITY_RICH_APPLICATION = "accessibility_rich_application"
    CANVAS_APPLICATION = "canvas_application"
    VIRTUALIZED_APPLICATION = "virtualized_application"
    CODE_EDITOR = "code_editor"
    RICH_DOCUMENT_EDITOR = "rich_document_editor"
    VISUAL_ONLY = "visual_only"
    UNKNOWN = "unknown"


class InteractionMethod(str, Enum):
    DOM = "dom"
    ACCESSIBILITY = "accessibility"
    KEYBOARD = "keyboard"
    MOUSE = "mouse"
    SCREENSHOT = "screenshot"
    ADAPTER = "adapter"
    NAVIGATION = "navigation"
    INSPECTION = "inspection"
    ARTIFACT = "artifact"


class VerificationLevel(str, Enum):
    EXECUTED = "executed"
    OBSERVED = "observed"
    VERIFIED = "verified"


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ExecutionError(BaseModel):
    type: ErrorType
    message: str
    is_retriable: bool = True


class TaskBudget(BaseModel):
    max_actions: int = 60
    max_actions_per_step: int = 5
    max_time_seconds: int = 300
    max_consecutive_failures: int = 4
    max_replans: int = 2


class ObservationConfig(BaseModel):
    max_elements: int = 250
    viewport_margin: float = 1.0
    max_text_chars: int = 16000
    max_headings: int = 50
    max_accessibility_nodes: int = 120
    include_offscreen_important: bool = True


class BrowserTask(BaseModel):
    task_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    objective: str
    instructions: List[str] = Field(default_factory=list)
    expected_outcome: Optional[str] = None
    constraints: List[str] = Field(default_factory=list)
    context: Dict[str, Any] = Field(default_factory=dict)
    budget: TaskBudget = Field(default_factory=TaskBudget)


class Milestone(BaseModel):
    milestone_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    description: str
    completion_condition: str
    complexity: str = "reasoning"
    status: MilestoneStatus = MilestoneStatus.PENDING
    satisfaction_evidence: Optional[str] = None


class LocalTrajectory(BaseModel):
    trajectory_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    objective: str
    milestones: List[Milestone]
    version: int = 1
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class PlanItem(BaseModel):
    description: str
    status: MilestoneStatus = MilestoneStatus.PENDING
    evidence: Optional[str] = None


class TabRef(BaseModel):
    tab_id: int | str
    title: str
    url: str
    active: bool = False


class ElementNode(BaseModel):
    element_ref: int
    tag_name: str
    text: Optional[str] = None
    role: str = ""
    label: str = ""
    placeholder: str = ""
    type: str = ""
    href: str = ""
    is_editable: bool = False
    frame_id: str = "main"
    dialog_scope: str = ""
    record_identity: str = ""
    in_active_dialog: bool = False
    attributes: Dict[str, str] = Field(default_factory=dict)
    is_interactive: bool = True
    is_visible: bool = True
    in_viewport: bool = False
    bounding_box: Optional[Dict[str, int]] = None


class ScreenshotRef(BaseModel):
    screenshot_id: str
    page_id: str = ""
    url: str = ""
    viewport: Dict[str, int] = Field(default_factory=dict)
    scroll: Dict[str, int] = Field(default_factory=dict)
    crop_region: Optional[Dict[str, int]] = None
    som_enabled: bool = False
    som_marks_count: int = 0
    captured_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    expires_at: datetime
    artifact_path: str


class AccessibilityNode(BaseModel):
    node_id: str = ""
    role: str = ""
    name: str = ""
    value: Optional[str] = None
    checked: Optional[bool | str] = None
    selected: Optional[bool] = None
    focused: bool = False
    disabled: bool = False
    bounds: Optional[Dict[str, int]] = None
    parent_id: Optional[str] = None
    backend_node_id: Optional[int] = None
    depth: int = 0
    child_count: int = 0


class FrameRef(BaseModel):
    frame_id: str
    name: str = ""
    url: str = ""
    origin: str = ""
    same_origin: bool = True
    is_main: bool = False
    has_editable: bool = False
    interactive_count: int = 0
    signals: List[str] = Field(default_factory=list)


class EditorSignal(BaseModel):
    canvas_count: int = 0
    large_canvas_count: int = 0
    contenteditable_count: int = 0
    hidden_textarea_count: int = 0
    iframe_count: int = 0
    virtualized_markers: List[str] = Field(default_factory=list)
    editor_markers: List[str] = Field(default_factory=list)
    has_visual_content: bool = False
    likely_app_type: Optional[str] = None
    active_adapter: Optional[str] = None


class FocusedElementInfo(BaseModel):
    tag_name: str = ""
    role: str = ""
    label: str = ""
    name: str = ""
    element_ref: Optional[int] = None
    is_editable: bool = False
    is_contenteditable: bool = False
    in_frame: bool = False
    frame_id: str = ""
    frame_url: str = ""
    value_preview: str = ""
    bounding_box: Optional[Dict[str, int]] = None


class EvidenceRecord(BaseModel):
    evidence_id: str
    kind: str
    url: str = ""
    summary: str = ""
    verification_level: VerificationLevel = VerificationLevel.OBSERVED
    data: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class BrowserObservation(BaseModel):
    observation_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    url: str = ""
    title: str = ""
    page_identity: str = ""
    tabs: List[TabRef] = Field(default_factory=list)
    active_tab_id: Optional[int | str] = None
    dom_elements: List[ElementNode] = Field(default_factory=list)
    screenshot_path: Optional[str] = None
    screenshot_ref: Optional[ScreenshotRef] = None
    viewport_size: Dict[str, int] = Field(default_factory=dict)
    scroll_position: Dict[str, int] = Field(default_factory=dict)
    page_text: str = ""
    browser_errors: List[str] = Field(default_factory=list)
    page_fingerprint: str = ""
    headings: List[str] = Field(default_factory=list)
    total_interactive_elements: int = 0
    included_interactive_elements: int = 0
    observation_truncated: bool = False
    collection_scope: str = "viewport_plus_buffer"
    page_capability: PageCapability = PageCapability.UNKNOWN
    capability_confidence: float = 0.0
    capability_signals: List[str] = Field(default_factory=list)
    observation_confidence: float = 1.0
    focused_element: Optional[FocusedElementInfo] = None
    frames: List[FrameRef] = Field(default_factory=list)
    editor_signals: EditorSignal = Field(default_factory=EditorSignal)
    accessibility_summary: Optional[str] = None
    accessibility_nodes: List[AccessibilityNode] = Field(default_factory=list)
    accessibility_truncated: bool = False
    has_blocking_overlay: bool = False
    active_dialog: Optional[Dict[str, str]] = None
    surface_regions: Dict[str, str] = Field(default_factory=dict)


class ToolCall(BaseModel):
    tool_name: str
    arguments: Dict[str, Any]
    call_id: str = Field(default_factory=lambda: str(uuid.uuid4()))


class ToolResult(BaseModel):
    success: bool
    output: Any = None
    error: Optional[ExecutionError] = None
    execution_method: Optional[str] = None
    interaction_method: Optional[InteractionMethod] = None
    verification_level: Optional[VerificationLevel] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class ActionRecord(BaseModel):
    record_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    milestone_id: str = ""
    step_number: int = 0
    observation: BrowserObservation
    llm_intent: str
    tool_call: ToolCall
    tool_result: ToolResult
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    page_fingerprint: str = ""
    interaction_method: Optional[InteractionMethod] = None
    evidence_ids: List[str] = Field(default_factory=list)
    duration_ms: float = 0.0
    ended_batch: bool = False


class AgentOutput(BaseModel):
    evaluation: str = ""
    memory: str = ""
    next_goal: str = ""
    plan: List[str] = Field(default_factory=list)
    actions: List[ToolCall] = Field(default_factory=list)
    done: bool = False
    evidence: str = ""
    needs_human: bool = False
    human_reason: str = ""
    replan: bool = False
    replan_reason: str = ""


class HumanInterventionState(BaseModel):
    reason: str
    prompt: str
    context: Dict[str, Any]


class RecoveryState(BaseModel):
    target_attempts: Dict[str, int] = Field(default_factory=dict)
    target_diagnostics: Dict[str, str] = Field(default_factory=dict)
    no_progress_streak: int = 0
    no_progress_seconds: float = 0.0


class BrowserAgentState(BaseModel):
    task: BrowserTask
    agent_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    status: AgentStatus = AgentStatus.INITIALIZING
    trajectory: Optional[LocalTrajectory] = None
    current_milestone_id: Optional[str] = None
    current_observation: Optional[BrowserObservation] = None
    action_history: List[ActionRecord] = Field(default_factory=list)
    errors: List[ExecutionError] = Field(default_factory=list)
    consecutive_failures: int = 0
    done_rejections: int = 0
    total_actions: int = 0
    total_replans: int = 0
    human_intervention_count: int = 0
    recovery_state: RecoveryState = Field(default_factory=RecoveryState)
    action_outcomes: List[Dict[str, Any]] = Field(default_factory=list)
    collection_state: Dict[str, Any] = Field(default_factory=dict)
    coverage_summary: Dict[str, Any] = Field(default_factory=dict)
    start_time: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    human_intervention: Optional[HumanInterventionState] = None
    step_number: int = 0
    current_goal: str = ""
    plan_items: List[PlanItem] = Field(default_factory=list)
    memory_notes: List[str] = Field(default_factory=list)
    last_model_output: Optional[AgentOutput] = None
    last_loop_warning: Optional[str] = None
    final_answer: str = ""
    verified_evidence: List[str] = Field(default_factory=list)
    verification_level: VerificationLevel = VerificationLevel.EXECUTED
    artifact_paths: List[str] = Field(default_factory=list)


class Artifact(BaseModel):
    type: str
    path: str
    description: str


class ExecutionMetadata(BaseModel):
    total_actions: int = 0
    total_time_seconds: float = 0.0
    replans: int = 0
    human_interventions: int = 0
    recovery_state: Dict[str, Any] = Field(default_factory=dict)
    action_outcomes: List[Dict[str, Any]] = Field(default_factory=list)
    collection_state: Dict[str, Any] = Field(default_factory=dict)
    coverage_summary: Dict[str, Any] = Field(default_factory=dict)


class OutcomeEvaluation(BaseModel):
    objective_achieved: bool
    verification_level: VerificationLevel = VerificationLevel.EXECUTED
    evidence: List[str] = Field(default_factory=list)
    unmet_conditions: List[str] = Field(default_factory=list)


class BrowserTaskResult(BaseModel):
    task_id: str
    status: TaskStatus
    summary: str
    outcome: OutcomeEvaluation
    artifacts: List[Artifact] = Field(default_factory=list)
    errors: List[ExecutionError] = Field(default_factory=list)
    execution_metadata: ExecutionMetadata = Field(default_factory=ExecutionMetadata)
