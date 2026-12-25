"""Selective SQL-first retrieval, 1-2 hop relationship paths, FTS fallback, and budgeted bundles."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
import time
from typing import Dict, List, Optional, Set, Tuple

from .controls import inspect_memories
from .longterm.indexing import render_memory_text, sanitize_fts_query
from .longterm.store import SQLiteMemoryStore, row_to_memory
from .models import (
    ConflictNote,
    ContactRef,
    InspectRequest,
    MemoryContextBundle,
    MemoryMetrics,
    MemoryRecord,
    RelationPath,
    RetrievalMode,
    RetrievalRequest,
    RetrievedFact,
)
from .policy import mask_contact_value
from .registry import canonical_predicate
from .resolution import parse_source_timestamp
from .session.context import BundleCache

_WORD_RE = re.compile(r"[a-z0-9_]+", re.IGNORECASE)


def _estimate_tokens(text: str) -> int:
    return max(4, len(text or "") // 4 + 6)


def _source_class_for_memory(
    con: sqlite3.Connection, mem: MemoryRecord
) -> str:
    row = con.execute(
        """
        SELECT source_class FROM provenance
        WHERE owner_id = ? AND workspace_id = ? AND memory_id = ? AND memory_revision = ?
        ORDER BY ingress_seq DESC LIMIT 1;
        """,
        (mem.owner_id, mem.workspace_id, mem.memory_id, mem.revision),
    ).fetchone()
    if row is not None:
        return str(row["source_class"])
    return "authored_fiction" if mem.context_kind == "fictional_project" else "current_user_statement"


def _is_stale_contact(mem: MemoryRecord, now_iso: str, reval_days: int) -> bool:
    ref_iso = mem.last_verified_at or mem.updated_at or mem.last_source_time
    ref_dt = parse_source_timestamp(ref_iso)
    now_dt = parse_source_timestamp(now_iso)
    if ref_dt is None or now_dt is None:
        return False
    return (now_dt - ref_dt) > timedelta(days=max(1, reval_days))


def _resolve_named_entities(
    con: sqlite3.Connection,
    owner_id: str,
    workspace_id: str,
    self_eid: str,
    entity_refs: List[str],
) -> Tuple[Set[str], List[str]]:
    """Resolve explicit entity IDs or names; report ambiguous same-name collisions."""
    resolved: Set[str] = set()
    ambiguous_names: List[str] = []

    name_rows = con.execute(
        """
        SELECT subject_entity_id, value_text
        FROM memories
        WHERE owner_id = ? AND workspace_id = ?
          AND predicate IN ('person.name', 'person.alias')
          AND lifecycle = 'current';
        """,
        (owner_id, workspace_id),
    ).fetchall()
    by_low_name: Dict[str, Set[str]] = {}
    for nr in name_rows:
        if nr["value_text"]:
            by_low_name.setdefault(nr["value_text"].strip().lower(), set()).add(nr["subject_entity_id"])

    for ref in entity_refs:
        clean = (ref or "").strip()
        if not clean:
            continue
        low = clean.lower()
        if low in {"self", "me", "my", "myself", "user"} or clean == self_eid:
            resolved.add(self_eid)
            continue
        # Direct entity ID match
        ent_hit = con.execute(
            "SELECT entity_id FROM entities WHERE owner_id = ? AND workspace_id = ? AND entity_id = ?;",
            (owner_id, workspace_id, clean),
        ).fetchone()
        if ent_hit is not None:
            resolved.add(ent_hit["entity_id"])
            continue
        matches = by_low_name.get(low, set())
        if len(matches) == 1:
            resolved.update(matches)
        elif len(matches) > 1:
            ambiguous_names.append(clean)
    return resolved, ambiguous_names


def _detect_role_intent(topic_query: str) -> Optional[str]:
    low = (topic_query or "").lower()
    if re.search(r"\b(?:boss|manager|supervisor|reports?\s+to)\b", low):
        return "relationship.reports_to"
    if re.search(r"\b(?:colleague|coworker|teammate)\b", low):
        return "relationship.colleague_of"
    return None


def _select_retrieval_mode(req: RetrievalRequest, settings_enabled: bool) -> RetrievalMode:
    if req.principal.is_guest or req.principal.temporary_session or not settings_enabled:
        return "disabled"
    if req.mode_hint is not None:
        return req.mode_hint
    if req.purpose == "inspect":
        return "inspect"
    if req.contact_access_intent in {"lookup", "draft_handoff", "task_use"}:
        return "contact"
    if req.target_predicates or req.explicit_entity_refs or _detect_role_intent(req.topic_query):
        return "exact"
    if req.topic_query.strip():
        return "search"
    return "style_only"


def retrieve_memory_bundle(
    store: SQLiteMemoryStore,
    req: RetrievalRequest,
    *,
    cache: Optional[BundleCache] = None,
    metrics: Optional[MemoryMetrics] = None,
) -> MemoryContextBundle:
    """Execute bounded selective retrieval and return an attributed MemoryContextBundle."""
    t0 = time.perf_counter()
    principal = req.principal
    now_iso = store.clock()

    if principal.is_guest or principal.temporary_session:
        if metrics:
            metrics.routes_used["disabled"] = metrics.routes_used.get("disabled", 0) + 1
        return MemoryContextBundle(
            owner_id=principal.owner_id,
            workspace_id=principal.workspace_id,
            generation=0,
            deletion_generation=0,
            retrieval_mode="disabled",
        )

    scope_state = store.ensure_scope(principal.owner_id, principal.workspace_id, now_iso=now_iso)
    store.purge_or_transition_expired(principal.owner_id, principal.workspace_id, now_iso)
    scope_state = store.get_scope_state(principal.owner_id, principal.workspace_id)
    assert scope_state is not None
    settings = scope_state.settings

    if not settings.memory_enabled or not settings.retrieval_enabled:
        if metrics:
            metrics.routes_used["disabled"] = metrics.routes_used.get("disabled", 0) + 1
        return MemoryContextBundle(
            owner_id=principal.owner_id,
            workspace_id=principal.workspace_id,
            generation=scope_state.mutation_generation,
            deletion_generation=scope_state.deletion_generation,
            retrieval_mode="disabled",
        )

    mode = _select_retrieval_mode(req, True)
    if mode == "disabled":
        if metrics:
            metrics.routes_used["disabled"] = metrics.routes_used.get("disabled", 0) + 1
        return MemoryContextBundle(
            owner_id=principal.owner_id,
            workspace_id=principal.workspace_id,
            generation=scope_state.mutation_generation,
            deletion_generation=scope_state.deletion_generation,
            retrieval_mode="disabled",
        )

    if cache is not None and mode != "inspect":
        cached = cache.get(req, scope_state.mutation_generation, scope_state.deletion_generation)
        if cached is not None:
            if metrics:
                metrics.cache_hits += 1
            return cached
    if cache is not None and metrics:
        metrics.cache_misses += 1

    if mode == "inspect":
        page = inspect_memories(store, InspectRequest(principal=principal, limit=100))
        facts: List[RetrievedFact] = []
        used_tokens = 0
        for item in page.items:
            if item.index_policy == "restricted_exact":
                continue
            claim = f"{item.subject_name} {item.predicate or 'note'}: {item.display_value}"
            t_est = _estimate_tokens(claim)
            if used_tokens + t_est > req.token_budget and facts:
                break
            facts.append(
                RetrievedFact(
                    memory_id=item.memory_id,
                    revision=item.revision,
                    workspace_id=item.workspace_id,
                    kind=item.kind,
                    predicate=item.predicate,
                    rendered_claim=claim,
                    source_class=item.source_class,
                    source_time=item.last_source_time,
                    context_kind=item.context_kind,
                    lifecycle=item.lifecycle,
                    use_scope=item.use_scope,
                    valid_from=item.valid_from,
                    valid_to=item.valid_to,
                    temporal_precision=item.temporal_precision,
                    last_verified_at=item.last_verified_at,
                )
            )
            used_tokens += t_est
        return MemoryContextBundle(
            owner_id=principal.owner_id,
            workspace_id=principal.workspace_id,
            generation=scope_state.mutation_generation,
            deletion_generation=scope_state.deletion_generation,
            facts=facts,
            retrieval_mode="inspect",
            token_count=used_tokens,
            dependency_ids=[(f.memory_id, f.revision) for f in facts],
        )

    eff_workspaces = [principal.workspace_id]
    if (
        principal.include_personal_scope
        and settings.include_personal_scope
        and principal.personal_workspace_id != principal.workspace_id
    ):
        store.ensure_scope(principal.owner_id, principal.personal_workspace_id, now_iso=now_iso)
        store.purge_or_transition_expired(principal.owner_id, principal.personal_workspace_id, now_iso)
        eff_workspaces.append(principal.personal_workspace_id)

    allowed_ctx_kinds = tuple(req.allowed_context_kinds or ("real_world", "general_reference"))
    lifecycles = ("current", "historical") if req.include_history else ("current",)

    preferences: List[RetrievedFact] = []
    facts_pool: List[Tuple[int, MemoryRecord, str, str]] = []  # (priority, mem, rendered, source_class)
    seen_mem_ids: Set[str] = set()
    relation_paths: List[RelationPath] = []
    seen_rel_path_ids: Set[str] = set()
    contact_refs: List[ContactRef] = []
    conflicts: List[ConflictNote] = []
    missing_info: List[str] = []
    freshness_reqs: List[str] = []
    degraded_search = False

    with store.read_connection() as con:
        # 1. Load response_default preferences across permitted workspaces (current workspace takes priority).
        for ws in eff_workspaces:
            ws_state = store._get_scope_state_in_tx(con, principal.owner_id, ws)
            if ws_state is None:
                continue
            ent_names = store.load_entity_names_with_revs(con, principal.owner_id, ws)
            ctx_labels = store.load_context_labels(con, principal.owner_id, ws)
            style_rows = con.execute(
                """
                SELECT * FROM memories
                WHERE owner_id = ? AND workspace_id = ?
                  AND subject_entity_id = ?
                  AND use_scope = 'response_default'
                  AND index_policy = 'normal'
                  AND lifecycle = 'current'
                  AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY updated_at DESC;
                """,
                (principal.owner_id, ws, ws_state.self_entity_id, now_iso),
            ).fetchall()
            for sr in style_rows:
                m = row_to_memory(sr)
                if m.memory_id in seen_mem_ids:
                    continue
                seen_mem_ids.add(m.memory_id)
                rendered, _, _ = render_memory_text(m, ent_names, ctx_labels.get(m.context_id), {})
                preferences.append(
                    RetrievedFact(
                        memory_id=m.memory_id,
                        revision=m.revision,
                        workspace_id=ws,
                        kind=m.kind,
                        predicate=m.predicate,
                        rendered_claim=rendered,
                        source_class=_source_class_for_memory(con, m),
                        source_time=m.last_source_time,
                        context_kind=m.context_kind,
                        lifecycle=m.lifecycle,
                        use_scope=m.use_scope,
                        valid_from=m.valid_from,
                        valid_to=m.valid_to,
                        temporal_precision=m.temporal_precision,
                        last_verified_at=m.last_verified_at,
                    )
                )

        if mode != "style_only":
            target_preds = {canonical_predicate(p) or p for p in req.target_predicates if p}
            inferred_role = _detect_role_intent(req.topic_query)
            if inferred_role:
                target_preds.add(inferred_role)

            lc_ph = ", ".join("?" for _ in lifecycles)
            ctx_ph = ", ".join("?" for _ in allowed_ctx_kinds)

            for ws in eff_workspaces:
                ws_state = store._get_scope_state_in_tx(con, principal.owner_id, ws)
                if ws_state is None:
                    continue
                ent_names = store.load_entity_names_with_revs(con, principal.owner_id, ws)
                ctx_labels = store.load_context_labels(con, principal.owner_id, ws)

                # Surface any conflicted slots matching requested predicates or entities
                conf_rows = con.execute(
                    f"""
                    SELECT * FROM memories
                    WHERE owner_id = ? AND workspace_id = ?
                      AND lifecycle = 'conflicted'
                      AND context_kind IN ({ctx_ph});
                    """,
                    [principal.owner_id, ws, *allowed_ctx_kinds],
                ).fetchall()
                conf_by_slot: Dict[str, List[MemoryRecord]] = {}
                for cr in conf_rows:
                    cm = row_to_memory(cr)
                    if not target_preds or cm.predicate in target_preds:
                        conf_by_slot.setdefault(cm.slot_key, []).append(cm)
                for sk, cm_list in conf_by_slot.items():
                    conflicts.append(
                        ConflictNote(
                            slot_key=sk,
                            predicate=cm_list[0].predicate,
                            description=f"Conflicting unresolved claims for {cm_list[0].predicate}; clarify before acting.",
                            candidate_memory_ids=[c.memory_id for c in cm_list],
                        )
                    )

                seed_entities, ambiguous_names = _resolve_named_entities(
                    con, principal.owner_id, ws, ws_state.self_entity_id, req.explicit_entity_refs
                )
                if not seed_entities and (inferred_role or (mode in {"exact", "search"} and "my " in req.topic_query.lower())):
                    seed_entities.add(ws_state.self_entity_id)

                # Exact predicate lookup (excluding restricted contacts & response_default)
                non_contact_preds = sorted(p for p in target_preds if not p.startswith("contact."))
                if non_contact_preds:
                    p_ph = ", ".join("?" for _ in non_contact_preds)
                    rows = con.execute(
                        f"""
                        SELECT * FROM memories
                        WHERE owner_id = ? AND workspace_id = ?
                          AND index_policy = 'normal'
                          AND use_scope != 'response_default'
                          AND lifecycle IN ({lc_ph})
                          AND context_kind IN ({ctx_ph})
                          AND (expires_at IS NULL OR expires_at > ?)
                          AND predicate IN ({p_ph})
                        ORDER BY updated_at DESC;
                        """,
                        [principal.owner_id, ws, *lifecycles, *allowed_ctx_kinds, now_iso, *non_contact_preds],
                    ).fetchall()
                    for r in rows:
                        m = row_to_memory(r)
                        if m.slot_key in conf_by_slot:
                            continue
                        if m.memory_id not in seen_mem_ids:
                            seen_mem_ids.add(m.memory_id)
                            rendered, _, _ = render_memory_text(m, ent_names, ctx_labels.get(m.context_id), {})
                            facts_pool.append((100, m, rendered, _source_class_for_memory(con, m)))

                # Bounded 1-2 hop relationship traversal from seed entities
                rel_targets: Set[str] = set()
                frontier = set(seed_entities)
                visited = set(seed_entities)
                for hop in range(2):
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
                        ORDER BY updated_at DESC;
                        """,
                        [principal.owner_id, ws, *lifecycles, *allowed_ctx_kinds, now_iso, *frontier, *frontier],
                    ).fetchall()
                    next_frontier: Set[str] = set()
                    for r in rows:
                        m = row_to_memory(r)
                        if m.slot_key in conf_by_slot:
                            continue
                        rendered, _, _ = render_memory_text(m, ent_names, ctx_labels.get(m.context_id), {})
                        if m.memory_id not in seen_mem_ids:
                            seen_mem_ids.add(m.memory_id)
                            prio = 95 if hop == 0 else 80
                            facts_pool.append((prio, m, rendered, _source_class_for_memory(con, m)))
                        if m.value_type == "entity_ref" and m.object_entity_id:
                            quals = json.loads(m.qualifiers_json or "{}")
                            org_id = quals.get("organization_id")
                            org_name = (
                                ent_names.get(org_id, (quals.get("organization_name"), 0))[0]
                                if org_id
                                else quals.get("organization_name")
                            )
                            # Filter by organization mentioned in query if any
                            q_low = req.topic_query.lower()
                            if (
                                m.predicate == "relationship.reports_to"
                                and org_name
                                and org_name.lower() in q_low
                            ):
                                rel_targets.add(m.object_entity_id)
                            elif m.predicate == inferred_role and not any(
                                o_tok in q_low
                                for o_tok in ("acme", "company", "org")
                                if org_name and o_tok not in org_name.lower()
                            ):
                                rel_targets.add(m.object_entity_id)
                            if m.memory_id not in seen_rel_path_ids and (
                                not inferred_role or m.predicate == inferred_role
                            ):
                                seen_rel_path_ids.add(m.memory_id)
                                relation_paths.append(
                                    RelationPath(
                                        path_text=rendered,
                                        subject_entity_id=m.subject_entity_id,
                                        object_entity_id=m.object_entity_id,
                                        predicate=m.predicate or "",
                                        organization_id=org_id,
                                        organization_name=org_name,
                                        memory_refs=[(m.memory_id, m.revision)],
                                        evidence_claims=[rendered],
                                    )
                                )
                            if m.object_entity_id not in visited:
                                next_frontier.add(m.object_entity_id)
                                visited.add(m.object_entity_id)
                        if m.subject_entity_id not in visited:
                            next_frontier.add(m.subject_entity_id)
                            visited.add(m.subject_entity_id)
                    frontier = next_frontier

                # Ambiguity check on manager / named entities
                if ambiguous_names and not rel_targets:
                    missing_info.append(
                        f"Ambiguous entity match for {', '.join(sorted(set(ambiguous_names)))}; clarify which person."
                    )

                # If multiple distinct current reports_to exist without disambiguating org/project -> ask clarification
                if inferred_role == "relationship.reports_to" and len(rel_targets) > 1:
                    names_list = ", ".join(
                        ent_names.get(eid, (eid, 0))[0] for eid in sorted(rel_targets)
                    )
                    conflicts.append(
                        ConflictNote(
                            slot_key="ambiguous_manager",
                            predicate="relationship.reports_to",
                            description=f"Multiple current manager relationships match ({names_list}); clarify organization/project.",
                            candidate_memory_ids=[
                                ref_mid
                                for rp in relation_paths
                                if rp.predicate == "relationship.reports_to"
                                for ref_mid, _ in rp.memory_refs
                            ],
                        )
                    )
                    rel_targets.clear()

                # Contact resolution ONLY in contact mode (never FTS!)
                if mode == "contact":
                    contact_targets = set(rel_targets)
                    if not contact_targets and not ambiguous_names:
                        contact_targets = {eid for eid in seed_entities if eid != ws_state.self_entity_id}
                        if (
                            not contact_targets
                            and not rel_targets
                            and not inferred_role
                            and ("my " in req.topic_query.lower() or "self" in req.explicit_entity_refs)
                        ):
                            contact_targets = {ws_state.self_entity_id}
                    if not contact_targets and not ambiguous_names and not conflicts:
                        # Check if query names someone explicitly (supporting multi-word display names)
                        q_low = req.topic_query.lower()
                        q_tokens = {t.lower() for t in _WORD_RE.findall(req.topic_query)}
                        matched_by_q = {
                            eid
                            for eid, (nm, _) in ent_names.items()
                            if eid != ws_state.self_entity_id
                            and nm.strip()
                            and (
                                nm.strip().lower() in q_tokens
                                or re.search(r"\b" + re.escape(nm.strip().lower()) + r"\b", q_low)
                            )
                        }
                        if len(matched_by_q) == 1:
                            contact_targets = matched_by_q
                        elif len(matched_by_q) > 1:
                            contact_targets = matched_by_q
                            missing_info.append("Multiple contacts match query; clarify recipient.")

                    if contact_targets and not conflicts:
                        ct_ph = ", ".join("?" for _ in contact_targets)
                        c_rows = con.execute(
                            f"""
                            SELECT * FROM memories
                            WHERE owner_id = ? AND workspace_id = ?
                              AND subject_entity_id IN ({ct_ph})
                              AND predicate IN ('contact.email', 'contact.phone')
                              AND index_policy = 'restricted_exact'
                              AND lifecycle = 'current'
                              AND (expires_at IS NULL OR expires_at > ?)
                            ORDER BY updated_at DESC;
                            """,
                            [principal.owner_id, ws, *contact_targets, now_iso],
                        ).fetchall()
                        for cr in c_rows:
                            cm = row_to_memory(cr)
                            quals = json.loads(cm.qualifiers_json or "{}")
                            stale = _is_stale_contact(cm, now_iso, settings.contact_revalidation_days)
                            if stale:
                                freshness_reqs.append(f"revalidate_contact:{cm.memory_id}")
                            subj_name = (
                                "You"
                                if cm.subject_entity_id == ws_state.self_entity_id
                                else ent_names.get(cm.subject_entity_id, (cm.subject_entity_id, 0))[0]
                            )
                            contact_refs.append(
                                ContactRef(
                                    memory_id=cm.memory_id,
                                    revision=cm.revision,
                                    workspace_id=ws,
                                    subject_entity_id=cm.subject_entity_id,
                                    subject_name=subj_name,
                                    predicate=cm.predicate,  # type: ignore[arg-type]
                                    contact_label=quals.get("contact_label"),
                                    masked_value=mask_contact_value(cm.predicate or "", cm.value_text or ""),
                                    stale_needs_revalidation=stale,
                                    last_verified_at=cm.last_verified_at,
                                )
                            )

                # Scoped FTS search (strictly non-contact, never in contact mode!)
                if mode == "search" and req.topic_query.strip():
                    fts_q = sanitize_fts_query(req.topic_query)
                    if fts_q:
                        if not store.capabilities.fts5_available:
                            degraded_search = True
                        else:
                            try:
                                fts_rows = con.execute(
                                    f"""
                                    SELECT m.*, se.rendered_text
                                    FROM search_fts
                                    JOIN search_entries se
                                      ON se.fts_rowid = search_fts.rowid
                                     AND se.owner_id = search_fts.owner_id
                                     AND se.workspace_id = search_fts.workspace_id
                                    JOIN memories m
                                      ON m.owner_id = se.owner_id
                                     AND m.workspace_id = se.workspace_id
                                     AND m.memory_id = se.memory_id
                                     AND m.revision = se.source_revision
                                    WHERE search_fts MATCH ?
                                      AND search_fts.owner_id = ?
                                      AND search_fts.workspace_id = ?
                                      AND m.owner_id = ?
                                      AND m.workspace_id = ?
                                      AND m.index_policy = 'normal'
                                      AND m.use_scope != 'response_default'
                                      AND m.lifecycle IN ({lc_ph})
                                      AND m.context_kind IN ({ctx_ph})
                                      AND (m.expires_at IS NULL OR m.expires_at > ?)
                                    ORDER BY bm25(search_fts) ASC
                                    LIMIT 20;
                                    """,
                                    [
                                        fts_q,
                                        principal.owner_id,
                                        ws,
                                        principal.owner_id,
                                        ws,
                                        *lifecycles,
                                        *allowed_ctx_kinds,
                                        now_iso,
                                    ],
                                ).fetchall()
                                for rank, fr in enumerate(fts_rows):
                                    fm = row_to_memory(fr)
                                    if fm.slot_key in conf_by_slot or fm.memory_id in seen_mem_ids:
                                        continue
                                    seen_mem_ids.add(fm.memory_id)
                                    prio = 70 - rank
                                    facts_pool.append(
                                        (prio, fm, fr["rendered_text"], _source_class_for_memory(con, fm))
                                    )
                            except sqlite3.OperationalError:
                                degraded_search = True

                        if degraded_search:
                            # Exact/token fallback over search_entries without FTS
                            terms = {t.lower() for t in _WORD_RE.findall(req.topic_query) if len(t) >= 2}
                            se_rows = con.execute(
                                f"""
                                SELECT m.*, se.rendered_text
                                FROM search_entries se
                                JOIN memories m
                                  ON m.owner_id = se.owner_id
                                 AND m.workspace_id = se.workspace_id
                                 AND m.memory_id = se.memory_id
                                 AND m.revision = se.source_revision
                                WHERE m.owner_id = ? AND m.workspace_id = ?
                                  AND m.index_policy = 'normal'
                                  AND m.use_scope != 'response_default'
                                  AND m.lifecycle IN ({lc_ph})
                                  AND m.context_kind IN ({ctx_ph})
                                  AND (m.expires_at IS NULL OR m.expires_at > ?);
                                """,
                                [principal.owner_id, ws, *lifecycles, *allowed_ctx_kinds, now_iso],
                            ).fetchall()
                            for sr in se_rows:
                                sm = row_to_memory(sr)
                                if sm.slot_key in conf_by_slot or sm.memory_id in seen_mem_ids:
                                    continue
                                r_low = str(sr["rendered_text"]).lower()
                                if any(t in r_low for t in terms):
                                    seen_mem_ids.add(sm.memory_id)
                                    facts_pool.append(
                                        (50, sm, sr["rendered_text"], _source_class_for_memory(con, sm))
                                    )

    if mode == "contact" and not contact_refs and not conflicts and not missing_info:
        missing_info.append("No unambiguous contact record found for the requested recipient.")

    # Deterministic ranking & token budget packing
    facts_pool.sort(
        key=lambda tup: (
            tup[0],
            1 if tup[1].lifecycle == "current" else 0,
            1 if tup[1].capture_mode == "explicit" else 0,
            tup[1].updated_at,
        ),
        reverse=True,
    )

    budget = max(64, int(req.token_budget))
    used_tokens = 0
    packed_prefs: List[RetrievedFact] = []
    packed_facts: List[RetrievedFact] = []

    for pref in preferences:
        cost = _estimate_tokens(pref.rendered_claim)
        if used_tokens + cost <= budget:
            packed_prefs.append(pref)
            used_tokens += cost

    for prio, m, rendered, sclass in facts_pool:
        cost = _estimate_tokens(rendered)
        if used_tokens + cost > budget:
            if prio >= 90 or not packed_facts:
                missing_info.append("budget_exceeded: targeted retrieval recommended for remaining required context.")
            break
        packed_facts.append(
            RetrievedFact(
                memory_id=m.memory_id,
                revision=m.revision,
                workspace_id=m.workspace_id,
                kind=m.kind,
                predicate=m.predicate,
                rendered_claim=rendered,
                source_class=sclass,
                source_time=m.last_source_time,
                context_kind=m.context_kind,
                lifecycle=m.lifecycle,
                use_scope=m.use_scope,
                valid_from=m.valid_from,
                valid_to=m.valid_to,
                temporal_precision=m.temporal_precision,
                last_verified_at=m.last_verified_at,
            )
        )
        used_tokens += cost

    dep_ids = [(f.memory_id, f.revision) for f in packed_prefs + packed_facts] + [
        (c.memory_id, c.revision) for c in contact_refs
    ]
    bundle = MemoryContextBundle(
        owner_id=principal.owner_id,
        workspace_id=principal.workspace_id,
        generation=scope_state.mutation_generation,
        deletion_generation=scope_state.deletion_generation,
        facts=packed_facts,
        preferences=packed_prefs,
        relation_paths=relation_paths,
        permitted_contact_refs=contact_refs,
        conflicts=conflicts,
        missing_information=missing_info,
        freshness_requirements=freshness_reqs,
        retrieval_mode=mode,
        token_count=used_tokens,
        dependency_ids=list(dict.fromkeys(dep_ids)),
        degraded_search=degraded_search,
    )

    if cache is not None and not conflicts and not missing_info:
        cache.put(req, scope_state.mutation_generation, scope_state.deletion_generation, bundle)

    if metrics is not None:
        metrics.routes_used[mode] = metrics.routes_used.get(mode, 0) + 1
        metrics.total_query_latency_ms += (time.perf_counter() - t0) * 1000.0
        metrics.last_bundle_tokens = used_tokens
        metrics.conflicts_detected += len(conflicts)

    return bundle
