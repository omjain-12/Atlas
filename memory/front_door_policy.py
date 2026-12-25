"""Deterministic host routing policy and claim/support verification for FrontDoor."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Dict, List, Optional, Set, Tuple

from .models import (
    FrontDoorCapability,
    FrontDoorReasonCode,
    MemoryAnswer,
    MemoryContextBundle,
    FrontDoorDecision,
    FrontDoorDisposition,
    FrontDoorModelOutput,
    FrontDoorRequest,
    MemoryIntentHints,
    PolicyRejectedError,
)
from .query_planning import infer_memory_intent

# Centralized side-effect action cues (Plan §8.4, §9.4). Kept in host code, never in prompts.
SIDE_EFFECT_VERBS: Tuple[str, ...] = (
    "send",
    "submit",
    "purchase",
    "buy",
    "order",
    "pay",
    "book",
    "reserve",
    "delete",
    "remove",
    "erase",
    "edit",
    "modify",
    "update",
    "upload",
    "download",
    "install",
    "schedule",
    "reschedule",
    "open",
    "click",
    "run",
    "execute",
    "export",
    "post",
    "publish",
    "reply",
    "forward",
    "share",
    "transfer",
    "call",
    "dial",
    "email",
    "message",
    "dm",
)

_CONTROL_CUE_RE = re.compile(
    r"\b(?:forget\b|erase\b|remove\s+(?:from\s+)?memory|delete\s+(?:from\s+)?memory|"
    r"what\s+do\s+you\s+remember|show\s+(?:me\s+)?my\s+memor|list\s+my\s+memor|"
    r"correct\s+my\s+memory|update\s+my\s+memory|"
    r"do\s+not\s+save|don't\s+save|no[- ]?save|temporary\s+session|incognito)\b",
    re.IGNORECASE,
)

_STRONG_EXTERNAL_ACTION_RE = re.compile(
    r"\b(?:send|submit|purchase|buy|pay|book|reserve|upload|download|install|"
    r"reschedule|open|click|run|execute|export|post|publish|reply|forward|"
    r"transfer|call|dial|dm|reach\s+out|browse|navigate|fill\s+out|fill\s+in|"
    r"log\s*in|sign\s+in)\b",
    re.IGNORECASE,
)
# Verbs that are external actions when used imperatively/transitively, vs safe nouns like
# "what is my order status" or "saved meeting schedule" or memory controls ("forget/delete my memory").
_CONTEXTUAL_ACTION_RE = re.compile(
    r"\b(?:schedule\s+(?:a|an|the|my|this|that|it|meeting|call|appointment|event)\b|"
    r"(?:please|can\s+you|could\s+you|need\s+to|want\s+to|help\s+me)\s+(?:schedule|delete|remove|edit|modify|update|share|order|email|message|create)\b|"
    r"(?:email|message)\s+(?:to\s+|my\s+|[A-Z][a-z]+\b)|"
    r"(?:edit|modify|update|delete|remove)\s+(?:the|this|that|my\s+(?:file|document|doc|repo|code|calendar|event|email|draft))\b|"
    r"write\s+(?:a\s+file|to\s+disk|code|script)\b)",
    re.IGNORECASE,
)
_BARE_VERB_ACTION_RE = re.compile(
    r"^\s*(?:send|submit|purchase|buy|order|pay|book|reserve|delete|remove|erase|"
    r"edit|modify|update|upload|download|install|schedule|reschedule|open|click|"
    r"run|execute|export|post|publish|reply|forward|share|transfer|call|dial|email|message|dm)\b",
    re.IGNORECASE,
)

_BROWSER_CUE_RE = re.compile(
    r"(?:https?://|\b(?:website|web\s*page|browser|tab|chrome|google|gmail|outlook\.com|"
    r"slack|linkedin|github|jira|notion|search\s+(?:the\s+)?web|online|portal|dashboard)\b)",
    re.IGNORECASE,
)
_DESKTOP_CUE_RE = re.compile(
    r"\b(?:desktop|app|application|window|screen|screenshot|local\s+file|folder|directory|"
    r"finder|explorer|terminal|powershell|cmd|vscode|word|excel|notepad|calculator|"
    r"open\s+gmail|open\s+chrome|open\s+outlook)\b",
    re.IGNORECASE,
)
_FRESH_INFO_RE = re.compile(
    r"\b(?:latest|newest|current\s+(?:status|price|weather|news|score|stock|rate|version|build)|"
    r"today(?:'s)?|right\s+now|live\s+(?:data|feed|status|update|updates|price|prices|weather|score|scores|version|now|results|info|information)|"
    r"real[- ]?time|up[- ]?to[- ]?date|"
    r"recent\s+(?:status|news|update)|check\s+(?:the\s+)?(?:status|weather|price|website|site|inbox)|"
    r"what\s+happened\s+today|status\s+update)\b",
    re.IGNORECASE,
)
_MULTI_STEP_RE = re.compile(
    r"\b(?:and\s+then|after\s+that|followed\s+by|step\s+by\s+step|first\b.*\bthen)\b",
    re.IGNORECASE,
)
_UNMASKED_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]{2,}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_UNMASKED_PHONE_RE = re.compile(r"(?:\+?\d[\d\s\-()]{6,}\d)")
_ISO_DATE_OR_TIME_RE = re.compile(
    r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[T ]\d{1,2}:\d{2}(?::\d{2})?(?:[+-]\d{2}:?\d{2}|Z)?)?\b|\b\d{1,2}:\d{2}(?::\d{2})?\b"
)
_SEARCH_STOPWORDS = frozenset(
    {
        "what", "whats", "is", "are", "was", "were", "who", "where", "when", "which",
        "do", "does", "did", "can", "could", "would", "should", "will", "have", "has",
        "had", "i", "my", "me", "mine", "you", "your", "the", "a", "an", "in", "on",
        "at", "to", "of", "for", "with", "about", "from", "by", "and", "or", "tell",
        "remind", "find", "check", "look", "show", "get", "give", "saved", "save",
        "preference", "preferences", "preferred", "memory", "memories",
    }
)


class FrontDoorAnswerValidationError(PolicyRejectedError):
    """Raised when a candidate memory answer fails claim or disclosure validation."""

    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


@dataclass
class RouteHints:
    has_control_cue: bool = False
    has_external_action: bool = False
    needs_fresh_info: bool = False
    needs_browser: bool = False
    needs_desktop: bool = False
    is_multi_step: bool = False
    is_draft_request: bool = False
    is_memory_lookup: bool = False
    required_capabilities: List[FrontDoorCapability] = field(default_factory=list)
    reason_codes: List[str] = field(default_factory=list)


def has_external_action_cue(text: str) -> bool:
    """Return True when text requests an external side effect or application action."""
    raw = (text or "").strip()
    if not raw:
        return False
    # Read-only lookup questions about email/phone/schedule/status remain non-action
    # unless paired with a strong execution verb or imperative phrase.
    hints = infer_memory_intent(raw)
    if _STRONG_EXTERNAL_ACTION_RE.search(raw):
        # Allow "draft an email ...; don't send it" to remain classified as draft (not auto-answered unless drafts allowed)
        if hints.is_draft_request and re.search(
            r"\b(?:don't|do\s+not|without)\s+send(?:ing)?\b", raw, re.IGNORECASE
        ):
            without_neg = re.sub(
                r"\b(?:don't|do\s+not|without)\s+send(?:ing)?(?:\s+it)?\b",
                "",
                raw,
                flags=re.IGNORECASE,
            )
            if not _STRONG_EXTERNAL_ACTION_RE.search(without_neg):
                return False
        return True
    if _CONTEXTUAL_ACTION_RE.search(raw):
        return True
    if _BARE_VERB_ACTION_RE.search(raw):
        return True
    return False


def classify_route_hints(text: str, *, allow_drafts: bool = False) -> RouteHints:
    """Deterministically inspect a user turn for control, action, freshness, and capability cues."""
    raw = (text or "").strip()
    intent = infer_memory_intent(raw)
    has_ctrl = bool(_CONTROL_CUE_RE.search(raw) or intent.is_inspect_request)
    ext_action = has_external_action_cue(raw)
    fresh = bool(_FRESH_INFO_RE.search(raw))
    browser = bool(_BROWSER_CUE_RE.search(raw) or fresh)
    desktop = bool(_DESKTOP_CUE_RE.search(raw))
    multi = bool(_MULTI_STEP_RE.search(raw))
    draft = intent.is_draft_request

    caps: List[FrontDoorCapability] = []
    if browser:
        caps.append("browser")
    if desktop:
        caps.append("desktop")
    if (ext_action or (draft and not allow_drafts) or multi) and "main" not in caps:
        caps.append("main")

    reasons: List[str] = []
    if has_ctrl:
        reasons.append(FrontDoorReasonCode.CONTROL_PRECEDENCE.value)
    if ext_action:
        reasons.append(FrontDoorReasonCode.EXTERNAL_ACTION_CUE.value)
    if fresh:
        reasons.append(FrontDoorReasonCode.FRESH_INFO_REQUIRED.value)
    if browser:
        reasons.append(FrontDoorReasonCode.BROWSER_CAPABILITY_REQUIRED.value)
    if desktop:
        reasons.append(FrontDoorReasonCode.DESKTOP_CAPABILITY_REQUIRED.value)
    if multi:
        reasons.append(FrontDoorReasonCode.MULTI_STEP_TASK.value)
    if draft and not allow_drafts:
        reasons.append(FrontDoorReasonCode.DRAFT_DISABLED.value)

    is_lookup = bool(
        intent.is_memory_question
        and not ext_action
        and not fresh
        and not browser
        and not desktop
        and not multi
        and (not draft or allow_drafts)
    )
    return RouteHints(
        has_control_cue=has_ctrl,
        has_external_action=ext_action,
        needs_fresh_info=fresh,
        needs_browser=browser,
        needs_desktop=desktop,
        is_multi_step=multi,
        is_draft_request=draft,
        is_memory_lookup=is_lookup,
        required_capabilities=caps,
        reason_codes=reasons,
    )


def bundle_authorized_refs(
    bundle: MemoryContextBundle, *, include_contacts: bool = True
) -> Set[Tuple[str, int]]:
    """Return every exact (memory_id, revision) pair authorized inside the bundle."""
    refs: Set[Tuple[str, int]] = set()
    for fact in bundle.facts:
        refs.add((fact.memory_id, fact.revision))
    for pref in bundle.preferences:
        refs.add((pref.memory_id, pref.revision))
    for rp in bundle.relation_paths:
        for ref in rp.memory_refs:
            refs.add((ref[0], int(ref[1])))
    if include_contacts:
        for cref in bundle.permitted_contact_refs:
            refs.add((cref.memory_id, cref.revision))
    return refs


def bundle_conflict_refs(bundle: MemoryContextBundle) -> Set[str]:
    ids: Set[str] = set()
    for cn in bundle.conflicts:
        for mid in cn.candidate_memory_ids:
            ids.add(mid)
    return ids


def bundle_fact_index(bundle: MemoryContextBundle) -> Dict[Tuple[str, int], object]:
    idx: Dict[Tuple[str, int], object] = {}
    for fact in bundle.facts:
        idx[(fact.memory_id, fact.revision)] = fact
    for pref in bundle.preferences:
        idx[(pref.memory_id, pref.revision)] = pref
    for cref in bundle.permitted_contact_refs:
        idx[(cref.memory_id, cref.revision)] = cref
    return idx


def validate_answer_support(
    answer: MemoryAnswer,
    bundle: MemoryContextBundle,
    *,
    allow_contact_reveal: bool = False,
    contact_rendered_deterministically: bool = False,
) -> None:
    """Validate that a MemoryAnswer is non-empty, has zero unsupported claims, and cites authorized bundle refs."""
    if not (answer.text or "").strip():
        raise FrontDoorAnswerValidationError(
            FrontDoorReasonCode.UNSUPPORTED_CLAIM.value,
            "Memory answer text must not be empty.",
        )
    if answer.unsupported_claims:
        raise FrontDoorAnswerValidationError(
            FrontDoorReasonCode.UNSUPPORTED_CLAIM.value,
            f"Memory answer contains unsupported claims: {answer.unsupported_claims}",
        )
    if not answer.memory_refs:
        raise FrontDoorAnswerValidationError(
            FrontDoorReasonCode.UNSUPPORTED_CLAIM.value,
            "Memory answer must cite at least one supporting (memory_id, revision) reference.",
        )

    valid_refs = bundle_authorized_refs(bundle, include_contacts=True)
    contact_ref_keys = {(c.memory_id, c.revision) for c in bundle.permitted_contact_refs}
    conflict_ids = bundle_conflict_refs(bundle)

    for mid, rev in answer.memory_refs:
        key = (mid, int(rev))
        if key not in valid_refs:
            raise FrontDoorAnswerValidationError(
                FrontDoorReasonCode.UNVERIFIED_MEMORY_REF.value,
                f"Cited memory ref {key!r} is not present in the authorized MemoryContextBundle.",
            )
        if mid in conflict_ids:
            raise FrontDoorAnswerValidationError(
                FrontDoorReasonCode.AMBIGUOUS_IDENTITY_OR_CONFLICT.value,
                f"Cited memory ref '{mid}' belongs to an unresolved conflict.",
            )
        if key in contact_ref_keys and not allow_contact_reveal and not contact_rendered_deterministically:
            raise FrontDoorAnswerValidationError(
                FrontDoorReasonCode.CONTACT_DISCLOSURE_RESTRICTED.value,
                "Contact reference cannot be passed into generative output without disclosure authorization.",
            )

    if not allow_contact_reveal and (
        _UNMASKED_EMAIL_RE.search(answer.text) or _UNMASKED_PHONE_RE.search(answer.text)
    ):
        # Strip masked strings (containing '***') and ISO dates/timestamps before phone-leak detection.
        cleaned_for_check = re.sub(r"[A-Za-z0-9]?\*{2,}[^\s,;]*", "", answer.text)
        cleaned_for_check = _ISO_DATE_OR_TIME_RE.sub("", cleaned_for_check)
        if _UNMASKED_EMAIL_RE.search(cleaned_for_check) or _UNMASKED_PHONE_RE.search(cleaned_for_check):
            raise FrontDoorAnswerValidationError(
                FrontDoorReasonCode.CONTACT_DISCLOSURE_RESTRICTED.value,
                "Unmasked contact value emitted without host disclosure authorization.",
            )


def select_deterministic_facts(user_text: str, bundle: MemoryContextBundle):
    """Select unambiguous current (or requested historical) facts supporting deterministic lookup."""
    from .models import RetrievedFact

    plan = bundle.query_plan
    history_ok = bool(plan is not None and plan.history_requested)
    all_items: List[RetrievedFact] = list(bundle.facts) + list(bundle.preferences)
    fact_map: Dict[str, RetrievedFact] = {f.memory_id: f for f in all_items}

    selected: List[RetrievedFact] = []
    seen: Set[str] = set()
    for slot_items in bundle.resolved_slots.values():
        if isinstance(slot_items, list):
            for entry in slot_items:
                mid = entry.get("memory_id") if isinstance(entry, dict) else None
                if mid and mid in fact_map and mid not in seen:
                    seen.add(mid)
                    selected.append(fact_map[mid])
    if selected:
        return selected

    target_preds = set(plan.target_predicates) if plan is not None else set()
    if target_preds:
        if history_ok:
            hist_matches = [
                f for f in all_items if f.predicate in target_preds and f.lifecycle == "historical"
            ]
            if hist_matches:
                return hist_matches if len(hist_matches) == 1 else []
        cur_matches = [
            f for f in all_items if f.predicate in target_preds and f.lifecycle == "current"
        ]
        return cur_matches if len(cur_matches) == 1 else []

    topic_tokens = {
        tok
        for tok in re.findall(r"[a-z0-9]{3,}", (user_text or "").lower())
        if tok not in _SEARCH_STOPWORDS
    }
    eligible = [
        f
        for f in all_items
        if (f.lifecycle == "current" or history_ok) and f.use_scope != "response_default"
    ]
    if topic_tokens and eligible:
        matched = [
            f
            for f in eligible
            if topic_tokens.issubset(set(re.findall(r"[a-z0-9]{3,}", f.rendered_claim.lower())))
        ]
        if len(matched) == 1:
            return matched

    if len(eligible) == 1:
        return eligible
    if len(all_items) == 1 and (all_items[0].lifecycle == "current" or history_ok):
        return all_items
    return []


def can_answer_deterministically(
    bundle: MemoryContextBundle,
    request: FrontDoorRequest,
    *,
    intent_hints: Optional[MemoryIntentHints] = None,
    route_hints: Optional[RouteHints] = None,
) -> bool:
    """Return True only when exact/graph records safely support a model-free memory answer."""
    if bundle.unavailable:
        return False
    if request.control_receipt is not None:
        ck = getattr(request.control_receipt, "control_kind", "none")
        if ck not in {"none", "no_save", "one_turn_no_save", "add_learning_rule", "remove_learning_rule"}:
            return False
        ctrl_already_applied_safely = True
    else:
        ctrl_already_applied_safely = False
    rh = route_hints or classify_route_hints(
        request.user_text, allow_drafts=bool(request.allow_drafts)
    )
    if (
        (rh.has_control_cue and not ctrl_already_applied_safely)
        or rh.has_external_action
        or rh.needs_fresh_info
        or rh.needs_browser
        or rh.needs_desktop
        or rh.is_multi_step
        or rh.is_draft_request
    ):
        return False

    hints = intent_hints or infer_memory_intent(request.user_text)
    if not hints.is_memory_question:
        return False

    if bundle.conflicts or bundle.traversal_incomplete or bundle.missing_slots:
        return False

    if request.principal.is_guest or request.principal.temporary_session or request.retention_mode == "temporary":
        return False

    plan = bundle.query_plan
    eff_mode = plan.effective_mode if plan is not None else bundle.retrieval_mode
    if eff_mode == "disabled":
        return False

    # Contact lookup fast path: requires exactly one unambiguous resolved target person/contact or single contact_ref.
    if eff_mode == "contact" or hints.contact_access_intent == "lookup":
        if not bundle.permitted_contact_refs:
            return False
        distinct_subjects = {c.subject_entity_id for c in bundle.permitted_contact_refs}
        return len(distinct_subjects) == 1

    # Exact slot / predicate / single topic-matched fact lookup fast path:
    if bundle.resolved_slots and any(bool(v) for v in bundle.resolved_slots.values()):
        return True

    if select_deterministic_facts(request.user_text, bundle):
        return True

    if plan and plan.target_predicates and not plan.history_requested and len(bundle.relation_paths) == 1:
        return True
    return False


def enforce_front_door_policy(
    proposal: FrontDoorModelOutput,
    bundle: MemoryContextBundle,
    request: FrontDoorRequest,
    *,
    allow_drafts: bool = False,
    allow_contact_reveal: bool = False,
    max_output_tokens: int = 512,
    model_name: Optional[str] = None,
    route_hints: Optional[RouteHints] = None,
) -> FrontDoorDecision:
    """Authoritatively validate and enforce host policy on a front_door model proposal."""
    rh = route_hints or classify_route_hints(request.user_text, allow_drafts=allow_drafts)
    reason_codes = list(dict.fromkeys([*rh.reason_codes, *proposal.reason_codes]))
    conflict_refs: List[Tuple[str, int]] = []
    bundle_idx = {f.memory_id: f.revision for f in list(bundle.facts) + list(bundle.preferences)}
    for mid in bundle_conflict_refs(bundle):
        if mid in bundle_idx:
            conflict_refs.append((mid, bundle_idx[mid]))

    merged_caps: List[FrontDoorCapability] = []
    for c in [*rh.required_capabilities, *proposal.required_capabilities]:
        if c in ("main", "browser", "desktop") and c not in merged_caps:
            merged_caps.append(c)

    def _handoff(reason: str, extra_code: Optional[str] = None) -> FrontDoorDecision:
        codes = list(reason_codes)
        if extra_code and extra_code not in codes:
            codes.append(extra_code)
        caps = list(merged_caps) or ["main"]
        return FrontDoorDecision(
            disposition=FrontDoorDisposition.HANDOFF,
            handoff_reason=reason,
            required_capabilities=caps,
            missing_slots=list(dict.fromkeys([*bundle.missing_slots, *proposal.missing_slots])),
            conflict_refs=conflict_refs,
            confidence=proposal.confidence,
            policy_reason_codes=codes,
            bundle_id=bundle.bundle_id,
            bundle_generation=bundle.generation,
            model_used=True,
            model_name=model_name,
        )

    def _clarify(question: str, extra_code: str) -> FrontDoorDecision:
        codes = list(reason_codes)
        if extra_code not in codes:
            codes.append(extra_code)
        return FrontDoorDecision(
            disposition=FrontDoorDisposition.CLARIFY,
            clarification_question=question,
            missing_slots=list(dict.fromkeys([*bundle.missing_slots, *proposal.missing_slots])),
            conflict_refs=conflict_refs,
            confidence=proposal.confidence,
            policy_reason_codes=codes,
            bundle_id=bundle.bundle_id,
            bundle_generation=bundle.generation,
            model_used=True,
            model_name=model_name,
        )

    # 1. Unavailable retrieval cannot invent personal facts or answer from memory.
    if bundle.unavailable:
        if rh.has_external_action or rh.needs_fresh_info or rh.needs_browser or rh.needs_desktop:
            return _handoff(
                "Memory retrieval is unavailable; handing actionable request to MainAgent.",
                FrontDoorReasonCode.MEMORY_DB_UNAVAILABLE.value,
            )
        codes = list(dict.fromkeys([*reason_codes, FrontDoorReasonCode.MEMORY_DB_UNAVAILABLE.value]))
        return FrontDoorDecision(
            disposition=FrontDoorDisposition.CLARIFY,
            clarification_question="Personal memory storage is currently unavailable for this lookup.",
            policy_reason_codes=codes,
            bundle_id=bundle.bundle_id,
            bundle_generation=bundle.generation,
            model_used=True,
            model_name=model_name,
        )

    # 2. Hard host override for external action cues, fresh external data, browser/desktop/multi-step work.
    if rh.has_external_action or rh.needs_fresh_info or rh.needs_browser or rh.needs_desktop or rh.is_multi_step:
        return _handoff(
            proposal.handoff_reason or "External action or current non-memory capability required.",
            FrontDoorReasonCode.EXTERNAL_ACTION_CUE.value if rh.has_external_action else None,
        )

    # 3. Draft gating (Plan §11.3, §13).
    if rh.is_draft_request and not allow_drafts:
        return _handoff(
            proposal.handoff_reason or "FrontDoor draft generation is disabled; handing off to MainAgent.",
            FrontDoorReasonCode.DRAFT_DISABLED.value,
        )

    # 4. Guest or temporary session cannot answer owner persistent memory.
    if (
        (request.principal.is_guest or request.principal.temporary_session or request.retention_mode == "temporary")
        and proposal.disposition == FrontDoorDisposition.RESPOND
    ):
        return _clarify(
            "Saved personal memory cannot be accessed in temporary or guest mode.",
            FrontDoorReasonCode.GUEST_OR_TEMP_RESTRICTED.value,
        )

    # 5. Honor safe handoff/clarification proposals unless clarification is unwarranted.
    if proposal.disposition == FrontDoorDisposition.HANDOFF:
        if rh.is_draft_request and not allow_drafts:
            return _handoff(
                proposal.handoff_reason or "Drafting requires MainAgent.",
                FrontDoorReasonCode.DRAFT_DISABLED.value,
            )
        return _handoff(
            proposal.handoff_reason or "Request requires MainAgent execution.",
            FrontDoorReasonCode.FRONT_DOOR_MODEL_HANDOFF.value,
        )

    if proposal.disposition == FrontDoorDisposition.CLARIFY:
        q = (proposal.clarification_question or "").strip() or (
            "Could you clarify which saved detail or identity you mean?"
        )
        code = (
            FrontDoorReasonCode.AMBIGUOUS_IDENTITY_OR_CONFLICT.value
            if (bundle.conflicts or bundle.traversal_incomplete)
            else FrontDoorReasonCode.FRONT_DOOR_MODEL_CLARIFY.value
        )
        return _clarify(q, code)

    if proposal.disposition == FrontDoorDisposition.CLARIFY:
        return FrontDoorDecision(
            disposition=FrontDoorDisposition.CLARIFY,
            clarification_question=proposal.clarification_question
            or "No authorized memory matched this request.",
            policy_reason_codes=list(
                dict.fromkeys([*reason_codes, FrontDoorReasonCode.NO_MATCHING_MEMORY.value])
            ),
            bundle_id=bundle.bundle_id,
            bundle_generation=bundle.generation,
            model_used=True,
            model_name=model_name,
        )

    # 6. RESPOND: must pass conflicts/completeness, budget, and answer support validation.
    if bundle.conflicts or bundle.traversal_incomplete or bundle.missing_slots:
        reason_desc = "; ".join(c.description for c in bundle.conflicts) or "; ".join(bundle.incomplete_reasons)
        prompt_q = (
            reason_desc
            if reason_desc
            else "More details are needed to resolve ambiguity or missing memory fields before answering."
        )
        return _clarify(
            prompt_q,
            FrontDoorReasonCode.AMBIGUOUS_IDENTITY_OR_CONFLICT.value
            if bundle.conflicts
            else FrontDoorReasonCode.MISSING_REQUIRED_SLOT.value,
        )

    if not (proposal.response_text or "").strip():
        return _clarify(
            "Insufficient memory evidence to answer reliably; could you clarify or provide the detail?",
            FrontDoorReasonCode.INVALID_MODEL_OUTPUT.value,
        )

    # Approximate char budget guard from max_output_tokens (~6 chars/token conservative ceiling for text).
    if len(proposal.response_text) > max(200, int(max_output_tokens) * 6):
        return _handoff(
            "Requested output exceeds front_door response budget.",
            FrontDoorReasonCode.OUT_OF_FRONT_DOOR_BUDGET.value,
        )

    try:
        validate_answer_support(
            MemoryAnswer(
                text=proposal.response_text,
                memory_refs=list(proposal.memory_refs),
                unsupported_claims=list(proposal.unsupported_claims),
            ),
            bundle,
            allow_contact_reveal=allow_contact_reveal,
        )
    except FrontDoorAnswerValidationError as exc:
        return _clarify(
            "I could not verify that answer against your saved memory records; could you clarify?",
            exc.reason_code,
        )

    codes = list(dict.fromkeys([*reason_codes, FrontDoorReasonCode.FRONT_DOOR_MODEL_ANSWER.value]))
    if rh.is_draft_request and allow_drafts and FrontDoorReasonCode.DRAFT_ALLOWED.value not in codes:
        codes.append(FrontDoorReasonCode.DRAFT_ALLOWED.value)

    return FrontDoorDecision(
        disposition=FrontDoorDisposition.RESPOND,
        response_text=proposal.response_text.strip(),
        memory_refs=list(proposal.memory_refs),
        missing_slots=list(bundle.missing_slots),
        conflict_refs=[],
        confidence=proposal.confidence,
        policy_reason_codes=codes,
        bundle_id=bundle.bundle_id,
        bundle_generation=bundle.generation,
        model_used=True,
        model_name=model_name,
    )
