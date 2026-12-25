from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from enum import Enum
import json
import os
from pathlib import Path
import threading
from typing import Any, Callable, Dict, Iterator, List, Optional

TRACE_ENABLED_ENV = "MAIN_AGENT_TRACE_ENABLED"
DEFAULT_RUNS_ROOT = Path(__file__).resolve().parents[1] / "data" / "main-runs"
_SECRET_SUBSTRINGS = (
    "api_key",
    "apikey",
    "authorization",
    "password",
    "passwd",
    "secret",
    "access_token",
    "refresh_token",
    "auth_token",
    "id_token",
    "bearer",
    "credential",
)
_SECRET_EXACT = {"token", "key", "auth"}
_active_recorder: ContextVar[Optional["MainTraceRecorder"]] = ContextVar(
    "main_agent_trace_recorder", default=None
)
_active_worker_context: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "main_agent_worker_context", default=None
)
_live_lock = threading.Lock()
_live_listeners: List[Callable[[str, Dict[str, Any]], None]] = []
_live_display_listeners: List[Callable[[str, Dict[str, Any]], None]] = []
_thread_worker_contexts: Dict[int, Dict[str, Any]] = {}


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
    source: str,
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
            fn(source, payload)
        except Exception:
            pass


def get_worker_context() -> Optional[Dict[str, Any]]:
    ctx = _active_worker_context.get()
    if ctx is not None:
        return dict(ctx)
    with _live_lock:
        thread_ctx = _thread_worker_contexts.get(threading.get_ident())
    return dict(thread_ctx) if thread_ctx is not None else None


@contextmanager
def worker_step_context(
    session_id: str,
    step_id: str,
    agent_type: str,
    description: str = "",
) -> Iterator[None]:
    payload = {
        "session_id": session_id,
        "step_id": step_id,
        "agent_type": agent_type,
        "description": description,
    }
    tid = threading.get_ident()
    token = _active_worker_context.set(payload)
    with _live_lock:
        prev = _thread_worker_contexts.get(tid)
        _thread_worker_contexts[tid] = payload
    try:
        yield
    finally:
        _active_worker_context.reset(token)
        with _live_lock:
            if prev is None:
                _thread_worker_contexts.pop(tid, None)
            else:
                _thread_worker_contexts[tid] = prev


def _is_enabled() -> bool:
    return os.environ.get(TRACE_ENABLED_ENV, "1").strip().lower() not in {"0", "false", "no", "off"}


def _is_secret_key(key: Optional[str]) -> bool:
    if not key:
        return False
    lower = key.lower()
    return lower in _SECRET_EXACT or any(marker in lower for marker in _SECRET_SUBSTRINGS)


def _safe_value(value: Any, key: Optional[str] = None, *, live_display: bool = False) -> Any:
    if _is_secret_key(key):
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
    return _scrub(repr(value))


class MainTraceRecorder:
    """Thread-safe JSONL trace recorder for MainAgent orchestration runs."""

    def __init__(self, session_id: str, run_dir: Optional[Path] = None) -> None:
        self.session_id = session_id
        self.sequence = 0
        self._lock = threading.Lock()
        self.enabled = _is_enabled()
        try:
            from memory.retention import should_suppress_trace_persistence

            self.persist_enabled = self.enabled and not should_suppress_trace_persistence()
        except Exception:
            self.persist_enabled = self.enabled
        self.directory = run_dir or (DEFAULT_RUNS_ROOT / session_id)
        self.path: Optional[Path] = None
        self.html_path: Optional[Path] = None
        self._file = None

        if not self.persist_enabled:
            return
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.path = self.directory / "trace.jsonl"
            if self.path.is_file():
                with self.path.open("r", encoding="utf-8", errors="replace") as existing:
                    self.sequence = sum(1 for line in existing if line.strip())
            self._file = self.path.open("a", encoding="utf-8")
        except OSError:
            self.persist_enabled = False
            self.enabled = False

    def __enter__(self) -> "MainTraceRecorder":
        self._token = _active_recorder.set(self)
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        _active_recorder.reset(self._token)
        self.close()

    def emit(self, phase: str, event: str, **data: Any) -> None:
        if not self.enabled:
            return
        record: Dict[str, Any] = {
            "schema_version": 1,
            "session_id": self.session_id,
            "sequence": 0,
            "timestamp": datetime.now().astimezone().isoformat(),
            "phase": phase,
            "event": event,
            "data": _safe_value(data),
        }
        worker_ctx = get_worker_context()
        if worker_ctx is not None:
            record["worker_context"] = _safe_value(worker_ctx)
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
            live_rec: Dict[str, Any] = {
                "schema_version": 1,
                "session_id": self.session_id,
                "sequence": record["sequence"],
                "timestamp": record["timestamp"],
                "phase": phase,
                "event": event,
                "data": _safe_value(data, live_display=True),
            }
            if worker_ctx is not None:
                live_rec["worker_context"] = _safe_value(worker_ctx, live_display=True)
            return live_rec

        _notify_live_listeners("MAIN", record, _build_live_record)

    def write_result(self, result: Any) -> Optional[Path]:
        if not self.enabled or not getattr(self, "persist_enabled", True):
            return None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            out_path = self.directory / "result.json"
            if hasattr(result, "model_dump"):
                payload = json.dumps(_safe_value(result.model_dump(mode="json")), indent=2, ensure_ascii=False)
            else:
                payload = json.dumps(_safe_value(result), indent=2, ensure_ascii=False)
            turn_files = sorted(self.directory.glob("turn-*-result.json"))
            turn_path = self.directory / f"turn-{len(turn_files) + 1:04d}-result.json"
            temp_turn = turn_path.with_suffix(".tmp")
            temp_latest = out_path.with_suffix(".tmp")
            temp_turn.write_text(payload, encoding="utf-8")
            temp_latest.write_text(payload, encoding="utf-8")
            temp_turn.replace(turn_path)
            temp_latest.replace(out_path)
            return out_path
        except OSError:
            return None

    def close(self) -> None:
        with self._lock:
            if self._file is not None:
                try:
                    self._file.close()
                except OSError:
                    pass
                self._file = None
        if self.enabled and getattr(self, "persist_enabled", True) and self.path is not None:
            try:
                from .trace_viewer import write_html

                self.html_path = write_html(self.directory)
            except (ImportError, OSError, ValueError):
                self.html_path = None


def ensure_session_run_dir(session_id: str) -> Path:
    run_dir = DEFAULT_RUNS_ROOT / session_id
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def record_event(phase: str, event: str, **data: Any) -> None:
    recorder = _active_recorder.get()
    if recorder is not None:
        recorder.emit(phase, event, **data)


@contextmanager
def trace_session(session_id: str, run_dir: Optional[Path] = None) -> Iterator[MainTraceRecorder]:
    recorder = MainTraceRecorder(session_id, run_dir=run_dir)
    with recorder:
        yield recorder
