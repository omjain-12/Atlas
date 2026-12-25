"""Entity, temporal, slot, faithfulness, and write-plan resolution."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
from typing import Dict, List, Optional, Set, Tuple

from .longterm.store import SQLiteMemoryStore, row_to_entity, row_to_memory, row_to_rule
from .models import (
    CaptureRequest,
    ContextKind,
    ContextRecord,
    EntityRecord,
    EntityType,
    ExtractionProposal,
    HistoryReason,
    LearningRuleRecord,
    MemoryRecord,
    MutationReceipt,
    PrincipalScope,
    ProposedAssertion,
    ProposedNote,
    Qualifiers,
    ReconcileOutput,
    ReconciliationDecision,
    ScopeState,
    TemporalPrecision,
    new_id,
)
from .policy import (
    contains_contact_literal,
    contains_exact_address,
    contains_instruction_override,
    contains_prohibited_sensitive_content,
    contains_secret_or_gov_id,
    infer_temporal_precision,
    needs_sensitive_escalation,
    validate_proposed_assertion,
    validate_proposed_note,
)
from .registry import (
    POLICY_VERSION,
    PREDICATE_REGISTRY,
    REGISTRY_VERSION,
    PredicateSpec,
    canonical_predicate,
    compute_slot_key,
    effective_capture_mode,
    qualifiers_to_json,
)

_NEGATION_RE = re.compile(
    r"\b(?:never|not|wasn['’]t|weren['’]t|isn['’]t|aren['’]t|don['’]t|doesn['’]t|didn['’]t|no longer|stopped)\b",
    re.IGNORECASE,
)
_DRAFT_OR_HYPOTHETICAL_RE = re.compile(
    r"\b(?:write a story|in a story|fictional|imagine if|hypothetical|if i were|suppose i|"
    r"draft an? (?:application|email|letter) (?:saying|claiming|where)|pretend)\b",
    re.IGNORECASE,
)
_ISO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
_ISO_YEAR_RE = re.compile(r"^\d{4}$")


def parse_source_timestamp(source_time: str) -> Optional[datetime]:
    raw = (source_time or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def resolve_temporal_value(
    raw_value: Optional[str],
    precision: TemporalPrecision,
    source_time: str,
) -> Tuple[Optional[str], TemporalPrecision]:
    """Resolve relative date cues using captured turn timestamp/timezone without inventing precision."""
    if not raw_value:
        return None, precision
    text = raw_value.strip()
    if not text:
        return None, precision

    low = text.lower()
    dt = parse_source_timestamp(source_time)

    if _ISO_DAY_RE.fullmatch(text):
        return text, "exact_day"
    if _ISO_MONTH_RE.fullmatch(text):
        return text, "month" if precision == "unknown" else precision
    if _ISO_YEAR_RE.fullmatch(text):
        return text, "year" if precision == "unknown" else precision

    if dt is not None:
        if low in {"today", "from today", "as of today"}:
            return dt.date().isoformat(), "exact_day"
        if low == "yesterday":
            return (dt - timedelta(days=1)).date().isoformat(), "exact_day"
        if low == "tomorrow":
            return (dt + timedelta(days=1)).date().isoformat(), "exact_day"
        if low in {"this week", "last week", "next week"}:
            # Keep approximate precision for week-level cues; never invent exact day precision.
            offset_days = -7 if low == "last week" else (7 if low == "next week" else 0)
            approx_date = (dt + timedelta(days=offset_days)).date().isoformat()
            return f"week_of_{approx_date}", "approximate"
        if low in {"this month", "last month", "next month"}:
            year, month = dt.year, dt.month
            if low == "last month":
                month -= 1
                if month == 0:
                    month = 12
                    year -= 1
            elif low == "next month":
                month += 1
                if month == 13:
                    month = 1
                    year += 1
            return f"{year:04d}-{month:02d}", "month"
        if low in {"this year", "last year", "next year"}:
            delta = -1 if low == "last year" else (1 if low == "next year" else 0)
            return f"{dt.year + delta:04d}", "year"

    return text, infer_temporal_precision(text, precision)


def _locate_quote_span(quote: str, source_text: str) -> Optional[str]:
    """Locate a normalized or stripped quote substring inside source_text."""
    raw = (quote or "").strip()
    if not raw or not source_text:
        return None
    low_src = source_text.casefold()
    low_q = raw.casefold()
    idx = low_src.find(low_q)
    if idx >= 0:
        return source_text[idx : idx + len(raw)]

    trimmed = raw.strip(".,!?;:\"'()[]{}").strip()
    if trimmed and trimmed.casefold() != low_q:
        idx2 = low_src.find(trimmed.casefold())
        if idx2 >= 0:
            return source_text[idx2 : idx2 + len(trimmed)]

    # Fallback: flexible whitespace match while preserving exact words/characters.
    tokens = re.split(r"\s+", trimmed or raw)
    if tokens:
        pattern = r"\s+".join(re.escape(tok) for tok in tokens if tok)
        if pattern:
            m = re.search(pattern, source_text, re.IGNORECASE)
            if m is not None:
                return m.group(0)
    return None


def validate_source_faithfulness(
    candidate: ProposedAssertion | ProposedNote,
    source_text: str,
) -> Tuple[bool, Optional[str]]:
    """Verify source quotes/offsets and reject unfaithful negations or task/draft framing."""
    if candidate.is_negated:
        return False, "negated_claim_not_saved"
    if candidate.is_hypothetical_or_draft:
        return False, "ineligible_ephemeral_or_draft"

    span_text: Optional[str] = None
    has_offsets = candidate.source_start is not None and candidate.source_end is not None
    offsets_valid = bool(
        has_offsets
        and 0 <= int(candidate.source_start) < int(candidate.source_end) <= len(source_text)
    )
    if candidate.source_quote:
        if offsets_valid:
            candidate_slice = source_text[int(candidate.source_start) : int(candidate.source_end)]
            if candidate.source_quote.strip().casefold() in candidate_slice.casefold():
                span_text = candidate_slice
        if span_text is None:
            # LLMs frequently miscount 0-based character indices; ground by verbatim quote substring.
            span_text = _locate_quote_span(candidate.source_quote, source_text)
        if span_text is None:
            return False, "missing_current_evidence"
    elif has_offsets:
        if not offsets_valid:
            return False, "invalid_source_offsets"
        span_text = source_text[int(candidate.source_start) : int(candidate.source_end)]

    # Check local clause for explicit negation or hypothetical framing unless this is a correction/fiction.
    local_clause = span_text or ""
    if not local_clause and isinstance(candidate, ProposedAssertion):
        needle = (candidate.value_text or candidate.object_ref or "").strip()
        if needle:
            idx = source_text.casefold().find(needle.casefold())
            if idx >= 0:
                local_clause = source_text[max(0, idx - 60) : min(len(source_text), idx + len(needle) + 40)]

    if local_clause and _NEGATION_RE.search(local_clause) and getattr(candidate, "change_intent", "new") != "correction":
        # Allow ordinary negative preferences ("avoid cilantro", "don't use miles" only when explicitly structured).
        if isinstance(candidate, ProposedAssertion) and candidate.predicate == "preference.food" and candidate.qualifiers.like_or_avoid == "avoid":
            pass
        elif isinstance(candidate, ProposedAssertion) and candidate.predicate == "preference.language":
            pass
        else:
            return False, "negated_claim_not_saved"

    if candidate.context_kind == "real_world" and _DRAFT_OR_HYPOTHETICAL_RE.search(source_text):
        # Do not extract real-world work/identity from story/hypothetical prompts.
        if isinstance(candidate, ProposedAssertion) and candidate.predicate.startswith(("employment.", "relationship.", "location.")):
            return False, "ineligible_ephemeral_or_draft"

    return True, None


def context_id_for(owner_id: str, workspace_id: str, context_kind: ContextKind, context_slug: str) -> str:
    if context_kind == "real_world":
        return f"{owner_id}:{workspace_id}:real_world"
    slug = re.sub(r"[^a-z0-9_-]+", "_", (context_slug or "default").strip().lower()).strip("_") or "default"
    return f"{owner_id}:{workspace_id}:{context_kind}:{slug}"


class ResolutionSnapshot:
    def __init__(
        self,
        *,
        scope_state: ScopeState,
        entities: List[EntityRecord],
        entity_names: Dict[str, str],
        memories: List[MemoryRecord],
        rules: List[LearningRuleRecord],
        note_deps: Dict[str, List[Tuple[str, int]]],
    ) -> None:
        self.scope_state = scope_state
        self.entities = entities
        self.entity_names = entity_names
        self.memories = memories
        self.rules = rules
        self.note_deps = note_deps


def load_resolution_snapshot(
    store: SQLiteMemoryStore,
    owner_id: str,
    workspace_id: str,
) -> ResolutionSnapshot:
    scope_state = store.ensure_scope(owner_id, workspace_id)
    with store.read_connection() as con:
        ent_rows = con.execute(
            "SELECT * FROM entities WHERE owner_id = ? AND workspace_id = ? ORDER BY created_at;",
            (owner_id, workspace_id),
        ).fetchall()
        entities = [row_to_entity(r) for r in ent_rows]
        name_map = {
            eid: name
            for eid, (name, _) in store.load_entity_names_with_revs(con, owner_id, workspace_id).items()
        }
        mem_rows = con.execute(
            """
            SELECT * FROM memories
            WHERE owner_id = ? AND workspace_id = ? AND lifecycle IN ('current', 'historical', 'conflicted')
            ORDER BY updated_at DESC;
            """,
            (owner_id, workspace_id),
        ).fetchall()
        memories = [row_to_memory(r) for r in mem_rows]
        rule_rows = con.execute(
            "SELECT * FROM learning_rules WHERE owner_id = ? AND workspace_id = ? ORDER BY created_at;",
            (owner_id, workspace_id),
        ).fetchall()
        rules = [row_to_rule(r) for r in rule_rows]
        dep_rows = con.execute(
            """
            SELECT dependent_memory_id, required_memory_id, required_revision
            FROM memory_dependencies
            WHERE owner_id = ? AND workspace_id = ?;
            """,
            (owner_id, workspace_id),
        ).fetchall()
        note_deps: Dict[str, List[Tuple[str, int]]] = {}
        for d in dep_rows:
            note_deps.setdefault(d["dependent_memory_id"], []).append(
                (d["required_memory_id"], int(d["required_revision"]))
            )
    return ResolutionSnapshot(
        scope_state=scope_state,
        entities=entities,
        entity_names=name_map,
        memories=memories,
        rules=rules,
        note_deps=note_deps,
    )


def needs_reconciliation(
    proposal: ExtractionProposal,
    snap: ResolutionSnapshot,
) -> bool:
    if not proposal.proposed_assertions and not proposal.proposed_notes:
        return False

    name_counts: Dict[str, int] = {}
    for ename in snap.entity_names.values():
        low = ename.strip().lower()
        name_counts[low] = name_counts.get(low, 0) + 1

    for ent in proposal.proposed_entities:
        if name_counts.get(ent.display_name.strip().lower(), 0) > 1:
            return True

    current_preds = {
        canonical_predicate(m.predicate) for m in snap.memories if m.lifecycle == "current" and m.predicate
    }
    has_notes = any(m.kind == "note" for m in snap.memories)

    for cand in proposal.proposed_assertions:
        canon = canonical_predicate(cand.predicate)
        if cand.change_intent in {"replace_preference", "life_transition", "correction", "ambiguous"}:
            return True
        if cand.value_text and needs_sensitive_escalation(cand.value_text, cand.context_kind):
            return True
        if canon in current_preds and cand.change_intent != "new":
            return True
        # Existing same-predicate single-valued slot collision -> let resolver/reconciler handle
        if canon and canon in current_preds:
            spec = PREDICATE_REGISTRY.get(canon)
            if spec and spec.is_single_valued:
                return True
        if has_notes and canon in PREDICATE_REGISTRY:
            return True

    for note in proposal.proposed_notes:
        if needs_sensitive_escalation(note.note_text, note.context_kind):
            return True
        if has_notes:
            return True

    return False


def is_blocked_by_rules(
    rules: List[LearningRuleRecord],
    *,
    predicate: Optional[str] = None,
    subject_id: Optional[str] = None,
    object_id: Optional[str] = None,
    text_blobs: Optional[List[str]] = None,
) -> bool:
    blobs = [b.lower() for b in (text_blobs or ()) if b]
    canon = canonical_predicate(predicate)
    for rule in rules:
        if rule.rule_scope == "predicate" and rule.target_predicate:
            if canonical_predicate(rule.target_predicate) == canon:
                return True
        if rule.rule_scope == "entity" and rule.target_entity_id:
            if subject_id == rule.target_entity_id or object_id == rule.target_entity_id:
                return True
        if rule.target_selector_text:
            sel = rule.target_selector_text.strip().lower()
            if sel and any(sel in blob for blob in blobs):
                return True
    return False


def commit_capture_proposal(
    store: SQLiteMemoryStore,
    request: CaptureRequest,
    proposal: ExtractionProposal,
    reconcile_out: ReconcileOutput,
    snap: ResolutionSnapshot,
    *,
    now_iso: str,
    max_auto_history_per_slot: int = 3,
) -> MutationReceipt:
    """Validate locally, resolve entities/slots, recheck generations, and commit atomically."""
    principal = request.principal
    owner_id = principal.owner_id
    workspace_id = principal.workspace_id
    scope_state = snap.scope_state
    settings = scope_state.settings

    decisions_by_key: Dict[Tuple[str, int], ReconciliationDecision] = {
        (d.candidate_kind, d.candidate_index): d for d in reconcile_out.decisions
    }
    entities_by_id = {e.entity_id: e for e in snap.entities}
    mems_by_id = {m.memory_id: m for m in snap.memories}
    occupied_slots: Dict[str, MemoryRecord] = {
        m.slot_key: m for m in snap.memories if m.lifecycle == "current"
    }

    rejected_codes: List[str] = []
    clarifications: List[str] = []
    saved_ids: List[str] = []
    updated_ids: List[str] = []
    corroborated_ids: List[str] = []
    deleted_ids: List[str] = []

    create_contexts: List[ContextRecord] = []
    create_entities: List[EntityRecord] = []
    created_ctx_ids: Set[str] = {f"{owner_id}:{workspace_id}:real_world"}
    created_ent_ids: Set[str] = set(entities_by_id.keys())

    ref_to_entity: Dict[str, Tuple[str, EntityType, ContextKind, str]] = {
        "self": (
            scope_state.self_entity_id,
            "self",
            "real_world",
            f"{owner_id}:{workspace_id}:real_world",
        )
    }
    display_to_ref: Dict[str, Optional[str]] = {}
    pending_name_inserts: List[Tuple[str, EntityType, ContextKind, str, str]] = []

    def _ensure_ctx(ckind: ContextKind, cslug: str) -> str:
        cid = context_id_for(owner_id, workspace_id, ckind, cslug)
        if cid not in created_ctx_ids and all(c.context_id != cid for c in create_contexts):
            if not any(e.context_id == cid for e in snap.entities):
                create_contexts.append(
                    ContextRecord(
                        owner_id=owner_id,
                        workspace_id=workspace_id,
                        context_id=cid,
                        context_kind=ckind,
                        label=cslug if ckind != "real_world" else "Real World",
                        created_at=now_iso,
                    )
                )
            created_ctx_ids.add(cid)
        return cid

    def _resolve_or_materialize_target_entity(
        display_name: str,
        spec: PredicateSpec,
        ckind: ContextKind,
        cslug: str,
        org_id_hint: Optional[str],
    ) -> Tuple[Optional[str], Optional[str]]:
        """Safely resolve or materialize missing object_ref when an entity_ref assertion received value_text."""
        clean = display_name.strip()
        if not clean:
            return None, "invalid_entity_ref_shape"
        if contains_secret_or_gov_id(clean):
            return None, "prohibited_secret"
        if contains_exact_address(clean):
            return None, "prohibited_exact_address"
        if contains_prohibited_sensitive_content(clean, ckind):
            return None, "prohibited_sensitive"
        if contains_instruction_override(clean):
            return None, "instruction_override_blocked"
        if contains_contact_literal(clean):
            return None, "contact_must_use_contact_predicate"

        cid = _ensure_ctx(ckind, cslug)
        allowed_objs = spec.allowed_objects or ("person",)
        low = clean.lower()

        # Check existing canonical entities in the same context and allowed object types
        matches = [
            e
            for e in snap.entities
            if e.context_id == cid
            and e.entity_type in allowed_objs
            and (
                snap.entity_names.get(e.entity_id, "").strip().lower() == low
                or (
                    e.entity_type in {"organization", "business"}
                    and any(
                        m.subject_entity_id == e.entity_id
                        and m.predicate == "person.alias"
                        and m.lifecycle == "current"
                        and (m.value_text or "").strip().lower() == low
                        for m in snap.memories
                    )
                )
            )
        ]

        # Check entities already queued in this capture batch
        pending_names_by_id = {pid: pname.strip().lower() for pid, _, _, _, pname in pending_name_inserts}
        for ce in create_entities:
            if ce.context_id == cid and ce.entity_type in allowed_objs and pending_names_by_id.get(ce.entity_id) == low:
                if ce not in matches:
                    matches.append(ce)

        if len(matches) > 1:
            if org_id_hint:
                chosen = _disambiguate_by_org(matches, org_id_hint)
                if chosen is not None:
                    return chosen.entity_id, None
            return None, "ambiguous_entity_reference"
        if len(matches) == 1:
            return matches[0].entity_id, None

        # Person / character references require an unambiguous existing match; never invent/merge people from value_text
        non_person_types = [t for t in allowed_objs if t not in {"self", "person", "character"}]
        if not non_person_types:
            return None, "unresolved_object_entity"

        new_ent_type = non_person_types[0]
        new_eid = new_id("ent")
        new_ent = EntityRecord(
            owner_id=owner_id,
            workspace_id=workspace_id,
            entity_id=new_eid,
            entity_type=new_ent_type,
            context_kind=ckind,
            context_id=cid,
            is_self=False,
            created_at=now_iso,
        )
        create_entities.append(new_ent)
        created_ent_ids.add(new_eid)
        entities_by_id[new_eid] = new_ent
        pending_name_inserts.append((new_eid, new_ent_type, ckind, cid, clean))
        return new_eid, None

    def _resolve_or_create_org(org_name: str) -> Optional[str]:
        clean = org_name.strip()
        cid = _ensure_ctx("real_world", "real_world")
        matches = [
            e
            for e in snap.entities
            if e.context_id == cid
            and e.entity_type in {"organization", "business"}
            and snap.entity_names.get(e.entity_id, "").lower() == clean.lower()
        ]
        if len(matches) == 1:
            return matches[0].entity_id
        if len(matches) > 1:
            return None
        alias_matches = [
            e
            for e in snap.entities
            if e.context_id == cid
            and e.entity_type in {"organization", "business"}
            and any(
                m.subject_entity_id == e.entity_id
                and m.predicate == "person.alias"
                and m.lifecycle == "current"
                and (m.value_text or "").strip().lower() == clean.lower()
                for m in snap.memories
            )
        ]
        if len(alias_matches) == 1:
            return alias_matches[0].entity_id
        if len(alias_matches) > 1:
            return None
        for ent in create_entities:
            if ent.context_id == cid and ent.entity_type == "organization":
                if any(
                    pid == ent.entity_id and pname.lower() == clean.lower()
                    for pid, _, _, _, pname in pending_name_inserts
                ):
                    return ent.entity_id
        new_eid = new_id("ent")
        create_entities.append(
            EntityRecord(
                owner_id=owner_id,
                workspace_id=workspace_id,
                entity_id=new_eid,
                entity_type="organization",
                context_kind="real_world",
                context_id=cid,
                is_self=False,
                created_at=now_iso,
            )
        )
        created_ent_ids.add(new_eid)
        pending_name_inserts.append((new_eid, "organization", "real_world", cid, clean))
        return new_eid

    def _disambiguate_by_org(
        candidates: List[EntityRecord], org_id: Optional[str]
    ) -> Optional[EntityRecord]:
        if not org_id or len(candidates) <= 1:
            return candidates[0] if len(candidates) == 1 else None
        org_matched = []
        for cand_ent in candidates:
            for m in snap.memories:
                if m.lifecycle != "current":
                    continue
                if m.subject_entity_id == cand_ent.entity_id or m.object_entity_id == cand_ent.entity_id:
                    if m.object_entity_id == org_id or f'"organization_id": "{org_id}"' in m.qualifiers_json:
                        org_matched.append(cand_ent)
                        break
        if len(org_matched) == 1:
            return org_matched[0]
        return None

    def _entity_orgs(entity_id: str) -> Set[str]:
        orgs: Set[str] = set()
        for m in snap.memories:
            if m.lifecycle != "current":
                continue
            if m.subject_entity_id == entity_id or m.object_entity_id == entity_id:
                quals_dict = json.loads(m.qualifiers_json or "{}")
                oname = (quals_dict.get("organization_name") or "").strip().lower()
                if oname:
                    orgs.add(oname)
                oid = quals_dict.get("organization_id")
                if oid and oid in snap.entity_names:
                    orgs.add(snap.entity_names[oid].strip().lower())
                if m.object_entity_id and m.object_entity_id in snap.entity_names:
                    obj_ent = entities_by_id.get(m.object_entity_id)
                    if obj_ent and obj_ent.entity_type in {"organization", "business"}:
                        orgs.add(snap.entity_names[m.object_entity_id].strip().lower())
        return orgs

    def _proposed_orgs_for_ref(temp_ref: str) -> Set[str]:
        found: Set[str] = set()
        for cand in proposal.proposed_assertions:
            if cand.subject_ref == temp_ref or cand.object_ref == temp_ref:
                oname = (cand.qualifiers.organization_name or "").strip().lower()
                if oname:
                    found.add(oname)
        return found

    for ent in proposal.proposed_entities:
        if ent.temp_ref == "self" or ent.entity_type == "self":
            ref_to_entity[ent.temp_ref] = ref_to_entity["self"]
            continue
        cid = _ensure_ctx(ent.context_kind, ent.context_slug)
        matches = [
            e
            for e in snap.entities
            if e.context_id == cid
            and e.entity_type == ent.entity_type
            and snap.entity_names.get(e.entity_id, "").lower() == ent.display_name.strip().lower()
        ]
        prop_orgs = _proposed_orgs_for_ref(ent.temp_ref)
        if prop_orgs and matches:
            compatible = []
            has_org_conflict = False
            for m_ent in matches:
                known_orgs = _entity_orgs(m_ent.entity_id)
                if not known_orgs or known_orgs.intersection(prop_orgs):
                    compatible.append(m_ent)
                else:
                    has_org_conflict = True
            if compatible:
                matches = compatible
            elif has_org_conflict:
                # Explicitly distinct organization -> treat as a separate person/entity!
                matches = []

        if len(matches) == 1:
            m_ent = matches[0]
            ref_to_entity[ent.temp_ref] = (
                m_ent.entity_id,
                m_ent.entity_type,
                m_ent.context_kind,
                m_ent.context_id,
            )
        elif len(matches) > 1:
            # Keep same-name entities ambiguous until qualifier/context resolves them.
            ref_to_entity[ent.temp_ref] = ("", ent.entity_type, ent.context_kind, cid)
        else:
            new_eid = new_id("ent")
            create_entities.append(
                EntityRecord(
                    owner_id=owner_id,
                    workspace_id=workspace_id,
                    entity_id=new_eid,
                    entity_type=ent.entity_type,
                    context_kind=ent.context_kind,
                    context_id=cid,
                    is_self=False,
                    created_at=now_iso,
                )
            )
            created_ent_ids.add(new_eid)
            ref_to_entity[ent.temp_ref] = (new_eid, ent.entity_type, ent.context_kind, cid)
            if ent.display_name.strip():
                pending_name_inserts.append(
                    (new_eid, ent.entity_type, ent.context_kind, cid, ent.display_name.strip())
                )
        if ent.display_name.strip():
            low_disp = ent.display_name.strip().lower()
            display_to_ref[low_disp] = None if low_disp in display_to_ref else ent.temp_ref

    def _resolve_ref(
        ref_str: str,
        decision_eid: Optional[str],
        ctx_kind_hint: Optional[ContextKind],
        ctx_slug_hint: Optional[str],
        org_id_hint: Optional[str] = None,
    ) -> Optional[Tuple[str, EntityType, ContextKind, str]]:
        if decision_eid and decision_eid in entities_by_id:
            e = entities_by_id[decision_eid]
            return (e.entity_id, e.entity_type, e.context_kind, e.context_id)
        if ref_str in ref_to_entity:
            resolved = ref_to_entity[ref_str]
            if resolved[0]:
                return resolved
            # Disambiguate if org_id_hint narrows multiple same-name matches
            if org_id_hint:
                _, etype, ckind, cid = resolved
                disp_name = next(
                    (pe.display_name.strip().lower() for pe in proposal.proposed_entities if pe.temp_ref == ref_str),
                    "",
                )
                candidates = [
                    e
                    for e in snap.entities
                    if e.context_id == cid
                    and e.entity_type == etype
                    and snap.entity_names.get(e.entity_id, "").lower() == disp_name
                ]
                chosen = _disambiguate_by_org(candidates, org_id_hint)
                if chosen is not None:
                    return (chosen.entity_id, chosen.entity_type, chosen.context_kind, chosen.context_id)
            return None
        ref_low = ref_str.strip().lower()
        mapped = display_to_ref.get(ref_low)
        if mapped and mapped in ref_to_entity and ref_to_entity[mapped][0]:
            return ref_to_entity[mapped]
        if ref_str in entities_by_id:
            e = entities_by_id[ref_str]
            return (e.entity_id, e.entity_type, e.context_kind, e.context_id)
        target_cid = (
            context_id_for(owner_id, workspace_id, ctx_kind_hint, ctx_slug_hint or "default")
            if ctx_kind_hint
            else None
        )
        hits = [
            e
            for e in snap.entities
            if snap.entity_names.get(e.entity_id, "").lower() == ref_low
            and (target_cid is None or e.context_id == target_cid)
        ]
        if len(hits) == 1:
            e = hits[0]
            return (e.entity_id, e.entity_type, e.context_kind, e.context_id)
        if len(hits) > 1 and org_id_hint:
            chosen = _disambiguate_by_org(hits, org_id_hint)
            if chosen is not None:
                return (chosen.entity_id, chosen.entity_type, chosen.context_kind, chosen.context_id)
        return None

    used_entities: Set[str] = set()
    assertion_outcomes: Dict[int, Tuple[str, int]] = {}
    planned_inserts: List[Tuple[MemoryRecord, List[Tuple[str, int]]]] = []
    planned_updates: List[Tuple[MemoryRecord, bool]] = []
    planned_transitions: List[Tuple[str, int, HistoryReason, Optional[str], TemporalPrecision, List[str]]] = []
    planned_corroborations: List[Tuple[str, int]] = []
    planned_conflicts: List[str] = []
    planned_evictions: List[str] = []
    planned_deletes: Set[str] = set()

    for idx, cand in enumerate(proposal.proposed_assertions):
        canon_pred = canonical_predicate(cand.predicate)
        cand_norm = cand.model_copy(update={"predicate": canon_pred or cand.predicate})

        # Automatic capture gate (explicit saves allowed if memory_enabled; automatic requires capture_enabled).
        eff_cap = effective_capture_mode(cand_norm.predicate, cand_norm.capture_mode)
        if not settings.memory_enabled:
            rejected_codes.append("memory_disabled")
            continue
        if eff_cap == "automatic" and not settings.capture_enabled:
            rejected_codes.append("automatic_capture_disabled")
            continue

        dec = decisions_by_key.get(("assertion", idx))
        if dec:
            if dec.action == "reject_policy":
                rejected_codes.append(dec.rejection_reason_code or "reconcile_policy_rejected")
                continue
            if dec.action == "skip":
                continue
            if dec.action == "clarify":
                if dec.clarification_prompt:
                    clarifications.append(dec.clarification_prompt)
                continue

        faithful, faith_err = validate_source_faithfulness(cand_norm, request.source_text)
        if not faithful:
            rejected_codes.append(faith_err or "unfaithful_proposal")
            continue

        # Resolve organization qualifier if named
        quals = cand_norm.qualifiers.model_copy()
        if quals.organization_name and not quals.organization_id:
            resolved_org = _resolve_or_create_org(quals.organization_name)
            if resolved_org is None:
                rejected_codes.append("ambiguous_organization_reference")
                continue
            quals.organization_id = resolved_org

        subj_info = _resolve_ref(
            cand_norm.subject_ref,
            dec.resolved_subject_entity_id if dec else None,
            cand_norm.context_kind,
            cand_norm.context_slug,
            quals.organization_id,
        )
        if subj_info is None:
            rejected_codes.append("unresolved_subject_entity")
            continue
        subj_id, subj_type, subj_ckind, subj_cid = subj_info
        if cand_norm.context_kind != subj_ckind:
            rejected_codes.append("context_mismatch_with_subject")
            continue

        spec_pre = PREDICATE_REGISTRY.get(cand_norm.predicate or "")
        if (
            spec_pre is not None
            and spec_pre.value_type == "entity_ref"
            and not cand_norm.object_ref
            and (cand_norm.value_text or "").strip()
        ):
            resolved_target_id, norm_err = _resolve_or_materialize_target_entity(
                cand_norm.value_text.strip(),
                spec_pre,
                cand_norm.context_kind,
                cand_norm.context_slug,
                quals.organization_id,
            )
            if norm_err or not resolved_target_id:
                rejected_codes.append(norm_err or "invalid_entity_ref_shape")
                continue
            cand_norm = cand_norm.model_copy(update={"object_ref": resolved_target_id, "value_text": None})

        obj_id: Optional[str] = None
        obj_type: Optional[EntityType] = None
        if cand_norm.object_ref:
            obj_info = _resolve_ref(
                cand_norm.object_ref,
                dec.resolved_object_entity_id if dec else None,
                cand_norm.context_kind if cand_norm.context_kind != "real_world" else None,
                cand_norm.context_slug if cand_norm.context_kind != "real_world" else None,
                quals.organization_id,
            )
            if obj_info is None:
                code = (
                    "ambiguous_entity_reference"
                    if cand_norm.object_ref in ref_to_entity and not ref_to_entity[cand_norm.object_ref][0]
                    else "unresolved_object_entity"
                )
                rejected_codes.append(code)
                continue
            obj_id, obj_type, _, _ = obj_info

        ok, norm_val, err_code = validate_proposed_assertion(cand_norm, subj_type, obj_type)
        if not ok:
            rejected_codes.append(err_code or "validation_rejected")
            continue

        if is_blocked_by_rules(
            snap.rules,
            predicate=cand_norm.predicate,
            subject_id=subj_id,
            object_id=obj_id,
            text_blobs=[norm_val or "", cand_norm.subject_ref, cand_norm.object_ref or ""],
        ):
            rejected_codes.append("blocked_by_learning_rule")
            continue

        spec = PREDICATE_REGISTRY[cand_norm.predicate]
        if spec.value_type == "date_text" and norm_val:
            norm_val, resolved_prec = resolve_temporal_value(
                norm_val, cand_norm.temporal_precision, request.source_time
            )
        else:
            resolved_prec = cand_norm.temporal_precision

        v_from, prec_from = resolve_temporal_value(
            cand_norm.valid_from, resolved_prec, request.source_time
        )
        v_to, prec_to = resolve_temporal_value(
            cand_norm.valid_to, prec_from, request.source_time
        )
        final_prec = prec_to if prec_to != "unknown" else prec_from

        qual_json = qualifiers_to_json(quals)
        slot_key, is_single = compute_slot_key(
            subj_cid, subj_id, cand_norm.predicate, quals, object_entity_id=obj_id, value_text=norm_val
        )

        # Resolve existing slot or target memory
        existing = occupied_slots.get(slot_key)
        if dec and dec.target_memory_id and dec.target_memory_id in mems_by_id:
            t_mem = mems_by_id[dec.target_memory_id]
            if (
                t_mem.kind == "assertion"
                and t_mem.predicate == cand_norm.predicate
                and t_mem.subject_entity_id == subj_id
            ):
                existing = t_mem

        if existing is not None:
            same_val = (
                existing.value_text == norm_val
                and existing.object_entity_id == obj_id
                and existing.qualifiers_json == qual_json
            )
            if same_val and (not dec or dec.action in {"corroborate", "insert"}):
                planned_corroborations.append((existing.memory_id, existing.revision))
                assertion_outcomes[idx] = (existing.memory_id, existing.revision)
                used_entities.update([subj_id, *([obj_id] if obj_id else []), *([quals.organization_id] if quals.organization_id else [])])
                continue

            action = dec.action if dec else None
            if action is None or action == "insert":
                if cand_norm.change_intent == "life_transition" and spec.keeps_auto_history:
                    action = "transition_to_history"
                elif cand_norm.change_intent == "correction":
                    action = "replace_in_place"
                elif spec.update_rule in {"replace_obsolete"}:
                    action = "replace_in_place"
                elif cand_norm.change_intent == "ambiguous" or (
                    spec.is_single_valued and cand_norm.change_intent == "new" and spec.keeps_auto_history
                ):
                    action = "mark_conflicted"
                else:
                    action = "replace_in_place"

            if action == "mark_conflicted":
                planned_conflicts.append(existing.memory_id)
                clarifications.append(
                    f"Conflicting values detected for {cand_norm.predicate}; please clarify which is current."
                )
                continue

            if action == "transition_to_history":
                h_reason: HistoryReason = (
                    "explicit_history_request"
                    if existing.retention_intent == "keep_history"
                    else ("project_milestone" if cand_norm.predicate == "project.status" else "life_transition")
                )
                repoint = [
                    nid
                    for nid, deps in snap.note_deps.items()
                    if any(rid == existing.memory_id for rid, _ in deps)
                ]
                if dec and dec.invalidate_note_ids:
                    repoint = [nid for nid in repoint if nid not in dec.invalidate_note_ids]
                    planned_deletes.update(dec.invalidate_note_ids)
                planned_transitions.append(
                    (
                        existing.memory_id,
                        existing.revision + 1,
                        h_reason,
                        v_to or v_from or request.source_time,
                        final_prec,
                        repoint,
                    )
                )
                if spec.keeps_auto_history and existing.retention_intent != "keep_history":
                    auto_hist = [
                        m
                        for m in snap.memories
                        if m.slot_key == slot_key
                        and m.lifecycle == "historical"
                        and m.retention_intent != "keep_history"
                    ]
                    auto_hist.sort(key=lambda m: m.updated_at)
                    excess = (len(auto_hist) + 1) - max_auto_history_per_slot
                    for evict in auto_hist[: max(0, excess)]:
                        planned_evictions.append(evict.memory_id)

                new_mid = new_id("mem")
                new_mem = MemoryRecord(
                    owner_id=owner_id,
                    workspace_id=workspace_id,
                    memory_id=new_mid,
                    revision=1,
                    kind="assertion",
                    subject_entity_id=subj_id,
                    context_kind=subj_ckind,
                    context_id=subj_cid,
                    slot_key=slot_key,
                    is_single_valued=is_single,
                    predicate=cand_norm.predicate,
                    value_type=spec.value_type,
                    value_text=norm_val,
                    object_entity_id=obj_id,
                    qualifiers_json=qual_json,
                    lifecycle="current",
                    valid_from=v_from,
                    valid_to=None,
                    temporal_precision=final_prec,
                    expires_at=cand_norm.expires_at,
                    capture_mode=eff_cap,
                    retention_intent=cand_norm.retention_intent,
                    evidence_kind=cand_norm.evidence_kind,
                    use_scope=spec.use_scope,
                    index_policy=spec.index_policy,
                    policy_version=POLICY_VERSION,
                    registry_version=REGISTRY_VERSION,
                    last_source_event_id=request.source_event_id,
                    last_source_conv_id=request.conversation_id,
                    last_source_msg_pos=request.message_pos,
                    last_source_time=request.source_time,
                    created_at=now_iso,
                    updated_at=now_iso,
                    last_verified_at=now_iso if spec.family == "contacts" else None,
                )
                planned_inserts.append((new_mem, []))
                occupied_slots[slot_key] = new_mem
                assertion_outcomes[idx] = (new_mid, 1)
                used_entities.update([subj_id, *([obj_id] if obj_id else []), *([quals.organization_id] if quals.organization_id else [])])
                continue

            # replace_in_place (correction or routine preference replacement)
            new_rev = existing.revision + 1
            upd_mem = existing.model_copy(
                update={
                    "revision": new_rev,
                    "value_text": norm_val,
                    "object_entity_id": obj_id,
                    "qualifiers_json": qual_json,
                    "lifecycle": "current",
                    "history_reason": None,
                    "valid_from": v_from,
                    "valid_to": v_to,
                    "temporal_precision": final_prec,
                    "expires_at": cand_norm.expires_at,
                    "capture_mode": eff_cap,
                    "retention_intent": cand_norm.retention_intent,
                    "evidence_kind": cand_norm.evidence_kind,
                    "last_source_event_id": request.source_event_id,
                    "last_source_conv_id": request.conversation_id,
                    "last_source_msg_pos": request.message_pos,
                    "last_source_time": request.source_time,
                    "updated_at": now_iso,
                    "last_verified_at": now_iso if spec.family == "contacts" else existing.last_verified_at,
                }
            )
            planned_updates.append((upd_mem, cand_norm.predicate != "person.name"))
            assertion_outcomes[idx] = (existing.memory_id, new_rev)
            used_entities.update([subj_id, *([obj_id] if obj_id else []), *([quals.organization_id] if quals.organization_id else [])])
            continue

        # New assertion insert
        new_mid = new_id("mem")
        new_mem = MemoryRecord(
            owner_id=owner_id,
            workspace_id=workspace_id,
            memory_id=new_mid,
            revision=1,
            kind="assertion",
            subject_entity_id=subj_id,
            context_kind=subj_ckind,
            context_id=subj_cid,
            slot_key=slot_key,
            is_single_valued=is_single,
            predicate=cand_norm.predicate,
            value_type=spec.value_type,
            value_text=norm_val,
            object_entity_id=obj_id,
            qualifiers_json=qual_json,
            lifecycle="current",
            valid_from=v_from,
            valid_to=v_to,
            temporal_precision=final_prec,
            expires_at=cand_norm.expires_at,
            capture_mode=eff_cap,
            retention_intent=cand_norm.retention_intent,
            evidence_kind=cand_norm.evidence_kind,
            use_scope=spec.use_scope,
            index_policy=spec.index_policy,
            policy_version=POLICY_VERSION,
            registry_version=REGISTRY_VERSION,
            last_source_event_id=request.source_event_id,
            last_source_conv_id=request.conversation_id,
            last_source_msg_pos=request.message_pos,
            last_source_time=request.source_time,
            created_at=now_iso,
            updated_at=now_iso,
            last_verified_at=now_iso if spec.family == "contacts" else None,
        )
        planned_inserts.append((new_mem, []))
        occupied_slots[slot_key] = new_mem
        assertion_outcomes[idx] = (new_mid, 1)
        used_entities.update([subj_id, *([obj_id] if obj_id else []), *([quals.organization_id] if quals.organization_id else [])])

    # Notes
    for idx, note in enumerate(proposal.proposed_notes):
        if not settings.memory_enabled:
            rejected_codes.append("memory_disabled")
            continue
        if note.capture_mode == "automatic" and not settings.capture_enabled:
            rejected_codes.append("automatic_capture_disabled")
            continue
        dec = decisions_by_key.get(("note", idx))
        if dec:
            if dec.action == "reject_policy":
                rejected_codes.append(dec.rejection_reason_code or "reconcile_note_policy_rejected")
                continue
            if dec.action == "skip":
                continue

        faithful, faith_err = validate_source_faithfulness(note, request.source_text)
        if not faithful:
            rejected_codes.append(faith_err or "unfaithful_note")
            continue
        ok, err_code = validate_proposed_note(note)
        if not ok:
            rejected_codes.append(err_code or "note_validation_rejected")
            continue

        subj_info = _resolve_ref(
            note.subject_ref,
            dec.resolved_subject_entity_id if dec else None,
            note.context_kind,
            note.context_slug,
        )
        if subj_info is None:
            rejected_codes.append("unresolved_note_subject")
            continue
        subj_id, _, subj_ckind, subj_cid = subj_info
        if note.context_kind != subj_ckind:
            rejected_codes.append("note_context_mismatch")
            continue
        if is_blocked_by_rules(
            snap.rules, subject_id=subj_id, text_blobs=[note.note_text, note.subject_ref]
        ):
            rejected_codes.append("blocked_by_learning_rule")
            continue

        deps: List[Tuple[str, int]] = []
        missing_dep = False
        for a_idx in note.depends_on_assertion_indexes:
            if a_idx not in assertion_outcomes:
                missing_dep = True
                break
            deps.append(assertion_outcomes[a_idx])
        if missing_dep:
            rejected_codes.append("note_dependency_rejected")
            continue

        note_body = note.note_text.strip()
        note_entity_ids: Set[str] = set()
        for eref in note.entity_refs:
            rinfo = _resolve_ref(eref, None, note.context_kind, note.context_slug)
            if rinfo is not None:
                note_entity_ids.add(rinfo[0])
        for tref, (eid, _, _, _) in ref_to_entity.items():
            if eid and re.search(rf"\{{\{{?ent:{re.escape(tref)}\}}?\}}", note_body):
                note_entity_ids.add(eid)
            if eid:
                note_body = note_body.replace(f"{{{{ent:{tref}}}}}", f"{{ent:{eid}}}")
                note_body = note_body.replace(f"{{ent:{tref}}}", f"{{ent:{eid}}}")

        note_key = re.sub(r"\s+", " ", note_body).strip().rstrip(".!?").casefold()
        dup = next(
            (
                m
                for m in snap.memories
                if m.kind == "note"
                and m.subject_entity_id == subj_id
                and m.context_id == subj_cid
                and re.sub(r"\s+", " ", (m.note_text or "")).strip().rstrip(".!?").casefold() == note_key
            ),
            None,
        )
        if dup is not None:
            planned_corroborations.append((dup.memory_id, dup.revision))
            used_entities.update(note_entity_ids)
            used_entities.add(subj_id)
            continue

        v_from, p_from = resolve_temporal_value(note.valid_from, note.temporal_precision, request.source_time)
        v_to, p_to = resolve_temporal_value(note.valid_to, p_from, request.source_time)
        n_mid = new_id("note")
        n_slot, n_single = compute_slot_key(subj_cid, subj_id, None, Qualifiers(), memory_id=n_mid)
        n_mem = MemoryRecord(
            owner_id=owner_id,
            workspace_id=workspace_id,
            memory_id=n_mid,
            revision=1,
            kind="note",
            subject_entity_id=subj_id,
            context_kind=subj_ckind,
            context_id=subj_cid,
            slot_key=n_slot,
            is_single_valued=n_single,
            note_text=note_body,
            lifecycle="current",
            valid_from=v_from,
            valid_to=v_to,
            temporal_precision=p_to if p_to != "unknown" else p_from,
            expires_at=note.expires_at,
            capture_mode=note.capture_mode,
            retention_intent=note.retention_intent,
            evidence_kind=note.evidence_kind,
            use_scope="topic_bound",
            index_policy="normal",
            policy_version=POLICY_VERSION,
            registry_version=REGISTRY_VERSION,
            last_source_event_id=request.source_event_id,
            last_source_conv_id=request.conversation_id,
            last_source_msg_pos=request.message_pos,
            last_source_time=request.source_time,
            created_at=now_iso,
            updated_at=now_iso,
        )
        planned_inserts.append((n_mem, deps))
        used_entities.update(note_entity_ids)
        used_entities.add(subj_id)

    # Auto name assertions for newly created used entities
    for eid, etype, ckind, cid, disp_name in pending_name_inserts:
        if eid in used_entities and not any(
            ins_m.subject_entity_id == eid and ins_m.predicate == "person.name"
            for ins_m, _ in planned_inserts
        ):
            name_slot, name_single = compute_slot_key(cid, eid, "person.name", Qualifiers())
            if name_slot not in occupied_slots:
                n_mem = MemoryRecord(
                    owner_id=owner_id,
                    workspace_id=workspace_id,
                    memory_id=new_id("mem"),
                    revision=1,
                    kind="assertion",
                    subject_entity_id=eid,
                    context_kind=ckind,
                    context_id=cid,
                    slot_key=name_slot,
                    is_single_valued=name_single,
                    predicate="person.name",
                    value_type="text",
                    value_text=disp_name,
                    qualifiers_json="{}",
                    lifecycle="current",
                    capture_mode="automatic",
                    retention_intent="default",
                    evidence_kind="reported_by_user" if ckind == "real_world" else "authored_fiction",
                    use_scope="topic_bound",
                    index_policy="normal",
                    policy_version=POLICY_VERSION,
                    registry_version=REGISTRY_VERSION,
                    last_source_event_id=request.source_event_id,
                    last_source_conv_id=request.conversation_id,
                    last_source_msg_pos=request.message_pos,
                    last_source_time=request.source_time,
                    created_at=now_iso,
                    updated_at=now_iso,
                )
                planned_inserts.append((n_mem, []))
                occupied_slots[name_slot] = n_mem

    create_entities = [e for e in create_entities if e.entity_id in used_entities]
    keep_ctxs = {e.context_id for e in create_entities} | {m.context_id for m, _ in planned_inserts}
    create_contexts = [c for c in create_contexts if c.context_id in keep_ctxs]

    receipt_id = new_id("rcpt")
    with store.write_transaction() as con:
        cur_state = store._get_scope_state_in_tx(con, owner_id, workspace_id)
        assert cur_state is not None

        # Recheck idempotency (operation_id + ingestion_ledger) inside the writer transaction!
        if request.operation_id:
            prior_row = con.execute(
                """
                SELECT receipt_id, operation_id, source_event_id, status, reason_codes_json,
                       mutation_generation, deletion_generation
                FROM mutation_receipts
                WHERE owner_id = ? AND workspace_id = ? AND operation_id = ?;
                """,
                (owner_id, workspace_id, request.operation_id),
            ).fetchone()
            if prior_row is not None:
                return MutationReceipt(
                    receipt_id=prior_row["receipt_id"],
                    operation_id=prior_row["operation_id"],
                    source_event_id=prior_row["source_event_id"],
                    status=prior_row["status"],
                    rejected_codes=list(json.loads(prior_row["reason_codes_json"] or "[]")),
                    mutation_generation=int(prior_row["mutation_generation"]),
                    deletion_generation=int(prior_row["deletion_generation"]),
                    replayed_receipt=True,
                )

        ledger_evt = con.execute(
            """
            SELECT 1 FROM ingestion_ledger
            WHERE owner_id = ? AND workspace_id = ? AND source_event_id = ?;
            """,
            (owner_id, workspace_id, request.source_event_id),
        ).fetchone()
        ledger_pos = (
            con.execute(
                """
                SELECT 1 FROM ingestion_ledger
                WHERE owner_id = ? AND workspace_id = ? AND conversation_id = ? AND message_pos = ?;
                """,
                (owner_id, workspace_id, request.conversation_id, request.message_pos),
            ).fetchone()
            if ledger_evt is None and request.message_pos >= 0
            else None
        )
        if ledger_evt is not None or ledger_pos is not None:
            return MutationReceipt(
                receipt_id=receipt_id,
                operation_id=request.operation_id,
                source_event_id=request.source_event_id,
                status="noop",
                rejected_codes=["already_ingested"],
                mutation_generation=cur_state.mutation_generation,
                deletion_generation=cur_state.deletion_generation,
                replayed_receipt=True,
            )

        # Recheck no-save, deletion barriers, and expected/snapshot generations before commit!
        ctrl = con.execute(
            "SELECT no_save FROM conversation_controls WHERE owner_id = ? AND workspace_id = ? AND conversation_id = ?;",
            (owner_id, workspace_id, request.conversation_id),
        ).fetchone()
        if (ctrl and ctrl["no_save"] == 1) or request.retention_mode in {"no_save", "temporary"}:
            return MutationReceipt(
                receipt_id=receipt_id,
                operation_id=request.operation_id,
                source_event_id=request.source_event_id,
                status="skipped",
                rejected_codes=["no_save_active"],
                mutation_generation=cur_state.mutation_generation,
                deletion_generation=cur_state.deletion_generation,
            )

        barrier_row = con.execute(
            """
            SELECT barrier_id FROM deletion_barriers
            WHERE owner_id = ? AND workspace_id = ?
              AND (
                  (selector_kind = 'conversation' AND target_conversation_id = ?)
                  OR (cutoff_source_time IS NOT NULL AND ? <= cutoff_source_time AND ? = 1)
              )
            LIMIT 1;
            """,
            (owner_id, workspace_id, request.conversation_id, request.source_time, 1 if request.is_backfill else 0),
        ).fetchone()
        blocked_by_cutoff = bool(
            request.is_backfill
            and cur_state.deletion_cutoff_source_time
            and request.source_time <= cur_state.deletion_cutoff_source_time
        )
        if barrier_row is not None or blocked_by_cutoff:
            return MutationReceipt(
                receipt_id=receipt_id,
                operation_id=request.operation_id,
                source_event_id=request.source_event_id,
                status="skipped",
                rejected_codes=["blocked_by_deletion_barrier"],
                mutation_generation=cur_state.mutation_generation,
                deletion_generation=cur_state.deletion_generation,
            )

        if (
            (
                request.expected_deletion_generation is not None
                and cur_state.deletion_generation != request.expected_deletion_generation
            )
            or (
                request.expected_mutation_generation is not None
                and cur_state.mutation_generation != request.expected_mutation_generation
            )
            or cur_state.deletion_generation != snap.scope_state.deletion_generation
        ):
            return MutationReceipt(
                receipt_id=receipt_id,
                operation_id=request.operation_id,
                source_event_id=request.source_event_id,
                status="stale_rejected",
                rejected_codes=["stale_generation_conflict"],
                mutation_generation=cur_state.mutation_generation,
                deletion_generation=cur_state.deletion_generation,
            )

        if cur_state.mutation_generation != snap.scope_state.mutation_generation:
            # Verify whether any rule, touched slot, referenced record, or pending entity name changed.
            stale_conflict = bool(reconcile_out.decisions)
            if not stale_conflict:
                cur_rule_ids = {
                    r[0]
                    for r in con.execute(
                        "SELECT rule_id FROM learning_rules WHERE owner_id = ? AND workspace_id = ?;",
                        (owner_id, workspace_id),
                    ).fetchall()
                }
                if cur_rule_ids != {r.rule_id for r in snap.rules}:
                    stale_conflict = True
            if not stale_conflict:
                touched_slots = (
                    {m.slot_key for m, _ in planned_inserts}
                    | {m.slot_key for m, _ in planned_updates}
                )
                if touched_slots:
                    s_ph = ", ".join("?" for _ in touched_slots)
                    cur_slot_map = {
                        (r["slot_key"], r["memory_id"], int(r["revision"]), r["lifecycle"])
                        for r in con.execute(
                            f"""
                            SELECT slot_key, memory_id, revision, lifecycle FROM memories
                            WHERE owner_id = ? AND workspace_id = ? AND slot_key IN ({s_ph})
                              AND lifecycle = 'current';
                            """,
                            [owner_id, workspace_id, *sorted(touched_slots)],
                        ).fetchall()
                    }
                    snap_slot_map = {
                        (m.slot_key, m.memory_id, m.revision, m.lifecycle)
                        for m in snap.memories
                        if m.slot_key in touched_slots and m.lifecycle == "current"
                    }
                    if cur_slot_map != snap_slot_map:
                        stale_conflict = True
            if not stale_conflict:
                ref_mids = (
                    {mid for mid, _ in planned_corroborations}
                    | {m.memory_id for m, _ in planned_updates}
                    | {mid for mid, *_ in planned_transitions}
                    | set(planned_conflicts)
                )
                if ref_mids:
                    m_ph = ", ".join("?" for _ in ref_mids)
                    cur_revs = {
                        (r["memory_id"], int(r["revision"]), r["lifecycle"])
                        for r in con.execute(
                            f"""
                            SELECT memory_id, revision, lifecycle FROM memories
                            WHERE owner_id = ? AND workspace_id = ? AND memory_id IN ({m_ph});
                            """,
                            [owner_id, workspace_id, *sorted(ref_mids)],
                        ).fetchall()
                    }
                    snap_revs = {
                        (m.memory_id, m.revision, m.lifecycle)
                        for m in snap.memories
                        if m.memory_id in ref_mids
                    }
                    if cur_revs != snap_revs:
                        stale_conflict = True
            if not stale_conflict and pending_name_inserts:
                cur_names = {
                    (r[0] or "").strip().lower()
                    for r in con.execute(
                        "SELECT value_text FROM memories WHERE owner_id = ? AND workspace_id = ? AND predicate = 'person.name' AND lifecycle = 'current';",
                        (owner_id, workspace_id),
                    ).fetchall()
                }
                if any(pname.strip().lower() in cur_names for _, _, _, _, pname in pending_name_inserts):
                    stale_conflict = True
            if stale_conflict:
                return MutationReceipt(
                    receipt_id=receipt_id,
                    operation_id=request.operation_id,
                    source_event_id=request.source_event_id,
                    status="stale_rejected",
                    rejected_codes=["stale_generation_conflict"],
                    mutation_generation=cur_state.mutation_generation,
                    deletion_generation=cur_state.deletion_generation,
                )

        ingress_seq = cur_state.ingress_sequence + 1
        con.execute(
            """
            UPDATE memory_scopes SET ingress_sequence = ? WHERE owner_id = ? AND workspace_id = ?;
            """,
            (ingress_seq, owner_id, workspace_id),
        )

        # Apply deletes / evictions / dependent invalidations
        in_place_invalidated: Set[str] = set()
        for upd_mem, inv_notes in planned_updates:
            if inv_notes:
                rows = con.execute(
                    """
                    SELECT dependent_memory_id FROM memory_dependencies
                    WHERE owner_id = ? AND workspace_id = ? AND required_memory_id = ?;
                    """,
                    (owner_id, workspace_id, upd_mem.memory_id),
                ).fetchall()
                in_place_invalidated.update(r["dependent_memory_id"] for r in rows)

        seed_del = planned_deletes | set(planned_evictions) | in_place_invalidated
        del_mems: Set[str] = set()
        if seed_del:
            del_mems, del_ents = store.expand_deletion_closure(
                con, owner_id, workspace_id, seed_del, set(), set()
            )
            store.delete_closed_targets(con, owner_id, workspace_id, del_mems, del_ents, set())
            deleted_ids.extend(sorted(del_mems))

        for ctx in create_contexts:
            con.execute(
                """
                INSERT OR IGNORE INTO contexts (owner_id, workspace_id, context_id, context_kind, label, created_at)
                VALUES (?, ?, ?, ?, ?, ?);
                """,
                (owner_id, workspace_id, ctx.context_id, ctx.context_kind, ctx.label, ctx.created_at),
            )
        for ent in create_entities:
            con.execute(
                """
                INSERT OR IGNORE INTO entities (
                    owner_id, workspace_id, entity_id, entity_type, context_kind, context_id, is_self, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    owner_id,
                    workspace_id,
                    ent.entity_id,
                    ent.entity_type,
                    ent.context_kind,
                    ent.context_id,
                    1 if ent.is_self else 0,
                    ent.created_at,
                ),
            )

        sync_ids: Set[str] = set()
        renamed_entities: Set[str] = set()

        for tr_mid, new_rev, h_reason, v_to, t_prec, repoint_notes in planned_transitions:
            if tr_mid in del_mems:
                continue
            con.execute(
                """
                UPDATE memories
                SET revision = ?, lifecycle = 'historical', history_reason = ?,
                    valid_to = ?, temporal_precision = ?,
                    last_source_event_id = ?, last_source_conv_id = ?, last_source_msg_pos = ?, last_source_time = ?,
                    updated_at = ?
                WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;
                """,
                (
                    new_rev,
                    h_reason,
                    v_to,
                    t_prec,
                    request.source_event_id,
                    request.conversation_id,
                    request.message_pos,
                    request.source_time,
                    now_iso,
                    owner_id,
                    workspace_id,
                    tr_mid,
                ),
            )
            con.execute(
                """
                INSERT OR IGNORE INTO provenance (
                    owner_id, workspace_id, memory_id, memory_revision, support_kind,
                    source_event_id, conversation_id, message_pos, ingress_seq, source_time, source_class
                )
                VALUES (?, ?, ?, ?, 'transition', ?, ?, ?, ?, ?, 'current_user_statement');
                """,
                (
                    owner_id,
                    workspace_id,
                    tr_mid,
                    new_rev,
                    request.source_event_id,
                    request.conversation_id,
                    request.message_pos,
                    ingress_seq,
                    request.source_time,
                ),
            )
            sync_ids.add(tr_mid)
            updated_ids.append(tr_mid)
            for nid in repoint_notes:
                if nid in del_mems:
                    continue
                con.execute(
                    """
                    UPDATE memory_dependencies
                    SET required_revision = ?
                    WHERE owner_id = ? AND workspace_id = ? AND dependent_memory_id = ? AND required_memory_id = ?;
                    """,
                    (new_rev, owner_id, workspace_id, nid, tr_mid),
                )
                sync_ids.add(nid)

        for upd_mem, _ in planned_updates:
            if upd_mem.memory_id in del_mems:
                continue
            con.execute(
                """
                UPDATE memories
                SET revision = ?, value_text = ?, object_entity_id = ?, note_text = ?,
                    qualifiers_json = ?, lifecycle = ?, history_reason = ?,
                    valid_from = ?, valid_to = ?, temporal_precision = ?, expires_at = ?,
                    capture_mode = ?, retention_intent = ?, evidence_kind = ?,
                    last_source_event_id = ?, last_source_conv_id = ?, last_source_msg_pos = ?, last_source_time = ?,
                    updated_at = ?, last_verified_at = ?
                WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;
                """,
                (
                    upd_mem.revision,
                    upd_mem.value_text,
                    upd_mem.object_entity_id,
                    upd_mem.note_text,
                    upd_mem.qualifiers_json,
                    upd_mem.lifecycle,
                    upd_mem.history_reason,
                    upd_mem.valid_from,
                    upd_mem.valid_to,
                    upd_mem.temporal_precision,
                    upd_mem.expires_at,
                    upd_mem.capture_mode,
                    upd_mem.retention_intent,
                    upd_mem.evidence_kind,
                    request.source_event_id,
                    request.conversation_id,
                    request.message_pos,
                    request.source_time,
                    now_iso,
                    upd_mem.last_verified_at,
                    owner_id,
                    workspace_id,
                    upd_mem.memory_id,
                ),
            )
            con.execute(
                "DELETE FROM provenance WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;",
                (owner_id, workspace_id, upd_mem.memory_id),
            )
            con.execute(
                """
                INSERT INTO provenance (
                    owner_id, workspace_id, memory_id, memory_revision, support_kind,
                    source_event_id, conversation_id, message_pos, ingress_seq, source_time, source_class
                )
                VALUES (?, ?, ?, ?, 'value', ?, ?, ?, ?, ?, ?);
                """,
                (
                    owner_id,
                    workspace_id,
                    upd_mem.memory_id,
                    upd_mem.revision,
                    request.source_event_id,
                    request.conversation_id,
                    request.message_pos,
                    ingress_seq,
                    request.source_time,
                    "authored_fiction" if upd_mem.context_kind == "fictional_project" else "current_user_statement",
                ),
            )
            sync_ids.add(upd_mem.memory_id)
            updated_ids.append(upd_mem.memory_id)
            if upd_mem.predicate == "person.name":
                renamed_entities.add(upd_mem.subject_entity_id)

        for cid in planned_conflicts:
            if cid in del_mems:
                continue
            con.execute(
                "UPDATE memories SET lifecycle = 'conflicted', updated_at = ? WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;",
                (now_iso, owner_id, workspace_id, cid),
            )
            sync_ids.add(cid)
            updated_ids.append(cid)

        for cor_mid, cor_rev in planned_corroborations:
            if cor_mid in del_mems:
                continue
            con.execute(
                """
                INSERT OR IGNORE INTO provenance (
                    owner_id, workspace_id, memory_id, memory_revision, support_kind,
                    source_event_id, conversation_id, message_pos, ingress_seq, source_time, source_class
                )
                VALUES (?, ?, ?, ?, 'value', ?, ?, ?, ?, ?, 'current_user_statement');
                """,
                (
                    owner_id,
                    workspace_id,
                    cor_mid,
                    cor_rev,
                    request.source_event_id,
                    request.conversation_id,
                    request.message_pos,
                    ingress_seq,
                    request.source_time,
                ),
            )
            corroborated_ids.append(cor_mid)

        for ins_mem, deps in planned_inserts:
            con.execute(
                """
                INSERT INTO memories (
                    owner_id, workspace_id, memory_id, revision, kind, subject_entity_id,
                    context_kind, context_id, slot_key, is_single_valued,
                    predicate, value_type, value_text, object_entity_id, note_text, qualifiers_json,
                    lifecycle, history_reason, valid_from, valid_to, temporal_precision, expires_at,
                    capture_mode, retention_intent, evidence_kind, use_scope, index_policy,
                    policy_version, registry_version,
                    last_source_event_id, last_source_conv_id, last_source_msg_pos, last_source_time,
                    created_at, updated_at, last_verified_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    owner_id,
                    workspace_id,
                    ins_mem.memory_id,
                    ins_mem.revision,
                    ins_mem.kind,
                    ins_mem.subject_entity_id,
                    ins_mem.context_kind,
                    ins_mem.context_id,
                    ins_mem.slot_key,
                    1 if ins_mem.is_single_valued else 0,
                    ins_mem.predicate,
                    ins_mem.value_type,
                    ins_mem.value_text,
                    ins_mem.object_entity_id,
                    ins_mem.note_text,
                    ins_mem.qualifiers_json,
                    ins_mem.lifecycle,
                    ins_mem.history_reason,
                    ins_mem.valid_from,
                    ins_mem.valid_to,
                    ins_mem.temporal_precision,
                    ins_mem.expires_at,
                    ins_mem.capture_mode,
                    ins_mem.retention_intent,
                    ins_mem.evidence_kind,
                    ins_mem.use_scope,
                    ins_mem.index_policy,
                    ins_mem.policy_version,
                    ins_mem.registry_version,
                    request.source_event_id,
                    ins_mem.last_source_conv_id,
                    ins_mem.last_source_msg_pos,
                    ins_mem.last_source_time,
                    ins_mem.created_at,
                    ins_mem.updated_at,
                    ins_mem.last_verified_at,
                ),
            )
            con.execute(
                """
                INSERT INTO provenance (
                    owner_id, workspace_id, memory_id, memory_revision, support_kind,
                    source_event_id, conversation_id, message_pos, ingress_seq, source_time, source_class
                )
                VALUES (?, ?, ?, ?, 'value', ?, ?, ?, ?, ?, ?);
                """,
                (
                    owner_id,
                    workspace_id,
                    ins_mem.memory_id,
                    ins_mem.revision,
                    request.source_event_id,
                    request.conversation_id,
                    request.message_pos,
                    ingress_seq,
                    request.source_time,
                    "authored_fiction" if ins_mem.context_kind == "fictional_project" else "current_user_statement",
                ),
            )
            for req_id, req_rev in deps:
                con.execute(
                    """
                    INSERT INTO memory_dependencies (
                        owner_id, workspace_id, dependent_memory_id, dependent_kind, dependent_revision,
                        required_memory_id, required_kind, required_revision
                    )
                    VALUES (?, ?, ?, 'note', ?, ?, 'assertion', ?);
                    """,
                    (owner_id, workspace_id, ins_mem.memory_id, ins_mem.revision, req_id, req_rev),
                )
            sync_ids.add(ins_mem.memory_id)
            saved_ids.append(ins_mem.memory_id)
            if ins_mem.predicate == "person.name":
                renamed_entities.add(ins_mem.subject_entity_id)

        if renamed_entities:
            ph = ", ".join("?" for _ in renamed_entities)
            for r in con.execute(
                f"""
                SELECT DISTINCT memory_id FROM note_entity_refs
                WHERE owner_id = ? AND workspace_id = ? AND entity_id IN ({ph});
                """,
                [owner_id, workspace_id, *renamed_entities],
            ).fetchall():
                if r["memory_id"] not in del_mems:
                    sync_ids.add(r["memory_id"])
            for r in con.execute(
                f"""
                SELECT memory_id FROM memories
                WHERE owner_id = ? AND workspace_id = ?
                  AND (subject_entity_id IN ({ph}) OR object_entity_id IN ({ph}));
                """,
                [owner_id, workspace_id, *renamed_entities, *renamed_entities],
            ).fetchall():
                if r["memory_id"] not in del_mems:
                    sync_ids.add(r["memory_id"])
            for eid in renamed_entities:
                for r in con.execute(
                    """
                    SELECT memory_id FROM memories
                    WHERE owner_id = ? AND workspace_id = ? AND qualifiers_json LIKE ?;
                    """,
                    (owner_id, workspace_id, f'%"{eid}"%'),
                ).fetchall():
                    if r["memory_id"] not in del_mems:
                        sync_ids.add(r["memory_id"])

        if sync_ids:
            store.sync_memories_search(con, owner_id, workspace_id, sync_ids, now_iso)

        has_muts = bool(saved_ids or updated_ids or deleted_ids)
        mut_gen = cur_state.mutation_generation + (1 if has_muts else 0)
        del_gen = cur_state.deletion_generation + (1 if deleted_ids else 0)
        if has_muts:
            con.execute(
                """
                UPDATE memory_scopes
                SET mutation_generation = ?, deletion_generation = ?, updated_at = ?
                WHERE owner_id = ? AND workspace_id = ?;
                """,
                (mut_gen, del_gen, now_iso, owner_id, workspace_id),
            )

        status = "committed"
        if rejected_codes and not (saved_ids or updated_ids or corroborated_ids or deleted_ids):
            status = "rejected" if not clarifications else "noop"
        elif rejected_codes and (saved_ids or updated_ids or corroborated_ids):
            status = "partial"
        elif not (saved_ids or updated_ids or corroborated_ids or deleted_ids):
            status = "noop"

        con.execute(
            """
            INSERT OR IGNORE INTO ingestion_ledger (
                owner_id, workspace_id, source_event_id, conversation_id, message_pos,
                ingress_seq, source_time, status, receipt_id, processed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                owner_id,
                workspace_id,
                request.source_event_id,
                request.conversation_id,
                request.message_pos,
                ingress_seq,
                request.source_time,
                "processed",
                receipt_id,
                now_iso,
            ),
        )
        store.record_receipt_in_tx(
            con,
            owner_id=owner_id,
            workspace_id=workspace_id,
            receipt_id=receipt_id,
            operation_id=request.operation_id,
            source_event_id=request.source_event_id,
            operation_kind="capture",
            status=status,
            affected_ids=sorted(set(saved_ids + updated_ids + corroborated_ids + deleted_ids)),
            counts={
                "saved": len(saved_ids),
                "updated": len(updated_ids),
                "corroborated": len(corroborated_ids),
                "deleted": len(deleted_ids),
                "rejected": len(rejected_codes),
            },
            reason_codes=rejected_codes,
            mutation_generation=mut_gen,
            deletion_generation=del_gen,
            created_at=now_iso,
        )

    return MutationReceipt(
        receipt_id=receipt_id,
        operation_id=request.operation_id,
        source_event_id=request.source_event_id,
        status=status,  # type: ignore[arg-type]
        saved_ids=saved_ids,
        updated_ids=updated_ids,
        corroborated_ids=corroborated_ids,
        deleted_ids=deleted_ids,
        rejected_codes=rejected_codes,
        clarifications=clarifications,
        mutation_generation=mut_gen,
        deletion_generation=del_gen,
    )
