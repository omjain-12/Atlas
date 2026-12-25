"""Owner- and workspace-scoped SQLite repository with serialized writer locks."""

from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import threading
import uuid
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

from ..models import (
    ContextKind,
    ContextRecord,
    DeletionBarrierRecord,
    EntityRecord,
    LearningRuleRecord,
    MemoryRecord,
    MemoryUnavailableError,
    MemorySettingsUpdate,
    OwnerSettings,
    ProvenanceRecord,
    ScopeState,
    utc_now_iso,
)
from .indexing import sync_search_for_memory
from .schema import StorageCapabilities, check_and_migrate, configure_connection_pragmas

_DB_LOCKS_GUARD = threading.Lock()
_DB_LOCKS: Dict[str, threading.RLock] = {}


def _get_db_lock(db_key: str) -> threading.RLock:
    with _DB_LOCKS_GUARD:
        lock = _DB_LOCKS.get(db_key)
        if lock is None:
            lock = threading.RLock()
            _DB_LOCKS[db_key] = lock
        return lock


def _placeholders(count: int) -> str:
    return ", ".join("?" for _ in range(count))


def self_entity_id(owner_id: str, workspace_id: str) -> str:
    return f"{owner_id}:{workspace_id}:self"


def default_context_id(owner_id: str, workspace_id: str) -> str:
    return f"{owner_id}:{workspace_id}:real_world"


def row_to_memory(row: sqlite3.Row) -> MemoryRecord:
    return MemoryRecord(
        owner_id=row["owner_id"],
        workspace_id=row["workspace_id"],
        memory_id=row["memory_id"],
        revision=int(row["revision"]),
        kind=row["kind"],
        subject_entity_id=row["subject_entity_id"],
        context_kind=row["context_kind"],
        context_id=row["context_id"],
        slot_key=row["slot_key"],
        is_single_valued=bool(row["is_single_valued"]),
        predicate=row["predicate"],
        value_type=row["value_type"],
        value_text=row["value_text"],
        object_entity_id=row["object_entity_id"],
        note_text=row["note_text"],
        qualifiers_json=row["qualifiers_json"],
        lifecycle=row["lifecycle"],
        history_reason=row["history_reason"],
        valid_from=row["valid_from"],
        valid_to=row["valid_to"],
        temporal_precision=row["temporal_precision"],
        expires_at=row["expires_at"],
        capture_mode=row["capture_mode"],
        retention_intent=row["retention_intent"],
        evidence_kind=row["evidence_kind"],
        use_scope=row["use_scope"],
        index_policy=row["index_policy"],
        policy_version=int(row["policy_version"]),
        registry_version=int(row["registry_version"]),
        last_source_event_id=row["last_source_event_id"],
        last_source_conv_id=row["last_source_conv_id"],
        last_source_msg_pos=int(row["last_source_msg_pos"]),
        last_source_time=row["last_source_time"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        last_verified_at=row["last_verified_at"],
    )


def row_to_entity(row: sqlite3.Row) -> EntityRecord:
    return EntityRecord(
        owner_id=row["owner_id"],
        workspace_id=row["workspace_id"],
        entity_id=row["entity_id"],
        entity_type=row["entity_type"],
        context_kind=row["context_kind"],
        context_id=row["context_id"],
        is_self=bool(row["is_self"]),
        created_at=row["created_at"],
    )


def row_to_rule(row: sqlite3.Row) -> LearningRuleRecord:
    return LearningRuleRecord(
        owner_id=row["owner_id"],
        workspace_id=row["workspace_id"],
        rule_id=row["rule_id"],
        rule_scope=row["rule_scope"],
        target_predicate=row["target_predicate"],
        target_entity_id=row["target_entity_id"],
        target_selector_text=row["target_selector_text"],
        rule_effect=row["rule_effect"],
        created_from_conv_id=row["created_from_conv_id"],
        created_at=row["created_at"],
    )


class SQLiteMemoryStore:
    """Thread-safe per-operation SQLite storage with serialized writes."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        journal_mode: str = "WAL",
        busy_timeout_ms: int = 10000,
        allow_fts_degraded: bool = True,
        clock: Callable[[], str] = utc_now_iso,
    ) -> None:
        self.db_path = str(db_path)
        self.is_memory_db = self.db_path == ":memory:"
        self.journal_mode = "DELETE" if self.is_memory_db else journal_mode
        self.busy_timeout_ms = busy_timeout_ms
        self.allow_fts_degraded = allow_fts_degraded
        self.clock = clock
        self._lock = _get_db_lock(
            f"mem:{id(self)}" if self.is_memory_db else str(Path(self.db_path).resolve())
        )
        self._shared_mem_con: Optional[sqlite3.Connection] = None

        if not self.is_memory_db:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            con = self._open_raw_connection()
            try:
                self.capabilities: StorageCapabilities = check_and_migrate(
                    con,
                    journal_mode=self.journal_mode,
                    busy_timeout_ms=self.busy_timeout_ms,
                    allow_fts_degraded=self.allow_fts_degraded,
                )
            finally:
                if not self.is_memory_db:
                    con.close()
                else:
                    self._shared_mem_con = con

    def _open_raw_connection(self) -> sqlite3.Connection:
        if self.is_memory_db and self._shared_mem_con is not None:
            return self._shared_mem_con
        try:
            con = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False)
        except sqlite3.Error as exc:
            raise MemoryUnavailableError(f"Failed to open memory store: {type(exc).__name__}") from exc
        con.row_factory = sqlite3.Row
        return con

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            con = self._open_raw_connection()
            try:
                configure_connection_pragmas(
                    con, journal_mode=self.journal_mode, busy_timeout_ms=self.busy_timeout_ms
                )
                yield con
            except sqlite3.Error as exc:
                raise MemoryUnavailableError(f"Memory database read failed: {type(exc).__name__}") from exc
            finally:
                if not self.is_memory_db:
                    con.close()

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            con = self._open_raw_connection()
            try:
                configure_connection_pragmas(
                    con, journal_mode=self.journal_mode, busy_timeout_ms=self.busy_timeout_ms
                )
                if con.in_transaction:
                    yield con
                else:
                    con.execute("BEGIN IMMEDIATE;")
                    try:
                        yield con
                    except BaseException:
                        if con.in_transaction:
                            con.execute("ROLLBACK;")
                        raise
                    else:
                        con.execute("COMMIT;")
            except sqlite3.IntegrityError:
                raise
            except sqlite3.Error as exc:
                raise MemoryUnavailableError(f"Memory database write failed: {type(exc).__name__}") from exc
            finally:
                if not self.is_memory_db:
                    con.close()

    def checkpoint_wal(self) -> None:
        if self.is_memory_db:
            return
        with self._lock:
            con = self._open_raw_connection()
            try:
                if self.capabilities.journal_mode == "wal":
                    con.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except sqlite3.Error:
                pass
            finally:
                con.close()

    def close(self) -> None:
        with self._lock:
            if self._shared_mem_con is not None:
                self._shared_mem_con.close()
                self._shared_mem_con = None

    # --- Scope & Settings ---

    def ensure_scope(
        self,
        owner_id: str,
        workspace_id: str,
        *,
        display_label: Optional[str] = None,
        now_iso: Optional[str] = None,
    ) -> ScopeState:
        stamp = now_iso or self.clock()
        self_id = self_entity_id(owner_id, workspace_id)
        ctx_id = default_context_id(owner_id, workspace_id)
        with self.write_transaction() as con:
            con.execute(
                """
                INSERT OR IGNORE INTO memory_scopes (
                    owner_id, workspace_id, display_label, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?);
                """,
                (owner_id, workspace_id, display_label or owner_id, stamp, stamp),
            )
            con.execute(
                """
                INSERT OR IGNORE INTO contexts (
                    owner_id, workspace_id, context_id, context_kind, label, created_at
                )
                VALUES (?, ?, ?, 'real_world', 'Real World', ?);
                """,
                (owner_id, workspace_id, ctx_id, stamp),
            )
            con.execute(
                """
                INSERT OR IGNORE INTO entities (
                    owner_id, workspace_id, entity_id, entity_type, context_kind, context_id, is_self, created_at
                )
                VALUES (?, ?, ?, 'self', 'real_world', ?, 1, ?);
                """,
                (owner_id, workspace_id, self_id, ctx_id, stamp),
            )
            state = self._get_scope_state_in_tx(con, owner_id, workspace_id)
            assert state is not None
            return state

    def get_scope_state(self, owner_id: str, workspace_id: str) -> Optional[ScopeState]:
        with self.read_connection() as con:
            return self._get_scope_state_in_tx(con, owner_id, workspace_id)

    def _get_scope_state_in_tx(
        self, con: sqlite3.Connection, owner_id: str, workspace_id: str
    ) -> Optional[ScopeState]:
        row = con.execute(
            """
            SELECT s.*, e.entity_id AS self_entity_id
            FROM memory_scopes s
            JOIN entities e
              ON e.owner_id = s.owner_id
             AND e.workspace_id = s.workspace_id
             AND e.is_self = 1
            WHERE s.owner_id = ? AND s.workspace_id = ?;
            """,
            (owner_id, workspace_id),
        ).fetchone()
        if row is None:
            return None
        settings = OwnerSettings(
            owner_id=row["owner_id"],
            workspace_id=row["workspace_id"],
            memory_enabled=bool(row["memory_enabled"]),
            capture_enabled=bool(row["capture_enabled"]),
            retrieval_enabled=bool(row["retrieval_enabled"]),
            include_personal_scope=bool(row["include_personal_scope"]),
            contact_revalidation_days=int(row["contact_revalidation_days"]),
            updated_at=row["updated_at"],
        )
        return ScopeState(
            owner_id=row["owner_id"],
            workspace_id=row["workspace_id"],
            display_label=row["display_label"],
            self_entity_id=row["self_entity_id"],
            mutation_generation=int(row["mutation_generation"]),
            deletion_generation=int(row["deletion_generation"]),
            ingress_sequence=int(row["ingress_sequence"]),
            deletion_cutoff_seq=int(row["deletion_cutoff_seq"]),
            deletion_cutoff_source_time=row["deletion_cutoff_source_time"],
            search_generation=int(row["search_generation"] or 0),
            active_embedding_profile_id=row["active_embedding_profile_id"],
            settings=settings,
        )

    def update_settings(
        self, owner_id: str, workspace_id: str, update: MemorySettingsUpdate
    ) -> OwnerSettings:
        stamp = self.clock()
        self.ensure_scope(owner_id, workspace_id, now_iso=stamp)
        with self.write_transaction() as con:
            cur = self._get_scope_state_in_tx(con, owner_id, workspace_id)
            assert cur is not None
            s = cur.settings
            mem_en = s.memory_enabled if update.memory_enabled is None else update.memory_enabled
            cap_en = s.capture_enabled if update.capture_enabled is None else update.capture_enabled
            ret_en = s.retrieval_enabled if update.retrieval_enabled is None else update.retrieval_enabled
            inc_pers = (
                s.include_personal_scope
                if update.include_personal_scope is None
                else update.include_personal_scope
            )
            reval_days = (
                s.contact_revalidation_days
                if update.contact_revalidation_days is None
                else max(1, int(update.contact_revalidation_days))
            )
            con.execute(
                """
                UPDATE memory_scopes
                SET memory_enabled = ?,
                    capture_enabled = ?,
                    retrieval_enabled = ?,
                    include_personal_scope = ?,
                    contact_revalidation_days = ?,
                    mutation_generation = mutation_generation + 1,
                    updated_at = ?
                WHERE owner_id = ? AND workspace_id = ?;
                """,
                (
                    1 if mem_en else 0,
                    1 if cap_en else 0,
                    1 if ret_en else 0,
                    1 if inc_pers else 0,
                    reval_days,
                    stamp,
                    owner_id,
                    workspace_id,
                ),
            )
            after = self._get_scope_state_in_tx(con, owner_id, workspace_id)
            assert after is not None
            return after.settings

    # --- Helpers for Entities, Names, Contexts, Search Sync, and Topological Delete ---

    def load_entity_names_with_revs(
        self, con: sqlite3.Connection, owner_id: str, workspace_id: str
    ) -> Dict[str, Tuple[str, int]]:
        rows = con.execute(
            """
            SELECT subject_entity_id, value_text, revision
            FROM memories
            WHERE owner_id = ? AND workspace_id = ?
              AND predicate = 'person.name' AND lifecycle = 'current'
            ORDER BY updated_at DESC;
            """,
            (owner_id, workspace_id),
        ).fetchall()
        result: Dict[str, Tuple[str, int]] = {}
        for row in rows:
            if row["subject_entity_id"] not in result and row["value_text"]:
                result[row["subject_entity_id"]] = (row["value_text"], int(row["revision"]))
        return result

    def load_context_labels(
        self, con: sqlite3.Connection, owner_id: str, workspace_id: str
    ) -> Dict[str, Optional[str]]:
        rows = con.execute(
            "SELECT context_id, label FROM contexts WHERE owner_id = ? AND workspace_id = ?;",
            (owner_id, workspace_id),
        ).fetchall()
        return {row["context_id"]: row["label"] for row in rows}

    def expand_deletion_closure(
        self,
        con: sqlite3.Connection,
        owner_id: str,
        workspace_id: str,
        seed_memory_ids: Set[str],
        seed_entity_ids: Set[str],
        removed_rule_ids: Set[str],
    ) -> Tuple[Set[str], Set[str]]:
        """Close over dependencies, entity mentions, and owned assertions/notes."""
        rule_protected = {
            row["target_entity_id"]
            for row in con.execute(
                """
                SELECT rule_id, target_entity_id FROM learning_rules
                WHERE owner_id = ? AND workspace_id = ? AND target_entity_id IS NOT NULL;
                """,
                (owner_id, workspace_id),
            ).fetchall()
            if row["rule_id"] not in removed_rule_ids
        }
        own_self = self_entity_id(owner_id, workspace_id)
        del_entities = {
            eid for eid in seed_entity_ids if eid != own_self and eid not in rule_protected
        }
        del_memories = set(seed_memory_ids)

        changed = True
        while changed:
            changed = False
            if del_entities:
                ph = _placeholders(len(del_entities))
                for row in con.execute(
                    f"""
                    SELECT memory_id FROM memories
                    WHERE owner_id = ? AND workspace_id = ?
                      AND (subject_entity_id IN ({ph}) OR object_entity_id IN ({ph}));
                    """,
                    [owner_id, workspace_id, *del_entities, *del_entities],
                ).fetchall():
                    if row["memory_id"] not in del_memories:
                        del_memories.add(row["memory_id"])
                        changed = True

                for row in con.execute(
                    f"""
                    SELECT memory_id FROM note_entity_refs
                    WHERE owner_id = ? AND workspace_id = ? AND entity_id IN ({ph});
                    """,
                    [owner_id, workspace_id, *del_entities],
                ).fetchall():
                    if row["memory_id"] not in del_memories:
                        del_memories.add(row["memory_id"])
                        changed = True

            if del_memories:
                ph = _placeholders(len(del_memories))
                for row in con.execute(
                    f"""
                    SELECT dependent_memory_id FROM memory_dependencies
                    WHERE owner_id = ? AND workspace_id = ? AND required_memory_id IN ({ph});
                    """,
                    [owner_id, workspace_id, *del_memories],
                ).fetchall():
                    if row["dependent_memory_id"] not in del_memories:
                        del_memories.add(row["dependent_memory_id"])
                        changed = True

        return del_memories, del_entities

    def delete_closed_targets(
        self,
        con: sqlite3.Connection,
        owner_id: str,
        workspace_id: str,
        del_memories: Set[str],
        del_entities: Set[str],
        removed_rule_ids: Set[str],
    ) -> List[str]:
        deleted_entities: List[str] = []
        if del_memories:
            ph = _placeholders(len(del_memories))
            args = [owner_id, workspace_id, *del_memories]
            if self.capabilities.fts5_available:
                fts_rows = con.execute(
                    f"""
                    SELECT fts_rowid FROM search_entries
                    WHERE owner_id = ? AND workspace_id = ? AND memory_id IN ({ph}) AND fts_rowid IS NOT NULL;
                    """,
                    args,
                ).fetchall()
                for frow in fts_rows:
                    try:
                        con.execute("DELETE FROM search_fts WHERE rowid = ?;", (frow["fts_rowid"],))
                    except sqlite3.OperationalError:
                        pass

            con.execute(
                f"DELETE FROM search_entries WHERE owner_id = ? AND workspace_id = ? AND memory_id IN ({ph});",
                args,
            )
            con.execute(
                f"""
                DELETE FROM memory_dependencies
                WHERE owner_id = ? AND workspace_id = ?
                  AND (dependent_memory_id IN ({ph}) OR required_memory_id IN ({ph}));
                """,
                [owner_id, workspace_id, *del_memories, *del_memories],
            )
            con.execute(
                f"DELETE FROM note_entity_refs WHERE owner_id = ? AND workspace_id = ? AND memory_id IN ({ph});",
                args,
            )
            con.execute(
                f"DELETE FROM provenance WHERE owner_id = ? AND workspace_id = ? AND memory_id IN ({ph});",
                args,
            )
            con.execute(
                f"DELETE FROM memories WHERE owner_id = ? AND workspace_id = ? AND memory_id IN ({ph});",
                args,
            )

        if del_entities:
            ph = _placeholders(len(del_entities))
            con.execute(
                f"DELETE FROM note_entity_refs WHERE owner_id = ? AND workspace_id = ? AND entity_id IN ({ph});",
                [owner_id, workspace_id, *del_entities],
            )
            rows = con.execute(
                f"""
                DELETE FROM entities
                WHERE owner_id = ? AND workspace_id = ? AND entity_id IN ({ph}) AND is_self = 0
                RETURNING entity_id;
                """,
                [owner_id, workspace_id, *del_entities],
            ).fetchall()
            deleted_entities = [r[0] for r in rows]

        self.cleanup_orphans(con, owner_id, workspace_id, removed_rule_ids)
        return deleted_entities

    def cleanup_orphans(
        self,
        con: sqlite3.Connection,
        owner_id: str,
        workspace_id: str,
        removed_rule_ids: Optional[Set[str]] = None,
    ) -> None:
        removed = sorted(removed_rule_ids) if removed_rule_ids else []
        rule_filter = f" AND lr.rule_id NOT IN ({_placeholders(len(removed))})" if removed else ""
        con.execute(
            f"""
            DELETE FROM entities
            WHERE owner_id = ?
              AND workspace_id = ?
              AND is_self = 0
              AND NOT EXISTS (
                  SELECT 1 FROM memories m
                  WHERE m.owner_id = entities.owner_id
                    AND m.workspace_id = entities.workspace_id
                    AND (m.subject_entity_id = entities.entity_id OR m.object_entity_id = entities.entity_id)
              )
              AND NOT EXISTS (
                  SELECT 1 FROM note_entity_refs ner
                  WHERE ner.owner_id = entities.owner_id
                    AND ner.workspace_id = entities.workspace_id
                    AND ner.entity_id = entities.entity_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM learning_rules lr
                  WHERE lr.owner_id = entities.owner_id
                    AND lr.workspace_id = entities.workspace_id
                    AND lr.target_entity_id = entities.entity_id{rule_filter}
              );
            """,
            [owner_id, workspace_id, *removed],
        )
        con.execute(
            """
            DELETE FROM contexts
            WHERE owner_id = ?
              AND workspace_id = ?
              AND context_id != ?
              AND NOT EXISTS (
                  SELECT 1 FROM entities e
                  WHERE e.owner_id = contexts.owner_id
                    AND e.workspace_id = contexts.workspace_id
                    AND e.context_id = contexts.context_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM memories m
                  WHERE m.owner_id = contexts.owner_id
                    AND m.workspace_id = contexts.workspace_id
                    AND m.context_id = contexts.context_id
              );
            """,
            (owner_id, workspace_id, default_context_id(owner_id, workspace_id)),
        )

    def delete_procedures_in_tx(
        self,
        con: sqlite3.Connection,
        owner_id: str,
        workspace_id: str,
        *,
        conversation_id: Optional[str] = None,
        all_records: bool = False,
    ) -> List[str]:
        if not all_records and conversation_id is None:
            return []
        if all_records:
            rows = con.execute(
                "SELECT procedure_id FROM procedures WHERE owner_id = ? AND workspace_id = ?;",
                (owner_id, workspace_id),
            ).fetchall()
            con.execute(
                "DELETE FROM procedures WHERE owner_id = ? AND workspace_id = ?;",
                (owner_id, workspace_id),
            )
        else:
            rows = con.execute(
                "SELECT procedure_id FROM procedures WHERE owner_id = ? AND workspace_id = ? "
                "AND source_conversation_id = ?;",
                (owner_id, workspace_id, conversation_id),
            ).fetchall()
            con.execute(
                "DELETE FROM procedures WHERE owner_id = ? AND workspace_id = ? "
                "AND source_conversation_id = ?;",
                (owner_id, workspace_id, conversation_id),
            )
        return [str(row[0]) for row in rows]

    def sync_memories_search(
        self,
        con: sqlite3.Connection,
        owner_id: str,
        workspace_id: str,
        memory_ids: Set[str],
        now_iso: str,
    ) -> None:
        if not memory_ids:
            return
        ent_names = self.load_entity_names_with_revs(con, owner_id, workspace_id)
        ctx_labels = self.load_context_labels(con, owner_id, workspace_id)
        ph = _placeholders(len(memory_ids))
        rows = con.execute(
            f"SELECT * FROM memories WHERE owner_id = ? AND workspace_id = ? AND memory_id IN ({ph});",
            [owner_id, workspace_id, *sorted(memory_ids)],
        ).fetchall()
        for r in rows:
            sync_search_for_memory(
                con,
                owner_id,
                workspace_id,
                row_to_memory(r),
                ent_names,
                ctx_labels,
                now_iso,
                fts_available=self.capabilities.fts5_available,
            )
        profile_row = con.execute(
            "SELECT active_embedding_profile_id FROM memory_scopes "
            "WHERE owner_id = ? AND workspace_id = ?;",
            (owner_id, workspace_id),
        ).fetchone()
        profile_id = profile_row[0] if profile_row else None
        if profile_id:
            self._enqueue_embedding_jobs_in_tx(
                con, owner_id, workspace_id, str(profile_id), set(memory_ids), now_iso
            )

    def rebuild_scope_index(self, owner_id: str, workspace_id: str) -> int:
        """Rebuild search_entries and search_fts from surviving canonical records only."""
        stamp = self.clock()
        self.ensure_scope(owner_id, workspace_id, now_iso=stamp)
        with self.write_transaction() as con:
            if self.capabilities.fts5_available:
                try:
                    con.execute(
                        "DELETE FROM search_fts WHERE owner_id = ? AND workspace_id = ?;",
                        (owner_id, workspace_id),
                    )
                except sqlite3.OperationalError:
                    pass
            con.execute(
                "DELETE FROM search_entries WHERE owner_id = ? AND workspace_id = ?;",
                (owner_id, workspace_id),
            )
            rows = con.execute(
                """
                SELECT * FROM memories
                WHERE owner_id = ? AND workspace_id = ?
                  AND index_policy = 'normal' AND lifecycle IN ('current', 'historical')
                ORDER BY updated_at ASC;
                """,
                (owner_id, workspace_id),
            ).fetchall()
            surviving = [row_to_memory(r) for r in rows]
            ent_names = self.load_entity_names_with_revs(con, owner_id, workspace_id)
            ctx_labels = self.load_context_labels(con, owner_id, workspace_id)
            for mem in surviving:
                sync_search_for_memory(
                    con,
                    owner_id,
                    workspace_id,
                    mem,
                    ent_names,
                    ctx_labels,
                    stamp,
                    fts_available=self.capabilities.fts5_available,
                )
            profile_row = con.execute(
                "SELECT active_embedding_profile_id FROM memory_scopes "
                "WHERE owner_id = ? AND workspace_id = ?;",
                (owner_id, workspace_id),
            ).fetchone()
            if profile_row and profile_row[0]:
                self._enqueue_embedding_jobs_in_tx(
                    con, owner_id, workspace_id, str(profile_row[0]),
                    {mem.memory_id for mem in surviving}, stamp
                )
            return len(surviving)

    # --- Durable semantic indexing (M3/M4) ---

    def create_embedding_profile(
        self,
        profile_id: str,
        provider_id: str,
        model_id: str,
        dimensions: int,
        *,
        now_iso: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not profile_id or dimensions <= 0:
            raise ValueError("A profile id and positive dimensions are required.")
        stamp = now_iso or self.clock()
        with self.write_transaction() as con:
            con.execute(
                """
                INSERT INTO embedding_profiles (profile_id, provider_id, model_id, dimensions, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(profile_id) DO UPDATE SET provider_id = excluded.provider_id,
                    model_id = excluded.model_id, dimensions = excluded.dimensions,
                    status = 'ready', retired_at = NULL;
                """,
                (profile_id, provider_id, model_id, int(dimensions), stamp),
            )
            row = con.execute(
                "SELECT * FROM embedding_profiles WHERE profile_id = ?;", (profile_id,)
            ).fetchone()
            return dict(row)

    def set_active_embedding_profile(
        self,
        owner_id: str,
        workspace_id: str,
        profile_id: Optional[str],
        *,
        now_iso: Optional[str] = None,
    ) -> int:
        stamp = now_iso or self.clock()
        self.ensure_scope(owner_id, workspace_id, now_iso=stamp)
        with self.write_transaction() as con:
            if profile_id is not None:
                profile = con.execute(
                    "SELECT status FROM embedding_profiles WHERE profile_id = ?;", (profile_id,)
                ).fetchone()
                if profile is None or profile["status"] != "ready":
                    raise ValueError(f"Embedding profile is not ready: {profile_id}")
            con.execute(
                "UPDATE memory_scopes SET active_embedding_profile_id = ?, "
                "search_generation = search_generation + 1, updated_at = ? "
                "WHERE owner_id = ? AND workspace_id = ?;",
                (profile_id, stamp, owner_id, workspace_id),
            )
            if profile_id is None:
                return 0
            ids = {
                str(row["memory_id"])
                for row in con.execute(
                    "SELECT memory_id FROM memories WHERE owner_id = ? AND workspace_id = ? "
                    "AND index_policy = 'normal' AND lifecycle IN ('current', 'historical');",
                    (owner_id, workspace_id),
                ).fetchall()
            }
            return self._enqueue_embedding_jobs_in_tx(con, owner_id, workspace_id, profile_id, ids, stamp)

    def retire_embedding_profile(self, profile_id: str, *, now_iso: Optional[str] = None) -> None:
        with self.write_transaction() as con:
            con.execute(
                "UPDATE embedding_profiles SET status = 'retired', retired_at = ? WHERE profile_id = ?;",
                (now_iso or self.clock(), profile_id),
            )

    def get_search_generation(self, owner_id: str, workspace_id: str) -> int:
        with self.read_connection() as con:
            row = con.execute(
                "SELECT search_generation FROM memory_scopes WHERE owner_id = ? AND workspace_id = ?;",
                (owner_id, workspace_id),
            ).fetchone()
            return int(row[0]) if row else 0

    def enqueue_embedding_jobs(
        self,
        owner_id: str,
        workspace_id: str,
        profile_id: str,
        *,
        memory_ids: Optional[Set[str]] = None,
        now_iso: Optional[str] = None,
    ) -> int:
        stamp = now_iso or self.clock()
        with self.write_transaction() as con:
            profile = con.execute(
                "SELECT status FROM embedding_profiles WHERE profile_id = ?;", (profile_id,)
            ).fetchone()
            if profile is None or profile["status"] != "ready":
                raise ValueError(f"Embedding profile is not ready: {profile_id}")
            return self._enqueue_embedding_jobs_in_tx(
                con, owner_id, workspace_id, profile_id, memory_ids, stamp
            )

    def _enqueue_embedding_jobs_in_tx(
        self,
        con: sqlite3.Connection,
        owner_id: str,
        workspace_id: str,
        profile_id: str,
        memory_ids: Optional[Set[str]],
        stamp: str,
    ) -> int:
        params: List[Any] = [owner_id, workspace_id]
        extra = ""
        if memory_ids:
            extra = f" AND m.memory_id IN ({_placeholders(len(memory_ids))})"
            params.extend(sorted(memory_ids))
        rows = con.execute(
            f"""
            SELECT m.memory_id, m.revision, se.rendering_version, se.dep_signature,
                   ms.deletion_generation
            FROM memories m
            JOIN search_entries se ON se.owner_id = m.owner_id
                AND se.workspace_id = m.workspace_id AND se.memory_id = m.memory_id
                AND se.source_revision = m.revision
            JOIN memory_scopes ms ON ms.owner_id = m.owner_id AND ms.workspace_id = m.workspace_id
            WHERE m.owner_id = ? AND m.workspace_id = ? AND m.index_policy = 'normal'
              AND m.lifecycle IN ('current', 'historical'){extra};
            """,
            params,
        ).fetchall()
        created = 0
        for row in rows:
            cur = con.execute(
                """
                INSERT INTO embedding_jobs (
                    job_id, owner_id, workspace_id, memory_id, source_revision, profile_id,
                    status, attempts, available_at, created_at, updated_at,
                    rendering_version, dep_signature, expected_deletion_generation
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id, workspace_id, memory_id, source_revision, profile_id)
                DO UPDATE SET status = CASE WHEN embedding_jobs.status = 'succeeded'
                    AND embedding_jobs.rendering_version = excluded.rendering_version
                    AND embedding_jobs.dep_signature = excluded.dep_signature
                    THEN embedding_jobs.status ELSE 'pending' END,
                    available_at = excluded.available_at, updated_at = excluded.updated_at,
                    rendering_version = excluded.rendering_version,
                    dep_signature = excluded.dep_signature,
                    expected_deletion_generation = excluded.expected_deletion_generation,
                    last_error = NULL, last_reason_code = NULL;
                """,
                (
                    str(uuid.uuid4()), owner_id, workspace_id, row["memory_id"], int(row["revision"]),
                    profile_id, stamp, stamp, stamp, int(row["rendering_version"]),
                    row["dep_signature"], int(row["deletion_generation"]),
                ),
            )
            created += int(cur.rowcount > 0)
        return created

    def claim_embedding_jobs(
        self,
        *,
        profile_id: str,
        limit: int = 16,
        lease_seconds: int = 120,
        now_iso: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        stamp = now_iso or self.clock()
        # Lease timestamps are ISO strings generated by the store clock.  The
        # worker's normal clock is UTC and the bounded lease is also represented
        # by a simple numeric epoch in the query to avoid date arithmetic in SQL.
        import datetime as _dt
        now_dt = _dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        lease_until = (now_dt + _dt.timedelta(seconds=max(1, int(lease_seconds)))).isoformat().replace("+00:00", "Z")
        with self.write_transaction() as con:
            rows = con.execute(
                """
                SELECT * FROM embedding_jobs
                WHERE profile_id = ? AND (
                    (status = 'pending' AND available_at <= ?)
                    OR (status = 'running' AND lease_until IS NOT NULL AND lease_until <= ?)
                )
                ORDER BY created_at, job_id LIMIT ?;
                """,
                (profile_id, stamp, stamp, max(1, int(limit))),
            ).fetchall()
            claimed: List[Dict[str, Any]] = []
            for row in rows:
                lease_token = str(uuid.uuid4())
                cur = con.execute(
                    """
                    UPDATE embedding_jobs SET status = 'running', attempts = attempts + 1,
                        lease_until = ?, lease_token = ?, updated_at = ?
                    WHERE job_id = ? AND (
                        status = 'pending' OR (status = 'running' AND lease_until <= ?)
                    );
                    """,
                    (lease_until, lease_token, stamp, row["job_id"], stamp),
                )
                if cur.rowcount:
                    item = dict(row)
                    item.update(
                        status="running", attempts=int(row["attempts"]) + 1,
                        lease_until=lease_until, lease_token=lease_token,
                    )
                    claimed.append(item)
            return claimed

    def fail_embedding_job(
        self,
        job_id: str,
        error: str,
        *,
        retry: bool = True,
        reason_code: Optional[str] = None,
        now_iso: Optional[str] = None,
    ) -> None:
        stamp = now_iso or self.clock()
        status = "pending" if retry else "failed"
        with self.write_transaction() as con:
            con.execute(
                "UPDATE embedding_jobs SET status = ?, lease_until = NULL, lease_token = NULL, "
                "last_error = NULL, last_reason_code = ?, available_at = ?, updated_at = ? "
                "WHERE job_id = ?;",
                (status, reason_code or "worker_error", stamp, stamp, job_id),
            )

    def reconcile_embedding_jobs(self, *, profile_id: Optional[str] = None) -> int:
        """Return expired running leases to pending after a worker restart."""
        stamp = self.clock()
        with self.write_transaction() as con:
            params: List[Any] = [stamp]
            extra = ""
            if profile_id:
                extra = " AND profile_id = ?"
                params.append(profile_id)
            cur = con.execute(
                f"UPDATE embedding_jobs SET status = 'pending', lease_until = NULL, lease_token = NULL, updated_at = ? "
                f"WHERE status = 'running' AND lease_until IS NOT NULL AND lease_until <= ?{extra};",
                [stamp, stamp, *params[1:]],
            )
            return int(cur.rowcount)

    # --- Receipts, Ledger, and Deletion Barriers ---

    def find_receipt_by_operation(
        self, owner_id: str, workspace_id: str, operation_id: str
    ) -> Optional[Dict[str, Any]]:
        if not operation_id:
            return None
        with self.read_connection() as con:
            row = con.execute(
                """
                SELECT * FROM mutation_receipts
                WHERE owner_id = ? AND workspace_id = ? AND operation_id = ?;
                """,
                (owner_id, workspace_id, operation_id),
            ).fetchone()
            if row is None:
                return None
            return {
                "receipt_id": row["receipt_id"],
                "operation_id": row["operation_id"],
                "source_event_id": row["source_event_id"],
                "operation_kind": row["operation_kind"],
                "status": row["status"],
                "affected_ids": json.loads(row["affected_ids_json"] or "[]"),
                "counts": json.loads(row["counts_json"] or "{}"),
                "reason_codes": json.loads(row["reason_codes_json"] or "[]"),
                "mutation_generation": int(row["mutation_generation"]),
                "deletion_generation": int(row["deletion_generation"]),
                "created_at": row["created_at"],
            }

    def record_receipt_in_tx(
        self,
        con: sqlite3.Connection,
        *,
        owner_id: str,
        workspace_id: str,
        receipt_id: str,
        operation_id: str,
        source_event_id: str,
        operation_kind: str,
        status: str,
        affected_ids: List[str],
        counts: Dict[str, int],
        reason_codes: List[str],
        mutation_generation: int,
        deletion_generation: int,
        created_at: str,
    ) -> None:
        con.execute(
            """
            INSERT OR IGNORE INTO mutation_receipts (
                owner_id, workspace_id, receipt_id, operation_id, source_event_id,
                operation_kind, status, affected_ids_json, counts_json, reason_codes_json,
                mutation_generation, deletion_generation, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                owner_id,
                workspace_id,
                receipt_id,
                operation_id,
                source_event_id,
                operation_kind,
                status,
                json.dumps(affected_ids),
                json.dumps(counts),
                json.dumps(reason_codes),
                mutation_generation,
                deletion_generation,
                created_at,
            ),
        )

    def check_replay_and_controls(
        self,
        owner_id: str,
        workspace_id: str,
        *,
        source_event_id: str,
        conversation_id: str,
        message_pos: int,
        source_time: str,
        is_backfill: bool,
    ) -> Dict[str, Any]:
        with self.read_connection() as con:
            ledger_evt = con.execute(
                """
                SELECT status, receipt_id FROM ingestion_ledger
                WHERE owner_id = ? AND workspace_id = ? AND source_event_id = ?;
                """,
                (owner_id, workspace_id, source_event_id),
            ).fetchone()
            ledger_pos = None
            if ledger_evt is None and message_pos >= 0:
                ledger_pos = con.execute(
                    """
                    SELECT status, receipt_id FROM ingestion_ledger
                    WHERE owner_id = ? AND workspace_id = ? AND conversation_id = ? AND message_pos = ?;
                    """,
                    (owner_id, workspace_id, conversation_id, message_pos),
                ).fetchone()

            ctrl = con.execute(
                """
                SELECT no_save, one_turn_no_save, cutoff_seq FROM conversation_controls
                WHERE owner_id = ? AND workspace_id = ? AND conversation_id = ?;
                """,
                (owner_id, workspace_id, conversation_id),
            ).fetchone()
            scope_row = con.execute(
                """
                SELECT ingress_sequence, deletion_cutoff_source_time, deletion_generation
                FROM memory_scopes WHERE owner_id = ? AND workspace_id = ?;
                """,
                (owner_id, workspace_id),
            ).fetchone()
            barrier_row = con.execute(
                """
                SELECT barrier_id FROM deletion_barriers
                WHERE owner_id = ? AND workspace_id = ?
                  AND (
                      (selector_kind = 'conversation' AND target_conversation_id = ?)
                      OR (cutoff_source_time IS NOT NULL AND ? <= cutoff_source_time AND ? = 1)
                  )
                LIMIT 1;
                """,
                (owner_id, workspace_id, conversation_id, source_time, 1 if is_backfill else 0),
            ).fetchone()

            cutoff_time = scope_row["deletion_cutoff_source_time"] if scope_row else None
            blocked_by_cutoff = bool(is_backfill and cutoff_time and source_time <= cutoff_time)
            blocked_by_barrier = barrier_row is not None
            hit = ledger_evt or ledger_pos
            next_seq = (int(scope_row["ingress_sequence"]) if scope_row else 0) + 1
            return {
                "already_processed": hit is not None,
                "ledger_status": hit["status"] if hit else None,
                "receipt_id": hit["receipt_id"] if hit else None,
                "no_save_active": bool(ctrl and ctrl["no_save"] == 1),
                "blocked_by_cutoff": blocked_by_cutoff,
                "blocked_by_barrier": blocked_by_barrier,
                "next_ingress_seq": next_seq,
            }

    def purge_or_transition_expired(
        self, owner_id: str, workspace_id: str, now_iso: str
    ) -> int:
        with self.write_transaction() as con:
            rows = con.execute(
                """
                SELECT * FROM memories
                WHERE owner_id = ? AND workspace_id = ?
                  AND lifecycle = 'current'
                  AND expires_at IS NOT NULL
                  AND expires_at <= ?;
                """,
                (owner_id, workspace_id, now_iso),
            ).fetchall()
            if not rows:
                return 0
            count = 0
            purge_ids: Set[str] = set()
            transition_rows: List[MemoryRecord] = []
            for r in rows:
                mem = row_to_memory(r)
                if mem.retention_intent == "keep_history":
                    transition_rows.append(mem)
                else:
                    purge_ids.add(mem.memory_id)

            sync_ids: Set[str] = set()
            for mem in transition_rows:
                new_rev = mem.revision + 1
                con.execute(
                    """
                    UPDATE memories
                    SET revision = ?, lifecycle = 'historical',
                        history_reason = COALESCE(history_reason, 'project_milestone'),
                        valid_to = COALESCE(valid_to, expires_at),
                        updated_at = ?
                    WHERE owner_id = ? AND workspace_id = ? AND memory_id = ?;
                    """,
                    (new_rev, now_iso, owner_id, workspace_id, mem.memory_id),
                )
                sync_ids.add(mem.memory_id)
                count += 1

            if sync_ids:
                self.sync_memories_search(con, owner_id, workspace_id, sync_ids, now_iso)

            if purge_ids:
                del_mems, del_ents = self.expand_deletion_closure(
                    con, owner_id, workspace_id, purge_ids, set(), set()
                )
                self.delete_closed_targets(con, owner_id, workspace_id, del_mems, del_ents, set())
                count += len(del_mems)

            con.execute(
                """
                UPDATE memory_scopes
                SET mutation_generation = mutation_generation + 1,
                    deletion_generation = deletion_generation + ?,
                    updated_at = ?
                WHERE owner_id = ? AND workspace_id = ?;
                """,
                (1 if purge_ids else 0, now_iso, owner_id, workspace_id),
            )
            return count

    def replay_deletion_barriers(self, owner_id: str, workspace_id: str) -> int:
        """Re-apply recorded deletion barriers after an older database restore before reads."""
        stamp = self.clock()
        with self.write_transaction() as con:
            barriers = con.execute(
                "SELECT * FROM deletion_barriers WHERE owner_id = ? AND workspace_id = ? ORDER BY created_at;",
                (owner_id, workspace_id),
            ).fetchall()
            if not barriers:
                return 0
            seed_mems: Set[str] = set()
            seed_ents: Set[str] = set()
            for b in barriers:
                kind = b["selector_kind"]
                if kind == "full_scope":
                    for r in con.execute(
                        "SELECT memory_id FROM memories WHERE owner_id = ? AND workspace_id = ?;",
                        (owner_id, workspace_id),
                    ).fetchall():
                        seed_mems.add(r["memory_id"])
                elif kind == "item" and b["target_memory_id"]:
                    seed_mems.add(b["target_memory_id"])
                elif kind == "entity" and b["target_entity_id"]:
                    seed_ents.add(b["target_entity_id"])
                elif kind == "predicate" and b["target_predicate"]:
                    params: List[Any] = [owner_id, workspace_id, b["target_predicate"]]
                    extra = ""
                    if b["target_entity_id"]:
                        extra = " AND (subject_entity_id = ? OR object_entity_id = ?)"
                        params.extend([b["target_entity_id"], b["target_entity_id"]])
                    for r in con.execute(
                        f"SELECT memory_id FROM memories WHERE owner_id = ? AND workspace_id = ? AND predicate = ?{extra};",
                        params,
                    ).fetchall():
                        seed_mems.add(r["memory_id"])
                elif kind == "conversation" and b["target_conversation_id"]:
                    for r in con.execute(
                        """
                        SELECT DISTINCT memory_id FROM provenance
                        WHERE owner_id = ? AND workspace_id = ? AND conversation_id = ?;
                        """,
                        (owner_id, workspace_id, b["target_conversation_id"]),
                    ).fetchall():
                        seed_mems.add(r["memory_id"])

            if not seed_mems and not seed_ents:
                return 0
            del_mems, del_ents = self.expand_deletion_closure(
                con, owner_id, workspace_id, seed_mems, seed_ents, set()
            )
            self.delete_closed_targets(con, owner_id, workspace_id, del_mems, del_ents, set())
            con.execute(
                """
                UPDATE memory_scopes
                SET mutation_generation = mutation_generation + 1,
                    deletion_generation = deletion_generation + 1,
                    updated_at = ?
                WHERE owner_id = ? AND workspace_id = ?;
                """,
                (stamp, owner_id, workspace_id),
            )
            return len(del_mems)
