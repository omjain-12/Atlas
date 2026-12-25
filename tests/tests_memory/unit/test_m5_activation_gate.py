from __future__ import annotations

import pytest

from memory import (
    HashEmbedder,
    MemoryQueryPlan,
    OwnerSettings,
    PrincipalScope,
    RetrievalRequest,
    activate_calibrated_profile,
    evaluate_activation,
)
from memory.retrieval_policy import build_effective_query_plan


def test_activation_requires_recall_gain_and_zero_false_recall() -> None:
    baseline = {"recall_at_limit": 0.50, "precision_at_limit": 0.90}
    hybrid = {"recall_at_limit": 0.61, "precision_at_limit": 0.89, "false_recall_rate": 0.0}
    decision = evaluate_activation(baseline, hybrid)
    assert decision.approved is True
    assert decision.recall_gain == pytest.approx(0.11)


def test_activation_rejects_false_recall() -> None:
    decision = evaluate_activation(
        {"recall_at_limit": 0.50, "precision_at_limit": 0.90},
        {"recall_at_limit": 0.70, "precision_at_limit": 0.90, "false_recall_rate": 0.01},
    )
    assert decision.approved is False
    assert "semantic_false_recall_detected" in decision.reasons


def test_untrusted_base_plan_cannot_enable_semantic_mode() -> None:
    principal = PrincipalScope(owner_id="owner", workspace_id="work")
    settings = OwnerSettings(
        owner_id="owner", workspace_id="work", memory_enabled=True,
        capture_enabled=True, retrieval_enabled=True,
    )
    untrusted = MemoryQueryPlan(
        principal=principal,
        raw_user_query="find something",
        semantic_mode="hybrid",
    )
    plan = build_effective_query_plan(
        RetrievalRequest(principal=principal, query_plan=untrusted),
        settings,
        readable_workspaces=["work"],
    )
    assert plan.semantic_mode == "disabled"


def test_activation_enables_only_an_approved_profile(tmp_path) -> None:
    from memory import MemoryService, MemorySettingsUpdate, PrincipalScope

    service = MemoryService(db_path=tmp_path / "activation.sqlite3", owner_id="owner")
    principal = PrincipalScope(owner_id="owner", workspace_id="work")
    service.update_settings(
        principal,
        MemorySettingsUpdate(memory_enabled=True, capture_enabled=True, retrieval_enabled=True),
    )
    try:
        with pytest.raises(ValueError):
            activate_calibrated_profile(
                service,
                owner_id="owner",
                workspace_id="work",
                embedder=HashEmbedder(),
                decision=evaluate_activation({}, {}),
            )
        decision = evaluate_activation(
            {"recall_at_limit": 0.50, "precision_at_limit": 0.90},
            {"recall_at_limit": 0.61, "precision_at_limit": 0.90, "false_recall_rate": 0.0},
        )
        activate_calibrated_profile(
            service,
            owner_id="owner",
            workspace_id="work",
            embedder=HashEmbedder(),
            decision=decision,
        )
        assert service.semantic_search_enabled is True
        assert service.semantic_default_mode == "hybrid"
    finally:
        service.store.close()

