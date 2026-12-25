"""In-process ephemeral MemoryContextBundle cache invalidated by generation, policy, and expiry."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import threading
from typing import Dict, Optional, Sequence, Tuple

from ..models import MemoryContextBundle, MemoryQueryPlan, RequiredSlot, RetrievalRequest
from ..resolution import parse_source_timestamp

DEFAULT_CACHE_TTL_SECONDS = 60.0

CacheKey = Tuple[
    str,  # owner_id
    str,  # workspace_id
    bool,  # include_personal_scope
    Tuple[str, ...],  # effective_workspaces
    str,  # purpose
    Tuple[str, ...],  # explicit_entity_refs
    Tuple[str, ...],  # target_predicates
    Tuple[Tuple[str, Optional[str], Optional[str], Optional[str], Optional[str], Optional[str], bool], ...],  # required_slots
    Tuple[str, ...],  # allowed_context_kinds
    str,  # raw_user_query
    str,  # lexical_query
    str,  # semantic_query
    str,  # contact_access_intent
    bool,  # history_requested
    Optional[Tuple[Optional[str], Optional[str], Optional[str], bool, Optional[int]]],  # temporal_filter
    Optional[str],  # effective_mode
    int,  # token_budget
    int,  # policy_version
    str,  # active_profile_id
    Tuple[Tuple[str, int, int, int], ...],  # scope_generations (ws, mut, del, search)
]


@dataclass
class _CacheEntry:
    bundle: MemoryContextBundle
    effective_workspaces: Tuple[str, ...]
    expires_at: datetime


def _slot_key(
    slot: RequiredSlot | str,
) -> Tuple[str, Optional[str], Optional[str], Optional[str], Optional[str], Optional[str], bool]:
    if isinstance(slot, RequiredSlot):
        return (
            slot.slot_name,
            slot.entity_ref,
            slot.predicate,
            slot.organization_name,
            slot.project_name,
            slot.contact_field,
            bool(slot.required),
        )
    clean = str(slot).strip()
    return (clean, None, clean, None, None, None, True)


def _parse_utc(ts_iso: Optional[str]) -> Optional[datetime]:
    if not ts_iso:
        return None
    dt = parse_source_timestamp(ts_iso)
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


class BundleCache:
    """Thread-safe in-process bundle cache (never persisted to disk)."""

    def __init__(self, max_entries: int = 128, *, default_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS) -> None:
        self._lock = threading.Lock()
        self._max_entries = max(8, max_entries)
        self._default_ttl_seconds = max(1.0, float(default_ttl_seconds))
        self._entries: Dict[CacheKey, _CacheEntry] = {}

    @staticmethod
    def make_key(
        req: RetrievalRequest,
        mutation_generation: int,
        deletion_generation: int,
        *,
        query_plan: Optional[MemoryQueryPlan] = None,
        effective_workspaces: Optional[Sequence[str]] = None,
        scope_generations: Optional[Dict[str, Tuple[int, int, int]]] = None,
        effective_mode: Optional[str] = None,
        policy_version: int = 1,
        active_profile_id: str = "",
    ) -> CacheKey:
        if query_plan is not None:
            eff_ws = (
                tuple(effective_workspaces)
                if effective_workspaces is not None
                else tuple(query_plan.readable_workspaces or [req.principal.workspace_id])
            )
            raw_q = query_plan.raw_user_query.strip().lower()
            lex_q = (query_plan.lexical_query or "").strip().lower()
            sem_q = query_plan.semantic_query.strip().lower()
            entities = tuple(sorted(query_plan.target_entities))
            preds = tuple(sorted(query_plan.target_predicates))
            slots = tuple(sorted(_slot_key(s) for s in query_plan.required_slots))
            ctx_kinds = tuple(sorted(dict.fromkeys(query_plan.allowed_context_kinds)))
            purpose = query_plan.purpose
            contact_intent = query_plan.contact_access_intent
            hist = bool(query_plan.history_requested)
            tf = query_plan.temporal_filter
            eff_mode = effective_mode if effective_mode is not None else query_plan.effective_mode
            budget = int(query_plan.token_budget)
            pol_ver = int(query_plan.policy_version)
        else:
            eff_ws = (
                tuple(effective_workspaces)
                if effective_workspaces is not None
                else tuple(req.principal.readable_workspaces() or [req.principal.workspace_id])
            )
            raw_q = (
                req.raw_user_query if req.raw_user_query is not None else req.topic_query
            ).strip().lower()
            lex_q = (req.lexical_query or "").strip().lower()
            sem_q = (
                req.semantic_query if req.semantic_query is not None else req.topic_query
            ).strip().lower()
            entities = tuple(sorted(req.explicit_entity_refs))
            preds = tuple(sorted(req.target_predicates))
            slots = tuple(sorted(_slot_key(s) for s in req.required_slots))
            ctx_kinds = tuple(sorted(dict.fromkeys(req.allowed_context_kinds)))
            purpose = req.purpose
            contact_intent = req.contact_access_intent
            hist = bool(
                req.include_history
                or (req.temporal_filter is not None and req.temporal_filter.include_historical)
            )
            tf = req.temporal_filter
            eff_mode = effective_mode if effective_mode is not None else req.mode_hint
            budget = int(req.token_budget)
            pol_ver = int(policy_version)

        tf_key = (
            (
                tf.valid_at,
                tf.valid_after,
                tf.valid_before,
                bool(tf.include_historical),
                tf.recent_window_days,
            )
            if tf is not None
            else None
        )
        if scope_generations:
            scope_gen_vec = tuple(
                sorted(
                    (ws, int(gens[0]), int(gens[1]), int(gens[2]))
                    for ws, gens in scope_generations.items()
                )
            )
        else:
            scope_gen_vec = (
                (req.principal.workspace_id, int(mutation_generation), int(deletion_generation), 0),
            )

        return (
            req.principal.owner_id,
            req.principal.workspace_id,
            bool(req.principal.include_personal_scope),
            eff_ws,
            purpose,
            entities,
            preds,
            slots,
            ctx_kinds,
            raw_q,
            lex_q,
            sem_q,
            contact_intent,
            hist,
            tf_key,
            eff_mode,
            budget,
            pol_ver,
            active_profile_id or "",
            scope_gen_vec,
        )

    def get(
        self,
        req: RetrievalRequest,
        mutation_generation: int,
        deletion_generation: int,
        *,
        query_plan: Optional[MemoryQueryPlan] = None,
        effective_workspaces: Optional[Sequence[str]] = None,
        scope_generations: Optional[Dict[str, Tuple[int, int, int]]] = None,
        effective_mode: Optional[str] = None,
        policy_version: int = 1,
        active_profile_id: str = "",
        now_iso: Optional[str] = None,
    ) -> Optional[MemoryContextBundle]:
        key = self.make_key(
            req,
            mutation_generation,
            deletion_generation,
            query_plan=query_plan,
            effective_workspaces=effective_workspaces,
            scope_generations=scope_generations,
            effective_mode=effective_mode,
            policy_version=policy_version,
            active_profile_id=active_profile_id,
        )
        now_dt = _parse_utc(now_iso) or datetime.now(timezone.utc)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if now_dt >= entry.expires_at:
                self._entries.pop(key, None)
                return None
            return entry.bundle.model_copy(deep=True)

    def put(
        self,
        req: RetrievalRequest,
        mutation_generation: int,
        deletion_generation: int,
        bundle: MemoryContextBundle,
        *,
        query_plan: Optional[MemoryQueryPlan] = None,
        effective_workspaces: Optional[Sequence[str]] = None,
        scope_generations: Optional[Dict[str, Tuple[int, int, int]]] = None,
        effective_mode: Optional[str] = None,
        policy_version: int = 1,
        active_profile_id: str = "",
        now_iso: Optional[str] = None,
        expires_at_iso: Optional[str] = None,
        max_ttl_seconds: Optional[float] = None,
    ) -> None:
        key = self.make_key(
            req,
            mutation_generation,
            deletion_generation,
            query_plan=query_plan,
            effective_workspaces=effective_workspaces,
            scope_generations=scope_generations,
            effective_mode=effective_mode,
            policy_version=policy_version,
            active_profile_id=active_profile_id,
        )
        now_dt = _parse_utc(now_iso) or datetime.now(timezone.utc)
        ttl_sec = (
            max(0.0, float(max_ttl_seconds))
            if max_ttl_seconds is not None
            else self._default_ttl_seconds
        )
        exp_dt = now_dt + timedelta(seconds=ttl_sec)
        explicit_exp = _parse_utc(expires_at_iso)
        if explicit_exp is not None and explicit_exp < exp_dt:
            exp_dt = explicit_exp
        eff_ws = key[3]
        with self._lock:
            if len(self._entries) >= self._max_entries:
                oldest = next(iter(self._entries))
                self._entries.pop(oldest, None)
            self._entries[key] = _CacheEntry(
                bundle=bundle.model_copy(deep=True),
                effective_workspaces=eff_ws,
                expires_at=exp_dt,
            )

    def invalidate_scope(self, owner_id: str, workspace_id: Optional[str] = None) -> int:
        with self._lock:
            to_drop = [
                k
                for k, entry in self._entries.items()
                if k[0] == owner_id
                and (
                    workspace_id is None
                    or k[1] == workspace_id
                    or workspace_id in entry.effective_workspaces
                )
            ]
            for k in to_drop:
                self._entries.pop(k, None)
            return len(to_drop)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
