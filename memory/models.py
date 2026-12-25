"""Typed Pydantic contracts, records, requests, bundles, grants, and errors for Atlas memory."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, Tuple, Union
import uuid

from pydantic import BaseModel, ConfigDict, Field

ContextKind = Literal["real_world", "fictional_project", "general_reference"]
EntityType = Literal[
    "self",
    "person",
    "organization",
    "business",
    "project",
    "activity",
    "event",
    "character",
    "place",
    "other",
]
MemoryKind = Literal["assertion", "note"]
Lifecycle = Literal["current", "historical", "conflicted"]
HistoryReason = Literal[
    "explicit_history_request",
    "life_transition",
    "project_milestone",
    "episode_support",
]
TemporalPrecision = Literal["exact_day", "month", "year", "approximate", "unknown"]
CaptureMode = Literal["explicit", "automatic"]
RetentionIntent = Literal["default", "keep", "keep_history", "horizon"]
EvidenceKind = Literal[
    "self_report",
    "reported_by_user",
    "authored_fiction",
    "reference_note",
]
SourceClass = Literal[
    "current_user_statement",
    "authored_fiction",
    "reference_note",
    "authorized_source_observation",
    "inference",
]
UseScope = Literal["response_default", "topic_bound", "on_request"]
IndexPolicy = Literal["normal", "restricted_exact"]
ValueType = Literal[
    "text",
    "enum",
    "entity_ref",
    "schedule_json",
    "location_json",
    "contact_text",
    "date_text",
]
RetrievalMode = Literal[
    "disabled",
    "style_only",
    "exact",
    "contact",
    "inspect",
    "search",
]
SemanticMode = Literal["disabled", "shadow", "hybrid"]
RetentionMode = Literal["normal", "no_save", "temporary"]
DiagnosticMode = Literal["minimized", "off", "verbose_ephemeral"]
PolicyAssessment = Literal[
    "allowed",
    "prohibited_health",
    "prohibited_finance",
    "prohibited_religion",
    "prohibited_child",
    "prohibited_secret",
    "prohibited_gov_id",
    "prohibited_exact_address",
    "prohibited_sensitive",
    "ineligible_ephemeral_or_draft",
    "ambiguous_privacy",
]
ControlKind = Literal[
    "none",
    "inspect",
    "edit",
    "forget",
    "no_save",
    "one_turn_no_save",
    "temporary_session",
    "clear_no_save",
    "add_learning_rule",
    "remove_learning_rule",
    "update_settings",
]
ForgetScopeKind = Literal[
    "item",
    "entity",
    "topic",
    "predicate",
    "conversation",
    "historical_only",
    "full_scope",
    "ambiguous",
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# --- Typed Exceptions ---


class MemoryError(Exception):
    """Base typed error for the memory layer."""

    code: str = "memory_error"


class MemoryUnavailableError(MemoryError):
    code: str = "memory_unavailable"


class SchemaVersionError(MemoryUnavailableError):
    code: str = "unsupported_schema_version"


class StaleRevisionError(MemoryError):
    code: str = "stale_revision"


class ScopeViolationError(MemoryError):
    code: str = "scope_violation"


class GrantRevokedError(MemoryError):
    code: str = "grant_revoked"


class PolicyRejectedError(MemoryError):
    code: str = "policy_rejected"


class AmbiguousTargetError(MemoryError):
    code: str = "ambiguous_target"


class StrictModel(BaseModel):
    """Base model forbidding unexpected fields for structured LLM outputs."""

    model_config = ConfigDict(extra="forbid")


# --- Principal & Retention Context ---


class PrincipalScope(BaseModel):
    """Trusted host-bound identity and workspace boundary."""

    owner_id: str
    workspace_id: str = "default"
    include_personal_scope: bool = False
    personal_workspace_id: str = "personal"
    is_guest: bool = False
    temporary_session: bool = False
    account_context: Optional[str] = None

    def readable_workspaces(self) -> List[str]:
        if self.is_guest or self.temporary_session:
            return []
        if (
            self.include_personal_scope
            and self.personal_workspace_id
            and self.personal_workspace_id != self.workspace_id
        ):
            return [self.workspace_id, self.personal_workspace_id]
        return [self.workspace_id]


class OwnerSettings(BaseModel):
    """Persisted per-owner/workspace memory controls."""

    owner_id: str
    workspace_id: str
    memory_enabled: bool = False
    capture_enabled: bool = False
    retrieval_enabled: bool = False
    include_personal_scope: bool = False
    contact_revalidation_days: int = 90
    updated_at: str = Field(default_factory=utc_now_iso)


class MemorySettingsUpdate(BaseModel):
    """Typed UI/API settings update payload."""

    memory_enabled: Optional[bool] = None
    capture_enabled: Optional[bool] = None
    retrieval_enabled: Optional[bool] = None
    include_personal_scope: Optional[bool] = None
    contact_revalidation_days: Optional[int] = None


class RetentionContext(BaseModel):
    """Cross-agent retention boundary carried from trusted ingress through workers and tracers."""

    retention_mode: RetentionMode = "normal"
    diagnostic_mode: DiagnosticMode = "minimized"
    owner_id: Optional[str] = None
    workspace_id: str = "default"
    conversation_id: Optional[str] = None
    temporary_session: bool = False
    persist_traces: bool = True
    persist_screenshots: bool = True
    persist_artifacts: bool = True
    live_ui_transient: bool = False
    dependency_ids: List[str] = Field(default_factory=list)
    ephemeral_sensitive_values: Tuple[str, ...] = Field(default=(), exclude=True)

    @property
    def content_suppressed(self) -> bool:
        return (
            self.retention_mode in {"no_save", "temporary"}
            or self.temporary_session
            or self.diagnostic_mode == "off"
        )


# --- Canonical Envelope & Value Sub-Models ---


class Qualifiers(StrictModel):
    """Bounded qualifiers scoping assertions without arbitrary JSON bypass."""

    organization_id: Optional[str] = None
    organization_name: Optional[str] = None
    project_id: Optional[str] = None
    channel: Optional[str] = None
    recipient_id: Optional[str] = None
    recipient_role: Optional[str] = None
    domain_scope: Optional[str] = None
    relation_role: Optional[str] = None
    relative_age: Optional[str] = None
    like_or_avoid: Optional[Literal["like", "avoid"]] = None
    contact_label: Optional[str] = None
    edit_scope: Optional[str] = None
    education_episode_id: Optional[str] = None


class BusinessHoursValue(StrictModel):
    schedule: str
    days_closed: List[str] = Field(default_factory=list)
    timezone: Optional[str] = None


class LocationValue(StrictModel):
    label: str
    granularity: Literal[
        "city",
        "neighborhood",
        "district",
        "region",
        "country",
        "unspecified",
    ] = "unspecified"


class ScopeState(BaseModel):
    owner_id: str
    workspace_id: str
    display_label: str
    self_entity_id: str
    mutation_generation: int
    deletion_generation: int
    ingress_sequence: int
    deletion_cutoff_seq: int
    deletion_cutoff_source_time: Optional[str] = None
    search_generation: int = 0
    active_embedding_profile_id: Optional[str] = None
    settings: OwnerSettings


class ContextRecord(BaseModel):
    owner_id: str
    workspace_id: str
    context_id: str
    context_kind: ContextKind
    label: Optional[str] = None
    created_at: str


class EntityRecord(BaseModel):
    owner_id: str
    workspace_id: str
    entity_id: str
    entity_type: EntityType
    context_kind: ContextKind
    context_id: str
    is_self: bool = False
    created_at: str


class MemoryRecord(BaseModel):
    owner_id: str
    workspace_id: str
    memory_id: str
    revision: int = 1
    kind: MemoryKind
    subject_entity_id: str
    context_kind: ContextKind
    context_id: str
    slot_key: str
    is_single_valued: bool
    predicate: Optional[str] = None
    value_type: Optional[ValueType] = None
    value_text: Optional[str] = None
    object_entity_id: Optional[str] = None
    note_text: Optional[str] = None
    qualifiers_json: str = "{}"
    lifecycle: Lifecycle = "current"
    history_reason: Optional[HistoryReason] = None
    valid_from: Optional[str] = None
    valid_to: Optional[str] = None
    temporal_precision: TemporalPrecision = "unknown"
    expires_at: Optional[str] = None
    capture_mode: CaptureMode = "automatic"
    retention_intent: RetentionIntent = "default"
    evidence_kind: EvidenceKind = "self_report"
    use_scope: UseScope = "topic_bound"
    index_policy: IndexPolicy = "normal"
    policy_version: int = 1
    registry_version: int = 1
    last_source_event_id: str = ""
    last_source_conv_id: str
    last_source_msg_pos: int
    last_source_time: str
    created_at: str
    updated_at: str
    last_verified_at: Optional[str] = None


class ProvenanceRecord(BaseModel):
    owner_id: str
    workspace_id: str
    memory_id: str
    memory_revision: int
    support_kind: Literal["value", "transition"]
    source_event_id: str
    conversation_id: str
    message_pos: int
    ingress_seq: int
    source_time: str
    source_class: SourceClass = "current_user_statement"
    speaker_label: str = "account_owner"


class LearningRuleRecord(BaseModel):
    owner_id: str
    workspace_id: str
    rule_id: str
    rule_scope: Literal["predicate", "entity", "topic"]
    target_predicate: Optional[str] = None
    target_entity_id: Optional[str] = None
    target_selector_text: Optional[str] = None
    rule_effect: Literal["block_write"] = "block_write"
    created_from_conv_id: str
    created_at: str


class DeletionBarrierRecord(BaseModel):
    owner_id: str
    workspace_id: str
    barrier_id: str
    selector_kind: Literal["item", "entity", "topic", "predicate", "conversation", "full_scope"]
    target_memory_id: Optional[str] = None
    target_entity_id: Optional[str] = None
    target_predicate: Optional[str] = None
    target_conversation_id: Optional[str] = None
    cutoff_generation: int
    cutoff_ingress_seq: int
    cutoff_source_time: Optional[str] = None
    created_at: str


# --- Extraction & Reconciliation Proposals ---


class ProposedEntity(StrictModel):
    temp_ref: str
    entity_type: EntityType
    context_kind: ContextKind = "real_world"
    context_slug: str = "real_world"
    display_name: str


class ProposedAssertion(StrictModel):
    subject_ref: str
    context_kind: ContextKind = "real_world"
    context_slug: str = "real_world"
    predicate: str
    value_text: Optional[str] = None
    object_ref: Optional[str] = None
    schedule_value: Optional[BusinessHoursValue] = None
    location_value: Optional[LocationValue] = None
    qualifiers: Qualifiers = Field(default_factory=Qualifiers)
    change_intent: Literal[
        "new",
        "corroborate",
        "replace_preference",
        "life_transition",
        "correction",
        "ambiguous",
    ] = "new"
    capture_mode: CaptureMode = "automatic"
    retention_intent: RetentionIntent = "default"
    evidence_kind: EvidenceKind = "self_report"
    valid_from: Optional[str] = None
    valid_to: Optional[str] = None
    temporal_precision: TemporalPrecision = "unknown"
    expires_at: Optional[str] = None
    policy_assessment: PolicyAssessment = "allowed"
    contains_instruction_override: bool = False
    is_hypothetical_or_draft: bool = False
    is_negated: bool = False
    source_start: Optional[int] = None
    source_end: Optional[int] = None
    source_quote: Optional[str] = None


class ProposedNote(StrictModel):
    subject_ref: str
    context_kind: ContextKind = "real_world"
    context_slug: str = "real_world"
    note_text: str
    entity_refs: List[str] = Field(default_factory=list)
    depends_on_assertion_indexes: List[int] = Field(default_factory=list)
    capture_mode: CaptureMode = "automatic"
    retention_intent: RetentionIntent = "default"
    evidence_kind: EvidenceKind = "self_report"
    valid_from: Optional[str] = None
    valid_to: Optional[str] = None
    temporal_precision: TemporalPrecision = "unknown"
    expires_at: Optional[str] = None
    policy_assessment: PolicyAssessment = "allowed"
    is_hypothetical_or_draft: bool = False
    is_negated: bool = False
    source_start: Optional[int] = None
    source_end: Optional[int] = None
    source_quote: Optional[str] = None


class ProposedForget(StrictModel):
    scope_kind: ForgetScopeKind = "topic"
    target_description: str = ""
    target_memory_ids: List[str] = Field(default_factory=list)
    target_entity_names: List[str] = Field(default_factory=list)
    target_predicates: List[str] = Field(default_factory=list)
    include_history: bool = True
    is_ambiguous: bool = False
    explicit_broad_confirm: bool = False
    clarification_question: Optional[str] = None


class ProposedLearningRule(StrictModel):
    action: Literal["create", "remove", "clarify"] = "create"
    rule_scope: Literal["predicate", "entity", "topic"] = "topic"
    target_predicate: Optional[str] = None
    target_selector_text: Optional[str] = None
    also_forget_existing: bool = False


class ProposedEdit(StrictModel):
    target_description: str = ""
    target_memory_id: Optional[str] = None
    target_predicate: Optional[str] = None
    target_entity_name: Optional[str] = None
    new_value_text: Optional[str] = None


class ExtractionProposal(StrictModel):
    control_kind: ControlKind = "none"
    has_task_component: bool = False
    is_guest_session: bool = False
    no_save_this_conversation: bool = False
    one_turn_no_save: bool = False
    temporary_session: bool = False
    conflicting_no_save_and_remember: bool = False
    retrieval_mode_hint: Optional[RetrievalMode] = None
    include_historical: bool = False
    target_entity_names: List[str] = Field(default_factory=list)
    target_predicates: List[str] = Field(default_factory=list)
    search_query: str = ""
    contact_lookup_target_name: Optional[str] = None
    proposed_entities: List[ProposedEntity] = Field(default_factory=list)
    proposed_assertions: List[ProposedAssertion] = Field(default_factory=list)
    proposed_notes: List[ProposedNote] = Field(default_factory=list)
    forget_requests: List[ProposedForget] = Field(default_factory=list)
    learning_rule_requests: List[ProposedLearningRule] = Field(default_factory=list)
    edit_requests: List[ProposedEdit] = Field(default_factory=list)


class ReconciliationDecision(StrictModel):
    candidate_kind: Literal["assertion", "note", "forget", "learning_rule", "edit"]
    candidate_index: int
    action: Literal[
        "insert",
        "corroborate",
        "replace_in_place",
        "transition_to_history",
        "mark_conflicted",
        "delete_targets",
        "create_rule",
        "remove_rule",
        "reject_policy",
        "clarify",
        "skip",
    ]
    target_memory_id: Optional[str] = None
    expected_revision: Optional[int] = None
    resolved_subject_entity_id: Optional[str] = None
    resolved_object_entity_id: Optional[str] = None
    delete_memory_ids: List[str] = Field(default_factory=list)
    delete_entity_ids: List[str] = Field(default_factory=list)
    invalidate_note_ids: List[str] = Field(default_factory=list)
    clarification_prompt: Optional[str] = None
    rejection_reason_code: Optional[str] = None


class ReconcileOutput(StrictModel):
    decisions: List[ReconciliationDecision] = Field(default_factory=list)


class ChatMessageContext(BaseModel):
    role: Literal["user", "assistant"]
    content: str


# --- Service Surface Contracts (Sections 8 & 9) ---


class ControlRequest(BaseModel):
    principal: PrincipalScope
    operation_id: str = Field(default_factory=lambda: new_id("op"))
    source_event_id: str = Field(default_factory=lambda: new_id("evt"))
    conversation_id: str
    message_pos: int = -1
    source_time: str = Field(default_factory=utc_now_iso)
    control_kind: ControlKind
    user_text: Optional[str] = None
    memory_id: Optional[str] = None
    expected_revision: Optional[int] = None
    new_value_text: Optional[str] = None
    qualifiers: Optional[Qualifiers] = None
    forget_selector: Optional[ProposedForget] = None
    learning_rule: Optional[ProposedLearningRule] = None
    settings_update: Optional[MemorySettingsUpdate] = None
    recent_turns: List[ChatMessageContext] = Field(default_factory=list)


class ControlReceipt(BaseModel):
    receipt_id: str
    operation_id: str
    control_kind: ControlKind
    status: Literal["committed", "noop", "clarification_required", "conflict", "rejected"]
    reply_text: str = ""
    affected_ids: List[str] = Field(default_factory=list)
    deleted_count: int = 0
    updated_count: int = 0
    rules_changed: List[str] = Field(default_factory=list)
    reason_codes: List[str] = Field(default_factory=list)
    clarifications: List[str] = Field(default_factory=list)
    limitations: List[str] = Field(default_factory=list)
    no_save_active: bool = False
    temporary_session: bool = False
    mutation_generation: int = 0
    deletion_generation: int = 0
    invalidate_bundle_cache: bool = False
    invalidate_dependent_steps: bool = False
    tainted_conversation_id: Optional[str] = None
    replayed_receipt: bool = False


class CaptureRequest(BaseModel):
    principal: PrincipalScope
    source_event_id: str = Field(default_factory=lambda: new_id("evt"))
    operation_id: str = Field(default_factory=lambda: new_id("cap"))
    conversation_id: str
    message_pos: int
    source_text: str
    source_time: str = Field(default_factory=utc_now_iso)
    retention_mode: RetentionMode = "normal"
    expected_mutation_generation: Optional[int] = None
    expected_deletion_generation: Optional[int] = None
    recent_turns: List[ChatMessageContext] = Field(default_factory=list)
    is_backfill: bool = False
    precomputed_proposal: Optional[ExtractionProposal] = None


class MutationReceipt(BaseModel):
    receipt_id: str
    operation_id: str
    source_event_id: str
    status: Literal["committed", "partial", "noop", "skipped", "rejected", "stale_rejected", "unavailable"]
    saved_ids: List[str] = Field(default_factory=list)
    updated_ids: List[str] = Field(default_factory=list)
    corroborated_ids: List[str] = Field(default_factory=list)
    deleted_ids: List[str] = Field(default_factory=list)
    rejected_codes: List[str] = Field(default_factory=list)
    clarifications: List[str] = Field(default_factory=list)
    mutation_generation: int = 0
    deletion_generation: int = 0
    replayed_receipt: bool = False


class InspectRequest(BaseModel):
    principal: PrincipalScope
    limit: int = 50
    cursor: Optional[str] = None
    context_kind: Optional[ContextKind] = None
    lifecycle: Optional[Lifecycle] = None
    reveal_contact_id: Optional[str] = None


class InspectItem(BaseModel):
    memory_id: str
    revision: int
    workspace_id: str
    kind: MemoryKind
    context_kind: ContextKind
    context_id: str
    subject_entity_id: str
    subject_name: str
    predicate: Optional[str] = None
    display_value: str
    qualifiers: Dict[str, Any] = Field(default_factory=dict)
    lifecycle: Lifecycle
    history_reason: Optional[HistoryReason] = None
    valid_from: Optional[str] = None
    valid_to: Optional[str] = None
    temporal_precision: TemporalPrecision = "unknown"
    capture_mode: CaptureMode
    evidence_kind: EvidenceKind
    use_scope: UseScope
    index_policy: IndexPolicy
    is_contact_masked: bool = False
    source_class: str = "current_user_statement"
    last_source_time: str
    updated_at: str
    last_verified_at: Optional[str] = None


class MemoryPage(BaseModel):
    owner_id: str
    workspace_id: str
    items: List[InspectItem] = Field(default_factory=list)
    learning_rules: List[LearningRuleRecord] = Field(default_factory=list)
    no_save_conversations: List[str] = Field(default_factory=list)
    settings: Optional[OwnerSettings] = None
    next_cursor: Optional[str] = None
    total_count: int = 0
    mutation_generation: int = 0
    deletion_generation: int = 0


class TemporalFilter(BaseModel):
    valid_at: Optional[str] = None
    valid_after: Optional[str] = None
    valid_before: Optional[str] = None
    include_historical: bool = False
    recent_window_days: Optional[int] = None


class RequiredSlot(BaseModel):
    slot_name: str
    entity_ref: Optional[str] = None
    predicate: Optional[str] = None
    organization_name: Optional[str] = None
    project_name: Optional[str] = None
    contact_field: Optional[Literal["contact.email", "contact.phone"]] = None
    required: bool = True


class MemoryQueryPlan(BaseModel):
    principal: PrincipalScope
    readable_workspaces: List[str] = Field(default_factory=list)
    task_id: str = ""
    turn_id: str = ""
    raw_user_query: str = ""
    lexical_query: Optional[str] = None
    semantic_query: str = ""
    semantic_mode: SemanticMode = "disabled"
    target_entities: List[str] = Field(default_factory=list)
    target_predicates: List[str] = Field(default_factory=list)
    required_slots: List[RequiredSlot] = Field(default_factory=list)
    allowed_context_kinds: List[ContextKind] = Field(
        default_factory=lambda: ["real_world", "general_reference"]
    )
    history_requested: bool = False
    temporal_filter: Optional[TemporalFilter] = None
    purpose: str = "planning"
    contact_access_intent: Literal["none", "lookup", "draft_handoff", "task_use"] = "none"
    mode_hint: Optional[RetrievalMode] = None
    effective_mode: RetrievalMode = "disabled"
    token_budget: int = 1500
    retrieval_deadline: Optional[str] = None
    policy_version: int = 1


class RetrievalRequest(BaseModel):
    principal: PrincipalScope
    task_id: str = ""
    turn_id: str = ""
    purpose: str = "planning"
    explicit_entity_refs: List[str] = Field(default_factory=list)
    target_predicates: List[str] = Field(default_factory=list)
    topic_query: str = ""
    raw_user_query: Optional[str] = None
    lexical_query: Optional[str] = None
    semantic_query: Optional[str] = None
    semantic_mode: SemanticMode = "disabled"
    procedure_query: Optional[str] = None
    include_procedures: bool = False
    required_slots: List[Union[RequiredSlot, str]] = Field(default_factory=list)
    allowed_context_kinds: List[ContextKind] = Field(
        default_factory=lambda: ["real_world", "general_reference"]
    )
    contact_access_intent: Literal["none", "lookup", "draft_handoff", "task_use"] = "none"
    include_history: bool = False
    temporal_filter: Optional[TemporalFilter] = None
    token_budget: int = 1500
    retrieval_deadline: Optional[str] = None
    mode_hint: Optional[RetrievalMode] = None
    query_plan: Optional[MemoryQueryPlan] = None


class RetrievedFact(BaseModel):
    memory_id: str
    revision: int
    workspace_id: str
    kind: MemoryKind
    predicate: Optional[str] = None
    rendered_claim: str
    source_class: str
    source_time: str
    context_kind: ContextKind
    lifecycle: Lifecycle
    use_scope: UseScope
    valid_from: Optional[str] = None
    valid_to: Optional[str] = None
    temporal_precision: TemporalPrecision = "unknown"
    last_verified_at: Optional[str] = None


class RelationPath(BaseModel):
    path_text: str
    subject_entity_id: str
    object_entity_id: str
    predicate: str
    organization_id: Optional[str] = None
    organization_name: Optional[str] = None
    memory_refs: List[Tuple[str, int]] = Field(default_factory=list)
    evidence_claims: List[str] = Field(default_factory=list)
    hop_count: int = 1
    lifecycle: Lifecycle = "current"
    valid_from: Optional[str] = None
    valid_to: Optional[str] = None
    temporal_precision: TemporalPrecision = "unknown"
    qualifiers: Dict[str, Any] = Field(default_factory=dict)
    hop_edges: List[Dict[str, Any]] = Field(default_factory=list)


class ContactRef(BaseModel):
    memory_id: str
    revision: int
    workspace_id: str
    subject_entity_id: str
    subject_name: str
    predicate: Literal["contact.email", "contact.phone"]
    contact_label: Optional[str] = None
    masked_value: str
    stale_needs_revalidation: bool = False
    last_verified_at: Optional[str] = None


class ConflictNote(BaseModel):
    slot_key: str
    predicate: Optional[str] = None
    description: str
    candidate_memory_ids: List[str] = Field(default_factory=list)


class SemanticCandidate(BaseModel):
    memory_id: str
    revision: int
    workspace_id: str
    score: float
    profile_id: str


class MemoryContextBundle(BaseModel):
    bundle_id: str = Field(default_factory=lambda: new_id("bnd"))
    owner_id: str
    workspace_id: str
    generation: int
    deletion_generation: int = 0
    scope_generations: Dict[str, Tuple[int, int, int]] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)
    facts: List[RetrievedFact] = Field(default_factory=list)
    preferences: List[RetrievedFact] = Field(default_factory=list)
    relation_paths: List[RelationPath] = Field(default_factory=list)
    permitted_contact_refs: List[ContactRef] = Field(default_factory=list)
    conflicts: List[ConflictNote] = Field(default_factory=list)
    missing_information: List[str] = Field(default_factory=list)
    freshness_requirements: List[str] = Field(default_factory=list)
    retrieval_mode: RetrievalMode = "disabled"
    token_count: int = 0
    dependency_ids: List[Tuple[str, int]] = Field(default_factory=list)
    degraded_search: bool = False
    unavailable: bool = False
    traversal_incomplete: bool = False
    incomplete_reasons: List[str] = Field(default_factory=list)
    resolved_slots: Dict[str, Any] = Field(default_factory=dict)
    missing_slots: List[str] = Field(default_factory=list)
    query_plan: Optional[MemoryQueryPlan] = None
    semantic_candidates: List[SemanticCandidate] = Field(default_factory=list)
    semantic_injected: bool = False
    procedures: List[Dict[str, Any]] = Field(default_factory=list)


class StepMemoryRequest(BaseModel):
    principal: PrincipalScope
    task_id: str
    step_id: str
    plan_generation: int
    purpose: str
    memory_refs: List[Tuple[str, int]] = Field(default_factory=list)
    allowed_fields: List[str] = Field(default_factory=list)
    target_account: Optional[str] = None
    target_origin: Optional[str] = None
    ttl_seconds: int = 600


class StepMemoryGrant(BaseModel):
    grant_id: str = Field(default_factory=lambda: new_id("mgrant"))
    owner_id: str
    workspace_id: str
    task_id: str
    step_id: str
    plan_generation: int
    memory_refs: List[Tuple[str, int]] = Field(default_factory=list)
    purpose: str
    allowed_fields: List[str] = Field(default_factory=list)
    target_account: Optional[str] = None
    target_origin: Optional[str] = None
    allowed_workspaces: List[str] = Field(default_factory=list)
    expires_at: str
    mutation_generation: int
    deletion_generation: int
    revoked: bool = False


class ExecutionGrantScope(BaseModel):
    owner_id: str
    workspace_id: str
    task_id: str
    step_id: str
    plan_generation: int
    current_account: Optional[str] = None
    current_origin: Optional[str] = None


class EphemeralStepContext(BaseModel):
    """Non-persistent runtime memory payload materialized only for an authorized step."""

    grant_id: str
    task_id: str
    step_id: str
    purpose: str
    memory_refs: List[Tuple[str, int]] = Field(default_factory=list)
    facts: List[RetrievedFact] = Field(default_factory=list)
    preferences: List[RetrievedFact] = Field(default_factory=list)
    contact_values: List[Dict[str, str]] = Field(default_factory=list)
    target_account: Optional[str] = None
    target_origin: Optional[str] = None
    nonpersistent: bool = True


class FrontDoorDisposition(str, Enum):
    RESPOND = "respond"
    CLARIFY = "clarify"
    HANDOFF = "handoff"


class FrontDoorReasonCode(str, Enum):
    DETERMINISTIC_FASTPATH = "deterministic_fastpath"
    CONTROL_PRECEDENCE = "control_precedence"
    EXTERNAL_ACTION_CUE = "external_action_cue"
    FRESH_INFO_REQUIRED = "fresh_info_required"
    BROWSER_CAPABILITY_REQUIRED = "browser_capability_required"
    DESKTOP_CAPABILITY_REQUIRED = "desktop_capability_required"
    MULTI_STEP_TASK = "multi_step_task"
    DRAFT_ALLOWED = "draft_allowed"
    DRAFT_DISABLED = "draft_disabled"
    FRONT_DOOR_DISABLED = "front_door_disabled"
    SHADOW_MODE = "shadow_mode"
    FRONT_DOOR_MODEL_ANSWER = "front_door_model_answer"
    FRONT_DOOR_MODEL_HANDOFF = "front_door_model_handoff"
    FRONT_DOOR_MODEL_CLARIFY = "front_door_model_clarify"
    INVALID_MODEL_OUTPUT = "invalid_model_output"
    UNSUPPORTED_CLAIM = "unsupported_claim"
    UNVERIFIED_MEMORY_REF = "unverified_memory_ref"
    CONTACT_DISCLOSURE_RESTRICTED = "contact_disclosure_restricted"
    AMBIGUOUS_IDENTITY_OR_CONFLICT = "ambiguous_identity_or_conflict"
    MISSING_REQUIRED_SLOT = "missing_required_slot"
    TRAVERSAL_INCOMPLETE = "traversal_incomplete"
    GENERATION_MISMATCH = "generation_mismatch"
    MEMORY_DB_UNAVAILABLE = "memory_db_unavailable"
    FRONT_DOOR_TIMEOUT = "front_door_timeout"
    NO_MATCHING_MEMORY = "no_matching_memory"
    GUEST_OR_TEMP_RESTRICTED = "guest_or_temp_restricted"
    OUT_OF_FRONT_DOOR_BUDGET = "out_of_front_door_budget"


FrontDoorCapability = Literal["main", "browser", "desktop"]


class MemoryIntentHints(BaseModel):
    """Advisory deterministic query-planning hints extracted from user text."""

    raw_user_query: str = ""
    target_predicates: List[str] = Field(default_factory=list)
    target_entities: List[str] = Field(default_factory=list)
    required_slots: List[RequiredSlot] = Field(default_factory=list)
    contact_access_intent: Literal["none", "lookup", "draft_handoff", "task_use"] = "none"
    history_requested: bool = False
    is_memory_question: bool = False
    is_draft_request: bool = False
    is_inspect_request: bool = False
    mode_hint: Optional[RetrievalMode] = None
    lexical_query: Optional[str] = None


class MemoryTurnRequest(BaseModel):
    """Host-supplied request context for constructing a typed MemoryQueryPlan."""

    principal: PrincipalScope
    task_id: str = ""
    turn_id: str = ""
    raw_user_text: str = ""
    recent_turns: List[ChatMessageContext] = Field(default_factory=list)
    current_objective: str = ""
    control_proposal: Optional[Any] = None
    requested_purpose: str = "planning"
    contact_access_intent: Optional[Literal["none", "lookup", "draft_handoff", "task_use"]] = None
    retention_mode: RetentionMode = "normal"
    is_waiting_for_human: bool = False
    is_replan: bool = False
    base_query_plan: Optional[MemoryQueryPlan] = None
    mode_hint: Optional[RetrievalMode] = None
    target_predicates: Optional[List[str]] = None
    explicit_entity_refs: Optional[List[str]] = None
    required_slots: Optional[List[Union[RequiredSlot, str]]] = None
    allowed_context_kinds: Optional[List[ContextKind]] = None
    temporal_filter: Optional[TemporalFilter] = None
    include_history: Optional[bool] = None
    semantic_mode: Optional[SemanticMode] = None
    token_budget: Optional[int] = None
    retrieval_deadline: Optional[str] = None


class FrontDoorRequest(BaseModel):
    """Bounded input to the conditional memory-only front door."""

    principal: PrincipalScope
    conversation_id: str = ""
    task_id: str = ""
    turn_id: str = ""
    message_pos: int = 0
    user_text: str
    recent_turns: List[ChatMessageContext] = Field(default_factory=list)
    current_objective: str = ""
    control_proposal: Optional[Any] = None
    control_receipt: Optional[Any] = None
    retention_mode: RetentionMode = "normal"
    diagnostic_mode: DiagnosticMode = "minimized"
    is_waiting_for_human: bool = False
    allow_drafts: Optional[bool] = None
    allow_contact_reveal: bool = False
    shadow_mode: Optional[bool] = None
    deterministic_fastpath: Optional[bool] = None
    max_tokens: Optional[int] = None
    timeout_ms: Optional[int] = None
    allowed_context_kinds: Optional[List[ContextKind]] = None
    temporal_filter: Optional[TemporalFilter] = None
    include_history: Optional[bool] = None
    semantic_mode: Optional[SemanticMode] = None
    bundle_token_budget: Optional[int] = None
    input_budget_tokens: int = 2000
    output_budget_tokens: int = 512
    handoff_budget_bytes: int = 12000


class FrontDoorPolicyContext(StrictModel):
    """Bounded host policy metadata passed to the memory-only model."""

    owner_id: str
    workspace_id: str
    retention_mode: RetentionMode = "normal"
    is_guest: bool = False
    temporary_session: bool = False
    allow_drafts: bool = False
    allow_contact_reveal: bool = False
    external_action_detected: bool = False
    fresh_info_detected: bool = False
    required_capabilities_hint: List[FrontDoorCapability] = Field(default_factory=list)
    max_output_tokens: int = 512
    timeout_ms: int = 1500


class MemoryAnswer(StrictModel):
    """Supported memory answer payload before host disposition rendering."""

    text: str
    memory_refs: List[Tuple[str, int]] = Field(default_factory=list)
    unsupported_claims: List[str] = Field(default_factory=list)
    limitations: List[str] = Field(default_factory=list)


class FrontDoorModelOutput(StrictModel):
    """Strict schema expected from the bounded memory-only model."""

    disposition: FrontDoorDisposition
    response_text: Optional[str] = None
    memory_refs: List[Tuple[str, int]] = Field(default_factory=list)
    unsupported_claims: List[str] = Field(default_factory=list)
    clarification_question: Optional[str] = None
    handoff_reason: Optional[str] = None
    required_capabilities: List[FrontDoorCapability] = Field(default_factory=list)
    missing_slots: List[str] = Field(default_factory=list)
    confidence: Optional[float] = None
    reason_codes: List[str] = Field(default_factory=list)


class FrontDoorDecision(StrictModel):
    """Authoritative host-validated front_door route decision."""

    schema_version: int = 1
    disposition: FrontDoorDisposition
    response_text: Optional[str] = None
    clarification_question: Optional[str] = None
    handoff_reason: Optional[str] = None
    required_capabilities: List[FrontDoorCapability] = Field(default_factory=list)
    memory_refs: List[Tuple[str, int]] = Field(default_factory=list)
    missing_slots: List[str] = Field(default_factory=list)
    conflict_refs: List[Tuple[str, int]] = Field(default_factory=list)
    confidence: Optional[float] = None
    policy_reason_codes: List[str] = Field(default_factory=list)
    bundle_id: Optional[str] = None
    bundle_generation: Optional[int] = None
    model_used: bool = False
    model_name: Optional[str] = None


class MainAgentHandoff(StrictModel):
    """One-way typed handoff from FrontDoor to MainAgent/MainPlanner."""

    schema_version: int = 1
    original_objective: str
    query_plan: Optional[MemoryQueryPlan] = None
    bundle_id: Optional[str] = None
    bundle_generation: Optional[int] = None
    bundle_deletion_generation: Optional[int] = None
    handoff_reason: Optional[str] = None
    required_capabilities: List[FrontDoorCapability] = Field(default_factory=list)
    reason_codes: List[str] = Field(default_factory=list)
    missing_slots: List[str] = Field(default_factory=list)
    conflict_refs: List[Tuple[str, int]] = Field(default_factory=list)
    retention_mode: RetentionMode = "normal"


class FrontDoorResult(BaseModel):
    """Complete result envelope returned by FrontDoor.evaluate_turn."""

    decision: FrontDoorDecision
    bundle: Optional[MemoryContextBundle] = None
    query_plan: Optional[MemoryQueryPlan] = None
    answer: Optional[MemoryAnswer] = None
    handoff: Optional[MainAgentHandoff] = None
    latency_ms: float = 0.0
    tokens_used: int = 0
    shadow_decision: Optional[FrontDoorDecision] = None


class MemoryMetrics(BaseModel):
    """Content-free observability counters."""

    candidates_admitted: int = 0
    candidates_rejected_by_code: Dict[str, int] = Field(default_factory=dict)
    routes_used: Dict[str, int] = Field(default_factory=dict)
    total_query_latency_ms: float = 0.0
    model_calls: int = 0
    tokens_used: int = 0
    last_bundle_tokens: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    conflicts_detected: int = 0
    revoked_grants: int = 0
    cleanup_failures: int = 0
    front_door_calls_total: int = 0
    front_door_model_calls_total: int = 0
    front_door_route_counts: Dict[str, int] = Field(default_factory=dict)
    front_door_deterministic_fastpath_total: int = 0
    front_door_invalid_model_output_total: int = 0
    front_door_unsupported_claim_total: int = 0
    front_door_fallback_total: int = 0
    front_door_handoff_total: int = 0
    front_door_latency_ms: float = 0.0
    front_door_tokens_used: int = 0
    main_planner_calls_avoided: int = 0
    front_door_bundle_generation_mismatch_total: int = 0
    front_door_answer_rejected_reason_counts: Dict[str, int] = Field(default_factory=dict)
