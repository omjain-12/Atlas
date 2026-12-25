"""Contract tests for FrontDoor models, schemas, retention scrubbing, and disclosure defaults."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from memory import (
    FrontDoorPolicyContext,
    FrontDoorReasonCode,
    MainAgentHandoff,
    MemoryAnswer,
    MemoryContextBundle,
    FrontDoorDecision,
    FrontDoorDisposition,
    FrontDoorModelOutput,
    MemoryMetrics,
    PrincipalScope,
    RetentionContext,
)
from memory.models import ContactRef, RetrievedFact
from memory.retention import scrub_diagnostic_payload


def test_all_dispositions_and_reason_codes_round_trip() -> None:
    for disp in FrontDoorDisposition:
        dec = FrontDoorDecision(
            disposition=disp,
            policy_reason_codes=[FrontDoorReasonCode.DETERMINISTIC_FASTPATH.value],
            bundle_id="bnd_1",
            bundle_generation=3,
        )
        raw = dec.model_dump(mode="json")
        restored = FrontDoorDecision.model_validate(raw)
        assert restored.disposition == disp
        assert restored.schema_version == 1
        assert restored.bundle_generation == 3


def test_unknown_fields_forbidden_on_front_door_strict_models() -> None:
    with pytest.raises(ValidationError):
        MemoryAnswer.model_validate({"text": "Hi", "memory_refs": [], "extra_field": 1})

    with pytest.raises(ValidationError):
        FrontDoorModelOutput.model_validate(
            {
                "disposition": "respond",
                "response_text": "Hi",
                "memory_refs": [("m1", 1)],
                "unexpected": "boom",
            }
        )

    with pytest.raises(ValidationError):
        FrontDoorModelOutput.model_validate(
            {
                "disposition": "handoff",
                "required_capabilities": ["shell_admin"],
            }
        )

    with pytest.raises(ValidationError):
        FrontDoorDecision.model_validate(
            {"disposition": "handoff", "unknown": True}
        )

    with pytest.raises(ValidationError):
        MainAgentHandoff.model_validate(
            {"original_objective": "Open app", "privilege": "admin"}
        )

    with pytest.raises(ValidationError):
        FrontDoorPolicyContext.model_validate(
            {"owner_id": "o1", "workspace_id": "default", "bypass": True}
        )


def test_handoff_preserves_generation_pins_and_advisory_capabilities() -> None:
    handoff = MainAgentHandoff(
        original_objective="Check live pricing on example.com",
        bundle_id="bnd_abc",
        bundle_generation=7,
        bundle_deletion_generation=2,
        handoff_reason="Fresh web lookup needed.",
        required_capabilities=["browser"],
        reason_codes=[FrontDoorReasonCode.FRESH_INFO_REQUIRED.value],
        retention_mode="no_save",
    )
    assert handoff.original_objective == "Check live pricing on example.com"
    assert handoff.bundle_generation == 7
    assert handoff.bundle_deletion_generation == 2
    assert handoff.required_capabilities == ["browser"]
    assert handoff.retention_mode == "no_save"


def test_memory_metrics_contains_front_door_observability_counters() -> None:
    metrics = MemoryMetrics()
    assert metrics.front_door_calls_total == 0
    assert metrics.front_door_model_calls_total == 0
    assert metrics.front_door_route_counts == {}
    assert metrics.front_door_deterministic_fastpath_total == 0
    assert metrics.front_door_invalid_model_output_total == 0
    assert metrics.front_door_unsupported_claim_total == 0
    assert metrics.front_door_fallback_total == 0
    assert metrics.front_door_handoff_total == 0
    assert metrics.front_door_latency_ms == 0.0
    assert metrics.front_door_tokens_used == 0
    assert metrics.main_planner_calls_avoided == 0
    assert metrics.front_door_bundle_generation_mismatch_total == 0
    assert metrics.front_door_answer_rejected_reason_counts == {}


def test_retention_scrubs_front_door_prose_while_preserving_route_telemetry() -> None:
    ctx = RetentionContext(
        retention_mode="normal",
        diagnostic_mode="minimized",
        owner_id="owner_1",
        workspace_id="default",
        conversation_id="c1",
    )
    payload = {
        "disposition": "respond",
        "policy_reason_codes": ["deterministic_fastpath"],
        "required_capabilities": ["browser"],
        "bundle_id": "bnd_1",
        "bundle_generation": 4,
        "fact_count": 2,
        "conflict_count": 0,
        "missing_slot_count": 0,
        "latency_ms": 12.5,
        "tokens_used": 0,
        "response_text": "Om Jain lives in Austin and email is maya@acme.example",
        "clarification_question": "Which Maya do you mean?",
        "front_door_decision": {"response_text": "secret"},
        "front_door_handoff": {"original_objective": "secret"},
    }
    scrubbed = scrub_diagnostic_payload(payload, ctx)
    assert scrubbed["disposition"] == "respond"
    assert scrubbed["policy_reason_codes"] == ["deterministic_fastpath"]
    assert scrubbed["bundle_generation"] == 4
    assert scrubbed["fact_count"] == 2
    assert scrubbed["response_text"] == "<minimized>"
    assert scrubbed["clarification_question"] == "<minimized>"
    assert scrubbed["front_door_decision"] == "<omitted_ephemeral_memory>"
    assert scrubbed["front_door_handoff"] == "<omitted_ephemeral_memory>"
