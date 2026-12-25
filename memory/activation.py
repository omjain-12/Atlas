"""Release-gated activation for semantic retrieval."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .embeddings import EmbedderProtocol
from .models import SemanticMode


@dataclass(frozen=True)
class ActivationDecision:
    approved: bool
    reasons: tuple[str, ...]
    recall_gain: float
    precision_delta: float
    false_recall_rate: float


def evaluate_activation(
    baseline: Mapping[str, Any],
    hybrid: Mapping[str, Any],
    *,
    min_recall_gain: float = 0.10,
    max_precision_loss: float = 0.02,
    max_false_recall_rate: float = 0.0,
) -> ActivationDecision:
    base_recall = float(baseline.get("recall_at_limit", 0.0))
    hybrid_recall = float(hybrid.get("recall_at_limit", 0.0))
    precision_delta = float(hybrid.get("precision_at_limit", 0.0)) - float(
        baseline.get("precision_at_limit", 0.0)
    )
    false_recall = float(hybrid.get("false_recall_rate", 1.0))
    reasons: list[str] = []
    if hybrid_recall - base_recall < min_recall_gain:
        reasons.append("semantic_recall_gain_below_threshold")
    if precision_delta < -max_precision_loss:
        reasons.append("semantic_precision_loss_above_threshold")
    if false_recall > max_false_recall_rate:
        reasons.append("semantic_false_recall_detected")
    return ActivationDecision(
        approved=not reasons,
        reasons=tuple(reasons),
        recall_gain=hybrid_recall - base_recall,
        precision_delta=precision_delta,
        false_recall_rate=false_recall,
    )


def activate_calibrated_profile(
    service,
    *,
    owner_id: str,
    workspace_id: str,
    embedder: EmbedderProtocol,
    decision: ActivationDecision,
    mode: SemanticMode = "hybrid",
) -> None:
    if not decision.approved:
        raise ValueError("Semantic activation gate rejected: " + ", ".join(decision.reasons))
    if mode == "disabled":
        raise ValueError("Activation mode must be shadow or hybrid.")
    service.configure_semantic_index(
        embedder,
        activate=True,
        enable_search=True,
        semantic_mode=mode,
        workspace_id=workspace_id,
    )

