"""Deterministic control operations: inspect, edit, forget, no-save, rules, and settings."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Dict, List, Optional, Set, Tuple

from .longterm.store import SQLiteMemoryStore, row_to_memory, row_to_rule, self_entity_id
from .models import (
    AmbiguousTargetError,
    ControlReceipt,
    ControlRequest,
    DeletionBarrierRecord,
    InspectItem,
    InspectRequest,
    LearningRuleRecord,
    MemoryPage,
    MemoryRecord,
    PolicyRejectedError,
    PrincipalScope,
    ProposedAssertion,
    ProposedForget,
    ProposedNote,
    Qualifiers,
    ScopeViolationError,
    StaleRevisionError,
    new_id,
)
from .policy import mask_contact_value, validate_proposed_assertion, validate_proposed_note
from .registry import PREDICATE_REGISTRY, canonical_predicate, compute_slot_key, qualifiers_to_json

_STOP_WORDS = {
    "the",
    "my",
    "that",
    "this",
    "all",
    "about",
    "her",
    "his",
    "their",
    "what",
    "told",
    "you",
    "remember",
    "forget",
    "delete",
    "remove",
    "please",
    "everything",
    "info",
    "information",
    "details",
}


def _receipt_from_stored(row: Dict[str, Any], kind: str) -> ControlReceipt:
    counts = row.get("counts") or {}
    return ControlReceipt(
        receipt_id=row["receipt_id"],
        operation_id=row["operation_id"],
        control_kind=kind,  # type: ignore[arg-type]
        status=row["status"],
        reply_text=f"Operation already applied ({row['status']}).",
        affected_ids=list(row.get("affected_ids") or []),
        deleted_count=int(counts.get("deleted", 0)),
        updated_count=int(counts.get("updated", 0)),
        reason_codes=list(row.get("reason_codes") or []),
        mutation_generation=int(row["mutation_generation"]),
        deletion_generation=int(row["deletion_generation"]),
        replayed_receipt=True,
    )


def _format_display_value(
    mem: MemoryRecord,
    entity_names: Dict[str, str],
    reveal: bool,
) -> Tuple[str, bool]:
    if mem.kind == "note":
        raw = mem.note_text or ""
        resolved = re.sub(
            r"\{\{?ent:([A-Za-z0-9_.:-]+)\}?\}",
            lambda m: entity_names.get(m.group(1), m.group(1)),
            raw,
        )
        return resolved, False
    if mem.predicate in {"contact.email", "contact.phone"}:
        val = mem.value_text or ""
        if reveal:
            return val, False
        return mask_contact_value(mem.predicate, val), True
    if mem.object_entity_id:
        return entity_names.get(mem.object_entity_id, mem.object_entity_id), False
    return mem.value_text or "", False


def inspect_memories(store: SQLiteMemoryStore, request: InspectRequest) -> MemoryPage:
    """Return owner- and workspace-scoped paginated inspection snapshot."""
    principal = request.principal
    if principal.is_guest or principal.temporary_session:
        return MemoryPage(
            owner_id=principal.owner_id,
            workspace_id=principal.workspace_id,
        )

    store.ensure_scope(principal.owner_id, principal.workspace_id)
    workspaces = principal.readable_workspaces()
    if not workspaces:
        workspaces = [principal.workspace_id]

    for ws in workspaces:
        if ws != principal.workspace_id:
            store.ensure_scope(principal.owner_id, ws)
        store.purge_or_transition_expired(principal.owner_id, ws, store.clock())

    scope_state = store.get_scope_state(principal.owner_id, principal.workspace_id)
    assert scope_state is not None

    # Only include personal scope if owner enabled it on current scope as well as principal.
    eff_workspaces = [principal.workspace_id]
    if (
        principal.include_personal_scope
        and scope_state.settings.include_personal_scope
        and principal.personal_workspace_id != principal.workspace_id
    ):
        eff_workspaces.append(principal.personal_workspace_id)

    offset = 0
    if request.cursor:
        try:
            offset = max(0, int(request.cursor.split(":")[-1]))
        except ValueError:
            offset = 0
    limit = max(1, min(200, int(request.limit)))

    items: List[InspectItem] = []
    all_rules: List[LearningRuleRecord] = []
    no_save_convs: List[str] = []

    with store.read_connection() as con:
        ws_ph = ", ".join("?" for _ in eff_workspaces)
        where_parts = [f"owner_id = ?", f"workspace_id IN ({ws_ph})"]
        params: List[Any] = [principal.owner_id, *eff_workspaces]
        if request.context_kind:
            where_parts.append("context_kind = ?")
            params.append(request.context_kind)
        if request.lifecycle:
            where_parts.append("lifecycle = ?")
            params.append(request.lifecycle)

        where_sql = " AND ".join(where_parts)
        total_count = int(
            con.execute(f"SELECT COUNT(*) FROM memories WHERE {where_sql};", params).fetchone()[0]
        )
        rows = con.execute(
            f"""
            SELECT * FROM memories
            WHERE {where_sql}
            ORDER BY updated_at DESC, memory_id ASC
            LIMIT ? OFFSET ?;
            """,
            [*params, limit, offset],
        ).fetchall()

        names_by_ws: Dict[str, Dict[str, str]] = {}
        for ws in eff_workspaces:
            names_by_ws[ws] = {
                eid: nm
                for eid, (nm, _) in store.load_entity_names_with_revs(con, principal.owner_id, ws).items()
            }

        for r in rows:
            mem = row_to_memory(r)
            ent_names = names_by_ws.get(mem.workspace_id, {})
            subj_name = (
                "You"
                if mem.subject_entity_id.endswith(":self")
                else ent_names.get(mem.subject_entity_id, mem.subject_entity_id)
            )
            reveal = bool(request.reveal_contact_id and request.reveal_contact_id == mem.memory_id)
            disp_val, is_masked = _format_display_value(mem, ent_names, reveal)
            prov_row = con.execute(
                """
                SELECT source_class FROM provenance
                WHERE owner_id = ? AND workspace_id = ? AND memory_id = ? AND memory_revision = ?
                ORDER BY ingress_seq DESC LIMIT 1;
                """,
                (mem.owner_id, mem.workspace_id, mem.memory_id, mem.revision),
            ).fetchone()
            items.append(
                InspectItem(
                    memory_id=mem.memory_id,
                    revision=mem.revision,
                    workspace_id=mem.workspace_id,
                    kind=mem.kind,
                    context_kind=mem.context_kind,
                    context_id=mem.context_id,
                    subject_entity_id=mem.subject_entity_id,
                    subject_name=subj_name,
                    predicate=mem.predicate,
                    display_value=disp_val,
                    qualifiers=json.loads(mem.qualifiers_json or "{}"),
                    lifecycle=mem.lifecycle,
                    history_reason=mem.history_reason,
                    valid_from=mem.valid_from,
                    valid_to=mem.valid_to,
                    temporal_precision=mem.temporal_precision,
                    capture_mode=mem.capture_mode,
                    evidence_kind=mem.evidence_kind,
                    use_scope=mem.use_scope,
                    index_policy=mem.index_policy,
                    is_contact_masked=is_masked,
                    source_class=prov_row["source_class"] if prov_row else "current_user_statement",
                    last_source_time=mem.last_source_time,
                    updated_at=mem.updated_at,
                    last_verified_at=mem.last_verified_at,
                )
            )

        rule_rows = con.execute(
            f"SELECT * FROM learning_rules WHERE owner_id = ? AND workspace_id IN ({ws_ph}) ORDER BY created_at;",
            [principal.owner_id, *eff_workspaces],
        ).fetchall()
        all_rules = [row_to_rule(rr) for rr in rule_rows]

        ctrl_rows = con.execute(
            f"""
            SELECT conversation_id FROM conversation_controls
            WHERE owner_id = ? AND workspace_id IN ({ws_ph}) AND no_save = 1
            ORDER BY conversation_id;
            """,
            [principal.owner_id, *eff_workspaces],
        ).fetchall()
        no_save_convs = [cr["conversation_id"] for cr in ctrl_rows]

    next_cursor = f"offset:{offset + len(items)}" if (offset + len(items)) < total_count else None
    return MemoryPage(
        owner_id=principal.owner_id,
        workspace_id=principal.workspace_id,
        items=items,
        learning_rules=all_rules,
        no_save_conversations=no_save_convs,
        settings=scope_state.settings,
        next_cursor=next_cursor,
        total_count=total_count,
        mutation_generation=scope_state.mutation_generation,
        deletion_generation=scope_state.deletion_generation,
    )


def reveal_contact_value(
    store: SQLiteMemoryStore, principal: PrincipalScope, memory_id: str
) -> str:
    """Explicit single-item contact reveal for the trusted management UI."""
    if principal.is_guest or principal.temporary_session:
        raise ScopeViolationError("Guests and temporary sessions cannot reveal contacts.")
    with store.read_connection() as con:
        row = con.execute(
            """
            SELECT value_text, predicate FROM memories
            WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?
              AND predicate IN ('contact.email', 'contact.phone');
            """,
            (principal.owner_id, principal.workspace_id, memory_id),
        ).fetchone()
        if row is None:
            raise ScopeViolationError(f"Contact memory {memory_id} not found in current scope.")
        return str(row["value_text"] or "")


def edit_memory_item(
    store: SQLiteMemoryStore,
    request: ControlRequest,
) -> ControlReceipt:
    """Edit an existing memory by ID + expected_revision with full policy & transaction checks."""
    principal = request.principal
    if principal.is_guest:
        raise ScopeViolationError("Guests cannot edit owner memories.")
    owner_id = principal.owner_id
    workspace_id = principal.workspace_id
    store.ensure_scope(owner_id, workspace_id)

    prior = store.find_receipt_by_operation(owner_id, workspace_id, request.operation_id)
    if prior is not None:
        return _receipt_from_stored(prior, "edit")

    if not request.memory_id:
        raise AmbiguousTargetError("memory_id is required for editing.")
    if request.expected_revision is None:
        raise StaleRevisionError("expected_revision is required for editing.")
    if request.new_value_text is None or not request.new_value_text.strip():
        raise PolicyRejectedError("New value cannot be empty.")

    now_iso = store.clock()
    receipt_id = new_id("rcpt")
    with store.write_transaction() as con:
        row = con.execute(
            "SELECT * FROM memories WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;",
            (owner_id, workspace_id, request.memory_id),
        ).fetchone()
        if row is None:
            raise ScopeViolationError(f"Memory {request.memory_id} does not exist in this scope.")
        mem = row_to_memory(row)
        if mem.revision != request.expected_revision:
            raise StaleRevisionError(
                f"Revision mismatch for {mem.memory_id}: expected {request.expected_revision}, current is {mem.revision}."
            )

        subj_row = con.execute(
            "SELECT entity_type FROM entities WHERE owner_id = ? AND workspace_id = ? AND entity_id = ?;",
            (owner_id, workspace_id, mem.subject_entity_id),
        ).fetchone()
        subj_type = subj_row["entity_type"] if subj_row else "other"

        new_quals = request.qualifiers or Qualifiers.model_validate(json.loads(mem.qualifiers_json or "{}"))
        if mem.kind == "note":
            cand_note = ProposedNote(
                subject_ref=mem.subject_entity_id,
                context_kind=mem.context_kind,
                note_text=request.new_value_text.strip(),
                capture_mode="explicit",
                retention_intent=mem.retention_intent,
                evidence_kind=mem.evidence_kind,
            )
            ok, err_code = validate_proposed_note(cand_note)
            if not ok:
                raise PolicyRejectedError(err_code or "note_validation_rejected")
            norm_val = request.new_value_text.strip()
            new_slot = mem.slot_key
        else:
            assert mem.predicate is not None
            new_obj_id = mem.object_entity_id
            if mem.value_type == "entity_ref":
                target_name = request.new_value_text.strip()
                spec = PREDICATE_REGISTRY.get(mem.predicate)
                allowed_objs = spec.allowed_objects if (spec and spec.allowed_objects) else ("person",)
                ent_type_rows = con.execute(
                    "SELECT entity_id, entity_type FROM entities WHERE owner_id = ? AND workspace_id = ?;",
                    (owner_id, workspace_id),
                ).fetchall()
                ent_types = {r["entity_id"]: r["entity_type"] for r in ent_type_rows}
                names_map = store.load_entity_names_with_revs(con, owner_id, workspace_id)
                matched_ent = None
                for eid, (ename, _) in names_map.items():
                    if ename.strip().lower() == target_name.lower() and ent_types.get(eid) in allowed_objs:
                        matched_ent = eid
                        break
                if matched_ent is None:
                    matched_ent = new_id("ent")
                    new_ent_type = allowed_objs[0]
                    con.execute(
                        """
                        INSERT INTO entities (
                            owner_id, workspace_id, entity_id, entity_type, context_kind, context_id, is_self, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 0, ?);
                        """,
                        (owner_id, workspace_id, matched_ent, new_ent_type, mem.context_kind, mem.context_id, now_iso),
                    )
                    name_mid = new_id("mem")
                    name_slot, _ = compute_slot_key(mem.context_id, matched_ent, "person.name", Qualifiers())
                    con.execute(
                        """
                        INSERT INTO memories (
                            owner_id, workspace_id, memory_id, revision, kind, subject_entity_id,
                            context_kind, context_id, slot_key, is_single_valued, predicate,
                            value_type, value_text, object_entity_id, note_text, qualifiers_json,
                            lifecycle, history_reason, valid_from, valid_to, temporal_precision,
                            expires_at, capture_mode, retention_intent, evidence_kind, use_scope,
                            index_policy, last_source_event_id, last_source_conv_id, last_source_msg_pos,
                            last_source_time, created_at, updated_at, last_verified_at
                        ) VALUES (?, ?, ?, 1, 'assertion', ?, ?, ?, ?, 1, 'person.name',
                            'text', ?, NULL, NULL, '{}', 'current', NULL, NULL, NULL, 'unknown',
                            NULL, 'explicit', 'keep', 'self_report', 'topic_bound',
                            'normal', ?, ?, ?, ?, ?, ?, NULL);
                        """,
                        (
                            owner_id,
                            workspace_id,
                            name_mid,
                            matched_ent,
                            mem.context_kind,
                            mem.context_id,
                            name_slot,
                            target_name,
                            request.source_event_id,
                            request.conversation_id,
                            request.message_pos,
                            request.source_time,
                            now_iso,
                            now_iso,
                        ),
                    )
                    matched_type = new_ent_type
                else:
                    matched_type = ent_types.get(matched_ent, allowed_objs[0])
                new_obj_id = matched_ent
                cand_assert = ProposedAssertion(
                    subject_ref=mem.subject_entity_id,
                    context_kind=mem.context_kind,
                    predicate=mem.predicate,
                    object_ref=new_obj_id,
                    qualifiers=new_quals,
                    capture_mode="explicit",
                    retention_intent=mem.retention_intent,
                    evidence_kind=mem.evidence_kind,
                    change_intent="correction",
                )
                ok, norm_val, err_code = validate_proposed_assertion(cand_assert, subj_type, matched_type)
                if not ok:
                    raise PolicyRejectedError(err_code or "validation_rejected")
                norm_val = None
            else:
                cand_assert = ProposedAssertion(
                    subject_ref=mem.subject_entity_id,
                    context_kind=mem.context_kind,
                    predicate=mem.predicate,
                    value_text=request.new_value_text.strip(),
                    qualifiers=new_quals,
                    capture_mode="explicit",
                    retention_intent=mem.retention_intent,
                    evidence_kind=mem.evidence_kind,
                    change_intent="correction",
                )
                ok, norm_val, err_code = validate_proposed_assertion(cand_assert, subj_type, None)
                if not ok or norm_val is None:
                    raise PolicyRejectedError(err_code or "validation_rejected")
            new_slot, _ = compute_slot_key(
                mem.context_id,
                mem.subject_entity_id,
                mem.predicate,
                new_quals,
                object_entity_id=new_obj_id,
                value_text=norm_val,
            )

        new_rev = mem.revision + 1
        qual_json = qualifiers_to_json(new_quals)
        if mem.kind == "note":
            con.execute(
                """
                UPDATE memories
                SET revision = ?, note_text = ?, lifecycle = 'current', history_reason = NULL,
                    updated_at = ?, last_source_event_id = ?, last_source_conv_id = ?, last_source_msg_pos = ?, last_source_time = ?
                WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;
                """,
                (
                    new_rev,
                    norm_val,
                    now_iso,
                    request.source_event_id,
                    request.conversation_id,
                    request.message_pos,
                    request.source_time,
                    owner_id,
                    workspace_id,
                    mem.memory_id,
                ),
            )
        else:
            con.execute(
                """
                UPDATE memories
                SET revision = ?, value_text = ?, object_entity_id = ?, slot_key = ?, qualifiers_json = ?,
                    lifecycle = 'current', history_reason = NULL, updated_at = ?,
                    last_verified_at = ?, last_source_event_id = ?, last_source_conv_id = ?, last_source_msg_pos = ?, last_source_time = ?
                WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;
                """,
                (
                    new_rev,
                    norm_val,
                    new_obj_id,
                    new_slot,
                    qual_json,
                    now_iso,
                    now_iso if mem.predicate in {"contact.email", "contact.phone"} else mem.last_verified_at,
                    request.source_event_id,
                    request.conversation_id,
                    request.message_pos,
                    request.source_time,
                    owner_id,
                    workspace_id,
                    mem.memory_id,
                ),
            )

        scope_state = store._get_scope_state_in_tx(con, owner_id, workspace_id)
        assert scope_state is not None
        ingress_seq = scope_state.ingress_sequence + 1
        con.execute(
            "DELETE FROM provenance WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;",
            (owner_id, workspace_id, mem.memory_id),
        )
        con.execute(
            """
            INSERT INTO provenance (
                owner_id, workspace_id, memory_id, memory_revision, support_kind,
                source_event_id, conversation_id, message_pos, ingress_seq, source_time, source_class
            )
            VALUES (?, ?, ?, ?, 'value', ?, ?, ?, ?, ?, 'current_user_statement');
            """,
            (
                owner_id,
                workspace_id,
                mem.memory_id,
                new_rev,
                request.source_event_id,
                request.conversation_id,
                request.message_pos,
                ingress_seq,
                request.source_time,
            ),
        )

        # Invalidate notes dependent on edited assertion unless only person.name changed.
        deleted_dep_notes: List[str] = []
        sync_ids: Set[str] = {mem.memory_id}
        if mem.predicate != "person.name":
            dep_rows = con.execute(
                """
                SELECT dependent_memory_id FROM memory_dependencies
                WHERE owner_id = ? AND workspace_id = ? AND required_memory_id = ?;
                """,
                (owner_id, workspace_id, mem.memory_id),
            ).fetchall()
            if dep_rows:
                seed_del = {r["dependent_memory_id"] for r in dep_rows}
                del_mems, del_ents = store.expand_deletion_closure(
                    con, owner_id, workspace_id, seed_del, set(), set()
                )
                store.delete_closed_targets(con, owner_id, workspace_id, del_mems, del_ents, set())
                deleted_dep_notes = sorted(del_mems)
        else:
            for r in con.execute(
                """
                SELECT DISTINCT memory_id FROM note_entity_refs
                WHERE owner_id = ? AND workspace_id = ? AND entity_id = ?;
                """,
                (owner_id, workspace_id, mem.subject_entity_id),
            ).fetchall():
                sync_ids.add(r["memory_id"])
            for r in con.execute(
                """
                SELECT memory_id FROM memories
                WHERE owner_id = ? AND workspace_id = ?
                  AND (subject_entity_id = ? OR object_entity_id = ? OR qualifiers_json LIKE ?);
                """,
                (
                    owner_id,
                    workspace_id,
                    mem.subject_entity_id,
                    mem.subject_entity_id,
                    f'%"{mem.subject_entity_id}"%',
                ),
            ).fetchall():
                sync_ids.add(r["memory_id"])
                sync_ids.add(r["memory_id"])

        store.sync_memories_search(con, owner_id, workspace_id, sync_ids, now_iso)
        mut_gen = scope_state.mutation_generation + 1
        del_gen = scope_state.deletion_generation + (1 if deleted_dep_notes else 0)
        con.execute(
            """
            UPDATE memory_scopes
            SET mutation_generation = ?, deletion_generation = ?, ingress_sequence = ?, updated_at = ?
            WHERE owner_id = ? AND workspace_id = ?;
            """,
            (mut_gen, del_gen, ingress_seq, now_iso, owner_id, workspace_id),
        )
        store.record_receipt_in_tx(
            con,
            owner_id=owner_id,
            workspace_id=workspace_id,
            receipt_id=receipt_id,
            operation_id=request.operation_id,
            source_event_id=request.source_event_id,
            operation_kind="edit",
            status="committed",
            affected_ids=[mem.memory_id, *deleted_dep_notes],
            counts={"updated": 1, "deleted": len(deleted_dep_notes)},
            reason_codes=[],
            mutation_generation=mut_gen,
            deletion_generation=del_gen,
            created_at=now_iso,
        )
        return ControlReceipt(
            receipt_id=receipt_id,
            operation_id=request.operation_id,
            control_kind="edit",
            status="committed",
            reply_text=f"Updated memory {mem.memory_id} to revision {new_rev}.",
            affected_ids=[mem.memory_id, *deleted_dep_notes],
            updated_count=1,
            deleted_count=len(deleted_dep_notes),
            mutation_generation=mut_gen,
            deletion_generation=del_gen,
            invalidate_bundle_cache=True,
            invalidate_dependent_steps=True,
        )


def _extract_topic_tokens(selector: ProposedForget) -> Set[str]:
    raw_parts = [
        selector.target_description,
        *selector.target_entity_names,
        *selector.target_predicates,
    ]
    tokens: Set[str] = set()
    for part in raw_parts:
        for tok in re.findall(r"[a-z0-9_.]+", (part or "").lower()):
            if len(tok) >= 3 and tok not in _STOP_WORDS:
                tokens.add(tok)
    return tokens


def forget_memories(store: SQLiteMemoryStore, request: ControlRequest) -> ControlReceipt:
    """Execute targeted deletion with dependency closure, barriers, and idempotent receipt."""
    principal = request.principal
    if principal.is_guest:
        raise ScopeViolationError("Guests cannot forget owner memories.")
    owner_id = principal.owner_id
    workspace_id = principal.workspace_id
    store.ensure_scope(owner_id, workspace_id)

    prior = store.find_receipt_by_operation(owner_id, workspace_id, request.operation_id)
    if prior is not None:
        return _receipt_from_stored(prior, "forget")

    selector = request.forget_selector or ProposedForget(
        scope_kind="item" if request.memory_id else "ambiguous",
        target_memory_ids=[request.memory_id] if request.memory_id else [],
        target_description=request.user_text or "",
        is_ambiguous=not bool(request.memory_id),
    )

    if selector.is_ambiguous or selector.scope_kind == "ambiguous":
        q = selector.clarification_question or "What specifically would you like me to forget?"
        return ControlReceipt(
            receipt_id=new_id("rcpt"),
            operation_id=request.operation_id,
            control_kind="forget",
            status="clarification_required",
            reply_text=q,
            clarifications=[q],
        )

    if selector.scope_kind == "full_scope" and not selector.explicit_broad_confirm:
        q = "Deleting all memories in this workspace will remove everything saved here. Please confirm full wipe."
        return ControlReceipt(
            receipt_id=new_id("rcpt"),
            operation_id=request.operation_id,
            control_kind="forget",
            status="clarification_required",
            reply_text=q,
            clarifications=[q],
        )

    now_iso = store.clock()
    receipt_id = new_id("rcpt")
    own_self = self_entity_id(owner_id, workspace_id)

    with store.write_transaction() as con:
        scope_state = store._get_scope_state_in_tx(con, owner_id, workspace_id)
        assert scope_state is not None

        mem_rows = con.execute(
            "SELECT * FROM memories WHERE owner_id = ? AND workspace_id = ?;",
            (owner_id, workspace_id),
        ).fetchall()
        all_mems = [row_to_memory(r) for r in mem_rows]
        mems_by_id = {m.memory_id: m for m in all_mems}
        ent_names = {
            eid: nm for eid, (nm, _) in store.load_entity_names_with_revs(con, owner_id, workspace_id).items()
        }
        alias_rows = con.execute(
            """
            SELECT subject_entity_id, value_text FROM memories
            WHERE owner_id = ? AND workspace_id = ? AND predicate = 'person.alias' AND lifecycle = 'current';
            """,
            (owner_id, workspace_id),
        ).fetchall()
        ent_aliases: Dict[str, Set[str]] = {}
        for ar in alias_rows:
            if ar["value_text"]:
                ent_aliases.setdefault(ar["subject_entity_id"], set()).add(ar["value_text"].lower())

        seed_mems: Set[str] = set()
        seed_ents: Set[str] = set()
        target_preds = {canonical_predicate(p) or p for p in selector.target_predicates if p}
        target_names_low = {n.strip().lower() for n in selector.target_entity_names if n.strip()}
        topic_tokens = _extract_topic_tokens(selector)

        # Match entity IDs by requested names/aliases (excluding self)
        matched_ent_ids: Set[str] = set()
        for eid, ename in ent_names.items():
            if eid == own_self:
                continue
            if ename.lower() in target_names_low or any(
                a in target_names_low for a in ent_aliases.get(eid, set())
            ):
                matched_ent_ids.add(eid)

        if selector.scope_kind == "full_scope":
            seed_mems.update(mems_by_id.keys())
            for r in con.execute(
                "SELECT entity_id FROM entities WHERE owner_id = ? AND workspace_id = ? AND is_self = 0;",
                (owner_id, workspace_id),
            ).fetchall():
                seed_ents.add(r["entity_id"])
        elif selector.scope_kind == "item":
            for mid in selector.target_memory_ids:
                clean = mid.split("@", 1)[0].strip()
                if clean in mems_by_id:
                    m = mems_by_id[clean]
                    # Reject unrelated model-suggested IDs if caller also gave target tokens/predicates.
                    if target_preds and m.predicate not in target_preds:
                        continue
                    seed_mems.add(clean)
        elif selector.scope_kind == "entity":
            if len(matched_ent_ids) > 1 and len(target_names_low) == 1:
                # Multiple distinct people with the exact same name unless disambiguated
                raise AmbiguousTargetError(
                    "Multiple people match that name; please clarify which one to forget."
                )
            seed_ents.update(matched_ent_ids)
        elif selector.scope_kind == "predicate":
            # Narrow deletion (e.g. "forget her email"): target ONLY the requested predicate(s), NOT the whole entity!
            for m in all_mems:
                if m.predicate in target_preds:
                    if matched_ent_ids:
                        if m.subject_entity_id in matched_ent_ids or m.object_entity_id in matched_ent_ids:
                            seed_mems.add(m.memory_id)
                    else:
                        seed_mems.add(m.memory_id)
            for mid in selector.target_memory_ids:
                clean = mid.split("@", 1)[0].strip()
                m = mems_by_id.get(clean)
                if m and (not target_preds or m.predicate in target_preds):
                    seed_mems.add(clean)
        elif selector.scope_kind == "conversation":
            conv_id = selector.target_description or request.conversation_id
            for r in con.execute(
                """
                SELECT DISTINCT memory_id FROM provenance
                WHERE owner_id = ? AND workspace_id = ? AND conversation_id = ?;
                """,
                (owner_id, workspace_id, conv_id),
            ).fetchall():
                seed_mems.add(r["memory_id"])
        elif selector.scope_kind == "historical_only":
            for m in all_mems:
                if m.lifecycle != "historical":
                    continue
                if target_preds and m.predicate not in target_preds:
                    continue
                if matched_ent_ids and m.subject_entity_id not in matched_ent_ids and m.object_entity_id not in matched_ent_ids:
                    continue
                if topic_tokens:
                    blob = " ".join(x for x in (m.predicate, m.value_text, m.note_text) if x).lower()
                    if not any(t in blob for t in topic_tokens):
                        continue
                seed_mems.add(m.memory_id)
        else:
            # Topic deletion: require meaningful match on entity, predicate, or topic tokens; reject unrelated IDs.
            for m in all_mems:
                subj_name = ent_names.get(m.subject_entity_id, "").lower()
                obj_name = ent_names.get(m.object_entity_id or "", "").lower()
                blob = " ".join(
                    x for x in (m.predicate, m.value_text, m.note_text, subj_name, obj_name, m.context_id) if x
                ).lower()
                if target_preds and m.predicate in target_preds:
                    if not matched_ent_ids or m.subject_entity_id in matched_ent_ids or m.object_entity_id in matched_ent_ids:
                        seed_mems.add(m.memory_id)
                        continue
                if matched_ent_ids and (m.subject_entity_id in matched_ent_ids or m.object_entity_id in matched_ent_ids):
                    if not target_preds:
                        seed_mems.add(m.memory_id)
                        continue
                if topic_tokens and all(t in blob for t in topic_tokens):
                    seed_mems.add(m.memory_id)
                elif topic_tokens and any(
                    re.search(rf"\b{re.escape(t)}\b", blob) for t in topic_tokens
                ):
                    seed_mems.add(m.memory_id)
            for mid in selector.target_memory_ids:
                clean = mid.split("@", 1)[0].strip()
                m = mems_by_id.get(clean)
                if m is None:
                    continue
                subj_name = ent_names.get(m.subject_entity_id, "").lower()
                obj_name = ent_names.get(m.object_entity_id or "", "").lower()
                blob = " ".join(
                    x for x in (m.predicate, m.value_text, m.note_text, subj_name, obj_name) if x
                ).lower()
                if (target_preds and m.predicate in target_preds) or (
                    topic_tokens and any(t in blob for t in topic_tokens)
                ):
                    seed_mems.add(clean)

        if selector.include_history and selector.scope_kind not in {"historical_only", "item", "full_scope", "entity"}:
            matched_slots = {mems_by_id[mid].slot_key for mid in seed_mems if mid in mems_by_id}
            for m in all_mems:
                if m.slot_key in matched_slots:
                    seed_mems.add(m.memory_id)

        if not selector.include_history and selector.scope_kind != "historical_only":
            seed_mems = {
                mid for mid in seed_mems if mid in mems_by_id and mems_by_id[mid].lifecycle != "historical"
            }

        del_mems, del_ents = store.expand_deletion_closure(
            con, owner_id, workspace_id, seed_mems, seed_ents, set()
        )
        deleted_source_times = [
            mems_by_id[mid].last_source_time for mid in del_mems if mid in mems_by_id
        ]
        deleted_entities = store.delete_closed_targets(
            con, owner_id, workspace_id, del_mems, del_ents, set()
        )
        deleted_procedure_ids = store.delete_procedures_in_tx(
            con,
            owner_id,
            workspace_id,
            all_records=selector.scope_kind == "full_scope",
        )

        ingress_seq = scope_state.ingress_sequence + 1
        deleted_sorted = sorted(del_mems)
        if not deleted_sorted and not deleted_entities and not deleted_procedure_ids:
            store.record_receipt_in_tx(
                con,
                owner_id=owner_id,
                workspace_id=workspace_id,
                receipt_id=receipt_id,
                operation_id=request.operation_id,
                source_event_id=request.source_event_id,
                operation_kind="forget",
                status="noop",
                affected_ids=[],
                counts={"deleted": 0, "deleted_procedures": 0},
                reason_codes=["no_matching_memories"],
                mutation_generation=scope_state.mutation_generation,
                deletion_generation=scope_state.deletion_generation,
                created_at=now_iso,
            )
            return ControlReceipt(
                receipt_id=receipt_id,
                operation_id=request.operation_id,
                control_kind="forget",
                status="noop",
                reply_text="No matching saved memories were found to forget.",
                deleted_count=0,
                reason_codes=["no_matching_memories"],
                mutation_generation=scope_state.mutation_generation,
                deletion_generation=scope_state.deletion_generation,
            )

        mut_gen = scope_state.mutation_generation + 1
        del_gen = scope_state.deletion_generation + 1
        cutoff_seq = scope_state.deletion_cutoff_seq + 1
        max_deleted_src_time = max(deleted_source_times) if deleted_source_times else None
        new_cutoff_time = scope_state.deletion_cutoff_source_time
        if max_deleted_src_time and (not new_cutoff_time or max_deleted_src_time > new_cutoff_time):
            new_cutoff_time = max_deleted_src_time

        con.execute(
            """
            UPDATE memory_scopes
            SET mutation_generation = ?, deletion_generation = ?, ingress_sequence = ?,
                deletion_cutoff_seq = ?, deletion_cutoff_source_time = ?, updated_at = ?
            WHERE owner_id = ? AND workspace_id = ?;
            """,
            (mut_gen, del_gen, ingress_seq, cutoff_seq, new_cutoff_time, now_iso, owner_id, workspace_id),
        )

        # Record content-free deletion barriers (no forgotten strings!)
        barrier_kind = (
            "full_scope"
            if selector.scope_kind == "full_scope"
            else ("conversation" if selector.scope_kind == "conversation" else selector.scope_kind)
        )
        if barrier_kind not in {"item", "entity", "topic", "predicate", "conversation", "full_scope"}:
            barrier_kind = "topic"
        barrier = DeletionBarrierRecord(
            owner_id=owner_id,
            workspace_id=workspace_id,
            barrier_id=new_id("bar"),
            selector_kind=barrier_kind,  # type: ignore[arg-type]
            target_memory_id=deleted_sorted[0] if barrier_kind == "item" and deleted_sorted else None,
            target_entity_id=deleted_entities[0] if barrier_kind == "entity" and deleted_entities else None,
            target_predicate=next(iter(target_preds), None) if barrier_kind == "predicate" else None,
            target_conversation_id=(selector.target_description or request.conversation_id)
            if barrier_kind == "conversation"
            else None,
            cutoff_generation=del_gen,
            cutoff_ingress_seq=ingress_seq,
            cutoff_source_time=new_cutoff_time if barrier_kind in {"topic", "full_scope", "entity"} else None,
            created_at=now_iso,
        )
        con.execute(
            """
            INSERT INTO deletion_barriers (
                owner_id, workspace_id, barrier_id, selector_kind,
                target_memory_id, target_entity_id, target_predicate, target_conversation_id,
                cutoff_generation, cutoff_ingress_seq, cutoff_source_time, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                barrier.owner_id,
                barrier.workspace_id,
                barrier.barrier_id,
                barrier.selector_kind,
                barrier.target_memory_id,
                barrier.target_entity_id,
                barrier.target_predicate,
                barrier.target_conversation_id,
                barrier.cutoff_generation,
                barrier.cutoff_ingress_seq,
                barrier.cutoff_source_time,
                barrier.created_at,
            ),
        )

        store.record_receipt_in_tx(
            con,
            owner_id=owner_id,
            workspace_id=workspace_id,
            receipt_id=receipt_id,
            operation_id=request.operation_id,
            source_event_id=request.source_event_id,
            operation_kind="forget",
            status="committed",
            affected_ids=[*deleted_sorted, *deleted_procedure_ids],
            counts={
                "deleted": len(deleted_sorted),
                "deleted_entities": len(deleted_entities),
                "deleted_procedures": len(deleted_procedure_ids),
            },
            reason_codes=[],
            mutation_generation=mut_gen,
            deletion_generation=del_gen,
            created_at=now_iso,
        )

    store.checkpoint_wal()
    return ControlReceipt(
        receipt_id=receipt_id,
        operation_id=request.operation_id,
        control_kind="forget",
        status="committed",
        reply_text=(
            f"Forgot {len(deleted_sorted)} memory record(s). "
            "Previously produced drafts or external outputs are not automatically deleted."
        ),
        affected_ids=[*deleted_sorted, *deleted_procedure_ids],
        deleted_count=len(deleted_sorted) + len(deleted_procedure_ids),
        limitations=[
            "Already-delivered replies, user-requested draft artifacts, and external systems cannot be retroactively recalled by local deletion."
        ],
        mutation_generation=mut_gen,
        deletion_generation=del_gen,
        invalidate_bundle_cache=True,
        invalidate_dependent_steps=True,
    )


def apply_no_save(
    store: SQLiteMemoryStore,
    request: ControlRequest,
    *,
    one_turn_only: bool = False,
) -> ControlReceipt:
    """Enable conversation no-save, retract provenance, and safely handle transition reversions."""
    principal = request.principal
    if principal.is_guest:
        raise ScopeViolationError("Guests cannot modify owner conversation controls.")
    owner_id = principal.owner_id
    workspace_id = principal.workspace_id
    store.ensure_scope(owner_id, workspace_id)

    prior = store.find_receipt_by_operation(owner_id, workspace_id, request.operation_id)
    if prior is not None:
        return _receipt_from_stored(prior, request.control_kind)

    now_iso = store.clock()
    receipt_id = new_id("rcpt")
    conv_id = request.conversation_id

    with store.write_transaction() as con:
        scope_state = store._get_scope_state_in_tx(con, owner_id, workspace_id)
        assert scope_state is not None

        con.execute(
            """
            INSERT INTO conversation_controls (
                owner_id, workspace_id, conversation_id, no_save, one_turn_no_save, no_save_set_at, cutoff_seq
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(owner_id, workspace_id, conversation_id) DO UPDATE SET
                no_save = CASE WHEN excluded.no_save = 1 THEN 1 ELSE conversation_controls.no_save END,
                one_turn_no_save = excluded.one_turn_no_save,
                no_save_set_at = COALESCE(conversation_controls.no_save_set_at, excluded.no_save_set_at);
            """,
            (
                owner_id,
                workspace_id,
                conv_id,
                0 if one_turn_only else 1,
                1 if one_turn_only else 0,
                now_iso,
                scope_state.ingress_sequence,
            ),
        )

        # If one-turn only, do not retract prior turns of the conversation.
        if one_turn_only:
            store.record_receipt_in_tx(
                con,
                owner_id=owner_id,
                workspace_id=workspace_id,
                receipt_id=receipt_id,
                operation_id=request.operation_id,
                source_event_id=request.source_event_id,
                operation_kind="one_turn_no_save",
                status="committed",
                affected_ids=[],
                counts={"deleted": 0},
                reason_codes=[],
                mutation_generation=scope_state.mutation_generation,
                deletion_generation=scope_state.deletion_generation,
                created_at=now_iso,
            )
            return ControlReceipt(
                receipt_id=receipt_id,
                operation_id=request.operation_id,
                control_kind="one_turn_no_save",
                status="committed",
                reply_text="This turn will not be saved to memory.",
                no_save_active=True,
                mutation_generation=scope_state.mutation_generation,
                deletion_generation=scope_state.deletion_generation,
                invalidate_bundle_cache=True,
            )

        # Full conversation no-save: retract all provenance from this conversation.
        deleted_procedure_ids = store.delete_procedures_in_tx(
            con, owner_id, workspace_id, conversation_id=conv_id
        )
        retracted = con.execute(
            """
            SELECT DISTINCT memory_id FROM provenance
            WHERE owner_id = ? AND workspace_id = ? AND conversation_id = ?;
            """,
            (owner_id, workspace_id, conv_id),
        ).fetchall()
        touched_ids = {r["memory_id"] for r in retracted}

        con.execute(
            "DELETE FROM provenance WHERE owner_id = ? AND workspace_id = ? AND conversation_id = ?;",
            (owner_id, workspace_id, conv_id),
        )

        mem_rows = con.execute(
            "SELECT * FROM memories WHERE owner_id = ? AND workspace_id = ?;",
            (owner_id, workspace_id),
        ).fetchall()
        mems_by_id = {r["memory_id"]: row_to_memory(r) for r in mem_rows}

        prov_rows = con.execute(
            "SELECT memory_id, memory_revision, support_kind FROM provenance WHERE owner_id = ? AND workspace_id = ?;",
            (owner_id, workspace_id),
        ).fetchall()
        val_revs: Dict[str, Set[int]] = {}
        trans_revs: Dict[str, Set[int]] = {}
        for pr in prov_rows:
            mid = pr["memory_id"]
            rev = int(pr["memory_revision"])
            if pr["support_kind"] == "value":
                val_revs.setdefault(mid, set()).add(rev)
            else:
                trans_revs.setdefault(mid, set()).add(rev)

        purge_ids: Set[str] = set()
        revert_candidates: List[Tuple[MemoryRecord, int]] = []
        incomplete_rollback_slots: List[str] = []

        for mid, mem in mems_by_id.items():
            v_revs = val_revs.get(mid, set())
            t_revs = trans_revs.get(mid, set())
            if not v_revs:
                if mid in touched_ids or mem.last_source_conv_id == conv_id:
                    purge_ids.add(mid)
                continue
            if mem.lifecycle in {"current", "conflicted"}:
                if mem.revision not in v_revs:
                    # Prior value was already purged in an in-place replacement; cannot reconstruct from hidden archive!
                    purge_ids.add(mid)
                    incomplete_rollback_slots.append(mem.predicate or mid)
            else:
                if mem.revision not in v_revs and mem.revision not in t_revs:
                    revert_candidates.append((mem, max(v_revs)))

        occupied_current = {
            m.slot_key
            for mid, m in mems_by_id.items()
            if mid not in purge_ids and m.lifecycle == "current" and m.is_single_valued
        }
        reverts: List[Tuple[MemoryRecord, int]] = []
        for mem, restored_rev in revert_candidates:
            if mem.is_single_valued and mem.slot_key in occupied_current:
                purge_ids.add(mem.memory_id)
                incomplete_rollback_slots.append(mem.predicate or mem.memory_id)
                continue
            if mem.is_single_valued:
                occupied_current.add(mem.slot_key)
            reverts.append((mem, restored_rev))

        del_mems, del_ents = store.expand_deletion_closure(
            con, owner_id, workspace_id, purge_ids, set(), set()
        )
        if del_mems or del_ents:
            store.delete_closed_targets(con, owner_id, workspace_id, del_mems, del_ents, set())

        sync_ids: Set[str] = set()
        for mem, restored_rev in reverts:
            if mem.memory_id in del_mems:
                continue
            con.execute(
                """
                UPDATE memories
                SET revision = ?, lifecycle = 'current', valid_to = NULL, history_reason = NULL, updated_at = ?
                WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;
                """,
                (restored_rev, now_iso, owner_id, workspace_id, mem.memory_id),
            )
            con.execute(
                """
                UPDATE memory_dependencies
                SET required_revision = ?
                WHERE owner_id = ? AND workspace_id = ? AND required_memory_id = ?;
                """,
                (restored_rev, owner_id, workspace_id, mem.memory_id),
            )
            sync_ids.add(mem.memory_id)
            for dr in con.execute(
                """
                SELECT dependent_memory_id FROM memory_dependencies
                WHERE owner_id = ? AND workspace_id = ? AND required_memory_id = ?;
                """,
                (owner_id, workspace_id, mem.memory_id),
            ).fetchall():
                if dr["dependent_memory_id"] not in del_mems:
                    sync_ids.add(dr["dependent_memory_id"])

        if sync_ids:
            store.sync_memories_search(con, owner_id, workspace_id, sync_ids, now_iso)

        mut_gen = scope_state.mutation_generation + 1
        del_gen = scope_state.deletion_generation + (1 if del_mems else 0)
        ingress_seq = scope_state.ingress_sequence + 1
        con.execute(
            """
            UPDATE memory_scopes
            SET mutation_generation = ?, deletion_generation = ?, ingress_sequence = ?, updated_at = ?
            WHERE owner_id = ? AND workspace_id = ?;
            """,
            (mut_gen, del_gen, ingress_seq, now_iso, owner_id, workspace_id),
        )
        limitations = [
            "User-requested draft outputs and already-sent model requests cannot be recalled locally."
        ]
        if incomplete_rollback_slots:
            limitations.append(
                "Prior replaced values were already purged and could not be reconstructed for: "
                + ", ".join(sorted(set(incomplete_rollback_slots)))
            )

        deleted_sorted = sorted(del_mems)
        store.record_receipt_in_tx(
            con,
            owner_id=owner_id,
            workspace_id=workspace_id,
            receipt_id=receipt_id,
            operation_id=request.operation_id,
            source_event_id=request.source_event_id,
            operation_kind="no_save",
            status="committed",
            affected_ids=[*deleted_sorted, *deleted_procedure_ids],
            counts={
                "deleted": len(deleted_sorted),
                "reverted": len(reverts),
                "deleted_procedures": len(deleted_procedure_ids),
            },
            reason_codes=["incomplete_rollback"] if incomplete_rollback_slots else [],
            mutation_generation=mut_gen,
            deletion_generation=del_gen,
            created_at=now_iso,
        )

    store.checkpoint_wal()
    return ControlReceipt(
        receipt_id=receipt_id,
        operation_id=request.operation_id,
        control_kind="no_save",
        status="committed",
        reply_text=(
            "This conversation is marked no-save and its memory contributions were retracted."
            + (" Some previously purged values could not be reconstructed." if incomplete_rollback_slots else "")
        ),
        affected_ids=[*deleted_sorted, *deleted_procedure_ids],
        deleted_count=len(deleted_sorted) + len(deleted_procedure_ids),
        updated_count=len(reverts),
        reason_codes=["incomplete_rollback"] if incomplete_rollback_slots else [],
        limitations=limitations,
        no_save_active=True,
        mutation_generation=mut_gen,
        deletion_generation=del_gen,
        invalidate_bundle_cache=True,
        invalidate_dependent_steps=True,
        tainted_conversation_id=conv_id,
    )


def manage_learning_rule(
    store: SQLiteMemoryStore, request: ControlRequest
) -> ControlReceipt:
    """Create or remove an explicit future learning rule."""
    principal = request.principal
    if principal.is_guest:
        raise ScopeViolationError("Guests cannot alter learning rules.")
    owner_id = principal.owner_id
    workspace_id = principal.workspace_id
    store.ensure_scope(owner_id, workspace_id)

    prior = store.find_receipt_by_operation(owner_id, workspace_id, request.operation_id)
    if prior is not None:
        return _receipt_from_stored(prior, request.control_kind)

    req_rule = request.learning_rule
    if req_rule is None:
        raise AmbiguousTargetError("learning_rule payload is required.")
    if req_rule.action == "clarify":
        q = "Please clarify what specific predicate, person, or topic should never be remembered."
        return ControlReceipt(
            receipt_id=new_id("rcpt"),
            operation_id=request.operation_id,
            control_kind=request.control_kind,
            status="clarification_required",
            reply_text=q,
            clarifications=[q],
        )

    now_iso = store.clock()
    receipt_id = new_id("rcpt")
    rules_changed: List[str] = []

    with store.write_transaction() as con:
        scope_state = store._get_scope_state_in_tx(con, owner_id, workspace_id)
        assert scope_state is not None

        if req_rule.action == "remove":
            rows = con.execute(
                "SELECT * FROM learning_rules WHERE owner_id = ? AND workspace_id = ?;",
                (owner_id, workspace_id),
            ).fetchall()
            target_pred = canonical_predicate(req_rule.target_predicate)
            removed_ids: Set[str] = set()
            for r in rows:
                rule = row_to_rule(r)
                if (
                    (target_pred and rule.target_predicate == target_pred)
                    or (
                        req_rule.target_selector_text
                        and rule.target_selector_text
                        and req_rule.target_selector_text.lower() in rule.target_selector_text.lower()
                    )
                    or (req_rule.target_selector_text and req_rule.target_selector_text == rule.rule_id)
                ):
                    removed_ids.add(rule.rule_id)
            for rid in sorted(removed_ids):
                con.execute(
                    "DELETE FROM learning_rules WHERE owner_id = ? AND workspace_id = ? AND rule_id = ?;",
                    (owner_id, workspace_id, rid),
                )
                rules_changed.append(f"removed:{rid}")
            store.cleanup_orphans(con, owner_id, workspace_id, removed_ids)
        else:
            target_pred = canonical_predicate(req_rule.target_predicate)
            target_eid: Optional[str] = None
            if req_rule.rule_scope == "entity" and req_rule.target_selector_text:
                names = store.load_entity_names_with_revs(con, owner_id, workspace_id)
                sel_low = req_rule.target_selector_text.strip().lower()
                own_self = self_entity_id(owner_id, workspace_id)
                for eid, (ename, _) in names.items():
                    if eid != own_self and ename.lower() == sel_low:
                        target_eid = eid
                        break

            rule_id = new_id("rule")
            con.execute(
                """
                INSERT INTO learning_rules (
                    owner_id, workspace_id, rule_id, rule_scope, target_predicate,
                    target_entity_id, target_selector_text, rule_effect, created_from_conv_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'block_write', ?, ?);
                """,
                (
                    owner_id,
                    workspace_id,
                    rule_id,
                    req_rule.rule_scope,
                    target_pred,
                    target_eid,
                    req_rule.target_selector_text,
                    request.conversation_id,
                    now_iso,
                ),
            )
            rules_changed.append(f"added:{rule_id}")

        mut_gen = scope_state.mutation_generation + 1
        con.execute(
            "UPDATE memory_scopes SET mutation_generation = ?, updated_at = ? WHERE owner_id = ? AND workspace_id = ?;",
            (mut_gen, now_iso, owner_id, workspace_id),
        )
        store.record_receipt_in_tx(
            con,
            owner_id=owner_id,
            workspace_id=workspace_id,
            receipt_id=receipt_id,
            operation_id=request.operation_id,
            source_event_id=request.source_event_id,
            operation_kind=request.control_kind,
            status="committed" if rules_changed else "noop",
            affected_ids=rules_changed,
            counts={"rules_changed": len(rules_changed)},
            reason_codes=[],
            mutation_generation=mut_gen,
            deletion_generation=scope_state.deletion_generation,
            created_at=now_iso,
        )

    return ControlReceipt(
        receipt_id=receipt_id,
        operation_id=request.operation_id,
        control_kind=request.control_kind,
        status="committed" if rules_changed else "noop",
        reply_text="Updated future learning preferences." if rules_changed else "No matching learning rule changed.",
        rules_changed=rules_changed,
        mutation_generation=mut_gen,
        deletion_generation=scope_state.deletion_generation,
        invalidate_bundle_cache=True,
    )
