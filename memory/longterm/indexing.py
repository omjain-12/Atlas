"""Derived FTS rendering, dependency signatures, sanitized queries, and SearchProvider interface."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Dict, List, Optional, Protocol, Tuple

from ..models import MemoryRecord
from ..registry import memory_uses_normal_index

_ENT_TOKEN_RE = re.compile(r"\{\{?ent:([A-Za-z0-9_.:-]+)\}?\}")
_WORD_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)


class SearchProvider(Protocol):
    """Extension interface for future optional embedding/vector search providers."""

    provider_id: str
    model_id: str

    def index_entry(self, owner_id: str, workspace_id: str, memory_id: str, source_revision: int, text: str) -> None: ...

    def delete_entry(self, owner_id: str, workspace_id: str, memory_id: str) -> None: ...

    def search(self, owner_id: str, workspace_id: str, query: str, limit: int) -> List[Tuple[str, float]]: ...


def _format_temporal_tag(memory: MemoryRecord) -> str:
    parts: List[str] = []
    if memory.valid_from:
        parts.append(f"from {memory.valid_from}")
    if memory.valid_to:
        parts.append(f"until {memory.valid_to}")
    if memory.temporal_precision and memory.temporal_precision != "unknown":
        parts.append(f"precision: {memory.temporal_precision}")
    return ", ".join(parts)


def _render_assertion_body(
    memory: MemoryRecord,
    subject_name: str,
    object_name: Optional[str],
    entity_names: Optional[Dict[str, Tuple[str, int]]] = None,
) -> str:
    pred = memory.predicate or ""
    val = memory.value_text or ""
    qualifiers = json.loads(memory.qualifiers_json or "{}")
    scope = qualifiers.get("domain_scope")
    scope_suffix = f" (for {scope})" if scope else ""
    org_id = qualifiers.get("organization_id")
    org_name = (
        entity_names.get(org_id, (qualifiers.get("organization_name") or org_id, 0))[0]
        if (org_id and entity_names)
        else (qualifiers.get("organization_name") or org_id)
    )

    if pred == "person.name":
        return f"{subject_name} is named {val}"
    if pred == "person.alias":
        return f"{subject_name} also goes by {val}"
    if pred == "location.birth_city":
        return f"{subject_name} was born in {val}"
    if pred == "location.residence_city":
        return (
            f"{subject_name} lives in {val}"
            if memory.lifecycle != "historical"
            else f"{subject_name} formerly lived in {val}"
        )
    if pred == "employment.organization" and object_name:
        return (
            f"{subject_name} works at {object_name}"
            if memory.lifecycle != "historical"
            else f"{subject_name} formerly worked at {object_name}"
        )
    if pred == "employment.role":
        org_txt = f" at {org_name}" if org_name else ""
        return (
            f"{subject_name} works as {val}{org_txt}{scope_suffix}"
            if memory.lifecycle != "historical"
            else f"{subject_name} formerly worked as {val}{org_txt}{scope_suffix}"
        )
    if pred == "employment.state":
        return (
            f"{subject_name}'s employment status is {val}"
            if memory.lifecycle != "historical"
            else f"{subject_name} was formerly {val}"
        )
    if pred == "preference.language":
        return f"{subject_name} prefers responses in {val}{scope_suffix}"
    if pred == "preference.units":
        return f"{subject_name} prefers {val} units{scope_suffix}"
    if pred == "preference.response_style":
        return f"{subject_name} prefers {val} responses{scope_suffix}"
    if pred == "preference.draft_tone":
        ch = qualifiers.get("channel")
        rec = qualifiers.get("recipient_role")
        extra = " ".join(p for p in (f"for {ch}" if ch else "", f"to {rec}" if rec else "") if p)
        extra_txt = f" ({extra})" if extra else ""
        return f"{subject_name} prefers {val} drafting tone{extra_txt}{scope_suffix}"
    if pred == "preference.format":
        return f"{subject_name} prefers answers formatted as {val}{scope_suffix}"
    if pred == "preference.explanation_level":
        return f"{subject_name} prefers {val} explanations{scope_suffix}"
    if pred == "preference.diet":
        return f"{subject_name} follows a {val} diet"
    if pred == "preference.food":
        stance = qualifiers.get("like_or_avoid") or "prefers"
        verb = "avoids" if stance == "avoid" else "likes"
        return f"{subject_name} {verb} {val}{scope_suffix}"
    if pred == "relationship.reports_to" and object_name:
        org_txt = f" at {org_name}" if org_name else ""
        proj_txt = f" on {qualifiers['project_id']}" if qualifiers.get("project_id") else ""
        return (
            f"{object_name} is {subject_name}'s manager{org_txt}{proj_txt}"
            if memory.lifecycle != "historical"
            else f"{object_name} was formerly {subject_name}'s manager{org_txt}{proj_txt}"
        )
    if pred == "relationship.colleague_of" and object_name:
        org_txt = f" at {org_name}" if org_name else ""
        return f"{object_name} is {subject_name}'s colleague{org_txt}"
    if pred == "relationship.related_to" and object_name:
        role = qualifiers.get("relation_role") or "related to"
        rel_age = qualifiers.get("relative_age")
        age_prefix = f"{rel_age} " if rel_age else ""
        return f"{object_name} is {subject_name}'s {age_prefix}{role}"
    if pred == "relationship.works_on" and object_name:
        return f"{subject_name} works on {object_name}"
    if pred == "relationship.operates" and object_name:
        return f"{subject_name} operates {object_name}"
    if pred == "relationship.pursues" and object_name:
        return f"{subject_name} is pursuing {object_name}"
    if pred == "project.fact":
        return f"Project note for {subject_name}: {val}"
    if pred == "project.status":
        return f"{subject_name} status is {val}"
    if pred == "project.deadline":
        return f"{subject_name} has deadline {val}"
    if pred == "activity.kind":
        return f"{subject_name} is a {val} activity"
    if pred == "activity.target_role":
        return f"{subject_name} targets the role {val}"
    if pred == "event.occurs_on":
        return f"{subject_name} occurs on {val}"
    if pred == "business.location":
        loc = json.loads(val)
        return f"{subject_name} is located in {loc.get('label', val)}"
    if pred == "business.hours":
        sched = json.loads(val)
        closed = sched.get("days_closed") or []
        closed_txt = f" (closed {', '.join(closed)})" if closed else ""
        tz = f" [{sched['timezone']}]" if sched.get("timezone") else ""
        return f"{subject_name} hours: {sched.get('schedule', val)}{closed_txt}{tz}"
    if pred == "education.institution" and object_name:
        ep = qualifiers.get("education_episode_id")
        ep_txt = f" ({ep})" if ep else ""
        return (
            f"{subject_name} studies at {object_name}{ep_txt}{scope_suffix}"
            if memory.lifecycle != "historical"
            else f"{subject_name} studied at {object_name}{ep_txt}{scope_suffix}"
        )
    if pred == "education.degree":
        org_txt = f" at {org_name}" if org_name else ""
        ep = qualifiers.get("education_episode_id")
        ep_txt = f" ({ep})" if ep else ""
        return f"{subject_name} earned/pursues degree {val}{org_txt}{ep_txt}{scope_suffix}"
    if pred == "skill.technical":
        org_txt = f" at {org_name}" if org_name else ""
        return f"{subject_name} has technical skill {val}{org_txt}{scope_suffix}"
    if pred == "hobby.interest":
        stance = qualifiers.get("like_or_avoid")
        verb = "avoids" if stance == "avoid" else "enjoys"
        return f"{subject_name} {verb} {val}{scope_suffix}"
    if pred == "fiction.character_in" and object_name:
        return f"{subject_name} is a character in {object_name}"
    if pred == "fiction.condition":
        edit_scope = qualifiers.get("edit_scope")
        scope_txt = f" ({edit_scope})" if edit_scope else ""
        return f"{subject_name} has {val}{scope_txt}"

    target = object_name if object_name else val
    return f"{subject_name} {pred}: {target}".strip()


def render_memory_text(
    memory: MemoryRecord,
    entity_names: Dict[str, Tuple[str, int]],
    context_label: Optional[str],
    dep_revs: Dict[str, int],
) -> Tuple[str, str, List[Tuple[str, str]]]:
    """Render natural-language index text, dep_signature, and note_entity_refs.

    Raises ValueError for restricted_exact contact memories.
    """
    if memory.index_policy == "restricted_exact" or memory.predicate in {
        "contact.email",
        "contact.phone",
    }:
        raise ValueError("Restricted contact values must never be rendered into search text.")

    entity_ref_pairs: List[Tuple[str, str]] = []
    seen_refs: set[Tuple[str, str]] = set()
    used_entity_revs: Dict[str, int] = {}

    def _resolve_name(entity_id: str, ref_role: str) -> str:
        name, rev = entity_names.get(entity_id, (entity_id, 0))
        if rev > 0:
            used_entity_revs[entity_id] = rev
        pair = (entity_id, ref_role)
        if pair not in seen_refs:
            seen_refs.add(pair)
            entity_ref_pairs.append(pair)
        return name

    is_self_subj = memory.subject_entity_id.endswith(":self") or memory.subject_entity_id == "self"
    subject_name = (
        "The user"
        if is_self_subj
        else _resolve_name(memory.subject_entity_id, "rendered_name")
    )
    if is_self_subj and memory.subject_entity_id in entity_names:
        _, rev = entity_names[memory.subject_entity_id]
        if rev > 0:
            used_entity_revs[memory.subject_entity_id] = rev

    if memory.kind == "assertion":
        object_name = (
            _resolve_name(memory.object_entity_id, "rendered_name")
            if memory.object_entity_id
            else None
        )
        quals = json.loads(memory.qualifiers_json or "{}")
        q_org_id = quals.get("organization_id")
        if q_org_id and q_org_id in entity_names:
            _, q_rev = entity_names[q_org_id]
            if q_rev > 0:
                used_entity_revs[q_org_id] = q_rev
        body = _render_assertion_body(memory, subject_name, object_name, entity_names)
    else:
        raw_note = memory.note_text or ""

        def _sub(match: re.Match[str]) -> str:
            ent_id = match.group(1)
            return _resolve_name(ent_id, "note_mention")

        body = _ENT_TOKEN_RE.sub(_sub, raw_note).strip()
        if not is_self_subj and (memory.subject_entity_id, "rendered_name") not in seen_refs:
            _resolve_name(memory.subject_entity_id, "note_mention")

    prefixes: List[str] = []
    if memory.lifecycle == "historical":
        prefixes.append("[HISTORICAL] (formerly)")
    elif memory.lifecycle == "conflicted":
        prefixes.append("[CONFLICTED]")

    if memory.context_kind == "fictional_project":
        prefixes.append(f"In fictional project {context_label or memory.context_id}:")
    elif memory.context_kind == "general_reference":
        prefixes.append(f"Reference note ({context_label or memory.context_id}):")

    temporal = _format_temporal_tag(memory)
    suffix = f" ({temporal})" if temporal else ""
    prefix_text = f"{' '.join(prefixes)} " if prefixes else ""
    rendered = f"{prefix_text}{body}{suffix}".strip()

    sig_payload = {
        "memory_id": memory.memory_id,
        "revision": memory.revision,
        "lifecycle": memory.lifecycle,
        "rendered": rendered,
        "entities": sorted(used_entity_revs.items()),
        "deps": sorted(dep_revs.items()),
    }
    dep_signature = hashlib.sha256(
        json.dumps(sig_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return rendered, dep_signature, entity_ref_pairs


def sanitize_fts_query(raw_query: str) -> str:
    seen: set[str] = set()
    tokens: List[str] = []
    for tok in _WORD_RE.findall(raw_query or ""):
        clean = tok.replace('"', "").strip()
        low = clean.lower()
        if not clean or low in seen:
            continue
        seen.add(low)
        tokens.append(f'"{clean}"')
    return " OR ".join(tokens)


def sync_search_for_memory(
    con: sqlite3.Connection,
    owner_id: str,
    workspace_id: str,
    memory: MemoryRecord,
    entity_names: Dict[str, Tuple[str, int]],
    context_labels: Dict[str, Optional[str]],
    now_iso: str,
    *,
    fts_available: bool = True,
) -> None:
    """Sync search_entries and search_fts for one memory inside an open transaction."""
    existing = con.execute(
        """
        SELECT fts_rowid FROM search_entries
        WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;
        """,
        (owner_id, workspace_id, memory.memory_id),
    ).fetchone()
    if fts_available and existing and existing["fts_rowid"] is not None:
        try:
            con.execute("DELETE FROM search_fts WHERE rowid = ?;", (existing["fts_rowid"],))
        except sqlite3.OperationalError:
            pass

    if not memory_uses_normal_index(memory):
        con.execute(
            "DELETE FROM search_entries WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;",
            (owner_id, workspace_id, memory.memory_id),
        )
        con.execute(
            "UPDATE memory_scopes SET search_generation = search_generation + 1 "
            "WHERE owner_id = ? AND workspace_id = ?;",
            (owner_id, workspace_id),
        )
        return

    dep_rows = con.execute(
        """
        SELECT required_memory_id, required_revision
        FROM memory_dependencies
        WHERE owner_id = ? AND workspace_id = ? AND dependent_memory_id = ?;
        """,
        (owner_id, workspace_id, memory.memory_id),
    ).fetchall()
    dep_revs = {r["required_memory_id"]: int(r["required_revision"]) for r in dep_rows}

    rendered, dep_sig, ref_pairs = render_memory_text(
        memory,
        entity_names,
        context_labels.get(memory.context_id),
        dep_revs,
    )

    fts_rowid: Optional[int] = None
    if fts_available:
        try:
            cur = con.execute(
                "INSERT INTO search_fts (memory_id, owner_id, workspace_id, rendered_text) VALUES (?, ?, ?, ?);",
                (memory.memory_id, owner_id, workspace_id, rendered),
            )
            fts_rowid = cur.lastrowid
        except sqlite3.OperationalError:
            fts_rowid = None

    con.execute(
        "DELETE FROM note_entity_refs WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;",
        (owner_id, workspace_id, memory.memory_id),
    )
    for ent_id, ref_role in ref_pairs:
        con.execute(
            """
            INSERT OR IGNORE INTO note_entity_refs (owner_id, workspace_id, memory_id, entity_id, ref_role)
            VALUES (?, ?, ?, ?, ?);
            """,
            (owner_id, workspace_id, memory.memory_id, ent_id, ref_role),
        )

    con.execute(
        """
        INSERT INTO search_entries (
            owner_id, workspace_id, memory_id, index_policy, source_revision,
            context_kind, context_id, lifecycle, rendered_text,
            rendering_version, dep_signature, fts_rowid, updated_at
        )
        VALUES (?, ?, ?, 'normal', ?, ?, ?, ?, ?, 1, ?, ?, ?)
        ON CONFLICT(owner_id, workspace_id, memory_id) DO UPDATE SET
            source_revision = excluded.source_revision,
            context_kind = excluded.context_kind,
            context_id = excluded.context_id,
            lifecycle = excluded.lifecycle,
            rendered_text = excluded.rendered_text,
            dep_signature = excluded.dep_signature,
            fts_rowid = excluded.fts_rowid,
            updated_at = excluded.updated_at;
        """,
        (
            owner_id,
            workspace_id,
            memory.memory_id,
            memory.revision,
            memory.context_kind,
            memory.context_id,
            memory.lifecycle,
            rendered,
            dep_sig,
            fts_rowid,
            now_iso,
        ),
    )
    con.execute(
        "UPDATE memory_scopes SET search_generation = search_generation + 1 "
        "WHERE owner_id = ? AND workspace_id = ?;",
        (owner_id, workspace_id),
    )
