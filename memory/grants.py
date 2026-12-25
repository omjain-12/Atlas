"""Purpose-scoped ephemeral StepMemoryGrant issuance, revocation, and tool-boundary checks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import threading
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

from .longterm.indexing import render_memory_text
from .longterm.store import SQLiteMemoryStore, row_to_memory
from .models import (
    EphemeralStepContext,
    ExecutionGrantScope,
    GrantRevokedError,
    MemoryMetrics,
    RetrievedFact,
    ScopeViolationError,
    StepMemoryGrant,
    StepMemoryRequest,
)
from .resolution import parse_source_timestamp


def _normalize_origin(url: Optional[str]) -> str:
    if not url:
        return ""
    parsed = urlparse(str(url).strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _is_contact_purpose_allowed(purpose: str, allowed_fields: List[str], predicate: Optional[str] = None) -> bool:
    p_low = (purpose or "").lower()
    purpose_ok = any(
        kw in p_low
        for kw in ("draft", "email", "compose", "contact", "message", "lookup", "address", "call")
    )
    if not purpose_ok:
        return False
    if predicate is not None:
        return predicate in allowed_fields
    return any(f in {"contact.email", "contact.phone"} for f in allowed_fields)


class GrantManager:
    """In-memory non-persistent registry of StepMemoryGrants and revocation state."""

    def __init__(self, store: SQLiteMemoryStore, *, metrics: Optional[MemoryMetrics] = None) -> None:
        self._store = store
        self._metrics = metrics
        self._lock = threading.RLock()
        self._grants: Dict[str, StepMemoryGrant] = {}

    def issue_grant(self, request: StepMemoryRequest) -> StepMemoryGrant:
        principal = request.principal
        if principal.is_guest or principal.temporary_session:
            raise ScopeViolationError("Guests and temporary sessions cannot receive memory grants.")

        scope_state = self._store.ensure_scope(principal.owner_id, principal.workspace_id)
        if not scope_state.settings.memory_enabled or not scope_state.settings.retrieval_enabled:
            raise ScopeViolationError("Memory retrieval is disabled for this scope.")

        now_iso = self._store.clock()
        now_dt = parse_source_timestamp(now_iso) or datetime.now(timezone.utc)
        expires_at = (now_dt + timedelta(seconds=max(10, int(request.ttl_seconds)))).isoformat()

        # Verify every pinned (memory_id, revision) exists within allowed workspaces & check contact authorization
        allowed_ws = principal.readable_workspaces()
        if not allowed_ws:
            allowed_ws = [principal.workspace_id]
        eff_ws = [principal.workspace_id]
        if (
            principal.include_personal_scope
            and scope_state.settings.include_personal_scope
            and principal.personal_workspace_id != principal.workspace_id
        ):
            eff_ws.append(principal.personal_workspace_id)

        verified_refs: List[Tuple[str, int]] = []

        with self._store.read_connection() as con:
            ws_ph = ", ".join("?" for _ in eff_ws)
            for mid, rev in request.memory_refs:
                row = con.execute(
                    f"""
                    SELECT * FROM memories
                    WHERE owner_id = ? AND workspace_id IN ({ws_ph})
                      AND memory_id = ? AND revision = ? AND lifecycle = 'current'
                      AND (expires_at IS NULL OR expires_at > ?);
                    """,
                    [principal.owner_id, *eff_ws, mid, rev, now_iso],
                ).fetchone()
                if row is None:
                    raise GrantRevokedError(
                        f"Memory {mid}@{rev} is missing, stale, expired, or outside principal scope."
                    )
                mem = row_to_memory(row)
                if mem.predicate in {"contact.email", "contact.phone"} and not _is_contact_purpose_allowed(
                    request.purpose, request.allowed_fields, mem.predicate
                ):
                    raise ScopeViolationError(
                        f"Step purpose '{request.purpose}' is not authorized to receive {mem.predicate}."
                    )
                verified_refs.append((mid, rev))

        grant = StepMemoryGrant(
            owner_id=principal.owner_id,
            workspace_id=principal.workspace_id,
            task_id=request.task_id,
            step_id=request.step_id,
            plan_generation=request.plan_generation,
            memory_refs=verified_refs,
            purpose=request.purpose,
            allowed_fields=list(request.allowed_fields),
            target_account=request.target_account or principal.account_context,
            target_origin=_normalize_origin(request.target_origin) or None,
            allowed_workspaces=list(eff_ws),
            expires_at=expires_at,
            mutation_generation=scope_state.mutation_generation,
            deletion_generation=scope_state.deletion_generation,
            revoked=False,
        )
        with self._lock:
            self._grants[grant.grant_id] = grant
        return grant

    def resolve_grant(
        self,
        grant_id: str,
        scope: ExecutionGrantScope,
    ) -> EphemeralStepContext:
        """Recheck grant validity, generations, account/origin, and materialize ephemeral values."""
        with self._lock:
            grant = self._grants.get(grant_id)
            if grant is None:
                raise GrantRevokedError(f"Unknown memory grant: {grant_id}")
            if grant.revoked:
                raise GrantRevokedError(f"Memory grant {grant_id} was revoked.")
            if (
                grant.owner_id != scope.owner_id
                or grant.workspace_id != scope.workspace_id
                or grant.task_id != scope.task_id
                or grant.step_id != scope.step_id
                or grant.plan_generation != scope.plan_generation
            ):
                raise ScopeViolationError(f"Execution scope mismatch for grant {grant_id}.")

            now_iso = self._store.clock()
            now_dt = parse_source_timestamp(now_iso) or datetime.now(timezone.utc)
            exp_dt = parse_source_timestamp(grant.expires_at)
            if exp_dt is not None and now_dt >= exp_dt:
                grant.revoked = True
                if self._metrics:
                    self._metrics.revoked_grants += 1
                raise GrantRevokedError(f"Memory grant {grant_id} expired.")

            if grant.target_origin:
                norm_origin = _normalize_origin(scope.current_origin)
                if not norm_origin or norm_origin != grant.target_origin:
                    raise ScopeViolationError(
                        f"Origin mismatch for grant {grant_id}: expected {grant.target_origin}."
                    )
            if grant.target_account:
                cur_account = (scope.current_account or "").strip().lower()
                if not cur_account or cur_account != grant.target_account.strip().lower():
                    raise ScopeViolationError(
                        f"Account mismatch for grant {grant_id}: expected {grant.target_account}."
                    )

        # Check live DB state for deletion/mutation generations & pinned revisions
        cur_state = self._store.get_scope_state(scope.owner_id, scope.workspace_id)
        if cur_state is None:
            self.revoke_by_id(grant_id)
            raise GrantRevokedError("Scope unavailable.")
        if not cur_state.settings.memory_enabled or not cur_state.settings.retrieval_enabled:
            self.revoke_by_id(grant_id)
            raise GrantRevokedError("Memory recall was disabled.")
        if cur_state.deletion_generation != grant.deletion_generation:
            self.revoke_by_id(grant_id)
            raise GrantRevokedError("Memory grant invalidated by subsequent deletion.")

        eff_ws = [scope.workspace_id]
        if cur_state.settings.include_personal_scope:
            if grant.allowed_workspaces:
                for ws in grant.allowed_workspaces:
                    if ws not in eff_ws:
                        eff_ws.append(ws)
            elif "personal" not in eff_ws:
                eff_ws.append("personal")
        if grant.allowed_workspaces:
            eff_ws = [ws for ws in eff_ws if ws in grant.allowed_workspaces]
        if not eff_ws:
            self.revoke_by_id(grant_id)
            raise ScopeViolationError(f"Workspace access revoked for grant {grant_id}.")

        facts: List[RetrievedFact] = []
        preferences: List[RetrievedFact] = []
        contact_values: List[Dict[str, str]] = []

        with self._store.read_connection() as con:
            ws_ph = ", ".join("?" for _ in eff_ws)
            for mid, rev in grant.memory_refs:
                row = con.execute(
                    f"""
                    SELECT * FROM memories
                    WHERE owner_id = ? AND workspace_id IN ({ws_ph})
                      AND memory_id = ? AND revision = ? AND lifecycle = 'current'
                      AND (expires_at IS NULL OR expires_at > ?);
                    """,
                    [scope.owner_id, *eff_ws, mid, rev, now_iso],
                ).fetchone()
                if row is None:
                    self.revoke_by_id(grant_id)
                    raise GrantRevokedError(
                        f"Pinned memory {mid}@{rev} was modified, deleted, expired, or conflicted."
                    )
                mem = row_to_memory(row)
                ent_names = self._store.load_entity_names_with_revs(con, scope.owner_id, mem.workspace_id)
                ctx_labels = self._store.load_context_labels(con, scope.owner_id, mem.workspace_id)

                if mem.predicate in {"contact.email", "contact.phone"}:
                    if not _is_contact_purpose_allowed(grant.purpose, grant.allowed_fields, mem.predicate):
                        raise ScopeViolationError(
                            f"Contact field {mem.predicate} access not authorized for step."
                        )
                    subj_name = (
                        "You"
                        if mem.subject_entity_id.endswith(":self")
                        else ent_names.get(mem.subject_entity_id, (mem.subject_entity_id, 0))[0]
                    )
                    contact_values.append(
                        {
                            "memory_id": mem.memory_id,
                            "revision": str(mem.revision),
                            "subject_name": subj_name,
                            "predicate": mem.predicate,
                            "value": mem.value_text or "",
                        }
                    )
                    continue

                rendered, _, _ = render_memory_text(mem, ent_names, ctx_labels.get(mem.context_id), {})
                rf = RetrievedFact(
                    memory_id=mem.memory_id,
                    revision=mem.revision,
                    workspace_id=mem.workspace_id,
                    kind=mem.kind,
                    predicate=mem.predicate,
                    rendered_claim=rendered,
                    source_class="authored_fiction" if mem.context_kind == "fictional_project" else "current_user_statement",
                    source_time=mem.last_source_time,
                    context_kind=mem.context_kind,
                    lifecycle=mem.lifecycle,
                    use_scope=mem.use_scope,
                    valid_from=mem.valid_from,
                    valid_to=mem.valid_to,
                    temporal_precision=mem.temporal_precision,
                    last_verified_at=mem.last_verified_at,
                )
                if mem.use_scope == "response_default":
                    preferences.append(rf)
                else:
                    facts.append(rf)

        return EphemeralStepContext(
            grant_id=grant.grant_id,
            task_id=grant.task_id,
            step_id=grant.step_id,
            purpose=grant.purpose,
            memory_refs=list(grant.memory_refs),
            facts=facts,
            preferences=preferences,
            contact_values=contact_values,
            target_account=grant.target_account,
            target_origin=grant.target_origin,
        )

    def revoke_by_id(self, grant_id: str) -> bool:
        with self._lock:
            g = self._grants.get(grant_id)
            if g and not g.revoked:
                g.revoked = True
                if self._metrics:
                    self._metrics.revoked_grants += 1
                return True
            return False

    def revoke_grants(
        self,
        *,
        owner_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        task_id: Optional[str] = None,
        plan_generation: Optional[int] = None,
        memory_ids: Optional[Iterable[str]] = None,
    ) -> int:
        mem_set = set(memory_ids or ())
        count = 0
        with self._lock:
            for g in self._grants.values():
                if g.revoked:
                    continue
                if owner_id is not None and g.owner_id != owner_id:
                    continue
                if workspace_id is not None and g.workspace_id != workspace_id and workspace_id not in (g.allowed_workspaces or ()):
                    continue
                if task_id is not None and g.task_id != task_id:
                    continue
                if plan_generation is not None and g.plan_generation != plan_generation:
                    continue
                if mem_set and not any(mid in mem_set for mid, _ in g.memory_refs):
                    continue
                g.revoked = True
                count += 1
        if self._metrics and count:
            self._metrics.revoked_grants += count
        return count
