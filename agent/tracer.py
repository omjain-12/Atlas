from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from enum import Enum
import json
import os
from pathlib import Path
import threading
from typing import Any, Iterator, Optional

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


def _is_enabled() -> bool:
    return os.environ.get(TRACE_ENABLED_ENV, "1").strip().lower() not in {"0", "false", "no", "off"}


def _is_secret_key(key: Optional[str]) -> bool:
    if not key:
        return False
    lower = key.lower()
    return lower in _SECRET_EXACT or any(marker in lower for marker in _SECRET_SUBSTRINGS)


def _safe_value(value: Any, key: Optional[str] = None) -> Any:
    if _is_secret_key(key):
        return "<redacted>"
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Enum):
        return _safe_value(value.value, key)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _safe_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_safe_value(item) for item in value]
    if hasattr(value, "model_dump"):
        return _safe_value(value.model_dump(), key)
    return repr(value)


class MainTraceRecorder:
    """Thread-safe JSONL trace recorder for MainAgent orchestration runs."""

    def __init__(self, session_id: str, run_dir: Optional[Path] = None) -> None:
        self.session_id = session_id
        self.sequence = 0
        self._lock = threading.Lock()
        self.enabled = _is_enabled()
        self.directory = run_dir or (DEFAULT_RUNS_ROOT / session_id)
        self.path: Optional[Path] = None
        self.html_path: Optional[Path] = None
        self._file = None

        if not self.enabled:
            return
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.path = self.directory / "trace.jsonl"
            if self.path.is_file():
                with self.path.open("r", encoding="utf-8", errors="replace") as existing:
                    self.sequence = sum(1 for line in existing if line.strip())
            self._file = self.path.open("a", encoding="utf-8")
        except OSError:
            self.enabled = False

    def __enter__(self) -> "MainTraceRecorder":
        self._token = _active_recorder.set(self)
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        _active_recorder.reset(self._token)
        self.close()

    def emit(self, phase: str, event: str, **data: Any) -> None:
        if not self.enabled or self._file is None:
            return
        with self._lock:
            self.sequence += 1
            record = {
                "schema_version": 1,
                "session_id": self.session_id,
                "sequence": self.sequence,
                "timestamp": datetime.now().astimezone().isoformat(),
                "phase": phase,
                "event": event,
                "data": _safe_value(data),
            }
            try:
                self._file.write(json.dumps(record, ensure_ascii=False) + "\n")
                self._file.flush()
            except (OSError, TypeError, ValueError):
                pass

    def write_result(self, result: Any) -> Optional[Path]:
        if not self.enabled:
            return None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            out_path = self.directory / "result.json"
            payload = result.model_dump_json(indent=2) if hasattr(result, "model_dump_json") else json.dumps(result, indent=2)
            out_path.write_text(payload, encoding="utf-8")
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
        if self.enabled and self.path is not None:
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
