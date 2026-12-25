"""Local, structured execution tracing for the desktop agent."""

from __future__ import annotations

import json
import os
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional


TRACE_ENABLED_ENV = "DESKTOP_AGENT_TRACE_ENABLED"
TRACE_DIRECTORY_ENV = "DESKTOP_AGENT_TRACE_DIR"
TRACE_SCHEMA_VERSION = 1

_active_recorder: ContextVar[Optional["TraceRecorder"]] = ContextVar(
    "desktop_agent_trace_recorder", default=None
)
_live_lock = threading.Lock()
_live_listeners: List[Callable[[str, Dict[str, Any]], None]] = []
_live_display_listeners: List[Callable[[str, Dict[str, Any]], None]] = []


def add_live_listener(
    callback: Callable[[str, Dict[str, Any]], None],
    *,
    live_display: bool = False,
) -> None:
    with _live_lock:
        if callback not in _live_listeners:
            _live_listeners.append(callback)
        if live_display and callback not in _live_display_listeners:
            _live_display_listeners.append(callback)


def remove_live_listener(callback: Callable[[str, Dict[str, Any]], None]) -> None:
    with _live_lock:
        _live_listeners[:] = [fn for fn in _live_listeners if fn != callback]
        _live_display_listeners[:] = [fn for fn in _live_display_listeners if fn != callback]


def _notify_live_listeners(
    record: Dict[str, Any],
    live_record_builder: Optional[Callable[[], Dict[str, Any]]] = None,
) -> None:
    with _live_lock:
        listeners = list(_live_listeners)
        live_display_set = list(_live_display_listeners)
    if not listeners:
        return
    live_record: Optional[Dict[str, Any]] = None
    if live_record_builder is not None and live_display_set:
        try:
            from memory.retention import should_build_live_display_record

            if should_build_live_display_record():
                live_record = live_record_builder()
        except Exception:
            live_record = None
    for fn in listeners:
        payload = live_record if (live_record is not None and fn in live_display_set) else record
        try:
            fn("DESKTOP", payload)
        except Exception:
            pass


def _is_enabled() -> bool:
    value = os.environ.get(TRACE_ENABLED_ENV, "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


_TOKEN_USAGE_KEYS = {
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cached_tokens",
    "cached_tokens_known",
    "cache_write_tokens",
    "reasoning_tokens",
}


def _safe_value(value: Any, key: Optional[str] = None, *, live_display: bool = False) -> Any:
    """Convert application values into JSON-safe data without leaking secrets."""
    lowered = key.lower() if key else ""
    if key and lowered not in _TOKEN_USAGE_KEYS and any(
        marker in lowered
        for marker in ("api_key", "authorization", "password", "secret", "token")
    ):
        return "<redacted>"

    def _scrub(obj: Any) -> Any:
        try:
            from memory.retention import scrub_diagnostic_payload

            return scrub_diagnostic_payload(obj, key=key, live_display=live_display)
        except Exception:
            return obj

    if value is None or isinstance(value, (str, int, float, bool)):
        return _scrub(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Enum):
        return _safe_value(value.value, key, live_display=live_display)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return _scrub({str(k): _safe_value(v, str(k), live_display=live_display) for k, v in value.items()})
    if isinstance(value, (list, tuple, set)):
        return [_safe_value(item, live_display=live_display) for item in value]
    if hasattr(value, "model_dump"):
        return _scrub(_safe_value(value.model_dump(), key, live_display=live_display))
    if hasattr(value, "dict"):
        return _scrub(_safe_value(value.dict(), key, live_display=live_display))
    return _scrub(repr(value))


class TraceRecorder:
    """Append one JSON object per lifecycle event to a local JSONL trace file."""

    def __init__(
        self,
        task_id: str,
        objective: str,
        trace_directory: Optional[str] = None,
    ) -> None:
        self.run_id = str(uuid.uuid4())
        self.sequence = 0
        self._lock = threading.Lock()
        self._file = None
        self.path: Optional[Path] = None
        self.html_path: Optional[Path] = None
        self.enabled = _is_enabled()
        try:
            from memory.retention import should_suppress_trace_persistence

            self.persist_enabled = self.enabled and not should_suppress_trace_persistence()
        except Exception:
            self.persist_enabled = self.enabled

        if not self.persist_enabled:
            return

        directory = Path(
            trace_directory
            or os.environ.get(TRACE_DIRECTORY_ENV, "desktop_agent/traces")
        )
        try:
            directory.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.path = directory / f"run_{timestamp}_{self.run_id[:8]}.jsonl"
            self._file = self.path.open("a", encoding="utf-8")
        except OSError:
            self.persist_enabled = False
            self.enabled = False

    def __enter__(self) -> "TraceRecorder":
        self._context_token = _active_recorder.set(self)
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        _active_recorder.reset(self._context_token)
        self.close()

    def emit(self, phase: str, event: str, **data: Any) -> None:
        """Write a lifecycle event; tracing failures never interrupt agent execution."""
        if not self.enabled:
            return

        record = {
            "schema_version": TRACE_SCHEMA_VERSION,
            "run_id": self.run_id,
            "sequence": 0,
            "timestamp": datetime.now().astimezone().isoformat(),
            "phase": phase,
            "event": event,
            "data": _safe_value(data),
        }
        with self._lock:
            self.sequence += 1
            record["sequence"] = self.sequence
            if self.persist_enabled and self._file is not None:
                try:
                    self._file.write(json.dumps(record, ensure_ascii=False) + "\n")
                    self._file.flush()
                except (OSError, TypeError, ValueError):
                    pass
        def _build_live_record() -> Dict[str, Any]:
            return {
                "schema_version": TRACE_SCHEMA_VERSION,
                "run_id": self.run_id,
                "sequence": record["sequence"],
                "timestamp": record["timestamp"],
                "phase": phase,
                "event": event,
                "data": _safe_value(data, live_display=True),
            }

        _notify_live_listeners(record, _build_live_record)

    def close(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            finally:
                self._file = None
        if self.path is not None and self.html_path is None and getattr(self, "persist_enabled", True):
            try:
                from .trace_viewer import write_html

                self.html_path = write_html(str(self.path))
            except (OSError, ValueError):
                self.html_path = None


def get_active_recorder() -> Optional[TraceRecorder]:
    """Return the recorder active in the current task execution context."""
    return _active_recorder.get()


def record_event(phase: str, event: str, **data: Any) -> None:
    """Record an event when a task trace is active."""
    recorder = get_active_recorder()
    if recorder is not None:
        recorder.emit(phase, event, **data)


@contextmanager
def trace_task(task_id: str, objective: str) -> Iterator[TraceRecorder]:
    """Create and activate a recorder for one desktop-agent task."""
    recorder = TraceRecorder(task_id=task_id, objective=objective)
    with recorder:
        yield recorder
