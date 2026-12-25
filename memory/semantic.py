"""Opt-in semantic candidate retrieval used for M4 shadow evaluation.

This module never creates a ``MemoryContextBundle`` and never grants a worker
access.  It only returns ranked IDs; the existing SQL/FTS retrieval remains the
production path until M5 activation gates are met.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List

from .embeddings import EmbedderProtocol
from .longterm.vector import SQLiteVectorSearchProvider, VectorHit


@dataclass(frozen=True)
class SemanticShadowResult:
    query: str
    profile_id: str
    candidates: List[VectorHit]
    injected_into_context: bool = False


def semantic_shadow_search(
    store,
    *,
    owner_id: str,
    workspace_ids: Iterable[str],
    query: str,
    embedder: EmbedderProtocol,
    limit: int = 20,
) -> SemanticShadowResult:
    provider = SQLiteVectorSearchProvider(store, embedder.profile_id)
    vector = embedder.encode_query(query)
    return SemanticShadowResult(
        query=query,
        profile_id=embedder.profile_id,
        candidates=provider.search_scoped(
            owner_id=owner_id,
            workspace_ids=workspace_ids,
            query_vector=vector,
            limit=limit,
        ),
    )

