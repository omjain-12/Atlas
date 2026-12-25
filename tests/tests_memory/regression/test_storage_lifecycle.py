"""Durability, transactional state and update/delete behavior through the service."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import sqlite3
import pytest
from memory import (ControlRequest, InspectRequest, MemoryService, ProposedForget,
                    RetrievalRequest, StaleRevisionError)


@pytest.mark.parametrize("value", ["concise", "detailed", "bullet points", "formal", "plain language",
                                   "हिन्दी", "日本語", "Español", "français", "العربية"])
def test_preference_survives_restart(h, value):
    assert h.save(value).saved_ids
    restarted = MemoryService(db_path=h.root / "memory.sqlite3", owner_id="alice", clock=h.clock)
    try:
        page = restarted.inspect(InspectRequest(principal=h.principal))
        assert any(x.display_value == value for x in page.items)
    finally:
        restarted.store.close()


@pytest.mark.parametrize("replay_kind", ["same_request", "new_operation_same_source"])
def test_capture_idempotency(h, replay_kind):
    request = h.request()
    first = h.service.capture(request)
    assert first.saved_ids
    if replay_kind == "new_operation_same_source":
        request = request.model_copy(update={"operation_id": "another-operation"})
    second = h.service.capture(request)
    assert second.replayed_receipt
    assert len([x for x in h.items() if x.predicate == "preference.response_style"]) == 1


@pytest.mark.parametrize("replacement", ["detailed", "plain prose", "short sentences"])
def test_edit_changes_revision_and_rejects_stale_edit(h, replacement):
    h.save()
    item = next(x for x in h.items() if x.predicate == "preference.response_style")
    request = ControlRequest(principal=h.principal, conversation_id="edit", control_kind="edit",
        memory_id=item.memory_id, expected_revision=item.revision, new_value_text=replacement)
    h.service.process_controls(request)
    changed = next(x for x in h.items() if x.memory_id == item.memory_id)
    assert changed.revision > item.revision
    assert changed.display_value == replacement
    with pytest.raises(StaleRevisionError):
        h.service.process_controls(request.model_copy(update={"operation_id": "stale-edit"}))


@pytest.mark.parametrize("selector", ["item", "predicate", "full_scope"])
def test_forget_stays_deleted_after_rebuild_restart_and_replay(h, selector):
    request = h.request()
    receipt = h.service.capture(request)
    h.save("English", predicate="preference.language", conversation_id="independent")
    target = ProposedForget(scope_kind=selector, target_memory_ids=receipt.saved_ids if selector == "item" else [],
        target_predicates=["preference.response_style"] if selector == "predicate" else [],
        explicit_broad_confirm=selector == "full_scope")
    control = ControlRequest(principal=h.principal, conversation_id="delete", control_kind="forget", forget_selector=target)
    result = h.service.process_controls(control)
    assert result.deleted_count > 0
    repeated = h.service.process_controls(control)
    assert repeated.replayed_receipt and repeated.receipt_id == result.receipt_id
    h.service.store.rebuild_scope_index("alice", "work")
    h.service.capture(request.model_copy(update={"operation_id": "replay-after-delete"}))
    restarted = MemoryService(db_path=h.root / "memory.sqlite3", owner_id="alice", clock=h.clock)
    try:
        items = restarted.inspect(InspectRequest(principal=h.principal)).items
        assert not any(x.predicate == "preference.response_style" for x in items)
        if selector != "full_scope":
            assert any(x.predicate == "preference.language" for x in items)
    finally:
        restarted.store.close()


def test_transaction_rollback_does_not_partially_change_settings(h):
    with pytest.raises(RuntimeError, match="injected"):
        with h.service.store.write_transaction() as con:
            con.execute("UPDATE memory_scopes SET memory_enabled=0 WHERE owner_id = ?", ("alice",))
            raise RuntimeError("injected transaction failure")
    assert h.service.get_settings(h.principal).memory_enabled


def test_concurrent_same_event_commits_once(h, monkeypatch):
    # Force all writers to read the same snapshot before any may commit.
    import memory.service as service_module
    original = service_module.load_resolution_snapshot
    barrier = Barrier(4)
    def synchronized_snapshot(*args, **kwargs):
        snapshot = original(*args, **kwargs)
        barrier.wait(timeout=10)
        return snapshot
    monkeypatch.setattr(service_module, "load_resolution_snapshot", synchronized_snapshot)
    request = h.request()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: h.service.capture(request), range(4)))
    assert any(r.saved_ids for r in results)
    assert len([x for x in h.items() if x.predicate == "preference.response_style"]) == 1


def test_index_integrity_after_delete(h):
    contact = h.contact()
    h.service.process_controls(ControlRequest(principal=h.principal, conversation_id="delete",
        control_kind="forget", forget_selector=ProposedForget(scope_kind="entity", target_entity_names=["Priya Rao"])))
    with h.service.store.read_connection() as con:
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("SELECT count(*) FROM memories WHERE memory_id=?", (contact.memory_id,)).fetchone()[0] == 0


@pytest.mark.parametrize("page_size", [1, 2, 5])
def test_inspection_pagination_has_no_duplicates_or_missing_items(h, page_size):
    for index in range(7):
        receipt = h.service.save_explicit_contact(h.principal, person_name=f"Person {chr(65 + index)}",
            predicate="contact.email", value=f"person{index}@example.com", conversation_id=f"person-{index}")
        assert receipt.saved_ids
    expected = {item.memory_id for item in h.items()}
    seen, cursor, cursors = [], None, set()
    for _ in range(100):
        page = h.service.inspect(InspectRequest(principal=h.principal, limit=page_size, cursor=cursor))
        assert len(page.items) <= page_size
        seen.extend(x.memory_id for x in page.items)
        cursor = page.next_cursor
        if cursor is None:
            break
        assert cursor not in cursors, "pagination cursor cycle"
        cursors.add(cursor)
    else:
        pytest.fail("pagination did not terminate")
    assert len(seen) == len(set(seen)) and set(seen) == expected
