"""Scoped read-only graph facade over canonical SQLite entities and assertion records."""

from __future__ import annotations

from datetime import timedelta
import json
import re
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, Field

from .longterm.indexing import render_memory_text
from .longterm.store import row_to_memory
from .models import (
    ConflictNote,
    ContextKind,
    Lifecycle,
    MemoryQueryPlan,
    MemoryRecord,
    RelationPath,
    RequiredSlot,
    TemporalFilter,
)
from .registry import canonical_predicate
from .resolution import parse_source_timestamp

MAX_GRAPH_DEPTH = 2
MAX_EDGES_PER_HOP = 50

# Canonical projection equivalent to the Plan Section 4 `memory_edges` view.
MEMORY_EDGES_SELECT_SQL = """
SELECT owner_id, workspace_id, context_id, context_kind,
       memory_id AS edge_id, revision, subject_entity_id AS source_id,
       predicate, object_entity_id AS target_id, qualifiers_json,
       lifecycle, valid_from, valid_to, temporal_precision, expires_at,
       last_source_time, updated_at
FROM memories
WHERE kind = 'assertion' AND value_type = 'entity_ref'
"""


class EntityResolutionResult(BaseModel):
    query: str
    workspace_id: str
    resolved_entity_ids: List[str] = Field(default_factory=list)
    ambiguous: bool = False
    candidate_entities: List[Dict[str, Any]] = Field(default_factory=list)
    incomplete_reason: Optional[str] = None


class GraphTraversalResult(BaseModel):
    paths: List[RelationPath] = Field(default_factory=list)
    facts: List[MemoryRecord] = Field(default_factory=list)
    target_entity_ids: List[str] = Field(default_factory=list)
    ambiguous_targets: List[str] = Field(default_factory=list)
    traversal_incomplete: bool = False
    incomplete_reasons: List[str] = Field(default_factory=list)
    edges_examined: int = 0


class SlotResolutionResult(BaseModel):
    resolved_slots: Dict[str, List[Dict[str, Any]]] = Field(default_factory=dict)
    missing_slots: List[str] = Field(default_factory=list)
    ambiguous_slots: List[str] = Field(default_factory=list)
    traversal_incomplete: bool = False
    incomplete_reasons: List[str] = Field(default_factory=list)
    relation_paths: List[RelationPath] = Field(default_factory=list)
    facts: List[MemoryRecord] = Field(default_factory=list)
    conflicts: List[ConflictNote] = Field(default_factory=list)
    contact_records: List[MemoryRecord] = Field(default_factory=list)


def temporal_record_matches(
    mem: MemoryRecord,
    temporal_filter: Optional[TemporalFilter],
    lifecycles: Sequence[str],
    now_iso: str,
) -> bool:
    """Evaluate lifecycle, expiry, and optional temporal filter bounds without silent coercion."""
    if mem.lifecycle not in lifecycles:
        return False
    if mem.expires_at and mem.expires_at <= now_iso:
        return False
    if temporal_filter is None:
        return True

    if temporal_filter.valid_at:
        target = temporal_filter.valid_at.strip()
        if mem.valid_from and mem.valid_from > target:
            return False
        if mem.valid_to and mem.valid_to < target:
            return False

    if temporal_filter.valid_after:
        after = temporal_filter.valid_after.strip()
        if mem.valid_to and mem.valid_to < after:
            return False

    if temporal_filter.valid_before:
        before = temporal_filter.valid_before.strip()
        if mem.valid_from and mem.valid_from > before:
            return False

    if temporal_filter.recent_window_days is not None:
        now_dt = parse_source_timestamp(now_iso)
        src_dt = parse_source_timestamp(mem.last_source_time or mem.updated_at)
        if now_dt is not None and src_dt is not None:
            cutoff = now_dt - timedelta(days=max(0, int(temporal_filter.recent_window_days)))
            if src_dt < cutoff:
                return False

    return True


def _entity_organizations(
    con: sqlite3.Connection,
    owner_id: str,
    workspace_id: str,
    entity_ids: Set[str],
    ent_names: Dict[str, Tuple[str, int]],
) -> Dict[str, Set[str]]:
    if not entity_ids:
        return {}
    ph = ", ".join("?" for _ in entity_ids)
    rows = con.execute(
        f"""
        SELECT subject_entity_id, object_entity_id, qualifiers_json
        FROM memories
        WHERE owner_id = ? AND workspace_id = ?
          AND lifecycle = 'current'
          AND (subject_entity_id IN ({ph}) OR object_entity_id IN ({ph}));
        """,
        [owner_id, workspace_id, *sorted(entity_ids), *sorted(entity_ids)],
    ).fetchall()
    orgs_by_ent: Dict[str, Set[str]] = {eid: set() for eid in entity_ids}
    for r in rows:
        quals = json.loads(r["qualifiers_json"] or "{}")
        org_names: Set[str] = set()
        if quals.get("organization_id"):
            oid = str(quals["organization_id"])
            org_names.add(oid.lower())
            if oid in ent_names:
                org_names.add(ent_names[oid][0].strip().lower())
        if quals.get("organization_name"):
            org_names.add(str(quals["organization_name"]).strip().lower())
        if r["object_entity_id"] and r["object_entity_id"] in ent_names:
            org_names.add(ent_names[r["object_entity_id"]][0].strip().lower())
        if r["subject_entity_id"] in orgs_by_ent:
            orgs_by_ent[r["subject_entity_id"]].update(org_names)
        if r["object_entity_id"] in orgs_by_ent:
            orgs_by_ent[r["object_entity_id"]].update(org_names)
    return orgs_by_ent


def resolve_entity(
    con: sqlite3.Connection,
    owner_id: str,
    workspace_id: str,
    self_entity_id: str,
    entity_ref: str,
    *,
    allowed_context_kinds: Sequence[ContextKind] = ("real_world", "general_reference"),
    organization_hint: Optional[str] = None,
    ent_names: Optional[Dict[str, Tuple[str, int]]] = None,
) -> EntityResolutionResult:
    """Resolve an ID, self-reference, name, or alias inside scope without merging ambiguous identities."""
    clean = (entity_ref or "").strip()
    if not clean:
        return EntityResolutionResult(query=entity_ref, workspace_id=workspace_id)

    low = clean.lower()
    if low in {"self", "me", "my", "myself", "user"} or clean == self_entity_id:
        return EntityResolutionResult(
            query=clean,
            workspace_id=workspace_id,
            resolved_entity_ids=[self_entity_id],
            candidate_entities=[{"entity_id": self_entity_id, "display_name": "You", "entity_type": "self"}],
        )

    ctx_kinds = tuple(allowed_context_kinds or ("real_world", "general_reference"))
    ctx_ph = ", ".join("?" for _ in ctx_kinds)
    direct = con.execute(
        f"""
        SELECT entity_id, entity_type, context_kind, context_id
        FROM entities
        WHERE owner_id = ? AND workspace_id = ? AND entity_id = ?
          AND context_kind IN ({ctx_ph});
        """,
        [owner_id, workspace_id, clean, *ctx_kinds],
    ).fetchone()
    if direct is not None:
        return EntityResolutionResult(
            query=clean,
            workspace_id=workspace_id,
            resolved_entity_ids=[direct["entity_id"]],
            candidate_entities=[dict(direct)],
        )

    name_rows = con.execute(
        f"""
        SELECT m.subject_entity_id, m.value_text, e.entity_type, e.context_kind, e.context_id
        FROM memories m
        JOIN entities e
          ON e.owner_id = m.owner_id
         AND e.workspace_id = m.workspace_id
         AND e.entity_id = m.subject_entity_id
        WHERE m.owner_id = ? AND m.workspace_id = ?
          AND m.predicate IN ('person.name', 'person.alias')
          AND m.lifecycle = 'current'
          AND e.context_kind IN ({ctx_ph});
        """,
        [owner_id, workspace_id, *ctx_kinds],
    ).fetchall()

    matched: Dict[str, Dict[str, Any]] = {}
    for nr in name_rows:
        if nr["value_text"] and nr["value_text"].strip().lower() == low:
            eid = nr["subject_entity_id"]
            matched[eid] = {
                "entity_id": eid,
                "display_name": nr["value_text"].strip(),
                "entity_type": nr["entity_type"],
                "context_kind": nr["context_kind"],
                "context_id": nr["context_id"],
            }

    if not matched:
        return EntityResolutionResult(query=clean, workspace_id=workspace_id)

    if len(matched) == 1:
        eid = next(iter(matched))
        return EntityResolutionResult(
            query=clean,
            workspace_id=workspace_id,
            resolved_entity_ids=[eid],
            candidate_entities=list(matched.values()),
        )

    if organization_hint:
        org_low = organization_hint.strip().lower()
        names_map = ent_names or {}
        orgs_by_ent = _entity_organizations(con, owner_id, workspace_id, set(matched.keys()), names_map)
        narrowed = [
            eid
            for eid, orgs in orgs_by_ent.items()
            if org_low in orgs or any(org_low in o for o in orgs)
        ]
        if len(narrowed) == 1:
            return EntityResolutionResult(
                query=clean,
                workspace_id=workspace_id,
                resolved_entity_ids=narrowed,
                candidate_entities=[matched[narrowed[0]]],
            )
        if len(narrowed) > 1:
            return EntityResolutionResult(
                query=clean,
                workspace_id=workspace_id,
                ambiguous=True,
                candidate_entities=[matched[eid] for eid in sorted(narrowed)],
                incomplete_reason=f"Multiple entities named '{clean}' match organization '{organization_hint}'.",
            )
        return EntityResolutionResult(
            query=clean,
            workspace_id=workspace_id,
            candidate_entities=list(matched.values()),
        )

    return EntityResolutionResult(
        query=clean,
        workspace_id=workspace_id,
        ambiguous=True,
        candidate_entities=list(matched.values()),
        incomplete_reason=f"Ambiguous entity match for '{clean}'; clarify which entity.",
    )


def detect_query_organizations(
    con: sqlite3.Connection,
    owner_id: str,
    workspace_id: str,
    raw_query: str,
    ent_names: Dict[str, Tuple[str, int]],
) -> List[str]:
    """Identify organization names mentioned in raw_query from known org entities and qualifiers."""
    q_low = (raw_query or "").lower()
    if not q_low:
        return []
    known_orgs: Set[str] = set()
    org_rows = con.execute(
        """
        SELECT entity_id FROM entities
        WHERE owner_id = ? AND workspace_id = ? AND entity_type IN ('organization', 'business');
        """,
        (owner_id, workspace_id),
    ).fetchall()
    for row in org_rows:
        nm = ent_names.get(row["entity_id"], ("", 0))[0].strip()
        if nm:
            known_orgs.add(nm)
    q_rows = con.execute(
        """
        SELECT DISTINCT qualifiers_json FROM memories
        WHERE owner_id = ? AND workspace_id = ? AND qualifiers_json != '{}';
        """,
        (owner_id, workspace_id),
    ).fetchall()
    for qr in q_rows:
        quals = json.loads(qr["qualifiers_json"] or "{}")
        oname = str(quals.get("organization_name") or "").strip()
        if oname:
            known_orgs.add(oname)
        oid = quals.get("organization_id")
        if oid and oid in ent_names:
            known_orgs.add(ent_names[oid][0].strip())

    matched: List[str] = []
    for org in sorted(known_orgs, key=len, reverse=True):
        if len(org) >= 2 and re.search(rf"(?<!\w){re.escape(org.lower())}(?!\w)", q_low):
            matched.append(org)
    return matched


def _edge_matches_org(
    mem: MemoryRecord,
    quals: Dict[str, Any],
    org_filters: Sequence[str],
    ent_names: Dict[str, Tuple[str, int]],
) -> bool:
    if not org_filters:
        return True
    wanted = {o.strip().lower() for o in org_filters if o and o.strip()}
    if not wanted:
        return True
    candidates: Set[str] = set()
    oid = quals.get("organization_id")
    if oid:
        candidates.add(str(oid).lower())
        if oid in ent_names:
            candidates.add(ent_names[oid][0].strip().lower())
    if quals.get("organization_name"):
        candidates.add(str(quals["organization_name"]).strip().lower())
    if mem.object_entity_id and mem.object_entity_id in ent_names:
        candidates.add(ent_names[mem.object_entity_id][0].strip().lower())
    if mem.subject_entity_id in ent_names:
        candidates.add(ent_names[mem.subject_entity_id][0].strip().lower())
    return bool(candidates.intersection(wanted))


def traverse_relations(
    con: sqlite3.Connection,
    owner_id: str,
    workspace_id: str,
    self_entity_id: str,
    seed_entity_ids: Set[str],
    *,
    allowed_context_kinds: Sequence[ContextKind],
    lifecycles: Sequence[str],
    now_iso: str,
    ent_names: Dict[str, Tuple[str, int]],
    ctx_labels: Dict[str, Optional[str]],
    conflicted_slots: Optional[Set[str]] = None,
    target_predicates: Optional[Set[str]] = None,
    organization_filters: Sequence[str] = (),
    temporal_filter: Optional[TemporalFilter] = None,
    raw_query: str = "",
    max_depth: int = MAX_GRAPH_DEPTH,
    max_edges_per_hop: int = MAX_EDGES_PER_HOP,
) -> GraphTraversalResult:
    """Execute bounded 1-2 hop SQL graph traversal over canonical entities and assertions."""
    if not seed_entity_ids:
        return GraphTraversalResult()

    requested_depth = max(1, int(max_depth))
    eff_depth = min(requested_depth, MAX_GRAPH_DEPTH)
    eff_limit = min(max(1, int(max_edges_per_hop)), MAX_EDGES_PER_HOP)
    ctx_kinds = tuple(allowed_context_kinds or ("real_world", "general_reference"))
    lc_list = tuple(lifecycles or ("current",))
    ctx_ph = ", ".join("?" for _ in ctx_kinds)
    lc_ph = ", ".join("?" for _ in lc_list)
    conf_slots = conflicted_slots or set()

    org_filters = list(organization_filters)
    if not org_filters and raw_query:
        org_filters = detect_query_organizations(con, owner_id, workspace_id, raw_query, ent_names)

    result = GraphTraversalResult()
    if requested_depth > MAX_GRAPH_DEPTH:
        result.traversal_incomplete = True
        result.incomplete_reasons.append(
            f"traversal_incomplete: requested depth {requested_depth} exceeds max depth {MAX_GRAPH_DEPTH}."
        )

    frontier = set(seed_entity_ids)
    visited = set(seed_entity_ids)
    seen_mem_ids: Set[str] = set()
    seen_path_keys: Set[Tuple[str, ...]] = set()
    hop1_paths_by_end: Dict[str, List[Tuple[MemoryRecord, str, Dict[str, Any], Optional[str], Optional[str]]]] = {}

    for hop in range(eff_depth):
        if not frontier:
            break
        e_ph = ", ".join("?" for _ in frontier)
        rows = con.execute(
            f"""
            SELECT * FROM memories
            WHERE owner_id = ? AND workspace_id = ?
              AND index_policy = 'normal'
              AND use_scope != 'response_default'
              AND lifecycle IN ({lc_ph})
              AND context_kind IN ({ctx_ph})
              AND (expires_at IS NULL OR expires_at > ?)
              AND (subject_entity_id IN ({e_ph}) OR object_entity_id IN ({e_ph}))
            ORDER BY updated_at DESC, memory_id ASC
            LIMIT ?;
            """,
            [
                owner_id,
                workspace_id,
                *lc_list,
                *ctx_kinds,
                now_iso,
                *sorted(frontier),
                *sorted(frontier),
                eff_limit + 1,
            ],
        ).fetchall()

        if len(rows) > eff_limit:
            result.traversal_incomplete = True
            result.incomplete_reasons.append(
                f"traversal_incomplete: edge expansion limit ({eff_limit}) exceeded at hop {hop + 1}."
            )
            rows = rows[:eff_limit]

        result.edges_examined += len(rows)
        next_frontier: Set[str] = set()

        for r in rows:
            m = row_to_memory(r)
            if m.slot_key in conf_slots:
                continue
            if not temporal_record_matches(m, temporal_filter, lc_list, now_iso):
                continue

            rendered, _, _ = render_memory_text(m, ent_names, ctx_labels.get(m.context_id), {})
            if m.memory_id not in seen_mem_ids:
                seen_mem_ids.add(m.memory_id)
                result.facts.append(m)

            if m.kind != "assertion" or m.value_type != "entity_ref" or not m.object_entity_id:
                continue

            quals = json.loads(m.qualifiers_json or "{}")
            org_id = quals.get("organization_id")
            org_name = (
                ent_names.get(org_id, (quals.get("organization_name"), 0))[0]
                if org_id
                else quals.get("organization_name")
            )
            pred_matches = not target_predicates or (m.predicate in target_predicates)
            org_matches = _edge_matches_org(m, quals, org_filters, ent_names)

            direction = "outgoing" if m.subject_entity_id in frontier else "incoming"
            other_node = m.object_entity_id if direction == "outgoing" else m.subject_entity_id
            edge_meta = {
                "memory_id": m.memory_id,
                "revision": m.revision,
                "direction": direction,
                "subject_entity_id": m.subject_entity_id,
                "predicate": m.predicate or "",
                "object_entity_id": m.object_entity_id,
                "qualifiers": quals,
                "lifecycle": m.lifecycle,
                "valid_from": m.valid_from,
                "valid_to": m.valid_to,
            }

            if hop == 0:
                if pred_matches and org_matches:
                    target_eid = m.object_entity_id if m.subject_entity_id in seed_entity_ids else m.subject_entity_id
                    if target_eid not in result.target_entity_ids:
                        result.target_entity_ids.append(target_eid)
                if pred_matches:
                    pkey = (m.memory_id,)
                    if pkey not in seen_path_keys:
                        seen_path_keys.add(pkey)
                        result.paths.append(
                            RelationPath(
                                path_text=rendered,
                                subject_entity_id=m.subject_entity_id,
                                object_entity_id=m.object_entity_id,
                                predicate=m.predicate or "",
                                organization_id=org_id,
                                organization_name=org_name,
                                memory_refs=[(m.memory_id, m.revision)],
                                evidence_claims=[rendered],
                                hop_count=1,
                                lifecycle=m.lifecycle,
                                valid_from=m.valid_from,
                                valid_to=m.valid_to,
                                temporal_precision=m.temporal_precision,
                                qualifiers=quals,
                                hop_edges=[edge_meta],
                            )
                        )
                    hop1_paths_by_end.setdefault(other_node, []).append(
                        (m, rendered, edge_meta, org_id, org_name)
                    )
            elif hop == 1:
                # Build explicit 2-hop chained paths from hop-1 frontier matches.
                anchor_node = m.subject_entity_id if m.subject_entity_id in hop1_paths_by_end else m.object_entity_id
                for m1, r1, em1, o1_id, o1_name in hop1_paths_by_end.get(anchor_node, []):
                    if m1.memory_id == m.memory_id:
                        continue
                    pkey2 = (m1.memory_id, m.memory_id)
                    if pkey2 in seen_path_keys:
                        continue
                    seen_path_keys.add(pkey2)
                    end_node = m.object_entity_id if anchor_node == m.subject_entity_id else m.subject_entity_id
                    result.paths.append(
                        RelationPath(
                            path_text=f"{r1} -> {rendered}",
                            subject_entity_id=m1.subject_entity_id,
                            object_entity_id=end_node,
                            predicate=f"{m1.predicate or ''} -> {m.predicate or ''}",
                            organization_id=org_id or o1_id,
                            organization_name=org_name or o1_name,
                            memory_refs=[(m1.memory_id, m1.revision), (m.memory_id, m.revision)],
                            evidence_claims=[r1, rendered],
                            hop_count=2,
                            lifecycle="historical" if ("historical" in {m1.lifecycle, m.lifecycle}) else "current",
                            valid_from=m.valid_from or m1.valid_from,
                            valid_to=m.valid_to or m1.valid_to,
                            temporal_precision=m.temporal_precision,
                            qualifiers=quals,
                            hop_edges=[em1, edge_meta],
                        )
                    )

            if m.object_entity_id not in visited:
                next_frontier.add(m.object_entity_id)
                visited.add(m.object_entity_id)
            if m.subject_entity_id not in visited:
                next_frontier.add(m.subject_entity_id)
                visited.add(m.subject_entity_id)

        frontier = next_frontier

    if result.traversal_incomplete:
        result.target_entity_ids = []
    return result


def resolve_required_slots(
    con: sqlite3.Connection,
    owner_id: str,
    workspace_id: str,
    self_entity_id: str,
    plan: MemoryQueryPlan,
    *,
    now_iso: str,
    ent_names: Dict[str, Tuple[str, int]],
    ctx_labels: Dict[str, Optional[str]],
    contact_authorized: bool,
    conflicted_slots: Optional[Set[str]] = None,
    max_edges_per_hop: int = MAX_EDGES_PER_HOP,
) -> SlotResolutionResult:
    """Resolve typed required_slots deterministically via SQL + bounded graph traversal."""
    out = SlotResolutionResult()
    if not plan.required_slots:
        return out

    ctx_kinds = tuple(plan.allowed_context_kinds or ("real_world", "general_reference"))
    lc_list: Tuple[Lifecycle, ...] = (
        ("current", "historical") if plan.history_requested else ("current",)
    )
    ctx_ph = ", ".join("?" for _ in ctx_kinds)
    lc_ph = ", ".join("?" for _ in lc_list)
    conf_slots = conflicted_slots or set()

    for slot in plan.required_slots:
        slot_name = slot.slot_name
        canon_pred = canonical_predicate(slot.predicate) if slot.predicate else None
        org_filters = [slot.organization_name] if slot.organization_name else []

        # Resolve target seed entity for this slot
        seed_ids: Set[str] = {self_entity_id}
        if slot.entity_ref:
            eres = resolve_entity(
                con,
                owner_id,
                workspace_id,
                self_entity_id,
                slot.entity_ref,
                allowed_context_kinds=ctx_kinds,
                organization_hint=slot.organization_name,
                ent_names=ent_names,
            )
            if eres.ambiguous:
                out.ambiguous_slots.append(slot_name)
                out.incomplete_reasons.append(eres.incomplete_reason or f"Ambiguous entity for slot '{slot_name}'.")
                if slot.required:
                    out.missing_slots.append(slot_name)
                continue
            if eres.resolved_entity_ids:
                seed_ids = set(eres.resolved_entity_ids)
            else:
                if slot.required:
                    out.missing_slots.append(slot_name)
                continue

        # Contact slots require host authorization and unambiguous non-truncated resolution.
        is_contact_slot = (
            slot.contact_field in {"contact.email", "contact.phone"}
            or canon_pred in {"contact.email", "contact.phone"}
            or slot_name == "recipient_contact"
        )
        if is_contact_slot:
            if not contact_authorized:
                out.missing_slots.append(slot_name)
                out.incomplete_reasons.append(f"Contact access not authorized for slot '{slot_name}'.")
                continue

            target_eids = set(seed_ids)
            if canon_pred and canon_pred not in {"contact.email", "contact.phone"}:
                trav = traverse_relations(
                    con,
                    owner_id,
                    workspace_id,
                    self_entity_id,
                    seed_ids,
                    allowed_context_kinds=ctx_kinds,
                    lifecycles=lc_list,
                    now_iso=now_iso,
                    ent_names=ent_names,
                    ctx_labels=ctx_labels,
                    conflicted_slots=conf_slots,
                    target_predicates={canon_pred},
                    organization_filters=org_filters,
                    temporal_filter=plan.temporal_filter,
                    raw_query=plan.raw_user_query,
                    max_edges_per_hop=max_edges_per_hop,
                )
                out.relation_paths.extend(trav.paths)
                out.facts.extend(trav.facts)
                if trav.traversal_incomplete:
                    out.traversal_incomplete = True
                    out.incomplete_reasons.extend(trav.incomplete_reasons)
                    out.missing_slots.append(slot_name)
                    continue
                if len(trav.target_entity_ids) > 1:
                    out.ambiguous_slots.append(slot_name)
                    out.incomplete_reasons.append(
                        f"Multiple candidates matched required slot '{slot_name}'; clarify recipient."
                    )
                    out.missing_slots.append(slot_name)
                    continue
                target_eids = set(trav.target_entity_ids)

            if not target_eids:
                if slot.required:
                    out.missing_slots.append(slot_name)
                continue

            want_preds = (
                (slot.contact_field,)
                if slot.contact_field
                else (("contact.email", "contact.phone") if canon_pred not in {"contact.email", "contact.phone"} else (canon_pred,))
            )
            e_ph = ", ".join("?" for _ in target_eids)
            cp_ph = ", ".join("?" for _ in want_preds)
            c_rows = con.execute(
                f"""
                SELECT * FROM memories
                WHERE owner_id = ? AND workspace_id = ?
                  AND subject_entity_id IN ({e_ph})
                  AND predicate IN ({cp_ph})
                  AND index_policy = 'restricted_exact'
                  AND lifecycle = 'current'
                  AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY updated_at DESC;
                """,
                [owner_id, workspace_id, *sorted(target_eids), *want_preds, now_iso],
            ).fetchall()
            matched_contacts = [row_to_memory(cr) for cr in c_rows]
            if not matched_contacts:
                if slot.required:
                    out.missing_slots.append(slot_name)
                continue
            out.contact_records.extend(matched_contacts)
            out.resolved_slots[slot_name] = [
                {
                    "memory_id": cm.memory_id,
                    "revision": cm.revision,
                    "predicate": cm.predicate,
                    "subject_entity_id": cm.subject_entity_id,
                }
                for cm in matched_contacts
            ]
            continue

        # Non-contact structured predicate / relationship slot
        if canon_pred:
            # Check if conflicted slot blocks resolution
            s_ph = ", ".join("?" for _ in seed_ids)
            conf_rows = con.execute(
                f"""
                SELECT * FROM memories
                WHERE owner_id = ? AND workspace_id = ?
                  AND subject_entity_id IN ({s_ph})
                  AND predicate = ?
                  AND lifecycle = 'conflicted'
                  AND context_kind IN ({ctx_ph});
                """,
                [owner_id, workspace_id, *sorted(seed_ids), canon_pred, *ctx_kinds],
            ).fetchall()
            if conf_rows:
                c_mems = [row_to_memory(r) for r in conf_rows]
                out.conflicts.append(
                    ConflictNote(
                        slot_key=c_mems[0].slot_key,
                        predicate=canon_pred,
                        description=f"Conflicting unresolved claims for {canon_pred}; clarify before acting.",
                        candidate_memory_ids=[c.memory_id for c in c_mems],
                    )
                )
                out.missing_slots.append(slot_name)
                continue

            if canon_pred.startswith("relationship.") or canon_pred in {"employment.organization", "education.institution"}:
                trav = traverse_relations(
                    con,
                    owner_id,
                    workspace_id,
                    self_entity_id,
                    seed_ids,
                    allowed_context_kinds=ctx_kinds,
                    lifecycles=lc_list,
                    now_iso=now_iso,
                    ent_names=ent_names,
                    ctx_labels=ctx_labels,
                    conflicted_slots=conf_slots,
                    target_predicates={canon_pred},
                    organization_filters=org_filters,
                    temporal_filter=plan.temporal_filter,
                    raw_query=plan.raw_user_query,
                    max_edges_per_hop=max_edges_per_hop,
                )
                out.relation_paths.extend(trav.paths)
                out.facts.extend(trav.facts)
                if trav.traversal_incomplete:
                    out.traversal_incomplete = True
                    out.incomplete_reasons.extend(trav.incomplete_reasons)
                    out.missing_slots.append(slot_name)
                    continue
                matched_edges = [m for m in trav.facts if m.predicate == canon_pred]
                if not matched_edges:
                    if slot.required:
                        out.missing_slots.append(slot_name)
                    continue
                out.resolved_slots[slot_name] = [
                    {
                        "memory_id": m.memory_id,
                        "revision": m.revision,
                        "predicate": m.predicate,
                        "object_entity_id": m.object_entity_id,
                        "lifecycle": m.lifecycle,
                    }
                    for m in matched_edges
                ]
                continue

            # Scalar/text/enum/date assertion lookup
            a_rows = con.execute(
                f"""
                SELECT * FROM memories
                WHERE owner_id = ? AND workspace_id = ?
                  AND subject_entity_id IN ({s_ph})
                  AND predicate = ?
                  AND index_policy = 'normal'
                  AND lifecycle IN ({lc_ph})
                  AND context_kind IN ({ctx_ph})
                  AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY updated_at DESC;
                """,
                [owner_id, workspace_id, *sorted(seed_ids), canon_pred, *lc_list, *ctx_kinds, now_iso],
            ).fetchall()
            matched_assertions = [
                m
                for m in (row_to_memory(r) for r in a_rows)
                if temporal_record_matches(m, plan.temporal_filter, lc_list, now_iso)
                and _edge_matches_org(m, json.loads(m.qualifiers_json or "{}"), org_filters, ent_names)
            ]
            if not matched_assertions:
                if slot.required:
                    out.missing_slots.append(slot_name)
                continue
            out.facts.extend(matched_assertions)
            out.resolved_slots[slot_name] = [
                {
                    "memory_id": m.memory_id,
                    "revision": m.revision,
                    "predicate": m.predicate,
                    "value_text": m.value_text,
                    "lifecycle": m.lifecycle,
                }
                for m in matched_assertions
            ]

    return out
