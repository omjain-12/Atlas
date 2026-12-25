"""Parameterized leak checks and transient context lifetime tests."""
import json
import pytest
from memory.retention import (DiagnosticSegmentStore, bind_retention_context, build_retention_context,
    get_retention_context, scrub_diagnostic_payload, should_suppress_screenshot_persistence,
    should_suppress_trace_persistence)

SENTINEL = "MEMORY_SENTINEL_private_42"


@pytest.mark.parametrize("mode", ["normal", "no_save", "temporary"])
@pytest.mark.parametrize("field", ["prompt", "content", "summary", "answer", "messages", "error",
    "observation", "worker_kwargs", "instructions", "screenshot_data_uri", "ephemeral_memory_bundle", "unknown_prose"])
def test_raw_content_absent_from_minimized_diagnostics(mode, field):
    ctx = build_retention_context(retention_mode=mode)
    raw = {"event": "test_event", "duration_ms": 1, field: {"nested": [SENTINEL]}}
    result = scrub_diagnostic_payload(raw, ctx)
    assert SENTINEL not in json.dumps(result)
    assert result["duration_ms"] == 1


@pytest.mark.parametrize("mode", ["no_save", "temporary"])
def test_private_modes_disable_disk_and_screenshot_retention(mode):
    ctx = build_retention_context(retention_mode=mode)
    assert should_suppress_trace_persistence(ctx)
    assert should_suppress_screenshot_persistence(ctx)


def test_nested_retention_context_restores_after_exception():
    before = get_retention_context()
    outer = build_retention_context(owner_id="alice")
    inner = build_retention_context(retention_mode="temporary")
    with bind_retention_context(outer):
        with pytest.raises(RuntimeError):
            with bind_retention_context(inner):
                assert get_retention_context() == inner
                raise RuntimeError("injected")
        assert get_retention_context() == outer
    assert get_retention_context() == before


@pytest.mark.parametrize("selector", ["conversation", "memory", "scope"])
def test_diagnostic_invalidation_preserves_other_owners(selector):
    store = DiagnosticSegmentStore()
    ctx = build_retention_context(diagnostic_mode="verbose_ephemeral")
    for owner in ["alice", "bob"]:
        store.record(owner_id=owner, workspace_id="work", conversation_id="private",
            memory_dependency_ids=["memory-1"], event_kind="test", payload={"content": SENTINEL}, ctx=ctx)
    kwargs = {"conversation_id": "private"} if selector == "conversation" else {"memory_ids": ["memory-1"]} if selector == "memory" else {}
    assert store.invalidate(owner_id="alice", workspace_id="work", **kwargs) == 1
    assert not store.list_segments("alice")
    assert len(store.list_segments("bob")) == 1
