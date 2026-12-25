"""Host-owned typed MemoryQueryPlan construction and deterministic intent hints."""

from __future__ import annotations

import re
from typing import Any, List, Optional, Sequence

from .models import (
    ContextKind,
    MemoryIntentHints,
    MemoryQueryPlan,
    MemoryTurnRequest,
    PrincipalScope,
    RequiredSlot,
)
from .registry import canonical_predicate
from .retrieval_policy import detect_role_intent

_HISTORY_CUE_RE = re.compile(
    r"\b(?:former|previous|previously|used\s+to|past|history|historically|previous\s+job|before\s+joining)\b",
    re.IGNORECASE,
)
_INSPECT_CUE_RE = re.compile(
    r"\b(?:what\s+do\s+you\s+remember|show\s+(?:me\s+)?my\s+memor|list\s+my\s+memor|what\s+have\s+you\s+saved)\b",
    re.IGNORECASE,
)
_CONTACT_NOUN_RE = re.compile(
    r"\b(?:e?-?mail(?:\s+address)?|phone(?:\s+number)?|mobile(?:\s+number)?|cell(?:\s+number)?)\b",
    re.IGNORECASE,
)
_CONTACT_ACTION_RE = re.compile(
    r"\b(?:draft|write|compose|e?-?mail|mail|message|contact|phone|call|dial|dm|reach\s+out|reply|send\s+(?:an?\s+)?(?:email|e?-?mail|message|mail|text|note))\b",
    re.IGNORECASE,
)
_EXPLICIT_COMM_VERB_RE = re.compile(
    r"\b(?:draft|write|compose|send|reply|call|dial|dm|reach\s+out|contact)\b",
    re.IGNORECASE,
)
_READ_ONLY_QUESTION_PREFIX_RE = re.compile(
    r"^\s*(?:what(?:'s|\s+is|\s+are|\s+was|\s+were|\s+did)|who(?:'s|\s+is|\s+are|\s+was|\s+were)|"
    r"where(?:'s|\s+is|\s+do|\s+am|\s+did|\s+was)|when(?:'s|\s+is|\s+do|\s+did|\s+was)|which|"
    r"do\s+i|am\s+i|did\s+i|how\s+(?:should|do)\s+i|tell\s+me|remind\s+me|look\s+up|check|find|summarize|explain)\b",
    re.IGNORECASE,
)
_DRAFT_REQUEST_RE = re.compile(
    r"\b(?:draft|compose|write\s+(?:an?\s+)?(?:email|e?-?mail|message|letter|reply|note))\b",
    re.IGNORECASE,
)
_SELF_QUESTION_RE = re.compile(
    r"\b(?:my|i|me)\b",
    re.IGNORECASE,
)

# Ordered exact single-fact / relationship rules for unambiguous self memory lookups.
_EXACT_SELF_PREDICATE_PATTERNS: tuple[tuple[re.Pattern[str], str, bool], ...] = (
    (
        re.compile(r"\b(?:what(?:'s|\s+is)\s+my\s+name|who\s+am\s+i)\b", re.IGNORECASE),
        "person.name",
        True,
    ),
    (
        re.compile(
            r"\b(?:where\s+do\s+i\s+live|what\s+city\s+do\s+i\s+live\s+in|what(?:'s|\s+is)\s+my\s+(?:residence|home\s+city|current\s+city))\b",
            re.IGNORECASE,
        ),
        "location.residence_city",
        True,
    ),
    (
        re.compile(
            r"\b(?:where\s+was\s+i\s+born|where\s+am\s+i\s+originally\s+from|what(?:'s|\s+is)\s+my\s+(?:birth\s+city|hometown))\b",
            re.IGNORECASE,
        ),
        "location.birth_city",
        True,
    ),
    (
        re.compile(
            r"\b(?:where\s+do\s+i\s+study|what\s+(?:school|college|university|alma\s+mater)\s+(?:do\s+i\s+(?:attend|study\s+at)|am\s+i\s+(?:at|in|studying\s+at)|did\s+i\s+attend))\b",
            re.IGNORECASE,
        ),
        "education.institution",
        True,
    ),
    (
        re.compile(
            r"\b(?:what(?:'s|\s+is)\s+my\s+(?:degree|major)|what\s+did\s+i\s+major\s+in)\b",
            re.IGNORECASE,
        ),
        "education.degree",
        False,
    ),
    (
        re.compile(
            r"\b(?:where\s+do\s+i\s+work|what(?:'s|\s+is)\s+my\s+(?:employer|company|organization))\b",
            re.IGNORECASE,
        ),
        "employment.organization",
        False,
    ),
    (
        re.compile(
            r"\b(?:what(?:'s|\s+is)\s+my\s+(?:job|role|occupation|job\s+title))\b",
            re.IGNORECASE,
        ),
        "employment.role",
        False,
    ),
    (
        re.compile(r"\b(?:preferred?\s+language|what\s+language\s+do\s+i\s+prefer)\b", re.IGNORECASE),
        "preference.language",
        False,
    ),
    (
        re.compile(r"\b(?:preferred?\s+units?|what\s+units?\s+do\s+i\s+prefer)\b", re.IGNORECASE),
        "preference.units",
        False,
    ),
    (
        re.compile(
            r"\b(?:what(?:'s|\s+is)\s+my\s+(?:diet|dietary\s+preference))\b",
            re.IGNORECASE,
        ),
        "preference.diet",
        False,
    ),
    (
        re.compile(
            r"\b(?:what(?:'s|\s+is|are)\s+my\s+(?:response\s+style|preferred?\s+format|answer\s+format))\b",
            re.IGNORECASE,
        ),
        "preference.response_style",
        False,
    ),
)

_PERSON_POSSESSIVE_RE = re.compile(
    r"\b(?:what(?:'s|\s+is)|find|get|look\s*up|show|tell\s+me)\s+([A-Za-z][a-z]+(?:\s+[A-Za-z][a-z]+)?)'s\s+(?:e?-?mail|phone|number)\b",
    re.IGNORECASE,
)
_POSSESSIVE_NON_ENTITY = {"my", "your", "his", "her", "their", "manager", "boss", "supervisor", "colleague", "coworker", "teammate"}


def _dedupe_str(items: Sequence[str]) -> List[str]:
    out: List[str] = []
    for item in items:
        s = (item or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def infer_memory_intent(user_text: str) -> MemoryIntentHints:
    """Infer deterministic, non-authoritative retrieval hints from user text."""
    raw = (user_text or "").strip()
    if not raw:
        return MemoryIntentHints(raw_user_query="")

    target_preds: List[str] = []
    target_entities: List[str] = []
    required_slots: List[RequiredSlot] = []

    is_inspect = bool(_INSPECT_CUE_RE.search(raw))
    history_requested = bool(_HISTORY_CUE_RE.search(raw))
    is_draft = bool(_DRAFT_REQUEST_RE.search(raw))
    inferred_role = detect_role_intent(raw)

    is_question = bool(
        (raw.endswith("?") or _READ_ONLY_QUESTION_PREFIX_RE.search(raw))
        and _SELF_QUESTION_RE.search(raw)
    )

    if is_question:
        for pat, pred, add_slot in _EXACT_SELF_PREDICATE_PATTERNS:
            if pat.search(raw):
                target_preds.append(pred)
                if add_slot and not history_requested:
                    required_slots.append(
                        RequiredSlot(slot_name=pred, entity_ref="self", predicate=pred)
                    )

    if inferred_role:
        target_preds.append(inferred_role)

    m_person = _PERSON_POSSESSIVE_RE.search(raw)
    named_person: Optional[str] = None
    if m_person:
        cand_person = m_person.group(1).strip()
        first_tok = cand_person.split()[0].lower() if cand_person else ""
        if first_tok not in _POSSESSIVE_NON_ENTITY:
            named_person = cand_person
            target_entities.append(named_person)

    # Distinguish read-only contact lookup vs communication/draft/send action cues.
    has_contact_noun = bool(_CONTACT_NOUN_RE.search(raw))
    has_action_verb = bool(_CONTACT_ACTION_RE.search(raw))
    has_explicit_comm = bool(_EXPLICIT_COMM_VERB_RE.search(raw))
    is_read_only_query = bool(_READ_ONLY_QUESTION_PREFIX_RE.search(raw) or raw.endswith("?"))
    low = raw.lower()
    want_email = bool(re.search(r"\be?-?mail\b", low))
    want_phone = bool(re.search(r"\b(?:phone|mobile|cell|call|dial)\b", low))
    contact_field: Optional[str] = None
    if want_email and not want_phone:
        contact_field = "contact.email"
    elif want_phone and not want_email:
        contact_field = "contact.phone"

    contact_intent: str = "none"
    if has_contact_noun and is_read_only_query and not has_explicit_comm and not is_draft:
        contact_intent = "lookup"
    elif has_action_verb:
        contact_intent = "draft_handoff"
    elif has_contact_noun:
        contact_intent = "lookup"

    if contact_intent != "none":
        if contact_field:
            target_preds.append(contact_field)
        else:
            target_preds.extend(["contact.email", "contact.phone"])
        if inferred_role:
            required_slots.append(
                RequiredSlot(
                    slot_name="recipient_contact",
                    entity_ref="self",
                    predicate=inferred_role,
                    contact_field=contact_field,  # type: ignore[arg-type]
                )
            )
        elif named_person:
            required_slots.append(
                RequiredSlot(
                    slot_name="recipient_contact",
                    entity_ref=named_person,
                    predicate=contact_field,
                    contact_field=contact_field,  # type: ignore[arg-type]
                )
            )
    elif inferred_role and is_question and not history_requested:
        required_slots.append(
            RequiredSlot(
                slot_name=inferred_role,
                entity_ref="self",
                predicate=inferred_role,
            )
        )

    is_pref_question = bool(
        re.search(
            r"\b(?:my\s+(?:saved\s+)?(?:preferred|preference|preferences|meeting\s+hours|schedule|diet|language|units|format|notes?|profile)|"
            r"what\s+(?:are|were|did)\s+(?:my|i)\s+saved)\b",
            low,
        )
    )
    is_memory_question = bool(
        is_question
        or is_pref_question
        or is_inspect
        or (contact_intent == "lookup")
        or bool(target_preds)
    )

    mode_hint = None
    if is_inspect:
        mode_hint = "inspect"
    elif contact_intent != "none":
        mode_hint = "contact"
    elif target_preds or required_slots:
        mode_hint = "exact"

    return MemoryIntentHints(
        raw_user_query=raw,
        target_predicates=_dedupe_str(target_preds),
        target_entities=_dedupe_str(target_entities),
        required_slots=required_slots,
        contact_access_intent=contact_intent,  # type: ignore[arg-type]
        history_requested=history_requested,
        is_memory_question=is_memory_question,
        is_draft_request=is_draft,
        is_inspect_request=is_inspect,
        mode_hint=mode_hint,  # type: ignore[arg-type]
        lexical_query=None,
    )


def validate_query_plan(
    plan: MemoryQueryPlan, principal: PrincipalScope
) -> MemoryQueryPlan:
    """Apply host-controlled validation and clamping to a MemoryQueryPlan."""
    valid_ctx: List[ContextKind] = []
    for ck in plan.allowed_context_kinds:
        if ck in ("real_world", "fictional_project", "general_reference") and ck not in valid_ctx:
            valid_ctx.append(ck)
    if not valid_ctx:
        valid_ctx = ["real_world", "general_reference"]

    canon_preds: List[str] = []
    for pred in plan.target_predicates:
        cp = canonical_predicate(pred)
        if cp and cp not in canon_preds:
            canon_preds.append(cp)

    clean_entities = _dedupe_str(plan.target_entities)
    bounded_budget = max(0, min(int(plan.token_budget), 8000))

    return plan.model_copy(
        update={
            "principal": principal,
            "readable_workspaces": [],
            "target_entities": clean_entities,
            "target_predicates": canon_preds,
            "allowed_context_kinds": valid_ctx,
            "token_budget": bounded_budget,
        }
    )


def build_memory_query_plan(request: MemoryTurnRequest) -> MemoryQueryPlan:
    """Construct or preserve a typed MemoryQueryPlan from host-supplied turn context."""
    principal = request.principal
    eff_principal = principal
    if request.retention_mode == "temporary" and not getattr(principal, "temporary_session", False):
        eff_principal = principal.model_copy(update={"temporary_session": True})

    base_plan = request.base_query_plan
    if request.is_replan and base_plan is not None:
        upd: dict[str, Any] = {
            "principal": eff_principal,
            "task_id": request.task_id or base_plan.task_id,
            "purpose": request.requested_purpose or base_plan.purpose,
        }
        if request.mode_hint is not None:
            upd["mode_hint"] = request.mode_hint
        if request.contact_access_intent is not None:
            upd["contact_access_intent"] = request.contact_access_intent
        if request.target_predicates is not None:
            upd["target_predicates"] = list(request.target_predicates)
        if request.explicit_entity_refs is not None:
            upd["target_entities"] = list(request.explicit_entity_refs)
        if request.required_slots is not None:
            upd["required_slots"] = _coerce_slots(request.required_slots)
        if request.allowed_context_kinds is not None:
            upd["allowed_context_kinds"] = list(request.allowed_context_kinds)
        if request.temporal_filter is not None:
            upd["temporal_filter"] = request.temporal_filter
        if request.include_history is not None:
            upd["history_requested"] = bool(request.include_history)
        if request.semantic_mode is not None:
            upd["semantic_mode"] = request.semantic_mode
        if request.token_budget is not None:
            upd["token_budget"] = int(request.token_budget)
        if request.retrieval_deadline is not None:
            upd["retrieval_deadline"] = request.retrieval_deadline
        return validate_query_plan(base_plan.model_copy(update=upd), eff_principal)

    clarifying_reply = bool(
        request.is_waiting_for_human
        and (request.raw_user_text or "").strip()
        and base_plan is not None
        and getattr(base_plan, "raw_user_query", "")
    )
    if clarifying_reply:
        clean_q = request.raw_user_text.strip()
        base_raw = base_plan.raw_user_query.strip()
        raw_query = base_raw if clean_q == base_raw else f"{base_raw}\nClarification: {clean_q}"
    else:
        raw_query = (request.raw_user_text or request.current_objective or "").strip()

    control_proposal = request.control_proposal
    hints = infer_memory_intent(raw_query)

    prop_search = (
        (getattr(control_proposal, "search_query", None) or "").strip()
        if control_proposal is not None
        else ""
    )
    lexical_query: Optional[str] = prop_search or hints.lexical_query or None
    semantic_query = raw_query

    merged_preds: List[str] = []
    for src in (
        request.target_predicates,
        getattr(control_proposal, "target_predicates", None) if control_proposal is not None else None,
        hints.target_predicates,
        getattr(base_plan, "target_predicates", None) if clarifying_reply and base_plan is not None else None,
    ):
        for p in src or ():
            if p and p not in merged_preds:
                merged_preds.append(p)

    merged_entities: List[str] = []
    for src in (
        request.explicit_entity_refs,
        getattr(control_proposal, "target_entity_names", None) if control_proposal is not None else None,
        hints.target_entities,
        getattr(base_plan, "target_entities", None) if clarifying_reply and base_plan is not None else None,
    ):
        for e in src or ():
            if e and e not in merged_entities:
                merged_entities.append(e)

    lookup_name = (
        getattr(control_proposal, "contact_lookup_target_name", None)
        if control_proposal is not None
        else None
    )
    if lookup_name and lookup_name not in merged_entities:
        merged_entities.append(lookup_name)

    if request.contact_access_intent is not None:
        eff_contact = request.contact_access_intent
    elif lookup_name or any(str(p).startswith("contact.") for p in merged_preds):
        eff_contact = hints.contact_access_intent if hints.contact_access_intent != "none" else "draft_handoff"
    elif hints.contact_access_intent != "none":
        eff_contact = hints.contact_access_intent
    elif clarifying_reply and base_plan is not None and base_plan.contact_access_intent != "none":
        eff_contact = base_plan.contact_access_intent
    else:
        eff_contact = "none"

    # Keep lookup non-upgraded to draft_handoff unless action cues exist.
    if request.requested_purpose == "memory_lookup" and eff_contact == "draft_handoff":
        if not hints.is_draft_request:
            eff_contact = "lookup"

    eff_mode_hint = (
        request.mode_hint
        if request.mode_hint is not None
        else (
            getattr(control_proposal, "retrieval_mode_hint", None)
            if control_proposal is not None
            else hints.mode_hint
        )
    )
    eff_history = bool(
        request.include_history
        or (getattr(control_proposal, "include_historical", False) if control_proposal is not None else False)
        or (request.temporal_filter is not None and request.temporal_filter.include_historical)
        or hints.history_requested
        or (clarifying_reply and base_plan is not None and base_plan.history_requested)
    )

    if request.required_slots is not None:
        eff_slots = _coerce_slots(request.required_slots)
    elif clarifying_reply and base_plan is not None and base_plan.required_slots:
        eff_slots = list(base_plan.required_slots)
    elif hints.required_slots:
        eff_slots = list(hints.required_slots)
    else:
        eff_slots = []
        inferred_role = detect_role_intent(raw_query)
        if eff_contact != "none" and inferred_role:
            eff_slots.append(
                RequiredSlot(
                    slot_name="recipient_contact",
                    entity_ref="self",
                    predicate=inferred_role,
                )
            )

    eff_ctx: List[ContextKind] = (
        list(request.allowed_context_kinds)
        if request.allowed_context_kinds is not None
        else ["real_world", "general_reference"]
    )
    plan = MemoryQueryPlan(
        principal=eff_principal,
        readable_workspaces=[],
        task_id=request.task_id,
        turn_id=request.turn_id,
        raw_user_query=raw_query,
        lexical_query=lexical_query,
        semantic_query=semantic_query,
        semantic_mode=request.semantic_mode or "disabled",
        target_entities=merged_entities,
        target_predicates=merged_preds,
        required_slots=eff_slots,
        allowed_context_kinds=eff_ctx,
        history_requested=eff_history,
        temporal_filter=request.temporal_filter,
        purpose=request.requested_purpose,
        contact_access_intent=eff_contact,  # type: ignore[arg-type]
        mode_hint=eff_mode_hint,
        token_budget=request.token_budget if request.token_budget is not None else 1500,
        retrieval_deadline=request.retrieval_deadline,
    )
    return validate_query_plan(plan, eff_principal)


def _coerce_slots(items: Sequence[Any]) -> List[RequiredSlot]:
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
