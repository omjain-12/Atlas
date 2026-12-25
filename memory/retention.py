"""Cross-agent retention context propagation, diagnostic minimization, and segment invalidation."""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import re
import threading
from typing import Any, Deque, Dict, Iterable, Iterator, List, Optional, Set

from .models import DiagnosticMode, RetentionContext, RetentionMode, utc_now_iso

_ACTIVE_RETENTION: ContextVar[Optional[RetentionContext]] = ContextVar(
    "atlas_memory_retention_context", default=None
)
_THREAD_LOCK = threading.Lock()
_THREAD_RETENTION: Dict[int, RetentionContext] = {}

# Fields carrying raw user/model/page prose suppressed in minimized or off diagnostic modes.
_CONTENT_FIELDS = {
    "content",
    "prompt",
    "system_prompt",
    "raw",
    "reasoning_content",
    "messages",
    "page_text",
    "page_text_preview",
    "deliverable_contents",
    "worker_kwargs",
    "summary",
    "answer",
    "objective",
    "description",
    "instructions",
    "constraints",
    "expected_outcome",
    "arguments",
    "output",
    "observation",
    "human_reason",
    "human_prompt",
    "human_context",
    "human_intervention",
    "screenshot_path",
    "screenshot_data_uri",
    "screenshot_data_url",
    "attached_images",
    "error",
    "errors",
    "unmet_conditions",
    "evidence",
    "result",
    "task",
    "response_text",
    "final_answer",
    "clarification_question",
    "handoff_reason",
    "original_objective",
    "user_text",
}
_MINIMIZED_ALLOWED_FIELDS = {
    "schema_version",
    "session_id",
    "run_id",
    "task_id",
    "sequence",
    "step",
    "step_id",
    "id",
    "timestamp",
    "phase",
    "event",
    "agent",
    "agent_type",
    "source",
    "source_agent",
    "kind",
    "action",
    "operation",
    "status",
    "intent",
    "response_type",
    "model",
    "role",
    "attempt",
    "plan_generation",
    "mutation_generation",
    "deletion_generation",
    "search_generation",
    "duration_ms",
    "elapsed_seconds",
    "usage",
    "raw_usage",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cached_tokens",
    "reasoning_tokens",
    "prompt_chars",
    "system_chars",
    "total_prompt_chars",
    "raw_chars",
    "reasoning_chars",
    "message_count",
    "steps_completed",
    "steps_failed",
    "steps_total",
    "reason_code",
    "reason_codes",
    "rejected_codes",
    "error_type",
    "step_succeeded",
    "objective_achieved",
    "needs_replanning",
    "needs_clarification",
    "requires_gui",
    "requires_human_approval",
    "tool_name",
    "success",
    "verification_level",
    "interaction_method",
    "ends_batch",
    "finish_reason",
    "retriable",
    "retry_count",
    "memory_receipts",
    "receipt_id",
    "operation_id",
    "source_event_id",
    "control_kind",
    "affected_ids",
    "saved_ids",
    "updated_ids",
    "corroborated_ids",
    "deleted_ids",
    "replayed_receipt",
    "no_save_active",
    "temporary_session",
    "retention_mode",
    "diagnostic_mode",
    "trace_path",
    "trace_html_path",
    "llm_phase",
    "rulebook_enabled",
    "rulebook_version",
    "rulebook_hash",
    "pack_ids",
    "rule_ids",
    "skill_ids",
    "static_chars",
    "dynamic_chars",
    "tool_schema_hash",
    "cache_prefix_key",
    "cache_capability_state",
    "provider",
    "cached_tokens_known",
    "cache_status",
    "cache_write_tokens",
    "cache_key_applied",
    "system_prompt_override",
    "dependencies",
    "memory_purpose",
    "allowed_memory_fields",
    "memory_grant_id",
    "page_capability",
    "capability",
    "observation_id",
    "page_identity",
    "active_tab_id",
    "tab_id",
    "milestone_id",
    "channel_id",
    "owner_id",
    "workspace_id",
    "bundle_id",
    "retrieval_mode",
    "disposition",
    "shadow_disposition",
    "bundle_generation",
    "model_used",
    "model_name",
    "fact_count",
    "conflict_count",
    "missing_slot_count",
    "latency_ms",
    "tokens_used",
    "policy_reason_codes",
    "required_capabilities",
    "missing_slots",
}
_MINIMIZED_ALLOWED_CONTAINERS = {
    "data",
    "worker_context",
    "usage",
    "raw_usage",
    "token_usage",
    "steps",
    "new_steps",
    "memory_receipts",
    "outcome",
    "human_intervention",
    "request",
    "decision",
    "artifacts",
    "metrics",
    "rulebook",
    "recovery_state",
    "coverage_summary",
    "task",
    "pack_ids",
    "rule_ids",
    "skill_ids",
    "dependencies",
    "affected_ids",
    "saved_ids",
    "updated_ids",
    "corroborated_ids",
    "deleted_ids",
    "rejected_codes",
    "reason_codes",
    "allowed_memory_fields",
    "requested_memory_refs",
    "memory_evidence",
    "candidates",
    "channels_used",
    "policy_reason_codes",
    "required_capabilities",
    "missing_slots",
}
_NEVER_PERSIST_FIELDS = {
    "memory_context",
    "memory_bundle",
    "ephemeral_memory_bundle",
    "retrieved_memory_inputs",
    "ephemeral_step_context",
    "ephemeral_step_contexts",
    "ephemeral_sensitive_values",
    "contact_values",
    "permitted_contact_refs",
    "front_door_decision",
    "front_door_handoff",
    "shadow_decision",
    "front_door_prompt",
}


def get_retention_context() -> Optional[RetentionContext]:
    ctx = _ACTIVE_RETENTION.get()
    if ctx is not None:
        return ctx
    with _THREAD_LOCK:
        return _THREAD_RETENTION.get(threading.get_ident())


_EPHEMERAL_FILES_LOCK = threading.Lock()
_EPHEMERAL_FILES: Dict[int, List[str]] = {}


def register_ephemeral_temp_file(path: str) -> None:
    tid = threading.get_ident()
    with _EPHEMERAL_FILES_LOCK:
        _EPHEMERAL_FILES.setdefault(tid, []).append(path)


def cleanup_ephemeral_temp_files() -> None:
    import os

    tid = threading.get_ident()
    with _EPHEMERAL_FILES_LOCK:
        paths = _EPHEMERAL_FILES.pop(tid, [])
    for p in paths:
        try:
            if p and os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass


@contextmanager
def bind_retention_context(ctx: Optional[RetentionContext]) -> Iterator[Optional[RetentionContext]]:
    if ctx is None:
        yield get_retention_context()
        return
    tid = threading.get_ident()
    token = _ACTIVE_RETENTION.set(ctx)
    with _THREAD_LOCK:
        prev = _THREAD_RETENTION.get(tid)
        _THREAD_RETENTION[tid] = ctx
    try:
        yield ctx
    finally:
        cleanup_ephemeral_temp_files()
        _ACTIVE_RETENTION.reset(token)
        with _THREAD_LOCK:
            if prev is None:
                _THREAD_RETENTION.pop(tid, None)
            else:
                _THREAD_RETENTION[tid] = prev


def build_retention_context(
    *,
    retention_mode: RetentionMode = "normal",
    diagnostic_mode: DiagnosticMode = "minimized",
    owner_id: Optional[str] = None,
    workspace_id: str = "default",
    conversation_id: Optional[str] = None,
    temporary_session: bool = False,
    dependency_ids: Optional[Iterable[str]] = None,
    ephemeral_sensitive_values: Iterable[str] = (),
) -> RetentionContext:
    suppressed = retention_mode in {"no_save", "temporary"} or temporary_session
    eff_diag: DiagnosticMode = "off" if suppressed else diagnostic_mode
    return RetentionContext(
        retention_mode="temporary" if temporary_session else retention_mode,
        diagnostic_mode=eff_diag,
        owner_id=owner_id,
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        temporary_session=temporary_session,
        persist_traces=not suppressed,
        persist_screenshots=not suppressed,
        persist_artifacts=not suppressed,
        live_ui_transient=suppressed,
        dependency_ids=list(dict.fromkeys(dependency_ids or ())),
        ephemeral_sensitive_values=tuple(v for v in ephemeral_sensitive_values if v and len(v) >= 3),
    )


def should_suppress_trace_persistence(ctx: Optional[RetentionContext] = None) -> bool:
    active = ctx or get_retention_context()
    return bool(active is not None and (active.content_suppressed or not active.persist_traces))


def should_suppress_screenshot_persistence(ctx: Optional[RetentionContext] = None) -> bool:
    active = ctx or get_retention_context()
    return bool(active is not None and (active.content_suppressed or not active.persist_screenshots))


def scrub_sensitive_text(text: str, ctx: Optional[RetentionContext] = None) -> str:
    active = ctx or get_retention_context()
    if not text or active is None or not active.ephemeral_sensitive_values:
        return text
    cleaned = text
    for val in active.ephemeral_sensitive_values:
        if val in cleaned:
            cleaned = cleaned.replace(val, "<redacted_memory_value>")
        low = val.lower()
        if low != val and low in cleaned:
            cleaned = cleaned.replace(low, "<redacted_memory_value>")
    return cleaned


def revalidate_memory_grant_from_context(
    context: Optional[Dict[str, Any]],
    *,
    operation: str = "",
    target_url: str = "",
    target_account: Optional[str] = None,
) -> Optional[Any]:
    """Invoke live step grant revalidation callback attached to a worker attempt context."""
    if not isinstance(context, dict):
        return None
    checker = context.get("memory_grant_recheck")
    if not callable(checker):
        return None
    return checker(operation=operation, target_url=target_url, target_account=target_account)


def should_build_live_display_record(ctx: Optional[RetentionContext] = None) -> bool:
    """Return True when minimized retention allows live in-memory dev UI display."""
    active = ctx or get_retention_context()
    return bool(
        active is not None
        and active.diagnostic_mode == "minimized"
        and not active.content_suppressed
    )


def scrub_diagnostic_payload(
    value: Any,
    ctx: Optional[RetentionContext] = None,
    *,
    key: Optional[str] = None,
    live_display: bool = False,
) -> Any:
    """Scrub memory bundles, disclosed contacts, and content under active RetentionContext."""
    active = ctx or get_retention_context()
    if key and key.lower() in _NEVER_PERSIST_FIELDS:
        return "<omitted_ephemeral_memory>"

    if active is None:
        if isinstance(value, dict):
            return {
                str(k): (
                    "<omitted_ephemeral_memory>"
                    if str(k).lower() in _NEVER_PERSIST_FIELDS
                    else scrub_diagnostic_payload(v, None, key=str(k), live_display=live_display)
                )
                for k, v in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [scrub_diagnostic_payload(item, None, live_display=live_display) for item in value]
        return value

    if active.diagnostic_mode == "off" or active.content_suppressed:
        if key and key.lower() in _CONTENT_FIELDS:
            return "<omitted_by_retention>"
        if isinstance(value, dict):
            if key is not None and key.lower() not in _MINIMIZED_ALLOWED_CONTAINERS:
                return "<omitted_by_retention>"
            cleaned: Dict[str, Any] = {}
            for k, v in value.items():
                sk = str(k)
                if sk.lower() in _NEVER_PERSIST_FIELDS:
                    cleaned[sk] = "<omitted_ephemeral_memory>"
                elif sk.lower() in _CONTENT_FIELDS:
                    cleaned[sk] = "<omitted_by_retention>"
                else:
                    cleaned[sk] = scrub_diagnostic_payload(v, active, key=sk, live_display=live_display)
            return cleaned
        if isinstance(value, (list, tuple)):
            if key is not None and key.lower() not in _MINIMIZED_ALLOWED_CONTAINERS:
                return "<omitted_by_retention>"
            return [scrub_diagnostic_payload(item, active, key=key, live_display=live_display) for item in value]
        if isinstance(value, str):
            if not key or key.lower() not in _MINIMIZED_ALLOWED_FIELDS:
                return "<omitted_by_retention>"
            return scrub_sensitive_text(value, active)
        return value

    if active.diagnostic_mode == "minimized" and not live_display:
        if key and key.lower() in _CONTENT_FIELDS:
            return "<minimized>"
        if isinstance(value, dict):
            if key is not None and key.lower() not in _MINIMIZED_ALLOWED_CONTAINERS:
                return "<minimized>"
            out: Dict[str, Any] = {}
            for k, v in value.items():
                sk = str(k)
                if sk.lower() in _NEVER_PERSIST_FIELDS:
                    out[sk] = "<omitted_ephemeral_memory>"
                elif sk.lower() in _CONTENT_FIELDS:
                    out[sk] = "<minimized>"
                else:
                    out[sk] = scrub_diagnostic_payload(v, active, key=sk, live_display=False)
            return out
        if isinstance(value, (list, tuple)):
            if key is not None and key.lower() not in _MINIMIZED_ALLOWED_CONTAINERS:
                return "<minimized>"
            return [scrub_diagnostic_payload(item, active, key=key, live_display=False) for item in value]
        if isinstance(value, str):
            if not key or key.lower() not in _MINIMIZED_ALLOWED_FIELDS:
                return "<minimized>"
            return scrub_sensitive_text(value, active)
        return value

    # verbose_ephemeral (or minimized live_display) omits never-persist memory fields and active disclosed contacts.
    if isinstance(value, dict):
        return {
            str(k): scrub_diagnostic_payload(v, active, key=str(k), live_display=live_display)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [scrub_diagnostic_payload(item, active, live_display=live_display) for item in value]
    if isinstance(value, str):
        return scrub_sensitive_text(value, active)
    return value


@dataclass
class DiagnosticSegment:
    segment_id: str
    owner_id: str
    workspace_id: str
    conversation_id: str
    memory_dependency_ids: Set[str] = field(default_factory=set)
    event_kind: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now_iso)


class DiagnosticSegmentStore:
    """Bounded in-memory verbose diagnostic store tagged by conversation and dependencies."""

    def __init__(self, max_segments: int = 200) -> None:
        self._lock = threading.Lock()
        self._segments: Deque[DiagnosticSegment] = deque(maxlen=max(10, max_segments))

    def record(
        self,
        *,
        owner_id: str,
        workspace_id: str,
        conversation_id: str,
        memory_dependency_ids: Iterable[str],
        event_kind: str,
        payload: Dict[str, Any],
        ctx: Optional[RetentionContext] = None,
    ) -> None:
        active = ctx or get_retention_context()
        if active is not None and active.diagnostic_mode != "verbose_ephemeral":
            return
        safe_payload = scrub_diagnostic_payload(payload, active)
        seg = DiagnosticSegment(
            segment_id=f"seg_{len(self._segments) + 1}_{re.sub(r'[^a-zA-Z0-9]', '', conversation_id)[:8]}",
            owner_id=owner_id,
            workspace_id=workspace_id,
            conversation_id=conversation_id,
            memory_dependency_ids=set(memory_dependency_ids),
            event_kind=event_kind,
            payload=safe_payload if isinstance(safe_payload, dict) else {"data": safe_payload},
        )
        with self._lock:
            self._segments.append(seg)

    def invalidate(
        self,
        *,
        owner_id: str,
        workspace_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        memory_ids: Optional[Iterable[str]] = None,
    ) -> int:
        dep_set = set(memory_ids or ())
        with self._lock:
            before = len(self._segments)
            kept = [
                seg
                for seg in self._segments
                if not (
                    seg.owner_id == owner_id
                    and (workspace_id is None or seg.workspace_id == workspace_id)
                    and (
                        (conversation_id is not None and seg.conversation_id == conversation_id)
                        or (dep_set and seg.memory_dependency_ids.intersection(dep_set))
                        or (conversation_id is None and not dep_set)
                    )
                )
            ]
            self._segments = deque(kept, maxlen=self._segments.maxlen)
            return before - len(self._segments)

    def list_segments(self, owner_id: str, workspace_id: Optional[str] = None) -> List[DiagnosticSegment]:
        with self._lock:
            return [
                seg
                for seg in self._segments
                if seg.owner_id == owner_id and (workspace_id is None or seg.workspace_id == workspace_id)
            ]
