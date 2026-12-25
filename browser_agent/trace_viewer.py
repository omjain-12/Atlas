"""Record full browser-agent runs and render self-contained HTML trace viewers.

Usage:
    python -m browser_agent.trace_viewer data/browser-runs/<run_id>
    python -m browser_agent.trace_viewer data/browser-runs/<run_id>/trace.jsonl --open
    python -m browser_agent.trace_viewer --latest --open
    python -m browser_agent.trace_viewer --all
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import mimetypes
import os
import re
import threading
import uuid
import webbrowser
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

TRACE_ENABLED_ENV = "ATLAS_TRACE_ENABLED"
TRACE_SCHEMA_VERSION = 1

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

_active_recorder: ContextVar[Optional["BrowserTraceRecorder"]] = ContextVar(
    "browser_agent_trace_recorder", default=None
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


def _should_use_live_display_for_sanitize() -> bool:
    with _live_lock:
        has_live = bool(_live_display_listeners)
    if not has_live:
        return False
    try:
        from memory.retention import should_build_live_display_record

        return should_build_live_display_record()
    except Exception:
        return False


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
            fn("BROWSER", payload)
        except Exception:
            pass


def _is_enabled() -> bool:
    value = os.environ.get(TRACE_ENABLED_ENV, "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def _is_secret_key(key: Optional[str]) -> bool:
    if not key:
        return False
    lower = key.lower()
    if lower in _SECRET_EXACT:
        return True
    return any(marker in lower for marker in _SECRET_SUBSTRINGS)


def _safe_value(value: Any, key: Optional[str] = None, *, live_display: bool = False) -> Any:
    """Convert objects into JSON-safe values while redacting sensitive credentials."""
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
    if hasattr(value, "dict"):
        return _scrub(_safe_value(value.dict(), key, live_display=live_display))
    return _scrub(repr(value))


def sanitize_messages_for_trace(messages: Any) -> tuple[Any, List[str]]:
    """Preserve prompt text while detaching large inline data-URI images into attachments."""
    live_display = _should_use_live_display_for_sanitize()
    if not isinstance(messages, list):
        return _safe_value(messages, live_display=live_display), []

    images: List[str] = []
    cleaned_messages: List[Dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            cleaned_messages.append(_safe_value(msg, live_display=live_display))
            continue
        role = str(msg.get("role", "user"))
        content = msg.get("content")
        if isinstance(content, list):
            parts = []
            for part in content:
                if (
                    isinstance(part, dict)
                    and part.get("type") == "image_url"
                    and isinstance(part.get("image_url"), dict)
                ):
                    url = str(part["image_url"].get("url", ""))
                    if url.startswith("data:image/"):
                        images.append(url)
                        parts.append(
                            {
                                "type": "image_url",
                                "image_url": {"url": f"<attached_image #{len(images)}>"},
                            }
                        )
                    else:
                        parts.append(_safe_value(part, live_display=live_display))
                else:
                    parts.append(_safe_value(part, live_display=live_display))
            cleaned_messages.append({"role": role, "content": parts})
        else:
            cleaned_messages.append({"role": role, "content": _safe_value(content, live_display=live_display)})
    return cleaned_messages, images


class BrowserTraceRecorder:
    """Append structured lifecycle events for a browser-agent run to trace.jsonl."""

    def __init__(
        self,
        task_id: str,
        objective: str,
        directory: Path | str,
        run_id: Optional[str] = None,
    ) -> None:
        self.task_id = task_id
        self.objective = objective
        self.directory = Path(directory)
        self.run_id = run_id or self.directory.name or uuid.uuid4().hex
        self.sequence = 0
        self.current_step: Optional[int] = None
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

        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.path = self.directory / "trace.jsonl"
            self._file = self.path.open("a", encoding="utf-8")
        except OSError:
            self.persist_enabled = False
            self.enabled = False

    def __enter__(self) -> "BrowserTraceRecorder":
        self._context_token = _active_recorder.set(self)
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        _active_recorder.reset(self._context_token)
        self.close()

    def set_step(self, step: Optional[int]) -> None:
        self.current_step = step

    def emit(
        self,
        phase: str,
        event: str,
        step: Optional[int] = None,
        **data: Any,
    ) -> None:
        if not self.enabled:
            return

        effective_step = step if step is not None else self.current_step
        record = {
            "schema_version": TRACE_SCHEMA_VERSION,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "sequence": 0,
            "step": effective_step,
            "timestamp": datetime.now().astimezone().isoformat(),
            "phase": phase,
            "event": event,
            "data": _safe_value(data),
        }
        with self._lock:
            self.sequence += 1
            record["sequence"] = self.sequence
            if getattr(self, "persist_enabled", True) and self._file is not None:
                try:
                    self._file.write(json.dumps(record, ensure_ascii=False) + "\n")
                    self._file.flush()
                except (OSError, TypeError, ValueError):
                    pass
        def _build_live_record() -> Dict[str, Any]:
            return {
                "schema_version": TRACE_SCHEMA_VERSION,
                "run_id": self.run_id,
                "task_id": self.task_id,
                "sequence": record["sequence"],
                "step": effective_step,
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
                self.html_path = write_html(str(self.directory))
            except (OSError, ValueError):
                self.html_path = None


def get_active_recorder() -> Optional[BrowserTraceRecorder]:
    return _active_recorder.get()


def set_trace_step(step: Optional[int]) -> None:
    recorder = get_active_recorder()
    if recorder is not None:
        recorder.set_step(step)


def record_event(
    phase: str,
    event: str,
    step: Optional[int] = None,
    **data: Any,
) -> None:
    recorder = get_active_recorder()
    if recorder is not None:
        recorder.emit(phase, event, step=step, **data)


@contextmanager
def trace_run(
    task_id: str,
    objective: str,
    directory: Path | str,
    task: Any = None,
) -> Iterator[BrowserTraceRecorder]:
    recorder = BrowserTraceRecorder(
        task_id=task_id,
        objective=objective,
        directory=directory,
    )
    with recorder:
        if task is not None:
            recorder.emit("TASK", "task_started", step=0, task=_safe_value(task))
        else:
            recorder.emit(
                "TASK",
                "task_started",
                step=0,
                task={"task_id": task_id, "objective": objective},
            )
        yield recorder


_HTML_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root {
  color-scheme: dark;
  --bg: #0b1120;
  --panel: #111827;
  --panel-alt: #0f172a;
  --border: #243044;
  --muted: #94a3b8;
  --text: #e5e7eb;
  --accent: #38bdf8;
  --purple: #a78bfa;
  --ok: #34d399;
  --warn: #fbbf24;
  --bad: #fb7185;
}
* { box-sizing: border-box; }
body { margin: 0; font-family: Inter, Segoe UI, Arial, sans-serif; background: var(--bg); color: var(--text); line-height: 1.45; }
header { position: sticky; top: 0; z-index: 10; padding: 16px 24px; background: rgba(11, 17, 32, 0.96); backdrop-filter: blur(8px); border-bottom: 1px solid var(--border); }
h1 { margin: 0 0 8px; font-size: 20px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; letter-spacing: .04em; background: #1e293b; color: var(--accent); border: 1px solid #334155; }
.badge.ok { color: var(--ok); border-color: rgba(52, 211, 153, .45); background: rgba(52, 211, 153, .1); }
.badge.bad { color: var(--bad); border-color: rgba(251, 113, 133, .45); background: rgba(251, 113, 133, .1); }
.badge.warn { color: var(--warn); border-color: rgba(251, 191, 36, .45); background: rgba(251, 191, 36, .1); }
.badge.purple { color: var(--purple); border-color: rgba(167, 139, 250, .45); background: rgba(167, 139, 250, .1); }
.summary { color: var(--muted); font-size: 13px; display: flex; gap: 16px; flex-wrap: wrap; }
main { max-width: 1220px; margin: 0 auto; padding: 20px 18px 80px; }
.overview-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 14px; margin-bottom: 18px; }
.overview-card { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
.overview-card h2 { margin: 0 0 10px; font-size: 14px; color: var(--accent); text-transform: uppercase; letter-spacing: .06em; }
.kv { font-size: 13px; margin-bottom: 8px; }
.kv strong { color: #cbd5e1; }
.toolbar { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 16px; padding: 12px; background: var(--panel); border: 1px solid var(--border); border-radius: 10px; }
button { border: 1px solid #334155; border-radius: 8px; background: #1e293b; color: var(--text); padding: 6px 11px; font-size: 12px; cursor: pointer; }
button:hover { border-color: var(--accent); }
button.active { border-color: var(--accent); color: var(--accent); background: rgba(56, 189, 248, .12); }
input[type="search"] { flex: 1; min-width: 220px; padding: 7px 10px; border-radius: 8px; border: 1px solid #334155; background: #0f172a; color: var(--text); font-size: 13px; }
.event { display: grid; grid-template-columns: 150px 1fr; gap: 14px; margin-bottom: 12px; }
@media (max-width: 780px) { .event { grid-template-columns: 1fr; gap: 4px; } .time { text-align: left !important; padding-top: 0 !important; } }
.time { color: var(--muted); font-size: 11px; padding-top: 14px; text-align: right; font-variant-numeric: tabular-nums; }
.card { min-width: 0; background: var(--panel); border: 1px solid var(--border); border-left: 4px solid var(--accent); border-radius: 10px; padding: 12px 15px; }
.card.phase-LLM { border-left-color: var(--purple); }
.card.phase-OBSERVATION { border-left-color: #60a5fa; }
.card.phase-TOOL { border-left-color: var(--ok); }
.card.phase-VERIFICATION { border-left-color: var(--warn); }
.card.phase-RESULT { border-left-color: var(--ok); }
.card.is-error { border-left-color: var(--bad) !important; }
.card.is-warn { border-left-color: var(--warn) !important; }
.heading { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.phase { color: var(--accent); font-size: 11px; letter-spacing: .08em; font-weight: 700; }
.card.phase-LLM .phase { color: var(--purple); }
.card.phase-TOOL .phase { color: var(--ok); }
.card.phase-VERIFICATION .phase { color: var(--warn); }
.card.is-error .phase { color: var(--bad); }
.name { font-weight: 700; font-size: 14px; }
.meta { margin-left: auto; color: var(--muted); font-size: 12px; display: flex; gap: 10px; align-items: center; }
.highlights { margin-top: 8px; display: flex; flex-wrap: wrap; gap: 6px; font-size: 12px; }
.chip { background: #0f172a; border: 1px solid #253248; border-radius: 6px; padding: 3px 8px; color: #cbd5e1; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
details { margin-top: 10px; border: 1px solid #1e293b; border-radius: 8px; background: var(--panel-alt); }
summary { cursor: pointer; padding: 8px 12px; font-size: 12px; font-weight: 600; color: #cbd5e1; user-select: none; }
summary:hover { color: var(--accent); }
pre { white-space: pre-wrap; overflow-wrap: anywhere; overflow: auto; margin: 0; padding: 10px 12px; background: #090e1a; border-top: 1px solid #1e293b; border-radius: 0 0 8px 8px; color: #cbd5e1; font-size: 12px; max-height: 560px; }
.msg-box { margin: 8px 10px; border: 1px solid #223047; border-radius: 8px; background: #090e1a; }
.msg-header { padding: 6px 10px; font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: .06em; border-bottom: 1px solid #1e293b; color: var(--accent); }
.msg-header.role-system { color: var(--warn); }
.msg-header.role-assistant { color: var(--purple); }
.msg-body { padding: 8px 10px; }
img.shot { display: block; max-width: 100%; max-height: 520px; margin-top: 10px; border-radius: 8px; border: 1px solid #334155; }
.answer-box { white-space: pre-wrap; overflow-wrap: anywhere; background: #090e1a; border: 1px solid #223047; border-radius: 8px; padding: 10px 12px; font-size: 13px; max-height: 360px; overflow: auto; }
</style>
</head>
<body>
<header>
  <h1>
    <span>__TITLE__</span>
    <span id="status-badge" class="badge">UNKNOWN</span>
  </h1>
  <div class="summary" id="summary"></div>
</header>
<main>
  <section class="overview-grid" id="overview"></section>
  <div class="toolbar">
    <div id="filters" style="display:flex;gap:6px;flex-wrap:wrap;"></div>
    <input id="search" type="search" placeholder="Search URL, tool name, prompt text, error, step...">
    <button id="expand-all" type="button">Expand details</button>
    <button id="collapse-all" type="button">Collapse details</button>
  </div>
  <section id="timeline"></section>
</main>
<script>
const RUN = __PAYLOAD__;
const events = RUN.events || [];
const retainedMap = RUN.retained || {};
const phases = ['ALL', ...new Set(events.map(e => e.phase || 'UNKNOWN'))];
const filtersEl = document.getElementById('filters');
const timelineEl = document.getElementById('timeline');
const searchEl = document.getElementById('search');
let selectedPhase = 'ALL';
let searchQuery = '';

function formatDisplayValue(value, depth = 0) {
  const indent = ' '.repeat(depth);
  const childIndent = ' '.repeat(depth + 2);
  if (typeof value === 'string') {
    let text = value;
    if (text.includes('\\n') && !text.includes('\n') && !/^[A-Za-z]:\\/.test(text)) {
      text = text.replaceAll('\\n', '\n').replaceAll('\\"', '"');
    }
    text = text.replaceAll('\r\n', '\n');
    if (text.includes('\n')) {
      const content = text
        .split('\n')
        .map(line => (line.length ? childIndent + line : ''))
        .join('\n');
      return '[multiline]\n' + content + '\n' + indent + '[/multiline]';
    }
    return JSON.stringify(text);
  }
  if (value === undefined) return 'undefined';
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) {
    if (!value.length) return '[]';
    return '[\n' + value.map(item => childIndent + formatDisplayValue(item, depth + 2)).join(',\n') + '\n' + indent + ']';
  }
  const entries = Object.entries(value);
  if (!entries.length) return '{}';
  return '{\n' + entries.map(([k, v]) => childIndent + JSON.stringify(k) + ': ' + formatDisplayValue(v, depth + 2)).join(',\n') + '\n' + indent + '}';
}

function makeDetails(label, contentNodeOrText, openByDefault = false) {
  const details = document.createElement('details');
  if (openByDefault) details.open = true;
  const summary = document.createElement('summary');
  summary.textContent = label;
  details.appendChild(summary);
  if (typeof contentNodeOrText === 'string') {
    const pre = document.createElement('pre');
    pre.textContent = contentNodeOrText;
    details.appendChild(pre);
  } else {
    details.appendChild(contentNodeOrText);
  }
  return details;
}

function statusBadgeClass(status) {
  const s = String(status || '').toUpperCase();
  if (['COMPLETED', 'VERIFIED', 'TRUE', 'PASS'].includes(s)) return 'badge ok';
  if (['FAILED', 'ERROR', 'BLOCKED', 'CANCELLED', 'FALSE'].includes(s)) return 'badge bad';
  if (['WAITING_FOR_HUMAN', 'RECOVERING', 'REPLANNING'].includes(s)) return 'badge warn';
  return 'badge';
}

function renderOverview() {
  const overview = document.getElementById('overview');
  overview.innerHTML = '';
  const result = RUN.result || {};
  const taskStarted = events.find(e => e.event === 'task_started')?.data?.task || {};
  const meta = result.execution_metadata || {};
  const status = result.status || (events.some(e => e.phase === 'RESULT') ? 'UNKNOWN' : 'IN_PROGRESS');

  const statusBadge = document.getElementById('status-badge');
  statusBadge.textContent = status;
  statusBadge.className = statusBadgeClass(status);

  const llmRequests = events.filter(e => e.phase === 'LLM' && e.event === 'request_started').length;
  const toolCalls = events.filter(e => e.phase === 'TOOL' && e.event === 'tool_call_completed').length;
  const errors = (result.errors || []).length;
  document.getElementById('summary').textContent =
    `Run ${RUN.run_id || 'unknown'} · ${events.length} events · ${llmRequests} LLM calls · ${toolCalls} tool actions` +
    (meta.total_time_seconds ? ` · ${Number(meta.total_time_seconds).toFixed(1)}s` : '') +
    (errors ? ` · ${errors} errors` : '');

  const taskCard = document.createElement('div');
  taskCard.className = 'overview-card';
  const taskTitle = document.createElement('h2');
  taskTitle.textContent = 'Task Input';
  taskCard.appendChild(taskTitle);
  const addKv = (parent, k, v) => {
    if (v === undefined || v === null || v === '' || (Array.isArray(v) && !v.length)) return;
    const div = document.createElement('div');
    div.className = 'kv';
    const strong = document.createElement('strong');
    strong.textContent = k + ': ';
    div.appendChild(strong);
    div.appendChild(document.createTextNode(Array.isArray(v) ? v.join(' | ') : (typeof v === 'object' ? JSON.stringify(v) : String(v))));
    parent.appendChild(div);
  };
  addKv(taskCard, 'Objective', taskStarted.objective || RUN.objective || '');
  addKv(taskCard, 'Expected Outcome', taskStarted.expected_outcome);
  addKv(taskCard, 'Budget', taskStarted.budget);
  if (Array.isArray(taskStarted.instructions) && taskStarted.instructions.length) {
    taskCard.appendChild(makeDetails(`Instructions (${taskStarted.instructions.length})`, formatDisplayValue(taskStarted.instructions)));
  }
  if (Array.isArray(taskStarted.constraints) && taskStarted.constraints.length) {
    taskCard.appendChild(makeDetails(`Constraints (${taskStarted.constraints.length})`, formatDisplayValue(taskStarted.constraints)));
  }
  overview.appendChild(taskCard);

  const outCard = document.createElement('div');
  outCard.className = 'overview-card';
  const outTitle = document.createElement('h2');
  outTitle.textContent = 'Final Output';
  outCard.appendChild(outTitle);
  addKv(outCard, 'Status', status);
  if (result.outcome) {
    addKv(outCard, 'Objective Achieved', String(result.outcome.objective_achieved));
    addKv(outCard, 'Verification Level', result.outcome.verification_level);
  }
  if (result.summary) {
    const ans = document.createElement('div');
    ans.className = 'answer-box';
    ans.textContent = result.summary;
    outCard.appendChild(ans);
  }
  if (result.outcome?.evidence?.length) {
    outCard.appendChild(makeDetails(`Verification Evidence (${result.outcome.evidence.length})`, formatDisplayValue(result.outcome.evidence)));
  }
  if (result.errors?.length) {
    outCard.appendChild(makeDetails(`Errors (${result.errors.length})`, formatDisplayValue(result.errors)));
  }
  if (result.artifacts?.length) {
    outCard.appendChild(makeDetails(`Artifacts (${result.artifacts.length})`, formatDisplayValue(result.artifacts)));
  }
  overview.appendChild(outCard);
}

function renderLlmMessage(msg, idx) {
  const box = document.createElement('div');
  box.className = 'msg-box';
  const hdr = document.createElement('div');
  hdr.className = `msg-header role-${msg.role || 'user'}`;
  hdr.textContent = `Message #${idx + 1} · ${msg.role || 'user'}`;
  box.appendChild(hdr);
  const body = document.createElement('div');
  body.className = 'msg-body';

  const renderTextOrState = (text) => {
    if (typeof text !== 'string') {
      const pre = document.createElement('pre');
      pre.textContent = formatDisplayValue(text);
      return pre;
    }
    try {
      const parsed = JSON.parse(text);
      if (parsed && typeof parsed === 'object' && parsed.browser_state) {
        const container = document.createElement('div');
        const sections = [
          ['Goal / Plan / Memory', { current_goal: parsed.current_goal, memory: parsed.memory, plan: parsed.plan, loop_warning: parsed.loop_warning }],
          ['Browser State', parsed.browser_state],
          ['Recent Actions & Errors', { recent_actions: parsed.recent_actions, recent_errors: parsed.recent_errors }],
          ['Retained & Evidence IDs', { retained_content: parsed.retained_content, evidence_ids: parsed.evidence_ids }],
          ['Task', parsed.task],
        ];
        if (parsed.output_schema) sections.push(['Output Schema', parsed.output_schema]);
        if (Array.isArray(parsed.available_tools)) {
          sections.push([`Available Tools (${parsed.available_tools.length})`, parsed.available_tools]);
        }
        sections.forEach(([title, obj], sIdx) => {
          container.appendChild(makeDetails(title, formatDisplayValue(obj), sIdx === 1));
        });
        container.appendChild(makeDetails('Verbatim State JSON', text));
        return container;
      }
    } catch (_) {}
    const pre = document.createElement('pre');
    pre.textContent = text;
    return pre;
  };

  if (Array.isArray(msg.content)) {
    msg.content.forEach((part, pIdx) => {
      if (part && part.type === 'text') {
        body.appendChild(renderTextOrState(part.text || ''));
      } else {
        body.appendChild(makeDetails(`Part #${pIdx + 1} (${part?.type || 'data'})`, formatDisplayValue(part)));
      }
    });
  } else {
    body.appendChild(renderTextOrState(msg.content));
  }
  box.appendChild(body);
  return box;
}

function eventHighlights(event) {
  const d = event.data || {};
  const chips = [];
  if (d.model) chips.push(`model: ${d.model}`);
  if (d.attempt) chips.push(`attempt: ${d.attempt}`);
  if (d.url) chips.push(`url: ${d.url}`);
  if (d.page_capability) chips.push(`capability: ${d.page_capability}`);
  if (d.included_interactive_elements !== undefined) {
    chips.push(`elements: ${d.included_interactive_elements}/${d.total_interactive_elements}`);
  }
  if (d.tool_name) chips.push(`tool: ${d.tool_name}`);
  if (d.response_type) chips.push(`response: ${d.response_type}`);
  if (d.success !== undefined) chips.push(`success: ${d.success}`);
  if (d.verified !== undefined) chips.push(`verified: ${d.verified}`);
  if (d.verification_level) chips.push(`level: ${d.verification_level}`);
  if (d.duration_ms !== undefined) chips.push(`${Number(d.duration_ms).toFixed(0)}ms`);
  if (d.prompt_chars !== undefined) chips.push(`prompt: ${d.prompt_chars}c`);
  if (d.usage && d.usage.total_tokens) {
    chips.push(`tok: ${d.usage.prompt_tokens || 0}→${d.usage.completion_tokens || 0}`);
    if (d.usage.cached_tokens) chips.push(`cached: ${d.usage.cached_tokens}`);
    if (d.usage.reasoning_tokens) chips.push(`reason: ${d.usage.reasoning_tokens}`);
  }
  if (d.reasoning_chars) chips.push(`reason_chars: ${d.reasoning_chars}`);
  return chips;
}

function renderFilters() {
  filtersEl.innerHTML = '';
  phases.forEach(phase => {
    const btn = document.createElement('button');
    btn.textContent = phase;
    btn.className = phase === selectedPhase ? 'active' : '';
    btn.onclick = () => { selectedPhase = phase; renderFilters(); renderTimeline(); };
    filtersEl.appendChild(btn);
  });
}

function renderTimeline() {
  timelineEl.innerHTML = '';
  const needle = searchQuery.trim().toLowerCase();
  const visible = events.filter(e => {
    if (selectedPhase !== 'ALL' && (e.phase || 'UNKNOWN') !== selectedPhase) return false;
    if (!needle) return true;
    return JSON.stringify(e).toLowerCase().includes(needle);
  });

  visible.forEach(event => {
    const wrapper = document.createElement('article');
    wrapper.className = 'event';

    const time = document.createElement('div');
    time.className = 'time';
    time.textContent = (event.timestamp || '') + (event.step !== null && event.step !== undefined ? `\nStep ${event.step}` : '');

    const card = document.createElement('div');
    const data = { ...(event.data || {}) };
    const isErr = event.event?.includes('failed') || data.success === false || data.verified === false || Boolean(data.error);
    const isWarn = event.event?.includes('warning') || event.event?.includes('human') || event.event?.includes('replan');
    card.className = `card phase-${event.phase || 'UNKNOWN'}` + (isErr ? ' is-error' : isWarn ? ' is-warn' : '');

    const heading = document.createElement('div');
    heading.className = 'heading';
    const phaseEl = document.createElement('span');
    phaseEl.className = 'phase';
    phaseEl.textContent = event.phase || 'UNKNOWN';
    const nameEl = document.createElement('span');
    nameEl.className = 'name';
    nameEl.textContent = event.event || 'event';
    heading.append(phaseEl, nameEl);

    if (event.step !== null && event.step !== undefined) {
      const stepBadge = document.createElement('span');
      stepBadge.className = 'badge';
      stepBadge.textContent = `STEP ${event.step}`;
      heading.appendChild(stepBadge);
    }
    const metaEl = document.createElement('span');
    metaEl.className = 'meta';
    metaEl.textContent = `#${event.sequence || ''}`;
    heading.appendChild(metaEl);
    card.appendChild(heading);

    const chips = eventHighlights(event);
    if (chips.length) {
      const row = document.createElement('div');
      row.className = 'highlights';
      chips.forEach(text => {
        const chip = document.createElement('span');
        chip.className = 'chip';
        chip.textContent = text;
        chip.title = text;
        row.appendChild(chip);
      });
      card.appendChild(row);
    }

    const screenshots = [];
    if (data.screenshot_data_uri) {
      screenshots.push(data.screenshot_data_uri);
      delete data.screenshot_data_uri;
    }
    if (Array.isArray(data.attached_images)) {
      data.attached_images.forEach(img => { if (typeof img === 'string') screenshots.push(img); });
      delete data.attached_images;
    }

    if (event.phase === 'LLM' && event.event === 'request_started' && Array.isArray(data.messages)) {
      const wrap = document.createElement('div');
      data.messages.forEach((m, idx) => wrap.appendChild(renderLlmMessage(m, idx)));
      card.appendChild(makeDetails(`Messages given to LLM (${data.messages.length})`, wrap, false));
      const rest = { ...data };
      delete rest.messages;
      if (Object.keys(rest).length) {
        card.appendChild(makeDetails('Request Metadata', formatDisplayValue(rest)));
      }
    } else if (event.phase === 'LLM' && event.event === 'response_received') {
      const rawText = data.raw;
      let prettyRaw = rawText;
      try {
        prettyRaw = formatDisplayValue(JSON.parse(rawText));
      } catch (_) {}
      card.appendChild(makeDetails('Raw LLM Output', String(prettyRaw || ''), true));
      const rest = { ...data };
      delete rest.raw;
      if (Object.keys(rest).length) {
        card.appendChild(makeDetails('Response Metadata', formatDisplayValue(rest)));
      }
    } else if (event.phase === 'OBSERVATION') {
      const summaryObj = { ...data };
      const domEls = summaryObj.dom_elements;
      const axNodes = summaryObj.accessibility_nodes;
      const pageText = summaryObj.page_text;
      delete summaryObj.dom_elements;
      delete summaryObj.accessibility_nodes;
      delete summaryObj.page_text;
      card.appendChild(makeDetails('Observation Summary', formatDisplayValue(summaryObj), false));
      if (pageText) {
        card.appendChild(makeDetails(`Page Text (${pageText.length} chars)`, pageText, false));
      }
      if (Array.isArray(domEls)) {
        card.appendChild(makeDetails(`Interactive DOM Elements (${domEls.length})`, formatDisplayValue(domEls), false));
      }
      if (Array.isArray(axNodes) && axNodes.length) {
        card.appendChild(makeDetails(`Accessibility Nodes (${axNodes.length})`, formatDisplayValue(axNodes), false));
      }
    } else {
      card.appendChild(makeDetails('Event Payload', formatDisplayValue(data), event.phase === 'TOOL' || event.phase === 'VERIFICATION' || isErr));
      const contentId = data.output?.content_id;
      if (contentId && retainedMap[contentId]) {
        card.appendChild(makeDetails(`Retained Full Content (${contentId})`, formatDisplayValue(retainedMap[contentId]), false));
      }
    }

    screenshots.forEach((src, i) => {
      const img = document.createElement('img');
      img.className = 'shot';
      img.src = src;
      img.alt = `Screenshot ${i + 1}`;
      card.appendChild(img);
    });

    wrapper.append(time, card);
    timelineEl.appendChild(wrapper);
  });
}

searchEl.addEventListener('input', e => {
  searchQuery = e.target.value || '';
  renderTimeline();
});
document.getElementById('expand-all').onclick = () => {
  timelineEl.querySelectorAll('details').forEach(d => { d.open = true; });
};
document.getElementById('collapse-all').onclick = () => {
  timelineEl.querySelectorAll('details').forEach(d => { d.open = false; });
};

renderOverview();
renderFilters();
renderTimeline();
</script>
</body>
</html>
"""


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    if not path.is_file():
        return records
    with path.open("r", encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                records.append(
                    {
                        "sequence": line_number,
                        "phase": "TRACE",
                        "event": "invalid_jsonl_line",
                        "data": {"line": line.rstrip()},
                    }
                )
    return records


def _find_screenshot_path(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        for key, nested in value.items():
            if key in {"screenshot_path", "artifact_path"} and isinstance(nested, str) and nested.lower().endswith(".png"):
                return nested
            found = _find_screenshot_path(nested)
            if found:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = _find_screenshot_path(nested)
            if found:
                return found
    return None


def _with_attached_screenshot(event: Dict[str, Any], base_dir: Path) -> Dict[str, Any]:
    data = event.get("data")
    if not isinstance(data, dict):
        return event
    raw_path = _find_screenshot_path(data)
    if not raw_path:
        return event
    candidate = Path(raw_path)
    if not candidate.is_file():
        candidate = base_dir / raw_path
    if not candidate.is_file():
        candidate = base_dir / "screenshots" / Path(raw_path).name
    if not candidate.is_file():
        return event
    try:
        mime_type = mimetypes.guess_type(str(candidate))[0] or "image/png"
        encoded = base64.b64encode(candidate.read_bytes()).decode("ascii")
        updated_data = dict(data)
        updated_data["screenshot_data_uri"] = f"data:{mime_type};base64,{encoded}"
        return {**event, "data": updated_data}
    except OSError:
        return event


def _load_retained(run_dir: Path) -> Dict[str, Any]:
    retained: Dict[str, Any] = {}
    retained_dir = run_dir / "retained"
    if not retained_dir.is_dir():
        return retained
    for file_path in sorted(retained_dir.glob("*.json")):
        try:
            retained[file_path.stem] = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return retained


def _reconstruct_legacy_events(run_dir: Path, result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Build a timeline for runs created before trace.jsonl existed."""
    events: List[Dict[str, Any]] = []
    seq = 0

    def push(timestamp: str, phase: str, event_name: str, step: Optional[int], data: Dict[str, Any]) -> None:
        nonlocal seq
        seq += 1
        events.append(
            {
                "schema_version": TRACE_SCHEMA_VERSION,
                "run_id": run_dir.name,
                "task_id": result.get("task_id", ""),
                "sequence": seq,
                "step": step,
                "timestamp": timestamp,
                "phase": phase,
                "event": event_name,
                "data": data,
            }
        )

    observations = _load_jsonl(run_dir / "observations.jsonl")
    actions = _load_jsonl(run_dir / "actions.jsonl")

    raw_items: List[tuple[str, str, Dict[str, Any]]] = []
    for obs in observations:
        raw_items.append((str(obs.get("timestamp", "")), "obs", obs))
    for act in actions:
        ts = act.get("timestamp")
        iso = (
            datetime.fromtimestamp(float(ts)).astimezone().isoformat()
            if isinstance(ts, (int, float))
            else str(ts or "")
        )
        raw_items.append((iso, "act", act))
    raw_items.sort(key=lambda item: item[0])

    for iso, kind, payload in raw_items:
        if kind == "obs":
            shot_id = payload.get("screenshot_id")
            if shot_id and "screenshot_path" not in payload:
                shot_file = run_dir / "screenshots" / f"{shot_id}.png"
                if shot_file.is_file():
                    payload = {**payload, "screenshot_path": str(shot_file)}
            push(iso, "OBSERVATION", "observation_captured", None, payload)
        else:
            step = payload.get("step")
            call = payload.get("call") or {}
            res = payload.get("result") or {}
            push(
                iso,
                "TOOL",
                "tool_call_completed",
                step,
                {
                    "tool_name": payload.get("tool_name", call.get("tool_name")),
                    "arguments": payload.get("arguments", call.get("arguments")),
                    "url": payload.get("url"),
                    "observation_id": payload.get("observation_id"),
                    "interaction_method": payload.get("interaction_method"),
                    "verification_level": payload.get("verification_level"),
                    "evidence_ids": payload.get("evidence_ids", []),
                    "duration_ms": payload.get("duration_ms"),
                    "success": res.get("success"),
                    "output": res.get("output"),
                    "error": res.get("error"),
                },
            )

    if result:
        push(
            datetime.now().astimezone().isoformat(),
            "RESULT",
            "task_finished",
            None,
            result,
        )
    return events


def build_html(
    events: List[Dict[str, Any]],
    *,
    run_id: str = "unknown",
    objective: str = "",
    result: Optional[Dict[str, Any]] = None,
    retained: Optional[Dict[str, Any]] = None,
    base_dir: Optional[Path] = None,
    title: Optional[str] = None,
) -> str:
    """Return a self-contained HTML trace viewer for a browser-agent run."""
    root = base_dir or Path(".")
    rendered_events = [_with_attached_screenshot(event, root) for event in events]
    if result is None:
        result_event = next((e for e in reversed(rendered_events) if e.get("phase") == "RESULT"), None)
        if result_event and isinstance(result_event.get("data"), dict):
            result = result_event["data"].get("result") or result_event["data"]

    payload_obj = {
        "run_id": run_id,
        "objective": objective,
        "result": result or {},
        "retained": retained or {},
        "events": rendered_events,
    }
    payload = (
        json.dumps(payload_obj, ensure_ascii=False, default=str)
        .replace("<", "\\u003c")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    resolved_title = title or f"Atlas Browser Agent Trace · {run_id}"
    replacements = {
        "__TITLE__": html.escape(resolved_title),
        "__PAYLOAD__": payload,
    }
    return re.sub(
        r"__TITLE__|__PAYLOAD__",
        lambda match: replacements[match.group(0)],
        _HTML_TEMPLATE,
    )


def write_html(source_path: str | Path, output_path: Optional[str | Path] = None) -> Optional[Path]:
    """Render a browser run directory or trace.jsonl into a self-contained HTML file."""
    try:
        from memory.retention import should_suppress_trace_persistence, scrub_diagnostic_payload

        if should_suppress_trace_persistence():
            return None
    except Exception:
        scrub_diagnostic_payload = lambda x, **kw: x
    source = Path(source_path).resolve()
    if source.is_dir():
        run_dir = source
        trace_file = run_dir / "trace.jsonl"
    else:
        run_dir = source.parent
        trace_file = source

    result_file = run_dir / "result.json"
    result: Dict[str, Any] = {}
    if result_file.is_file():
        try:
            result = json.loads(result_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            result = {}

    if trace_file.is_file():
        events = _load_jsonl(trace_file)
    else:
        events = _reconstruct_legacy_events(run_dir, result)

    retained = _load_retained(run_dir)
    run_id = (events[0].get("run_id") if events else None) or run_dir.name
    objective = ""
    for ev in events:
        if ev.get("event") == "task_started":
            task_obj = (ev.get("data") or {}).get("task") or {}
            objective = str(task_obj.get("objective", ""))
            break

    destination = (
        Path(output_path).resolve()
        if output_path
        else (run_dir / "trace.html")
    )
    destination.write_text(
        build_html(
            scrub_diagnostic_payload(events),
            run_id=str(run_id),
            objective=scrub_diagnostic_payload(objective, key="objective"),
            result=scrub_diagnostic_payload(result) or None,
            retained=scrub_diagnostic_payload(retained),
            base_dir=run_dir,
            title=f"Atlas Browser Agent Trace · {run_id}",
        ),
        encoding="utf-8",
    )
    return destination


def _runs_root() -> Path:
    return Path(__file__).resolve().parents[1] / "data" / "browser-runs"


def _find_run_dirs() -> List[Path]:
    root = _runs_root()
    if not root.is_dir():
        return []
    dirs = [d for d in root.iterdir() if d.is_dir()]
    dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
    return dirs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "target",
        nargs="?",
        help="Path to a browser run directory (data/browser-runs/<id>) or trace.jsonl.",
    )
    parser.add_argument("--latest", action="store_true", help="Render the newest run in data/browser-runs/.")
    parser.add_argument("--all", action="store_true", help="Render HTML for all runs in data/browser-runs/.")
    parser.add_argument("--output", help="Optional output HTML path (only for single target/--latest).")
    parser.add_argument("--open", action="store_true", help="Open the generated HTML in the browser.")
    args = parser.parse_args()

    if args.all:
        dirs = _find_run_dirs()
        if not dirs:
            print("No run directories found under", _runs_root())
            return 1
        for run_dir in dirs:
            out = write_html(run_dir)
            print(out)
        return 0

    if args.latest:
        dirs = _find_run_dirs()
        if not dirs:
            print("No run directories found under", _runs_root())
            return 1
        target = dirs[0]
    elif args.target:
        target = Path(args.target)
    else:
        parser.error("Provide a run directory / trace.jsonl path, --latest, or --all.")
        return 2

    output_path = write_html(target, args.output)
    print(output_path)
    if args.open:
        webbrowser.open(output_path.as_uri())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
