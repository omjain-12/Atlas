"""Host-authorized retrieval policy, query-plan normalization, and slot completeness evaluation."""

from __future__ import annotations

import re
from typing import Iterable, List, Optional, Sequence, Tuple

from .graph import SlotResolutionResult
from .models import (
    MemoryQueryPlan,
    OwnerSettings,
    RequiredSlot,
    RetrievalMode,
    RetrievalRequest,
    TemporalFilter,
)

RETRIEVAL_POLICY_VERSION = 1

_ROLE_BOSS_RE = re.compile(r"\b(?:boss|manager|supervisor|reports?\s+to)\b", re.IGNORECASE)
_ROLE_COLLEAGUE_RE = re.compile(r"\b(?:colleague|coworker|teammate)\b", re.IGNORECASE)

_LEXICAL_ALIASES = (
    (re.compile(r"\b(?:supervisor|manager)\b", re.IGNORECASE), "boss"),
    (re.compile(r"\b(?:coworker|co-worker|teammate)\b", re.IGNORECASE), "colleague"),
    (re.compile(r"\bemail\s+address\b", re.IGNORECASE), "email"),
)


def rewrite_lexical_query(raw_query: str) -> str:
    """Apply a tiny host-owned alias set without inventing entities or facts."""
    text = (raw_query or "").strip()
    if not text:
        return ""
    aliases: List[str] = []
    for pattern, alias in _LEXICAL_ALIASES:
        if pattern.search(text) and alias.casefold() not in text.casefold().split():
            aliases.append(alias)
    return f"{text} {' '.join(aliases)}".strip()


def detect_role_intent(text: str) -> Optional[str]:
    low = (text or "").lower()
    if _ROLE_BOSS_RE.search(low):
        return "relationship.reports_to"
    if _ROLE_COLLEAGUE_RE.search(low):
        return "relationship.colleague_of"
    return None


def _normalize_required_slots(items: Iterable[RequiredSlot | str]) -> List[RequiredSlot]:
    out: List[RequiredSlot] = []
    for item in items:
        if isinstance(item, RequiredSlot):
            out.append(item)
        elif isinstance(item, str) and item.strip():
            clean = item.strip()
            if clean in {"contact.email", "contact.phone"}:
                out.append(RequiredSlot(slot_name=clean, contact_field=clean))  # type: ignore[arg-type]
            else:
                out.append(RequiredSlot(slot_name=clean, predicate=clean))
    return out


def build_effective_query_plan(
    req: RetrievalRequest,
    settings: Optional[OwnerSettings],
    *,
    readable_workspaces: Optional[Sequence[str]] = None,
) -> MemoryQueryPlan:
    """Build host-authorized MemoryQueryPlan keeping raw, lexical, and semantic queries distinct.

    Model-supplied `mode_hint` is strictly advisory: it cannot enable `inspect`, `contact`,
    `history`, or bypass guest/temporary/disabled principal checks.
    """
    base_plan = req.query_plan
    principal = req.principal

    raw_query = (
        req.raw_user_query
        if req.raw_user_query is not None
        else (base_plan.raw_user_query if base_plan and base_plan.raw_user_query else req.topic_query)
    ) or ""
    explicit_lexical_query = req.lexical_query is not None
    lexical_query = (
        req.lexical_query
        if req.lexical_query is not None
        else (base_plan.lexical_query if base_plan else None)
    )
    semantic_query = (
        req.semantic_query
        if req.semantic_query is not None
        else (
            base_plan.semantic_query
            if base_plan and base_plan.semantic_query
            else raw_query
        )
    ) or raw_query
    semantic_mode = req.semantic_mode
    if semantic_mode == "disabled" and base_plan is not None:
        semantic_mode = base_plan.semantic_mode
    if not explicit_lexical_query and lexical_query:
        lexical_query = rewrite_lexical_query(lexical_query)

    target_entities = list(req.explicit_entity_refs or (base_plan.target_entities if base_plan else []))
    target_predicates = list(req.target_predicates or (base_plan.target_predicates if base_plan else []))
    req_slots = _normalize_required_slots(
        req.required_slots or (base_plan.required_slots if base_plan else [])
    )
    temporal_filter = req.temporal_filter or (base_plan.temporal_filter if base_plan else None)
    history_requested = bool(
        req.include_history
        or (temporal_filter is not None and temporal_filter.include_historical)
        or (base_plan is not None and base_plan.history_requested)
    )
    allowed_contexts = list(
        req.allowed_context_kinds
        or (base_plan.allowed_context_kinds if base_plan else ["real_world", "general_reference"])
    )
    mode_hint = req.mode_hint if req.mode_hint is not None else (base_plan.mode_hint if base_plan else None)
    contact_intent = req.contact_access_intent
    if contact_intent == "none" and base_plan is not None and base_plan.contact_access_intent != "none":
        contact_intent = base_plan.contact_access_intent
    retrieval_deadline = req.retrieval_deadline or (base_plan.retrieval_deadline if base_plan else None)

    enabled = bool(
        not principal.is_guest
        and not principal.temporary_session
        and settings is not None
        and settings.memory_enabled
        and settings.retrieval_enabled
    )

    if not enabled:
        return MemoryQueryPlan(
            principal=principal,
            readable_workspaces=[],
            task_id=req.task_id or (base_plan.task_id if base_plan else ""),
            turn_id=req.turn_id or (base_plan.turn_id if base_plan else ""),
            raw_user_query=raw_query,
            lexical_query=lexical_query,
            semantic_query=semantic_query,
            semantic_mode="disabled",
            target_entities=target_entities,
            target_predicates=target_predicates,
            required_slots=req_slots,
            allowed_context_kinds=allowed_contexts,
            history_requested=False,
            temporal_filter=None,
            purpose=req.purpose,
            contact_access_intent="none",
            mode_hint=mode_hint,
            effective_mode="disabled",
            token_budget=max(0, int(req.token_budget)),
            retrieval_deadline=retrieval_deadline,
            policy_version=RETRIEVAL_POLICY_VERSION,
        )

    eff_ws = list(readable_workspaces) if readable_workspaces is not None else [principal.workspace_id]
    eff_mode: RetrievalMode
    if mode_hint == "disabled":
        eff_mode = "disabled"
    elif req.purpose == "inspect":
        eff_mode = "inspect"
    elif mode_hint == "style_only":
        eff_mode = "style_only"
    elif contact_intent in {"lookup", "draft_handoff", "task_use"}:
        eff_mode = "contact"
    elif mode_hint == "search" and (lexical_query or raw_query).strip():
        eff_mode = "search"
    elif target_predicates or target_entities or req_slots or detect_role_intent(raw_query):
        eff_mode = "exact"
    elif (lexical_query or raw_query).strip():
        eff_mode = "search"
    else:
        eff_mode = "style_only"

    return MemoryQueryPlan(
        principal=principal,
        readable_workspaces=eff_ws,
        task_id=req.task_id or (base_plan.task_id if base_plan else ""),
        turn_id=req.turn_id or (base_plan.turn_id if base_plan else ""),
        raw_user_query=raw_query,
        lexical_query=lexical_query,
        semantic_query=semantic_query,
        semantic_mode=semantic_mode,
        target_entities=target_entities,
        target_predicates=target_predicates,
        required_slots=req_slots,
        allowed_context_kinds=allowed_contexts,
        history_requested=history_requested,
        temporal_filter=temporal_filter,
        purpose=req.purpose,
        contact_access_intent=contact_intent,
        mode_hint=mode_hint,
        effective_mode=eff_mode,
        token_budget=max(0, int(req.token_budget)),
        retrieval_deadline=retrieval_deadline,
        policy_version=RETRIEVAL_POLICY_VERSION,
    )


def evaluate_completeness(
    plan: MemoryQueryPlan,
    slot_result: SlotResolutionResult,
) -> Tuple[bool, List[str]]:
    """Verify whether all essential requested slots resolved cleanly without truncation or ambiguity."""
    reasons: List[str] = list(slot_result.incomplete_reasons)
    if slot_result.traversal_incomplete:
        if not any("traversal_incomplete" in r for r in reasons):
            reasons.append("traversal_incomplete: graph traversal exceeded bounds.")

    for slot in plan.required_slots:
        if not slot.required:
            continue
        if slot.slot_name in slot_result.ambiguous_slots:
            reasons.append(f"ambiguous_slot:{slot.slot_name}")
        elif slot.slot_name in slot_result.missing_slots or slot.slot_name not in slot_result.resolved_slots:
            reasons.append(f"missing_slot:{slot.slot_name}")

    deduped = list(dict.fromkeys(reasons))
    return (not deduped and not slot_result.traversal_incomplete), deduped
