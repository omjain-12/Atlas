"""SQLite-backed exact cosine search for approved memory index entries."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import struct
from typing import Iterable, List, Optional, Sequence, Tuple

from ..embeddings import normalize_vector


@dataclass(frozen=True)
class VectorHit:
    memory_id: str
    source_revision: int
    workspace_id: str
    score: float
    profile_id: str


def pack_vector(values: Sequence[float]) -> Tuple[bytes, float]:
    normalized = normalize_vector(values)
    return struct.pack(f"!{len(normalized)}f", *normalized), 1.0


def unpack_vector(blob: bytes, dimensions: int) -> List[float]:
    if len(blob) != dimensions * 4:
        raise ValueError("Malformed embedding byte length.")
    values = list(struct.unpack(f"!{dimensions}f", blob))
    return normalize_vector(values)


def content_hash(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


class SQLiteVectorSearchProvider:
    """Exact, filtered vector search; ANN is intentionally not hidden here."""

    provider_id = "sqlite-exact"

    def __init__(self, store, profile_id: str) -> None:
        self.store = store
        self.profile_id = profile_id

    def attach_embedding_guarded(
        self,
        *,
        owner_id: str,
        workspace_id: str,
        memory_id: str,
        source_revision: int,
        vector: Sequence[float],
        expected_generation: Optional[int] = None,
        expected_deletion_generation: Optional[int] = None,
        expected_rendering_version: Optional[int] = None,
        expected_dep_signature: Optional[str] = None,
        lease_token: Optional[str] = None,
    ) -> bool:
        blob, norm = pack_vector(vector)
        stamp = self.store.clock()
        with self.store.write_transaction() as con:
            profile = con.execute(
                "SELECT dimensions, status FROM embedding_profiles WHERE profile_id = ?;",
                (self.profile_id,),
            ).fetchone()
            if profile is None or profile["status"] != "ready":
                return False
            values = con.execute(
                """
                SELECT m.revision, m.index_policy, m.lifecycle, se.rendered_text,
                       se.rendering_version, se.dep_signature, ms.search_generation,
                       ms.deletion_generation
                FROM memories m
                JOIN search_entries se ON se.owner_id = m.owner_id
                    AND se.workspace_id = m.workspace_id AND se.memory_id = m.memory_id
                JOIN memory_scopes ms ON ms.owner_id = m.owner_id AND ms.workspace_id = m.workspace_id
                WHERE m.owner_id = ? AND m.workspace_id = ? AND m.memory_id = ?;
                """,
                (owner_id, workspace_id, memory_id),
            ).fetchone()
            if values is None or values["index_policy"] != "normal":
                return False
            if int(values["revision"]) != int(source_revision):
                return False
            if values["lifecycle"] not in {"current", "historical"}:
                return False
            generation = int(values["search_generation"])
            if expected_generation is not None and generation != int(expected_generation):
                return False
            if expected_deletion_generation is not None and int(values["deletion_generation"]) != int(expected_deletion_generation):
                return False
            if expected_rendering_version is not None and int(values["rendering_version"]) != int(expected_rendering_version):
                return False
            if expected_dep_signature is not None and str(values["dep_signature"]) != str(expected_dep_signature):
                return False
            if int(profile["dimensions"]) != len(vector):
                return False
            if lease_token:
                job = con.execute(
                    "SELECT lease_token, status FROM embedding_jobs WHERE owner_id = ? AND workspace_id = ? "
                    "AND memory_id = ? AND source_revision = ? AND profile_id = ?;",
                    (owner_id, workspace_id, memory_id, int(source_revision), self.profile_id),
                ).fetchone()
                if job is None or job["status"] != "running" or job["lease_token"] != lease_token:
                    return False
            con.execute(
                """
                INSERT INTO search_vectors (
                    owner_id, workspace_id, memory_id, source_revision, profile_id,
                    dimensions, vector_blob, vector_norm, content_hash, search_generation,
                    rendering_version, dep_signature, deletion_generation, attached_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id, workspace_id, memory_id, source_revision, profile_id)
                DO UPDATE SET dimensions = excluded.dimensions,
                    vector_blob = excluded.vector_blob, vector_norm = excluded.vector_norm,
                    content_hash = excluded.content_hash, search_generation = excluded.search_generation,
                    rendering_version = excluded.rendering_version, dep_signature = excluded.dep_signature,
                    deletion_generation = excluded.deletion_generation, attached_at = excluded.attached_at;
                """,
                (
                    owner_id, workspace_id, memory_id, int(source_revision), self.profile_id,
                    len(vector), blob, norm, content_hash(values["rendered_text"]), generation,
                    int(values["rendering_version"]), str(values["dep_signature"]),
                    int(values["deletion_generation"]), stamp,
                ),
            )
            con.execute(
                "DELETE FROM embedding_jobs WHERE owner_id = ? AND workspace_id = ? AND memory_id = ? "
                "AND source_revision = ? AND profile_id = ?;",
                (owner_id, workspace_id, memory_id, int(source_revision), self.profile_id),
            )
            return True

    def delete_entry(self, owner_id: str, workspace_id: str, memory_id: str) -> int:
        with self.store.write_transaction() as con:
            cur = con.execute(
                "DELETE FROM search_vectors WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;",
                (owner_id, workspace_id, memory_id),
            )
            con.execute(
                "DELETE FROM embedding_jobs WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;",
                (owner_id, workspace_id, memory_id),
            )
            return int(cur.rowcount)

    def search_scoped(
        self,
        *,
        owner_id: str,
        workspace_ids: Iterable[str],
        query_vector: Sequence[float],
        limit: int = 10,
    ) -> List[VectorHit]:
        query = normalize_vector(query_vector)
        workspaces = sorted(set(str(w) for w in workspace_ids if w))
        if not workspaces or limit <= 0:
            return []
        placeholders = ", ".join("?" for _ in workspaces)
        hits: List[VectorHit] = []
        with self.store.read_connection() as con:
            rows = con.execute(
                f"""
                SELECT sv.workspace_id, sv.memory_id, sv.source_revision, sv.profile_id, sv.dimensions,
                       sv.vector_blob, sv.content_hash, sv.search_generation,
                       se.source_revision AS indexed_revision, se.rendered_text,
                       ms.search_generation AS current_generation
                FROM search_vectors sv
                JOIN search_entries se ON se.owner_id = sv.owner_id
                    AND se.workspace_id = sv.workspace_id AND se.memory_id = sv.memory_id
                JOIN memory_scopes ms ON ms.owner_id = sv.owner_id AND ms.workspace_id = sv.workspace_id
                JOIN memories m ON m.owner_id = sv.owner_id AND m.workspace_id = sv.workspace_id
                    AND m.memory_id = sv.memory_id
                WHERE sv.owner_id = ? AND sv.workspace_id IN ({placeholders})
                  AND sv.profile_id = ? AND m.index_policy = 'normal'
                  AND m.lifecycle IN ('current', 'historical')
                  AND sv.source_revision = se.source_revision
                  AND sv.search_generation = ms.search_generation;
                """,
                [owner_id, *workspaces, self.profile_id],
            ).fetchall()
            # The query above cannot compare a per-row rendered-text hash with a
            # parameter. Filter that final integrity check in Python while keeping
            # scope, lifecycle and generation filtering in SQLite.
            rows = [r for r in rows if r["content_hash"] == content_hash(r["rendered_text"])]
            for row in rows:
                dims = int(row["dimensions"])
                if dims != len(query):
                    continue
                try:
                    vector = unpack_vector(row["vector_blob"], dims)
                except (TypeError, ValueError, struct.error):
                    continue
                score = sum(a * b for a, b in zip(query, vector))
                if math.isfinite(score):
                    hits.append(
                        VectorHit(
                            str(row["memory_id"]), int(row["source_revision"]),
                            str(row["workspace_id"]), float(score), self.profile_id,
                        )
                    )
        hits.sort(key=lambda item: (-item.score, item.memory_id))
        return hits[:limit]

