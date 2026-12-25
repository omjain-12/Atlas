"""In-process ephemeral MemoryContextBundle cache invalidated by generation bumps."""

from __future__ import annotations

import threading
from typing import Dict, Optional, Tuple

from ..models import MemoryContextBundle, RetrievalRequest

CacheKey = Tuple[
    str,  # owner_id
    str,  # workspace_id
    bool,  # include_personal_scope
    str,  # purpose
    Tuple[str, ...],  # explicit_entity_refs
    Tuple[str, ...],  # target_predicates
    str,  # topic_query
    str,  # contact_access_intent
    bool,  # include_history
    int,  # token_budget
    int,  # mutation_generation
    int,  # deletion_generation
]


class BundleCache:
    """Thread-safe in-process bundle cache (never persisted to disk)."""

    def __init__(self, max_entries: int = 128) -> None:
        self._lock = threading.Lock()
        self._max_entries = max(8, max_entries)
        self._entries: Dict[CacheKey, MemoryContextBundle] = {}

    @staticmethod
    def make_key(
        req: RetrievalRequest,
        mutation_generation: int,
        deletion_generation: int,
    ) -> CacheKey:
        return (
            req.principal.owner_id,
            req.principal.workspace_id,
            req.principal.include_personal_scope,
            req.purpose,
            tuple(sorted(req.explicit_entity_refs)),
            tuple(sorted(req.target_predicates)),
            req.topic_query.strip().lower(),
            req.contact_access_intent,
            req.include_history,
            req.token_budget,
            mutation_generation,
            deletion_generation,
        )

    def get(
        self,
        req: RetrievalRequest,
        mutation_generation: int,
        deletion_generation: int,
    ) -> Optional[MemoryContextBundle]:
        key = self.make_key(req, mutation_generation, deletion_generation)
        with self._lock:
            bundle = self._entries.get(key)
            return bundle.model_copy(deep=True) if bundle is not None else None

    def put(
        self,
        req: RetrievalRequest,
        mutation_generation: int,
        deletion_generation: int,
        bundle: MemoryContextBundle,
    ) -> None:
        key = self.make_key(req, mutation_generation, deletion_generation)
        with self._lock:
            if len(self._entries) >= self._max_entries:
                oldest = next(iter(self._entries))
                self._entries.pop(oldest, None)
            self._entries[key] = bundle.model_copy(deep=True)

    def invalidate_scope(self, owner_id: str, workspace_id: Optional[str] = None) -> int:
        with self._lock:
            to_drop = [
                k
                for k in self._entries
                if k[0] == owner_id and (workspace_id is None or k[1] == workspace_id)
            ]
            for k in to_drop:
                self._entries.pop(k, None)
            return len(to_drop)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
