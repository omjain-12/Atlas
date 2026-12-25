"""Evaluate lexical and semantic candidate quality on a small labeled JSONL set."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import statistics
import time
from typing import Callable, Iterable, List, Sequence


@dataclass(frozen=True)
class RetrievalCase:
    query: str
    relevant_ids: frozenset[str]
    forbidden_ids: frozenset[str] = frozenset()


def load_cases(path: Path) -> List[RetrievalCase]:
    cases: List[RetrievalCase] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        cases.append(
            RetrievalCase(
                query=str(row["query"]),
                relevant_ids=frozenset(str(x) for x in row.get("relevant_ids", [])),
                forbidden_ids=frozenset(str(x) for x in row.get("forbidden_ids", [])),
            )
        )
    return cases


def evaluate_cases(
    cases: Iterable[RetrievalCase],
    retrieve: Callable[[str], Sequence[str]],
    *,
    limit: int = 10,
) -> dict:
    if limit <= 0:
        raise ValueError("limit must be positive")
    rows = list(cases)
    recalls: List[float] = []
    precisions: List[float] = []
    no_answer_total = no_answer_correct = false_recall = 0
    latencies_ms: List[float] = []
    for case in rows:
        started = time.perf_counter()
        candidate_ids = [str(x) for x in retrieve(case.query)][:limit]
        latencies_ms.append((time.perf_counter() - started) * 1000.0)
        candidate_set = set(candidate_ids)
        if case.relevant_ids:
            recalls.append(len(candidate_set & case.relevant_ids) / len(case.relevant_ids))
            precisions.append(len(candidate_set & case.relevant_ids) / max(1, len(candidate_ids)))
        else:
            no_answer_total += 1
            no_answer_correct += int(not candidate_set)
        false_recall += int(bool(candidate_set & case.forbidden_ids))
    return {
        "queries": len(rows),
        "recall_at_limit": statistics.fmean(recalls) if recalls else 0.0,
        "precision_at_limit": statistics.fmean(precisions) if precisions else 0.0,
        "no_answer_accuracy": (no_answer_correct / no_answer_total) if no_answer_total else 1.0,
        "false_recall_rate": (false_recall / len(rows)) if rows else 0.0,
        "p50_latency_ms": statistics.median(latencies_ms) if latencies_ms else 0.0,
        "p95_latency_ms": sorted(latencies_ms)[max(0, int(len(latencies_ms) * 0.95) - 1)] if latencies_ms else 0.0,
    }


def _build_retrievers(args, cases: List[RetrievalCase]):
    from memory import HashEmbedder, MemoryService, RetrievalRequest, semantic_shadow_search

    service = MemoryService(db_path=args.db, owner_id=args.owner, workspace_id=args.workspace)
    principal = service.default_principal(workspace_id=args.workspace)
    embedder = HashEmbedder(profile_id=args.profile, dimensions=args.dimensions)

    def lexical(query: str) -> Sequence[str]:
        bundle = service.retrieve(RetrievalRequest(principal=principal, topic_query=query))
        return [fact.memory_id for fact in bundle.facts]

    def semantic(query: str) -> Sequence[str]:
        result = semantic_shadow_search(
            service.store,
            owner_id=args.owner,
            workspace_ids=[args.workspace],
            query=query,
            embedder=embedder,
            limit=args.limit,
        )
        return [hit.memory_id for hit in result.candidates]

    return service, lexical, semantic


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--queries", type=Path, required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--workspace", default="default")
    parser.add_argument("--profile", default="fake-hash-v1")
    parser.add_argument("--dimensions", type=int, default=32)
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    cases = load_cases(args.queries)
    service, lexical, semantic = _build_retrievers(args, cases)
    try:
        result = {
            "lexical": evaluate_cases(cases, lexical, limit=args.limit),
            "semantic_shadow": evaluate_cases(cases, semantic, limit=args.limit),
        }
        print(json.dumps(result, indent=2))
    finally:
        service.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

