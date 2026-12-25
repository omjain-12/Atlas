"""Bounded background embedding worker; canonical memory writes stay synchronous."""

from __future__ import annotations

from typing import Any, Dict, Optional

from .embeddings import EmbedderProtocol
from .longterm.vector import SQLiteVectorSearchProvider


class EmbeddingIndexWorker:
    def __init__(self, store, embedder: EmbedderProtocol, *, lease_seconds: int = 120) -> None:
        self.store = store
        self.embedder = embedder
        self.lease_seconds = lease_seconds
        self.provider = SQLiteVectorSearchProvider(store, embedder.profile_id)

    def ensure_profile(self) -> Dict[str, Any]:
        return self.store.create_embedding_profile(
            self.embedder.profile_id,
            "local-exact",
            self.embedder.model_id,
            self.embedder.dimensions,
        )

    def process_batch(self, *, limit: int = 8) -> Dict[str, int]:
        self.ensure_profile()
        jobs = self.store.claim_embedding_jobs(
            profile_id=self.embedder.profile_id,
            limit=limit,
            lease_seconds=self.lease_seconds,
        )
        processed = failed = attached = 0
        for job in jobs:
            processed += 1
            try:
                # Fetch the rendered text only after claiming. Model work is
                # deliberately outside the write transaction.
                with self.store.read_connection() as con:
                    row = con.execute(
                        """
                        SELECT se.rendered_text, se.source_revision
                               , se.rendering_version, se.dep_signature
                        FROM search_entries se
                        WHERE se.owner_id = ? AND se.workspace_id = ? AND se.memory_id = ?;
                        """,
                        (job["owner_id"], job["workspace_id"], job["memory_id"]),
                    ).fetchone()
                if row is None or int(row["source_revision"]) != int(job["source_revision"]):
                    raise ValueError("Search entry is stale or unavailable.")
                vector = self.embedder.encode_passage(row["rendered_text"])
                ok = self.provider.attach_embedding_guarded(
                    owner_id=job["owner_id"],
                    workspace_id=job["workspace_id"],
                    memory_id=job["memory_id"],
                    source_revision=int(job["source_revision"]),
                    vector=vector,
                    expected_deletion_generation=int(job["expected_deletion_generation"]),
                    expected_rendering_version=int(job["rendering_version"]),
                    expected_dep_signature=str(job["dep_signature"]),
                    lease_token=str(job.get("lease_token") or ""),
                )
                if not ok:
                    raise ValueError("Guard rejected stale, restricted, or changed memory.")
                attached += 1
            except Exception as exc:
                failed += 1
                message = str(exc)
                stale = any(
                    marker in message.casefold()
                    for marker in ("stale", "guard rejected", "restricted", "unavailable")
                )
                retryable = not stale
                self.store.fail_embedding_job(
                    job["job_id"], message, retry=retryable,
                    reason_code="stale_attachment" if stale else "worker_error",
                )
        return {"claimed": len(jobs), "processed": processed, "attached": attached, "failed": failed}

    def reconcile_pending(self) -> int:
        return self.store.reconcile_embedding_jobs(profile_id=self.embedder.profile_id)

