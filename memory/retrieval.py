"""Selective SQL-first retrieval, 1-2 hop relationship paths, FTS fallback, and budgeted bundles."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from .controls import inspect_memories
from .graph import (
    SlotResolutionResult,
    detect_query_organizations,
    resolve_entity,
    resolve_required_slots,
    temporal_record_matches,
    traverse_relations,
)
from .longterm.indexing import render_memory_text, sanitize_fts_query
from .longterm.store import SQLiteMemoryStore, row_to_memory
from .longterm.vector import SQLiteVectorSearchProvider, VectorHit
from .models import (
    ConflictNote,
    ContactRef,
    InspectRequest,
    MemoryContextBundle,
    MemoryMetrics,
    MemoryRecord,
    RelationPath,
    RetrievalRequest,
    RetrievedFact,
    SemanticCandidate,
)
from .embeddings import EmbedderProtocol
from .policy import mask_contact_value
from .registry import canonical_predicate
from .resolution import parse_source_timestamp
from .retrieval_policy import (
    build_effective_query_plan,
    detect_role_intent,
    evaluate_completeness,
)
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


def retrieve_memory_bundle(
    store: SQLiteMemoryStore,
    req: RetrievalRequest,
    *,
    cache: Optional[BundleCache] = None,
    metrics: Optional[MemoryMetrics] = None,
    semantic_embedder: Optional[EmbedderProtocol] = None,
    semantic_search_enabled: bool = False,
) -> MemoryContextBundle:
    """Execute bounded selective retrieval and return an attributed MemoryContextBundle."""
    t0 = time.perf_counter()
    principal = req.principal
    now_iso = store.clock()

    if principal.is_guest or principal.temporary_session:
        plan = build_effective_query_plan(req, None, readable_workspaces=[])
        if metrics:
            metrics.routes_used["disabled"] = metrics.routes_used.get("disabled", 0) + 1
        return MemoryContextBundle(
            owner_id=principal.owner_id,
            workspace_id=principal.workspace_id,
            generation=0,
            deletion_generation=0,
            retrieval_mode="disabled",
            query_plan=plan,
        )

    scope_state = store.ensure_scope(principal.owner_id, principal.workspace_id, now_iso=now_iso)
    store.purge_or_transition_expired(principal.owner_id, principal.workspace_id, now_iso)
    scope_state = store.get_scope_state(principal.owner_id, principal.workspace_id)
    assert scope_state is not None
    settings = scope_state.settings

    if not settings.memory_enabled or not settings.retrieval_enabled:
        plan = build_effective_query_plan(req, settings, readable_workspaces=[])
        if metrics:
            metrics.routes_used["disabled"] = metrics.routes_used.get("disabled", 0) + 1
        return MemoryContextBundle(
            owner_id=principal.owner_id,
            workspace_id=principal.workspace_id,
            generation=scope_state.mutation_generation,
            deletion_generation=scope_state.deletion_generation,
            retrieval_mode="disabled",
            query_plan=plan,
        )

    eff_workspaces = [principal.workspace_id]
    if (
        principal.include_personal_scope
        and settings.include_personal_scope
        and principal.personal_workspace_id
        and principal.personal_workspace_id != principal.workspace_id
    ):
        store.ensure_scope(principal.owner_id, principal.personal_workspace_id, now_iso=now_iso)
        store.purge_or_transition_expired(principal.owner_id, principal.personal_workspace_id, now_iso)
        eff_workspaces.append(principal.personal_workspace_id)

    scope_generations: Dict[str, Tuple[int, int, int]] = {}
    for ws in eff_workspaces:
        ws_st = (
            scope_state
            if ws == principal.workspace_id
            else store.get_scope_state(principal.owner_id, ws)
        )
        if ws_st is not None:
            scope_generations[ws] = (
                ws_st.mutation_generation,
                ws_st.deletion_generation,
                ws_st.search_generation,
            )

    plan = build_effective_query_plan(req, settings, readable_workspaces=eff_workspaces)
    mode = plan.effective_mode
    semantic_requested = plan.semantic_mode in {"shadow", "hybrid"}
    semantic_hits: List[VectorHit] = []
    semantic_candidates: List[SemanticCandidate] = []
    semantic_unavailable = False
    if semantic_requested:
        if not semantic_search_enabled or semantic_embedder is None:
            semantic_unavailable = True
        elif mode != "contact" and plan.semantic_query.strip():
            try:
                semantic_hits = SQLiteVectorSearchProvider(
                    store, semantic_embedder.profile_id
                ).search_scoped(
                    owner_id=principal.owner_id,
                    workspace_ids=eff_workspaces,
                    query_vector=semantic_embedder.encode_query(plan.semantic_query),
                    limit=30,
                )
            except (RuntimeError, ValueError):
                semantic_unavailable = True
    if mode == "disabled":
        if metrics:
            metrics.routes_used["disabled"] = metrics.routes_used.get("disabled", 0) + 1
        return MemoryContextBundle(
            owner_id=principal.owner_id,
            workspace_id=principal.workspace_id,
            generation=scope_state.mutation_generation,
            deletion_generation=scope_state.deletion_generation,
            scope_generations=scope_generations,
            retrieval_mode="disabled",
            query_plan=plan,
        )

    if plan.retrieval_deadline:
        dl_dt = parse_source_timestamp(plan.retrieval_deadline)
        cur_dt = parse_source_timestamp(now_iso)
        if dl_dt is not None and cur_dt is not None and cur_dt > dl_dt:
            if metrics:
                metrics.routes_used[mode] = metrics.routes_used.get(mode, 0) + 1
            return MemoryContextBundle(
                owner_id=principal.owner_id,
                workspace_id=principal.workspace_id,
                generation=scope_state.mutation_generation,
                deletion_generation=scope_state.deletion_generation,
                scope_generations=scope_generations,
                missing_information=["retrieval_deadline_exceeded"],
                retrieval_mode=mode,
                traversal_incomplete=True,
                incomplete_reasons=["retrieval_deadline_exceeded"],
                query_plan=plan,
            )

    if semantic_unavailable:
        semantic_candidates = []
    if cache is not None and mode != "inspect" and not semantic_requested:
        cached = cache.get(
            req,
            scope_state.mutation_generation,
            scope_state.deletion_generation,
            query_plan=plan,
            effective_workspaces=eff_workspaces,
            scope_generations=scope_generations,
            effective_mode=mode,
            policy_version=plan.policy_version,
            now_iso=now_iso,
        )
        if cached is not None:
            if metrics:
                metrics.cache_hits += 1
            return cached
    if cache is not None and metrics and not semantic_requested:
        metrics.cache_misses += 1

    if mode == "inspect":
        page = inspect_memories(store, InspectRequest(principal=principal, limit=100))
        budget = max(0, int(plan.token_budget))
        facts: List[RetrievedFact] = []
        used_tokens = 0
        budget_clipped = False
        for item in page.items:
            if item.index_policy == "restricted_exact":
                continue
            claim = f"{item.subject_name} {item.predicate or 'note'}: {item.display_value}"
            t_est = _estimate_tokens(claim)
            if used_tokens + t_est > budget:
                budget_clipped = True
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
            scope_generations=scope_generations,
            facts=facts,
            missing_information=(
                ["budget_exceeded: inspect results truncated by token_budget."]
                if budget_clipped
                else []
            ),
            retrieval_mode="inspect",
            token_count=used_tokens,
            dependency_ids=[(f.memory_id, f.revision) for f in facts],
            query_plan=plan,
        )

    allowed_ctx_kinds = tuple(plan.allowed_context_kinds or ("real_world", "general_reference"))
    lifecycles = ("current", "historical") if plan.history_requested else ("current",)

    preferences: List[RetrievedFact] = []
    facts_pool: List[Tuple[int, MemoryRecord, str, str]] = []
    seen_mem_ids: Set[str] = set()
    relation_paths: List[RelationPath] = []
    seen_rel_path_keys: Set[Tuple[Tuple[str, int], ...]] = set()
    contact_refs: List[ContactRef] = []
    seen_contact_ids: Set[str] = set()
    conflicts: List[ConflictNote] = []
    seen_conflict_keys: Set[Tuple[str, Tuple[str, ...]]] = set()
    missing_info: List[str] = []
    freshness_reqs: List[str] = []
    degraded_search = False
    traversal_incomplete = False
    incomplete_reasons: List[str] = []
    agg_resolved_slots: Dict[str, List[Dict[str, Any]]] = {}
    agg_ambiguous_slots: Set[str] = set()
    agg_missing_slots: Set[str] = set()
    agg_slot_incomplete = False
    agg_slot_reasons: List[str] = []
    earliest_expires_iso: Optional[str] = None

    with store.read_connection() as con:
        ws_ph = ", ".join("?" for _ in eff_workspaces)
        exp_row = con.execute(
            f"""
            SELECT MIN(expires_at) AS min_exp
            FROM memories
            WHERE owner_id = ? AND workspace_id IN ({ws_ph})
              AND expires_at IS NOT NULL AND expires_at > ?;
            """,
            [principal.owner_id, *eff_workspaces, now_iso],
        ).fetchone()
        if exp_row is not None and exp_row["min_exp"]:
            earliest_expires_iso = str(exp_row["min_exp"])

        # 1. Load response_default preferences across permitted workspaces.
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
            target_preds = {canonical_predicate(p) or p for p in plan.target_predicates if p}
            inferred_role = detect_role_intent(plan.raw_user_query)
            if inferred_role:
                target_preds.add(inferred_role)
            lexical_query = (
                plan.lexical_query if plan.lexical_query is not None else plan.raw_user_query
            ).strip()

            lc_ph = ", ".join("?" for _ in lifecycles)
            ctx_ph = ", ".join("?" for _ in allowed_ctx_kinds)

            def _add_conflict(cn: ConflictNote) -> None:
                ckey = (cn.slot_key, tuple(sorted(cn.candidate_memory_ids)))
                if ckey not in seen_conflict_keys:
                    seen_conflict_keys.add(ckey)
                    conflicts.append(cn)

            def _add_contact_record(cm: MemoryRecord, ws_id: str, self_eid: str, ent_map: Dict[str, Tuple[str, int]]) -> None:
                if cm.memory_id in seen_contact_ids:
                    return
                seen_contact_ids.add(cm.memory_id)
                quals = json.loads(cm.qualifiers_json or "{}")
                stale = _is_stale_contact(cm, now_iso, settings.contact_revalidation_days)
                if stale:
                    freshness_reqs.append(f"revalidate_contact:{cm.memory_id}")
                subj_name = (
                    "You"
                    if cm.subject_entity_id == self_eid
                    else ent_map.get(cm.subject_entity_id, (cm.subject_entity_id, 0))[0]
                )
                contact_refs.append(
                    ContactRef(
                        memory_id=cm.memory_id,
                        revision=cm.revision,
                        workspace_id=ws_id,
                        subject_entity_id=cm.subject_entity_id,
                        subject_name=subj_name,
                        predicate=cm.predicate,  # type: ignore[arg-type]
                        contact_label=quals.get("contact_label"),
                        masked_value=mask_contact_value(cm.predicate or "", cm.value_text or ""),
                        stale_needs_revalidation=stale,
                        last_verified_at=cm.last_verified_at,
                    )
                )

            def _add_rel_path(rp: RelationPath) -> None:
                rkey = tuple(rp.memory_refs)
                if rkey and rkey not in seen_rel_path_keys:
                    seen_rel_path_keys.add(rkey)
                    relation_paths.append(rp)

            for ws in eff_workspaces:
                ws_state = store._get_scope_state_in_tx(con, principal.owner_id, ws)
                if ws_state is None:
                    continue
                ent_names = store.load_entity_names_with_revs(con, principal.owner_id, ws)
                ctx_labels = store.load_context_labels(con, principal.owner_id, ws)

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
                    _add_conflict(
                        ConflictNote(
                            slot_key=sk,
                            predicate=cm_list[0].predicate,
                            description=f"Conflicting unresolved claims for {cm_list[0].predicate}; clarify before acting.",
                            candidate_memory_ids=[c.memory_id for c in cm_list],
                        )
                    )

                org_hints = detect_query_organizations(
                    con, principal.owner_id, ws, plan.raw_user_query, ent_names
                )
                org_hint = org_hints[0] if len(org_hints) == 1 else None

                seed_entities: Set[str] = set()
                ambiguous_names: List[str] = []
                for eref in plan.target_entities:
                    eres = resolve_entity(
                        con,
                        principal.owner_id,
                        ws,
                        ws_state.self_entity_id,
                        eref,
                        allowed_context_kinds=allowed_ctx_kinds,
                        organization_hint=org_hint,
                        ent_names=ent_names,
                    )
                    seed_entities.update(eres.resolved_entity_ids)
                    if eres.ambiguous:
                        ambiguous_names.append(eref)

                if not seed_entities and (
                    inferred_role
                    or (mode in {"exact", "search"} and "my " in plan.raw_user_query.lower())
                ):
                    seed_entities.add(ws_state.self_entity_id)

                # Structured required_slots resolution via canonical SQL graph facade
                slot_res = SlotResolutionResult()
                if plan.required_slots:
                    slot_res = resolve_required_slots(
                        con,
                        principal.owner_id,
                        ws,
                        ws_state.self_entity_id,
                        plan,
                        now_iso=now_iso,
                        ent_names=ent_names,
                        ctx_labels=ctx_labels,
                        contact_authorized=(mode == "contact"),
                        conflicted_slots=set(conf_by_slot.keys()),
                    )
                    for scn in slot_res.conflicts:
                        _add_conflict(scn)
                    for srp in slot_res.relation_paths:
                        _add_rel_path(srp)
                    for sm in slot_res.facts:
                        if sm.memory_id not in seen_mem_ids:
                            seen_mem_ids.add(sm.memory_id)
                            rendered, _, _ = render_memory_text(
                                sm, ent_names, ctx_labels.get(sm.context_id), {}
                            )
                            facts_pool.append((98, sm, rendered, _source_class_for_memory(con, sm)))
                    for scm in slot_res.contact_records:
                        _add_contact_record(scm, ws, ws_state.self_entity_id, ent_names)
                    for k, items in slot_res.resolved_slots.items():
                        agg_resolved_slots.setdefault(k, []).extend(items)
                    agg_ambiguous_slots.update(slot_res.ambiguous_slots)
                    agg_missing_slots.update(slot_res.missing_slots)
                    if slot_res.traversal_incomplete:
                        agg_slot_incomplete = True
                    for r in slot_res.incomplete_reasons:
                        if r not in agg_slot_reasons:
                            agg_slot_reasons.append(r)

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
                        if not temporal_record_matches(m, plan.temporal_filter, lifecycles, now_iso):
                            continue
                        if m.memory_id not in seen_mem_ids:
                            seen_mem_ids.add(m.memory_id)
                            rendered, _, _ = render_memory_text(m, ent_names, ctx_labels.get(m.context_id), {})
                            facts_pool.append((100, m, rendered, _source_class_for_memory(con, m)))

                # Bounded 1-2 hop graph traversal from resolved seed entities
                rel_targets: Set[str] = set()
                trav = traverse_relations(
                    con,
                    principal.owner_id,
                    ws,
                    ws_state.self_entity_id,
                    seed_entities,
                    allowed_context_kinds=allowed_ctx_kinds,
                    lifecycles=lifecycles,
                    now_iso=now_iso,
                    ent_names=ent_names,
                    ctx_labels=ctx_labels,
                    conflicted_slots=set(conf_by_slot.keys()),
                    target_predicates=target_preds if (target_preds or inferred_role) else None,
                    organization_filters=org_hints,
                    temporal_filter=plan.temporal_filter,
                    raw_query=plan.raw_user_query,
                )
                if trav.traversal_incomplete:
                    traversal_incomplete = True
                    for r in trav.incomplete_reasons:
                        if r not in incomplete_reasons:
                            incomplete_reasons.append(r)
                        if r not in missing_info:
                            missing_info.append(r)

                for tm in trav.facts:
                    if tm.memory_id not in seen_mem_ids:
                        seen_mem_ids.add(tm.memory_id)
                        rendered, _, _ = render_memory_text(
                            tm, ent_names, ctx_labels.get(tm.context_id), {}
                        )
                        is_hop1 = (
                            tm.subject_entity_id in seed_entities
                            or (tm.object_entity_id in seed_entities if tm.object_entity_id else False)
                        )
                        prio = 95 if is_hop1 else 80
                        facts_pool.append((prio, tm, rendered, _source_class_for_memory(con, tm)))

                for rp in trav.paths:
                    _add_rel_path(rp)
                rel_targets.update(trav.target_entity_ids)

                # Ambiguity check on manager / named entities
                if ambiguous_names and not rel_targets:
                    msg = f"Ambiguous entity match for {', '.join(sorted(set(ambiguous_names)))}; clarify which person."
                    if msg not in missing_info:
                        missing_info.append(msg)

                if (
                    inferred_role == "relationship.reports_to"
                    and len(rel_targets) > 1
                    and (mode == "contact" or not plan.history_requested)
                ):
                    names_list = ", ".join(
                        ent_names.get(eid, (eid, 0))[0] for eid in sorted(rel_targets)
                    )
                    _add_conflict(
                        ConflictNote(
                            slot_key="ambiguous_manager",
                            predicate="relationship.reports_to",
                            description=f"Multiple current manager relationships match ({names_list}); clarify organization/project.",
                            candidate_memory_ids=[
                                ref_mid
                                for rp in relation_paths
                                if "relationship.reports_to" in rp.predicate
                                for ref_mid, _ in rp.memory_refs
                            ],
                        )
                    )
                    rel_targets.clear()

                # Contact resolution ONLY in contact mode (never FTS, never if traversal incomplete!)
                if mode == "contact" and not trav.traversal_incomplete:
                    contact_targets = set(rel_targets)
                    if not contact_targets and not ambiguous_names:
                        contact_targets = {eid for eid in seed_entities if eid != ws_state.self_entity_id}
                        if (
                            not contact_targets
                            and not rel_targets
                            and not inferred_role
                            and ("my " in plan.raw_user_query.lower() or "self" in plan.target_entities)
                        ):
                            contact_targets = {ws_state.self_entity_id}
                    if not contact_targets and not ambiguous_names and not conflicts:
                        q_low = plan.raw_user_query.lower()
                        q_tokens = {t.lower() for t in _WORD_RE.findall(plan.raw_user_query)}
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
                            if "Multiple contacts match query; clarify recipient." not in missing_info:
                                missing_info.append("Multiple contacts match query; clarify recipient.")

                    if contact_targets and not conflicts:
                        want_contact_preds = sorted(
                            p for p in target_preds if p in {"contact.email", "contact.phone"}
                        ) or ["contact.email", "contact.phone"]
                        ct_ph = ", ".join("?" for _ in contact_targets)
                        cp_ph = ", ".join("?" for _ in want_contact_preds)
                        c_rows = con.execute(
                            f"""
                            SELECT * FROM memories
                            WHERE owner_id = ? AND workspace_id = ?
                              AND subject_entity_id IN ({ct_ph})
                              AND predicate IN ({cp_ph})
                              AND index_policy = 'restricted_exact'
                              AND lifecycle = 'current'
                              AND (expires_at IS NULL OR expires_at > ?)
                            ORDER BY updated_at DESC;
                            """,
                            [principal.owner_id, ws, *sorted(contact_targets), *want_contact_preds, now_iso],
                        ).fetchall()
                        for cr in c_rows:
                            _add_contact_record(row_to_memory(cr), ws, ws_state.self_entity_id, ent_names)

                # Scoped FTS search (strictly non-contact, never in contact mode!)
                if mode == "search" and lexical_query:
                    fts_q = sanitize_fts_query(lexical_query)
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
                                    if not temporal_record_matches(
                                        fm, plan.temporal_filter, lifecycles, now_iso
                                    ):
                                        continue
                                    seen_mem_ids.add(fm.memory_id)
                                    prio = 70 - rank
                                    facts_pool.append(
                                        (prio, fm, fr["rendered_text"], _source_class_for_memory(con, fm))
                                    )
                            except sqlite3.OperationalError:
                                degraded_search = True

                        if degraded_search:
                            terms = {t.lower() for t in _WORD_RE.findall(lexical_query) if len(t) >= 2}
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
                                if not temporal_record_matches(
                                    sm, plan.temporal_filter, lifecycles, now_iso
                                ):
                                    continue
                                r_low = str(sr["rendered_text"]).lower()
                                if any(t in r_low for t in terms):
                                    seen_mem_ids.add(sm.memory_id)
                                    facts_pool.append(
                                        (50, sm, sr["rendered_text"], _source_class_for_memory(con, sm))
                                    )

        if semantic_hits and not semantic_unavailable:
            hit_by_ws: Dict[Tuple[str, str], VectorHit] = {}
            conflicted_slots = {item.slot_key for item in conflicts}
            for hit in semantic_hits:
                if hit.workspace_id in eff_workspaces:
                    hit_by_ws[(hit.workspace_id, hit.memory_id)] = hit
            for (ws, memory_id), hit in hit_by_ws.items():
                row = con.execute(
                    """
                    SELECT m.*, se.rendered_text
                    FROM memories m JOIN search_entries se
                      ON se.owner_id = m.owner_id AND se.workspace_id = m.workspace_id
                     AND se.memory_id = m.memory_id AND se.source_revision = m.revision
                    WHERE m.owner_id = ? AND m.workspace_id = ? AND m.memory_id = ?
                      AND m.index_policy = 'normal' AND m.use_scope != 'response_default'
                      AND m.lifecycle IN ('current', 'historical')
                      AND (m.expires_at IS NULL OR m.expires_at > ?);
                    """,
                    (principal.owner_id, ws, memory_id, now_iso),
                ).fetchone()
                if row is None:
                    continue
                mem = row_to_memory(row)
                if mem.context_kind not in allowed_ctx_kinds:
                    continue
                if mem.slot_key in conflicted_slots:
                    continue
                if not temporal_record_matches(mem, plan.temporal_filter, lifecycles, now_iso):
                    continue
                semantic_candidates.append(
                    SemanticCandidate(
                        memory_id=mem.memory_id,
                        revision=mem.revision,
                        workspace_id=ws,
                        score=hit.score,
                        profile_id=hit.profile_id,
                    )
                )
                if plan.semantic_mode == "hybrid" and mem.memory_id not in seen_mem_ids:
                    seen_mem_ids.add(mem.memory_id)
                    facts_pool.append(
                        (int(60 + max(0.0, hit.score) * 20), mem, row["rendered_text"], _source_class_for_memory(con, mem))
                    )

    if mode == "contact" and not contact_refs and not conflicts and not missing_info:
        missing_info.append("No unambiguous contact record found for the requested recipient.")

    if (
        mode == "search"
        and not facts_pool
        and not preferences
        and not relation_paths
        and not contact_refs
        and not conflicts
        and not missing_info
    ):
        missing_info.append("no_matching_memory")
    if semantic_unavailable and semantic_requested:
        missing_info.append("semantic_unavailable_fell_back_to_lexical")

    final_ambiguous_slots = sorted(agg_ambiguous_slots)
    final_missing_slots = [s for s in dict.fromkeys(agg_missing_slots) if s not in agg_resolved_slots]
    if plan.required_slots:
        combined_slot_res = SlotResolutionResult(
            resolved_slots=agg_resolved_slots,
            missing_slots=final_missing_slots,
            ambiguous_slots=final_ambiguous_slots,
            traversal_incomplete=traversal_incomplete or agg_slot_incomplete,
            incomplete_reasons=list(dict.fromkeys([*incomplete_reasons, *agg_slot_reasons])),
        )
        complete, comp_reasons = evaluate_completeness(plan, combined_slot_res)
        if not complete:
            if combined_slot_res.traversal_incomplete:
                traversal_incomplete = True
            for reason in comp_reasons:
                if reason not in incomplete_reasons:
                    incomplete_reasons.append(reason)
                if reason not in missing_info and not reason.startswith("missing_slot:"):
                    missing_info.append(reason)

    # Deterministic ranking & strict token budget packing
    facts_pool.sort(
        key=lambda tup: (
            tup[0],
            1 if tup[1].lifecycle == "current" else 0,
            1 if tup[1].capture_mode == "explicit" else 0,
            tup[1].updated_at,
        ),
        reverse=True,
    )

    budget = max(0, int(plan.token_budget))
    used_tokens = 0
    packed_prefs: List[RetrievedFact] = []
    packed_facts: List[RetrievedFact] = []
    packed_paths: List[RelationPath] = []
    packed_contacts: List[ContactRef] = []
    budget_truncated = False

    for pref in preferences:
        cost = _estimate_tokens(
            f"[{pref.memory_id} rev={pref.revision} | {pref.source_class} | {pref.source_time}] {pref.rendered_claim}"
        )
        if used_tokens + cost > budget:
            budget_truncated = True
            continue
        packed_prefs.append(pref)
        used_tokens += cost

    for prio, m, rendered, sclass in facts_pool:
        temporal = f" ({m.valid_from or ''}..{m.valid_to or ''})" if (m.valid_from or m.valid_to) else ""
        cost = _estimate_tokens(
            f"[{m.memory_id} rev={m.revision} | {m.lifecycle}{temporal} | {sclass} | {m.last_source_time}] {rendered}"
        )
        if used_tokens + cost > budget:
            budget_truncated = True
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

    for rp in relation_paths:
        cost = _estimate_tokens(rp.path_text)
        if used_tokens + cost > budget:
            budget_truncated = True
            break
        packed_paths.append(rp)
        used_tokens += cost

    for cref in contact_refs:
        cost = _estimate_tokens(
            f"[{cref.memory_id} rev={cref.revision}] {cref.subject_name} ({cref.predicate}): {cref.masked_value}"
        )
        if used_tokens + cost > budget:
            budget_truncated = True
            break
        packed_contacts.append(cref)
        used_tokens += cost

    if budget_truncated:
        missing_info.append("budget_exceeded: targeted retrieval recommended for remaining required context.")

    dep_ids = [(f.memory_id, f.revision) for f in packed_prefs + packed_facts] + [
        (c.memory_id, c.revision) for c in packed_contacts
    ]
    bundle = MemoryContextBundle(
        owner_id=principal.owner_id,
        workspace_id=principal.workspace_id,
        generation=scope_state.mutation_generation,
        deletion_generation=scope_state.deletion_generation,
        scope_generations=scope_generations,
        facts=packed_facts,
        preferences=packed_prefs,
        relation_paths=packed_paths,
        permitted_contact_refs=packed_contacts,
        conflicts=conflicts,
        missing_information=missing_info,
        freshness_requirements=freshness_reqs,
        retrieval_mode=mode,
        token_count=used_tokens,
        dependency_ids=list(dict.fromkeys(dep_ids)),
        degraded_search=degraded_search,
        traversal_incomplete=traversal_incomplete,
        incomplete_reasons=incomplete_reasons,
        resolved_slots=agg_resolved_slots,
        missing_slots=final_missing_slots,
        query_plan=plan,
        semantic_candidates=semantic_candidates,
        semantic_injected=bool(plan.semantic_mode == "hybrid" and semantic_candidates),
    )

    if (
        cache is not None
        and not semantic_requested
        and not conflicts
        and not missing_info
        and not traversal_incomplete
        and not incomplete_reasons
    ):
        cache.put(
            req,
            scope_state.mutation_generation,
            scope_state.deletion_generation,
            bundle,
            query_plan=plan,
            effective_workspaces=eff_workspaces,
            scope_generations=scope_generations,
            effective_mode=mode,
            policy_version=plan.policy_version,
            now_iso=now_iso,
            expires_at_iso=earliest_expires_iso,
        )

    if metrics is not None:
        metrics.routes_used[mode] = metrics.routes_used.get(mode, 0) + 1
        metrics.total_query_latency_ms += (time.perf_counter() - t0) * 1000.0
        metrics.last_bundle_tokens = used_tokens
        metrics.conflicts_detected += len(conflicts)

    return bundle
