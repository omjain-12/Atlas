"""Numbered SQLite migrations, composite foreign-key invariants, and runtime checks."""

from __future__ import annotations

import sqlite3
from typing import Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel

from ..models import SchemaVersionError, utc_now_iso

CURRENT_SCHEMA_VERSION = 5


class StorageCapabilities(BaseModel):
    sqlite_version: str
    schema_version: int
    fts5_available: bool
    fts5_secure_delete_supported: bool
    secure_delete_enabled: bool
    foreign_keys_enabled: bool
    journal_mode: str
    busy_timeout_ms: int


_MIGRATION_V1_CORE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL,
    description TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_scopes (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    display_label TEXT NOT NULL,
    memory_enabled INTEGER NOT NULL DEFAULT 0 CHECK (memory_enabled IN (0, 1)),
    capture_enabled INTEGER NOT NULL DEFAULT 0 CHECK (capture_enabled IN (0, 1)),
    retrieval_enabled INTEGER NOT NULL DEFAULT 0 CHECK (retrieval_enabled IN (0, 1)),
    include_personal_scope INTEGER NOT NULL DEFAULT 0 CHECK (include_personal_scope IN (0, 1)),
    contact_revalidation_days INTEGER NOT NULL DEFAULT 90 CHECK (contact_revalidation_days >= 1),
    mutation_generation INTEGER NOT NULL DEFAULT 1,
    deletion_generation INTEGER NOT NULL DEFAULT 0,
    ingress_sequence INTEGER NOT NULL DEFAULT 0,
    deletion_cutoff_seq INTEGER NOT NULL DEFAULT 0,
    deletion_cutoff_source_time TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, workspace_id)
);

CREATE TABLE IF NOT EXISTS contexts (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    context_id TEXT NOT NULL,
    context_kind TEXT NOT NULL CHECK (context_kind IN ('real_world', 'fictional_project', 'general_reference')),
    label TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, workspace_id, context_id),
    UNIQUE (owner_id, workspace_id, context_id, context_kind),
    FOREIGN KEY (owner_id, workspace_id)
        REFERENCES memory_scopes(owner_id, workspace_id)
);

CREATE TABLE IF NOT EXISTS entities (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    entity_type TEXT NOT NULL CHECK (entity_type IN (
        'self', 'person', 'organization', 'business', 'project',
        'activity', 'event', 'character', 'place', 'other'
    )),
    context_kind TEXT NOT NULL CHECK (context_kind IN ('real_world', 'fictional_project', 'general_reference')),
    context_id TEXT NOT NULL,
    is_self INTEGER NOT NULL DEFAULT 0 CHECK (is_self IN (0, 1)),
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, workspace_id, entity_id),
    UNIQUE (owner_id, workspace_id, entity_id, context_kind, context_id),
    FOREIGN KEY (owner_id, workspace_id, context_id, context_kind)
        REFERENCES contexts(owner_id, workspace_id, context_id, context_kind),
    CHECK (is_self = 0 OR (entity_type = 'self' AND context_kind = 'real_world'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_entities_one_self
    ON entities(owner_id, workspace_id) WHERE is_self = 1;
CREATE INDEX IF NOT EXISTS idx_entities_scope_ctx
    ON entities(owner_id, workspace_id, context_kind, context_id, entity_type);

CREATE TABLE IF NOT EXISTS memories (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    kind TEXT NOT NULL CHECK (kind IN ('assertion', 'note')),
    subject_entity_id TEXT NOT NULL,
    context_kind TEXT NOT NULL CHECK (context_kind IN ('real_world', 'fictional_project', 'general_reference')),
    context_id TEXT NOT NULL,
    slot_key TEXT NOT NULL,
    is_single_valued INTEGER NOT NULL CHECK (is_single_valued IN (0, 1)),

    predicate TEXT,
    value_type TEXT CHECK (value_type IS NULL OR value_type IN (
        'text', 'enum', 'entity_ref', 'schedule_json', 'location_json', 'contact_text', 'date_text'
    )),
    value_text TEXT,
    object_entity_id TEXT,
    note_text TEXT,
    qualifiers_json TEXT NOT NULL DEFAULT '{}',

    lifecycle TEXT NOT NULL CHECK (lifecycle IN ('current', 'historical', 'conflicted')),
    history_reason TEXT CHECK (history_reason IS NULL OR history_reason IN (
        'explicit_history_request', 'life_transition', 'project_milestone', 'episode_support'
    )),
    valid_from TEXT,
    valid_to TEXT,
    temporal_precision TEXT NOT NULL DEFAULT 'unknown' CHECK (temporal_precision IN (
        'exact_day', 'month', 'year', 'approximate', 'unknown'
    )),
    expires_at TEXT,

    capture_mode TEXT NOT NULL CHECK (capture_mode IN ('explicit', 'automatic')),
    retention_intent TEXT NOT NULL CHECK (retention_intent IN ('default', 'keep', 'keep_history', 'horizon')),
    evidence_kind TEXT NOT NULL CHECK (evidence_kind IN (
        'self_report', 'reported_by_user', 'authored_fiction', 'reference_note'
    )),
    use_scope TEXT NOT NULL CHECK (use_scope IN ('response_default', 'topic_bound', 'on_request')),
    index_policy TEXT NOT NULL CHECK (index_policy IN ('normal', 'restricted_exact')),
    policy_version INTEGER NOT NULL DEFAULT 1,
    registry_version INTEGER NOT NULL DEFAULT 1,

    last_source_event_id TEXT NOT NULL DEFAULT '',
    last_source_conv_id TEXT NOT NULL,
    last_source_msg_pos INTEGER NOT NULL,
    last_source_time TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_verified_at TEXT,

    PRIMARY KEY (owner_id, workspace_id, memory_id),
    UNIQUE (owner_id, workspace_id, memory_id, index_policy),
    UNIQUE (owner_id, workspace_id, memory_id, kind),
    FOREIGN KEY (owner_id, workspace_id, context_id, context_kind)
        REFERENCES contexts(owner_id, workspace_id, context_id, context_kind),
    FOREIGN KEY (owner_id, workspace_id, subject_entity_id, context_kind, context_id)
        REFERENCES entities(owner_id, workspace_id, entity_id, context_kind, context_id),
    FOREIGN KEY (owner_id, workspace_id, object_entity_id)
        REFERENCES entities(owner_id, workspace_id, entity_id),

    CHECK (
        (
            kind = 'assertion'
            AND predicate IS NOT NULL
            AND value_type IS NOT NULL
            AND note_text IS NULL
            AND (
                (value_type = 'entity_ref' AND object_entity_id IS NOT NULL AND value_text IS NULL)
                OR
                (value_type != 'entity_ref' AND value_text IS NOT NULL AND object_entity_id IS NULL)
            )
        )
        OR
        (
            kind = 'note'
            AND note_text IS NOT NULL
            AND predicate IS NULL
            AND value_type IS NULL
            AND value_text IS NULL
            AND object_entity_id IS NULL
        )
    ),
    CHECK (
        (
            predicate IN ('contact.email', 'contact.phone')
            AND value_type = 'contact_text'
            AND index_policy = 'restricted_exact'
            AND use_scope = 'on_request'
            AND capture_mode = 'explicit'
            AND context_kind = 'real_world'
        )
        OR
        (
            (predicate IS NULL OR predicate NOT IN ('contact.email', 'contact.phone'))
            AND index_policy = 'normal'
            AND (value_type IS NULL OR value_type != 'contact_text')
        )
    ),
    CHECK (
        predicate IS NULL
        OR predicate NOT IN ('fiction.condition', 'fiction.character_in')
        OR context_kind = 'fictional_project'
    ),
    CHECK (lifecycle != 'historical' OR history_reason IS NOT NULL)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_single_current
    ON memories(owner_id, workspace_id, slot_key)
    WHERE lifecycle = 'current' AND is_single_valued = 1;
CREATE INDEX IF NOT EXISTS idx_memories_scope_lifecycle
    ON memories(owner_id, workspace_id, lifecycle, context_kind, context_id);
CREATE INDEX IF NOT EXISTS idx_memories_scope_slot
    ON memories(owner_id, workspace_id, slot_key, lifecycle, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_memories_subject
    ON memories(owner_id, workspace_id, subject_entity_id, predicate, lifecycle);
CREATE INDEX IF NOT EXISTS idx_memories_object
    ON memories(owner_id, workspace_id, object_entity_id) WHERE object_entity_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_memories_expiry
    ON memories(owner_id, workspace_id, expires_at) WHERE expires_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS provenance (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    memory_revision INTEGER NOT NULL CHECK (memory_revision >= 1),
    support_kind TEXT NOT NULL CHECK (support_kind IN ('value', 'transition')),
    source_event_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    message_pos INTEGER NOT NULL,
    ingress_seq INTEGER NOT NULL,
    source_time TEXT NOT NULL,
    source_class TEXT NOT NULL DEFAULT 'current_user_statement' CHECK (source_class IN (
        'current_user_statement', 'authored_fiction', 'reference_note', 'authorized_source_observation', 'inference'
    )),
    speaker_label TEXT NOT NULL DEFAULT 'account_owner',
    PRIMARY KEY (owner_id, workspace_id, memory_id, memory_revision, support_kind, source_event_id),
    FOREIGN KEY (owner_id, workspace_id, memory_id)
        REFERENCES memories(owner_id, workspace_id, memory_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_prov_conv
    ON provenance(owner_id, workspace_id, conversation_id, message_pos);

CREATE TABLE IF NOT EXISTS memory_dependencies (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    dependent_memory_id TEXT NOT NULL,
    dependent_kind TEXT NOT NULL DEFAULT 'note' CHECK (dependent_kind = 'note'),
    dependent_revision INTEGER NOT NULL CHECK (dependent_revision >= 1),
    required_memory_id TEXT NOT NULL,
    required_kind TEXT NOT NULL DEFAULT 'assertion' CHECK (required_kind = 'assertion'),
    required_revision INTEGER NOT NULL CHECK (required_revision >= 1),
    PRIMARY KEY (owner_id, workspace_id, dependent_memory_id, required_memory_id),
    FOREIGN KEY (owner_id, workspace_id, dependent_memory_id, dependent_kind)
        REFERENCES memories(owner_id, workspace_id, memory_id, kind) ON DELETE CASCADE,
    FOREIGN KEY (owner_id, workspace_id, required_memory_id, required_kind)
        REFERENCES memories(owner_id, workspace_id, memory_id, kind),
    CHECK (dependent_memory_id != required_memory_id)
);

CREATE INDEX IF NOT EXISTS idx_mem_deps_required
    ON memory_dependencies(owner_id, workspace_id, required_memory_id);

CREATE TABLE IF NOT EXISTS note_entity_refs (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    ref_role TEXT NOT NULL CHECK (ref_role IN ('note_mention', 'rendered_name')),
    PRIMARY KEY (owner_id, workspace_id, memory_id, entity_id, ref_role),
    FOREIGN KEY (owner_id, workspace_id, memory_id)
        REFERENCES memories(owner_id, workspace_id, memory_id) ON DELETE CASCADE,
    FOREIGN KEY (owner_id, workspace_id, entity_id)
        REFERENCES entities(owner_id, workspace_id, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_entity_refs_entity
    ON note_entity_refs(owner_id, workspace_id, entity_id);

CREATE TABLE IF NOT EXISTS search_entries (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    index_policy TEXT NOT NULL DEFAULT 'normal' CHECK (index_policy = 'normal'),
    source_revision INTEGER NOT NULL,
    context_kind TEXT NOT NULL,
    context_id TEXT NOT NULL,
    lifecycle TEXT NOT NULL CHECK (lifecycle IN ('current', 'historical')),
    rendered_text TEXT NOT NULL,
    rendering_version INTEGER NOT NULL DEFAULT 1,
    dep_signature TEXT NOT NULL,
    fts_rowid INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, workspace_id, memory_id),
    FOREIGN KEY (owner_id, workspace_id, memory_id, index_policy)
        REFERENCES memories(owner_id, workspace_id, memory_id, index_policy) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_search_scope_active
    ON search_entries(owner_id, workspace_id, lifecycle, context_kind);

CREATE TABLE IF NOT EXISTS conversation_controls (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    no_save INTEGER NOT NULL DEFAULT 0 CHECK (no_save IN (0, 1)),
    one_turn_no_save INTEGER NOT NULL DEFAULT 0 CHECK (one_turn_no_save IN (0, 1)),
    no_save_set_at TEXT,
    cutoff_seq INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (owner_id, workspace_id, conversation_id),
    FOREIGN KEY (owner_id, workspace_id)
        REFERENCES memory_scopes(owner_id, workspace_id)
);

CREATE TABLE IF NOT EXISTS learning_rules (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    rule_scope TEXT NOT NULL CHECK (rule_scope IN ('predicate', 'entity', 'topic')),
    target_predicate TEXT,
    target_entity_id TEXT,
    target_selector_text TEXT,
    rule_effect TEXT NOT NULL DEFAULT 'block_write' CHECK (rule_effect IN ('block_write')),
    created_from_conv_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, workspace_id, rule_id),
    FOREIGN KEY (owner_id, workspace_id)
        REFERENCES memory_scopes(owner_id, workspace_id),
    FOREIGN KEY (owner_id, workspace_id, target_entity_id)
        REFERENCES entities(owner_id, workspace_id, entity_id)
);

CREATE TABLE IF NOT EXISTS ingestion_ledger (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    message_pos INTEGER NOT NULL,
    ingress_seq INTEGER NOT NULL,
    source_time TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'processed',
        'skipped_no_save',
        'processed_no_save_controls',
        'skipped_guest',
        'skipped_temporary',
        'blocked_by_barrier',
        'blocked_by_cutoff',
        'capture_disabled'
    )),
    receipt_id TEXT,
    processed_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, workspace_id, source_event_id),
    FOREIGN KEY (owner_id, workspace_id)
        REFERENCES memory_scopes(owner_id, workspace_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_scope_seq
    ON ingestion_ledger(owner_id, workspace_id, ingress_seq);
CREATE INDEX IF NOT EXISTS idx_ledger_conv_pos
    ON ingestion_ledger(owner_id, workspace_id, conversation_id, message_pos);

CREATE TABLE IF NOT EXISTS deletion_barriers (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    barrier_id TEXT NOT NULL,
    selector_kind TEXT NOT NULL CHECK (selector_kind IN (
        'item', 'entity', 'topic', 'predicate', 'conversation', 'full_scope'
    )),
    target_memory_id TEXT,
    target_entity_id TEXT,
    target_predicate TEXT,
    target_conversation_id TEXT,
    cutoff_generation INTEGER NOT NULL,
    cutoff_ingress_seq INTEGER NOT NULL,
    cutoff_source_time TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, workspace_id, barrier_id),
    FOREIGN KEY (owner_id, workspace_id)
        REFERENCES memory_scopes(owner_id, workspace_id)
);

CREATE INDEX IF NOT EXISTS idx_barriers_scope
    ON deletion_barriers(owner_id, workspace_id, cutoff_generation, cutoff_source_time);

CREATE TABLE IF NOT EXISTS mutation_receipts (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    source_event_id TEXT NOT NULL DEFAULT '',
    operation_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    affected_ids_json TEXT NOT NULL DEFAULT '[]',
    counts_json TEXT NOT NULL DEFAULT '{}',
    reason_codes_json TEXT NOT NULL DEFAULT '[]',
    mutation_generation INTEGER NOT NULL,
    deletion_generation INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, workspace_id, receipt_id),
    UNIQUE (owner_id, workspace_id, operation_id),
    FOREIGN KEY (owner_id, workspace_id)
        REFERENCES memory_scopes(owner_id, workspace_id)
);
"""

_FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
    memory_id UNINDEXED,
    owner_id UNINDEXED,
    workspace_id UNINDEXED,
    rendered_text,
    tokenize='unicode61 remove_diacritics 2'
);
"""

_MIGRATION_V2_INDEXING = """
ALTER TABLE memory_scopes ADD COLUMN search_generation INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS embedding_profiles (
    profile_id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    dimensions INTEGER NOT NULL CHECK (dimensions > 0),
    distance_metric TEXT NOT NULL DEFAULT 'cosine' CHECK (distance_metric IN ('cosine')),
    status TEXT NOT NULL DEFAULT 'ready' CHECK (status IN ('ready', 'retired')),
    created_at TEXT NOT NULL,
    retired_at TEXT
);

CREATE TABLE IF NOT EXISTS search_vectors (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    source_revision INTEGER NOT NULL CHECK (source_revision >= 1),
    profile_id TEXT NOT NULL,
    dimensions INTEGER NOT NULL CHECK (dimensions > 0),
    vector_blob BLOB NOT NULL,
    vector_norm REAL NOT NULL CHECK (vector_norm > 0.0),
    content_hash TEXT NOT NULL,
    search_generation INTEGER NOT NULL,
    attached_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, workspace_id, memory_id, source_revision, profile_id),
    FOREIGN KEY (owner_id, workspace_id, memory_id)
        REFERENCES memories(owner_id, workspace_id, memory_id) ON DELETE CASCADE,
    FOREIGN KEY (profile_id) REFERENCES embedding_profiles(profile_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_search_vectors_scope_profile
    ON search_vectors(owner_id, workspace_id, profile_id, search_generation);

CREATE TABLE IF NOT EXISTS embedding_jobs (
    job_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    source_revision INTEGER NOT NULL CHECK (source_revision >= 1),
    profile_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'running', 'succeeded', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at TEXT NOT NULL,
    lease_until TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (owner_id, workspace_id, memory_id, source_revision, profile_id),
    FOREIGN KEY (owner_id, workspace_id, memory_id)
        REFERENCES memories(owner_id, workspace_id, memory_id) ON DELETE CASCADE,
    FOREIGN KEY (profile_id) REFERENCES embedding_profiles(profile_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_embedding_jobs_claim
    ON embedding_jobs(status, available_at, lease_until);
CREATE INDEX IF NOT EXISTS idx_embedding_jobs_scope
    ON embedding_jobs(owner_id, workspace_id, profile_id, status);
"""

_MIGRATION_V3_HARDENING = """
ALTER TABLE memory_scopes ADD COLUMN active_embedding_profile_id TEXT;
ALTER TABLE search_vectors ADD COLUMN rendering_version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE search_vectors ADD COLUMN dep_signature TEXT NOT NULL DEFAULT '';
ALTER TABLE search_vectors ADD COLUMN deletion_generation INTEGER NOT NULL DEFAULT 0;
ALTER TABLE embedding_jobs ADD COLUMN rendering_version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE embedding_jobs ADD COLUMN dep_signature TEXT NOT NULL DEFAULT '';
ALTER TABLE embedding_jobs ADD COLUMN expected_deletion_generation INTEGER NOT NULL DEFAULT 0;
ALTER TABLE embedding_jobs ADD COLUMN lease_token TEXT;
ALTER TABLE embedding_jobs ADD COLUMN last_reason_code TEXT;

CREATE INDEX IF NOT EXISTS idx_embedding_jobs_lease
    ON embedding_jobs(status, lease_until, available_at);
"""

_MIGRATION_V5_PROCEDURES = """
CREATE TABLE IF NOT EXISTS procedures (
    owner_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    procedure_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    procedure_kind TEXT NOT NULL CHECK (procedure_kind IN ('workflow', 'failure_playbook', 'website_guide')),
    site_origin TEXT,
    title TEXT NOT NULL,
    trigger_text TEXT NOT NULL,
    steps_json TEXT NOT NULL,
    constraints_json TEXT NOT NULL DEFAULT '[]',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'approved' CHECK (status IN ('candidate', 'approved', 'retired')),
    source_class TEXT NOT NULL CHECK (source_class IN ('user_approved', 'agent_suggestion', 'imported')),
    source_conversation_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, workspace_id, procedure_id),
    FOREIGN KEY (owner_id, workspace_id) REFERENCES memory_scopes(owner_id, workspace_id),
    CHECK (procedure_kind != 'website_guide' OR site_origin IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_procedures_scope_status
    ON procedures(owner_id, workspace_id, status, procedure_kind, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_procedures_site
    ON procedures(owner_id, workspace_id, site_origin, status);
"""


def _execute_sql_batch(con: sqlite3.Connection, sql_text: str) -> None:
    """Execute semicolon-separated DDL statements without implicit executescript commits."""
    buf = ""
    for line in sql_text.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            stmt = buf.strip()
            if stmt:
                con.execute(stmt)
            buf = ""
    if buf.strip():
        con.execute(buf.strip())


def _apply_v1(con: sqlite3.Connection) -> Tuple[bool, bool]:
    _execute_sql_batch(con, _MIGRATION_V1_CORE)
    fts_ok = False
    fts_secure_delete = False
    try:
        _execute_sql_batch(con, _FTS_DDL)
        fts_ok = True
        try:
            con.execute("INSERT INTO search_fts(search_fts, rank) VALUES('secure-delete', 1);")
            fts_secure_delete = True
        except sqlite3.OperationalError:
            fts_secure_delete = False
    except sqlite3.OperationalError:
        fts_ok = False
    return fts_ok, fts_secure_delete


def _apply_v2(con: sqlite3.Connection) -> None:
    # The column is intentionally additive. Fresh v2 databases receive it here
    # after the v1 core has created memory_scopes.
    columns = {str(row[1]) for row in con.execute("PRAGMA table_info(memory_scopes);").fetchall()}
    if "search_generation" not in columns:
        con.execute("ALTER TABLE memory_scopes ADD COLUMN search_generation INTEGER NOT NULL DEFAULT 0;")
    table_ddl = _MIGRATION_V2_INDEXING.replace(
        "ALTER TABLE memory_scopes ADD COLUMN search_generation INTEGER NOT NULL DEFAULT 0;", "", 1
    )
    _execute_sql_batch(con, table_ddl)


def _apply_v3(con: sqlite3.Connection) -> None:
    scope_columns = {str(row[1]) for row in con.execute("PRAGMA table_info(memory_scopes);").fetchall()}
    for name, statement in (
        ("active_embedding_profile_id", "ALTER TABLE memory_scopes ADD COLUMN active_embedding_profile_id TEXT;"),
    ):
        if name not in scope_columns:
            con.execute(statement)
    vector_columns = {str(row[1]) for row in con.execute("PRAGMA table_info(search_vectors);").fetchall()}
    for name, statement in (
        ("rendering_version", "ALTER TABLE search_vectors ADD COLUMN rendering_version INTEGER NOT NULL DEFAULT 1;"),
        ("dep_signature", "ALTER TABLE search_vectors ADD COLUMN dep_signature TEXT NOT NULL DEFAULT '';"),
        ("deletion_generation", "ALTER TABLE search_vectors ADD COLUMN deletion_generation INTEGER NOT NULL DEFAULT 0;"),
    ):
        if name not in vector_columns:
            con.execute(statement)
    job_columns = {str(row[1]) for row in con.execute("PRAGMA table_info(embedding_jobs);").fetchall()}
    for name, statement in (
        ("rendering_version", "ALTER TABLE embedding_jobs ADD COLUMN rendering_version INTEGER NOT NULL DEFAULT 1;"),
        ("dep_signature", "ALTER TABLE embedding_jobs ADD COLUMN dep_signature TEXT NOT NULL DEFAULT '';"),
        ("expected_deletion_generation", "ALTER TABLE embedding_jobs ADD COLUMN expected_deletion_generation INTEGER NOT NULL DEFAULT 0;"),
        ("lease_token", "ALTER TABLE embedding_jobs ADD COLUMN lease_token TEXT;"),
        ("last_reason_code", "ALTER TABLE embedding_jobs ADD COLUMN last_reason_code TEXT;"),
    ):
        if name not in job_columns:
            con.execute(statement)
    con.execute("CREATE INDEX IF NOT EXISTS idx_embedding_jobs_lease ON embedding_jobs(status, lease_until, available_at);")


def _apply_v4(con: sqlite3.Connection) -> None:
    """Repair v3 databases created before table-local column checks were fixed."""
    _apply_v3(con)


def _apply_v5(con: sqlite3.Connection) -> None:
    _execute_sql_batch(con, _MIGRATION_V5_PROCEDURES)


MIGRATIONS: List[Tuple[int, str, Callable[[sqlite3.Connection], Optional[Tuple[bool, bool]]]]] = [
    (1, "Initial Atlas Stage 1-2 personal memory schema", _apply_v1),
    (2, "Durable embedding profiles, vectors, jobs, and search generations", _apply_v2),
    (3, "Index metadata, active profiles, and lease diagnostics", _apply_v3),
    (4, "Repair table-local index metadata migration", _apply_v4),
    (5, "Approved procedural memory and website guide storage", _apply_v5),
]


def configure_connection_pragmas(
    con: sqlite3.Connection,
    *,
    journal_mode: str = "WAL",
    busy_timeout_ms: int = 10000,
) -> Dict[str, object]:
    con.execute("PRAGMA foreign_keys = ON;")
    con.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)};")
    sec_rows = con.execute("PRAGMA secure_delete = ON;").fetchall()
    sec_enabled = bool(sec_rows and sec_rows[0][0] == 1)

    desired_jm = journal_mode.upper() if journal_mode.upper() in {"WAL", "DELETE"} else "DELETE"
    jm_rows = con.execute(f"PRAGMA journal_mode = {desired_jm};").fetchall()
    actual_jm = str(jm_rows[0][0]).lower() if jm_rows else desired_jm.lower()
    if actual_jm == "wal":
        con.execute("PRAGMA synchronous = NORMAL;")

    fk_rows = con.execute("PRAGMA foreign_keys;").fetchall()
    fk_enabled = bool(fk_rows and fk_rows[0][0] == 1)
    bt_rows = con.execute("PRAGMA busy_timeout;").fetchall()
    actual_bt = int(bt_rows[0][0]) if bt_rows else int(busy_timeout_ms)
    return {
        "secure_delete_enabled": sec_enabled,
        "foreign_keys_enabled": fk_enabled,
        "journal_mode": actual_jm,
        "busy_timeout_ms": actual_bt,
    }


def _probe_fts5(con: sqlite3.Connection) -> Tuple[bool, bool]:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'search_fts';"
    ).fetchone()
    if row is None:
        return False, False
    try:
        con.execute("SELECT rowid FROM search_fts LIMIT 0;").fetchall()
    except sqlite3.OperationalError:
        return False, False
    try:
        con.execute("INSERT INTO search_fts(search_fts, rank) VALUES('secure-delete', 1);")
        return True, True
    except sqlite3.OperationalError:
        return True, False


def check_and_migrate(
    con: sqlite3.Connection,
    *,
    journal_mode: str = "WAL",
    busy_timeout_ms: int = 10000,
    allow_fts_degraded: bool = True,
) -> StorageCapabilities:
    """Validate SQLite version/pragmas, refuse newer schemas, and run migrations idempotently."""
    pragma_info = configure_connection_pragmas(
        con, journal_mode=journal_mode, busy_timeout_ms=busy_timeout_ms
    )

    has_mig_table = (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations';"
        ).fetchone()
        is not None
    )
    applied_version = 0
    if has_mig_table:
        max_row = con.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations;").fetchone()
        applied_version = int(max_row[0]) if max_row else 0
        if applied_version > CURRENT_SCHEMA_VERSION:
            raise SchemaVersionError(
                f"Memory database schema version {applied_version} is newer than supported version {CURRENT_SCHEMA_VERSION}."
            )

    fts_ok = False
    fts_sec_del = False
    for version, desc, fn in MIGRATIONS:
        if version <= applied_version:
            continue
        con.execute("BEGIN IMMEDIATE;")
        try:
            res = fn(con)
            if res is not None:
                fts_ok, fts_sec_del = res
            con.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?);",
                (version, utc_now_iso(), desc),
            )
            con.execute("COMMIT;")
            applied_version = version
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK;")
            raise

    if not fts_ok:
        fts_ok, fts_sec_del = _probe_fts5(con)

    if not fts_ok and not allow_fts_degraded:
        raise sqlite3.OperationalError("SQLite FTS5 is unavailable for search_fts.")

    return StorageCapabilities(
        sqlite_version=sqlite3.sqlite_version,
        schema_version=applied_version,
        fts5_available=fts_ok,
        fts5_secure_delete_supported=fts_sec_del,
        secure_delete_enabled=bool(pragma_info["secure_delete_enabled"]),
        foreign_keys_enabled=bool(pragma_info["foreign_keys_enabled"]),
        journal_mode=str(pragma_info["journal_mode"]),
        busy_timeout_ms=int(pragma_info["busy_timeout_ms"]),
    )
