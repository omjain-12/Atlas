"""Long-term transactional SQLite storage and FTS indexing for Atlas memory."""

from .indexing import SearchProvider, render_memory_text, sanitize_fts_query
from .schema import CURRENT_SCHEMA_VERSION, StorageCapabilities, check_and_migrate
from .store import SQLiteMemoryStore

__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "SQLiteMemoryStore",
    "SearchProvider",
    "StorageCapabilities",
    "check_and_migrate",
    "render_memory_text",
    "sanitize_fts_query",
]
