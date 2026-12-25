"""Explicitly approved procedural memory, kept separate from personal facts."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlsplit

from .models import PrincipalScope, new_id, utc_now_iso
from .policy import contains_contact_literal, contains_exact_address, contains_secret_or_gov_id


@dataclass(frozen=True)
class ProcedureCandidate:
    procedure_kind: str
    title: str
    trigger_text: str
    steps: tuple[str, ...]
    constraints: tuple[str, ...] = ()
    site_origin: Optional[str] = None
    evidence: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class ProcedureRecord:
    procedure_id: str
    revision: int
    owner_id: str
    workspace_id: str
    procedure_kind: str
    site_origin: Optional[str]
    title: str
    trigger_text: str
    steps: tuple[str, ...]
    constraints: tuple[str, ...]
    status: str
    source_class: str
    updated_at: str


def normalize_site_origin(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Website guides require an http(s) origin.")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _validate_candidate(candidate: ProcedureCandidate) -> ProcedureCandidate:
    if candidate.procedure_kind not in {"workflow", "failure_playbook", "website_guide"}:
        raise ValueError("Unsupported procedure kind.")
    title = candidate.title.strip()
    trigger = candidate.trigger_text.strip()
    steps = tuple(str(step).strip() for step in candidate.steps if str(step).strip())
    constraints = tuple(str(item).strip() for item in candidate.constraints if str(item).strip())
    if not title or not trigger or not steps or len(steps) > 32:
        raise ValueError("A procedure needs a title, trigger, and 1-32 steps.")
    joined = "\n".join((title, trigger, *steps, *constraints))
    if contains_contact_literal(joined) or contains_secret_or_gov_id(joined) or contains_exact_address(joined):
        raise ValueError("Procedures cannot persist contact literals, secrets, IDs, or exact addresses.")
    origin = normalize_site_origin(candidate.site_origin)
    if candidate.procedure_kind == "website_guide" and origin is None:
        raise ValueError("Website guides require site_origin.")
    if candidate.procedure_kind != "website_guide" and origin is not None:
        raise ValueError("site_origin is only valid for website guides.")
    return ProcedureCandidate(
        procedure_kind=candidate.procedure_kind,
        title=title,
        trigger_text=trigger,
        steps=steps,
        constraints=constraints,
        site_origin=origin,
        evidence=dict(candidate.evidence or {}),
    )


def _row_to_record(row) -> ProcedureRecord:
    return ProcedureRecord(
        procedure_id=row["procedure_id"],
        revision=int(row["revision"]),
        owner_id=row["owner_id"],
        workspace_id=row["workspace_id"],
        procedure_kind=row["procedure_kind"],
        site_origin=row["site_origin"],
        title=row["title"],
        trigger_text=row["trigger_text"],
        steps=tuple(json.loads(row["steps_json"] or "[]")),
        constraints=tuple(json.loads(row["constraints_json"] or "[]")),
        status=row["status"],
        source_class=row["source_class"],
        updated_at=row["updated_at"],
    )


def propose_failure_playbook(title: str, trigger_text: str, steps: Iterable[str], *, site_origin: Optional[str] = None) -> ProcedureCandidate:
    return _validate_candidate(
        ProcedureCandidate(
            procedure_kind="website_guide" if site_origin else "failure_playbook",
            title=title,
            trigger_text=trigger_text,
            steps=tuple(steps),
            site_origin=site_origin,
        )
    )


def save_approved_procedure(
    store,
    principal: PrincipalScope,
    candidate: ProcedureCandidate,
    *,
    conversation_id: str = "",
    now_iso: Optional[str] = None,
) -> ProcedureRecord:
    if principal.is_guest or principal.temporary_session:
        raise PermissionError("Guest and temporary sessions cannot persist procedures.")
    clean = _validate_candidate(candidate)
    stamp = now_iso or store.clock()
    procedure_id = new_id("proc")
    with store.write_transaction() as con:
        con.execute(
            """
            INSERT INTO procedures (
                owner_id, workspace_id, procedure_id, procedure_kind, site_origin,
                title, trigger_text, steps_json, constraints_json, evidence_json,
                status, source_class, source_conversation_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'approved', 'user_approved', ?, ?, ?);
            """,
            (
                principal.owner_id, principal.workspace_id, procedure_id, clean.procedure_kind,
                clean.site_origin, clean.title, clean.trigger_text, json.dumps(clean.steps),
                json.dumps(clean.constraints), json.dumps(clean.evidence), conversation_id, stamp, stamp,
            ),
        )
        row = con.execute(
            "SELECT * FROM procedures WHERE owner_id = ? AND workspace_id = ? AND procedure_id = ?;",
            (principal.owner_id, principal.workspace_id, procedure_id),
        ).fetchone()
        assert row is not None
        return _row_to_record(row)


def search_procedures(store, principal: PrincipalScope, query: str, *, site_origin: Optional[str] = None, limit: int = 10) -> List[ProcedureRecord]:
    if principal.is_guest or principal.temporary_session or limit <= 0:
        return []
    terms = [term.casefold() for term in query.split() if term.strip()]
    origin = normalize_site_origin(site_origin) if site_origin else None
    with store.read_connection() as con:
        rows = con.execute(
            "SELECT * FROM procedures WHERE owner_id = ? AND workspace_id = ? "
            "AND status = 'approved' AND (? IS NULL OR site_origin = ?) "
            "ORDER BY updated_at DESC LIMIT 100;",
            (principal.owner_id, principal.workspace_id, origin, origin),
        ).fetchall()
    records = [_row_to_record(row) for row in rows]
    if not terms:
        return records[:limit]
    scored = []
    for record in records:
        haystack = " ".join((record.title, record.trigger_text, *record.steps, *record.constraints)).casefold()
        score = sum(term in haystack for term in terms)
        if score:
            scored.append((score, record.updated_at, record))
    scored.sort(key=lambda item: (-item[0], item[1]), reverse=False)
    return [item[2] for item in scored[:limit]]


def forget_procedure(store, principal: PrincipalScope, procedure_id: str) -> bool:
    if principal.is_guest or principal.temporary_session:
        return False
    with store.write_transaction() as con:
        cur = con.execute(
            "DELETE FROM procedures WHERE owner_id = ? AND workspace_id = ? AND procedure_id = ?;",
            (principal.owner_id, principal.workspace_id, procedure_id),
        )
        return bool(cur.rowcount)

