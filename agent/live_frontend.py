"""Live web console for testing Atlas MainAgent, BrowserAgent, and DesktopAgent.

Starts a local zero-dependency HTTP + SSE server showing:
- MainAgent planning, delegation, LLM prompts, and LLM responses
- Dynamically created tabs per BrowserAgent / DesktopAgent / Main step
- Live parallel execution support (multiple concurrent worker tabs + optional split view)
- Live browser/desktop observations, screenshots, tool calls, and inline HITL prompts
"""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse
import uuid
import webbrowser

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agent import HumanInterventionRequest, MainAgent
from capabilities.cancellation import RunCancelledError
from agent.tracer import (
    DEFAULT_RUNS_ROOT,
    add_live_listener as add_main_listener,
    get_worker_context,
    remove_live_listener as remove_main_listener,
)
from browser_agent import BrowserAgent
from browser_agent.trace_viewer import (
    add_live_listener as add_browser_listener,
    remove_live_listener as remove_browser_listener,
)
from desktop_agent import DesktopAgent
from desktop_agent.tracer import (
    add_live_listener as add_desktop_listener,
    remove_live_listener as remove_desktop_listener,
)

load_dotenv()


def _load_benchmarks() -> List[Dict[str, Any]]:
    from agent.benchmark_presets import catalog
    return catalog()


def _list_run_history(runs_root: Path = DEFAULT_RUNS_ROOT, limit: int = 50) -> List[Dict[str, Any]]:
    if not runs_root.is_dir():
        return []
    entries: List[Tuple[float, Dict[str, Any]]] = []
    for child in runs_root.iterdir():
        if not child.is_dir():
            continue
        result_file = child / "result.json"
        trace_html = child / "trace.html"
        trace_jsonl = child / "trace.jsonl"
        ref_file = result_file if result_file.is_file() else (trace_jsonl if trace_jsonl.is_file() else child)
        try:
            mtime = ref_file.stat().st_mtime
        except OSError:
            continue
        status = "IN_PROGRESS"
        objective = ""
        steps_completed = 0
        steps_total = 0
        if result_file.is_file():
            try:
                data = json.loads(result_file.read_text(encoding="utf-8", errors="replace"))
                status = str(data.get("status") or "UNKNOWN")
                objective = str(data.get("objective") or "")
                steps_completed = int(data.get("steps_completed") or 0)
                steps_total = int(data.get("steps_total") or 0)
            except Exception:
                status = "UNKNOWN"
        entries.append(
            (
                mtime,
                {
                    "session_id": child.name,
                    "status": status,
                    "objective": objective,
                    "steps_completed": steps_completed,
                    "steps_total": steps_total,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)),
                    "has_trace_html": trace_html.is_file(),
                    "has_trace_jsonl": trace_jsonl.is_file(),
                },
            )
        )
    entries.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in entries[:limit]]


def _resolve_history_trace(session_id: str, runs_root: Path = DEFAULT_RUNS_ROOT) -> Optional[Path]:
    sid = (session_id or "").strip()
    if not sid or "/" in sid or "\\" in sid or ".." in sid:
        return None
    root = runs_root.resolve()
    trace_path = (root / sid / "trace.html").resolve()
    try:
        trace_path.relative_to(root)
    except ValueError:
        return None
    return trace_path if trace_path.is_file() else None


def _default_agent_factory(human_handler: Callable[[HumanInterventionRequest], Any]) -> MainAgent:
    return MainAgent(
        browser_agent=BrowserAgent(),
        desktop_agent=DesktopAgent(),
        human_handler=human_handler,
    )


class LiveRunManager:
    """Thread-safe coordinator managing live MainAgent runs and SSE trace fan-out."""

    def __init__(
        self,
        agent_factory: Optional[Callable[[Callable[[HumanInterventionRequest], Any]], Any]] = None,
        attach_tracers: bool = True,
        memory_service: Optional[Any] = None,
        workspace_id: str = "default",
    ) -> None:
        self._custom_agent_factory = agent_factory is not None
        self._agent_factory = agent_factory or _default_agent_factory
        self._lock = threading.RLock()
        self._events: List[Dict[str, Any]] = []
        self._next_seq = 0
        self._subscribers: List[queue.Queue] = []
        self._channels: Dict[str, Dict[str, Any]] = {}
        self._plan_steps: Dict[str, Dict[str, Any]] = {}
        self._run_to_channel: Dict[Tuple[str, str], str] = {}
        self._allowed_paths: set[str] = set()
        self._agent: Optional[Any] = None
        self._running = False
        self._status = "IDLE"
        self._objective = ""
        self._session_id: Optional[str] = None
        self._final_result: Optional[Dict[str, Any]] = None
        self._run_error: Optional[str] = None
        self._started_at: Optional[float] = None
        self._finished_at: Optional[float] = None
        self._rulebook_meta: Dict[str, Any] = {
            "version": None,
            "hash": None,
            "pack_ids": [],
        }
        self._totals = {
            "llm_calls": 0,
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "cached_tokens_known": False,
            "cache_status": "unknown",
            "completion_tokens": 0,
            "front_door_tokens": 0,
            "total_tokens": 0,
            "planner_avoided": 0,
        }
        self._pending_hitl: Optional[Dict[str, Any]] = None
        self._hitl_event = threading.Event()
        self._hitl_reply: Optional[str] = None
        self._run_thread: Optional[threading.Thread] = None
        self._tracers_attached = False
        self._memory_service = memory_service
        self._workspace_id = workspace_id or "default"
        self._temporary_session = False
        self._retention_mode = "normal"
        self._memory_receipts: List[Dict[str, Any]] = []
        self._front_door_overrides: Dict[str, Optional[bool]] = {
            "enabled": None,
            "shadow": None,
            "allow_drafts": None,
            "fastpath": None,
        }
        self._front_door_last_decision: Optional[Dict[str, Any]] = None

        self._reset_state_locked()
        if not self._custom_agent_factory and self._memory_service is None:
            self._auto_attach_enabled_memory_store()
        if attach_tracers:
            self.attach_tracers()

    def _auto_attach_enabled_memory_store(self) -> None:
        """Reconnect persisted MemoryService automatically after server restarts when already enabled in SQLite."""
        try:
            import sqlite3
            from memory.service import DEFAULT_MEMORY_ROOT

            profile_file = DEFAULT_MEMORY_ROOT / "owner_profile.json"
            if not profile_file.is_file():
                return
            data = json.loads(profile_file.read_text(encoding="utf-8"))
            owner_id = str(data.get("owner_id") or "").strip()
            if not owner_id:
                return
            db_path = DEFAULT_MEMORY_ROOT / owner_id / "memory.sqlite3"
            if not db_path.is_file():
                return
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                row = con.execute(
                    "SELECT memory_enabled FROM memory_scopes WHERE owner_id = ? AND workspace_id = ?;",
                    (owner_id, self._workspace_id),
                ).fetchone()
            finally:
                con.close()
            if row and int(row[0]) == 1:
                self.get_memory_service()
        except Exception:
            pass

    def get_memory_service(self) -> Any:
        with self._lock:
            if self._memory_service is None:
                from memory import AtlasMemoryLLM, MemoryService

                self._memory_service = MemoryService(
                    workspace_id=self._workspace_id,
                    llm=AtlasMemoryLLM(),
                )
            return self._memory_service

    def trusted_principal(
        self,
        *,
        workspace_id: Optional[str] = None,
        temporary_session: Optional[bool] = None,
        requested_owner_id: Optional[str] = None,
    ) -> Any:
        from memory.models import PrincipalScope, ScopeViolationError

        svc = self.get_memory_service()
        server_owner = svc.default_owner_id
        if requested_owner_id and str(requested_owner_id).strip() != server_owner:
            raise ScopeViolationError("Owner identity cannot be switched by request payload.")
        ws = (workspace_id or self._workspace_id or "default").strip() or "default"
        if ws not in {"default", "personal", "work"} and not ws.startswith("ws_"):
            raise ScopeViolationError(f"Invalid workspace identifier: {ws}")
        temp = self._temporary_session if temporary_session is None else bool(temporary_session)
        return PrincipalScope(
            owner_id=server_owner,
            workspace_id=ws,
            active_session=True,
            temporary_session=temp,
            include_personal_scope=(ws != "personal"),
        )

    def set_temporary_session(self, enabled: bool) -> Dict[str, Any]:
        with self._lock:
            self._temporary_session = bool(enabled)
            self._retention_mode = "temporary" if self._temporary_session else "normal"
            if self._temporary_session:
                self._events = []
                self._final_result = None
            if self._agent is not None and hasattr(self._agent, "set_memory_principal"):
                try:
                    self._agent.set_memory_principal(
                        self.trusted_principal(temporary_session=self._temporary_session)
                    )
                except Exception:
                    pass
            snap = self.snapshot()
            self._broadcast_locked({"type": "snapshot", "snapshot": snap})
            return {"temporary_session": self._temporary_session, "snapshot": snap}

    def invalidate_transient_ui(
        self,
        *,
        conversation_id: Optional[str] = None,
        affected_ids: Optional[List[str]] = None,
        reason: str = "memory_control",
    ) -> None:
        with self._lock:
            if conversation_id and conversation_id == self._session_id:
                self._events = []
                self._final_result = None
            elif affected_ids:
                # Purge live events and cached result that may reference deleted memory items.
                self._events = []
                if isinstance(self._final_result, dict):
                    self._final_result = None
            if self._agent is not None and self._memory_service is not None:
                try:
                    self._memory_service.revoke_grants(
                        owner_id=self._memory_service.default_owner_id,
                        task_id=self._session_id,
                    )
                    st = self._agent.get_state() if hasattr(self._agent, "get_state") else None
                    if st is not None:
                        st.ephemeral_step_contexts.clear()
                        st.ephemeral_memory_bundle = None
                        st.compressed_summary_tainted = True
                        st.plan_generation += 1
                except Exception:
                    pass
            self._broadcast_locked(
                {
                    "type": "memory_invalidated",
                    "reason": reason,
                    "affected_ids": affected_ids or [],
                    "snapshot": self.snapshot(),
                }
            )

    def attach_tracers(self) -> None:
        if self._tracers_attached:
            return
        add_main_listener(self._on_trace_event, live_display=True)
        add_browser_listener(self._on_trace_event, live_display=True)
        add_desktop_listener(self._on_trace_event, live_display=True)
        self._tracers_attached = True

    def close(self) -> None:
        if self._tracers_attached:
            remove_main_listener(self._on_trace_event)
            remove_browser_listener(self._on_trace_event)
            remove_desktop_listener(self._on_trace_event)
            self._tracers_attached = False
        self._hitl_reply = "Cancel"
        self._hitl_event.set()

    def _reset_state_locked(self) -> None:
        self._events = []
        self._next_seq = 0
        self._channels = {
            "main": {
                "id": "main",
                "title": "MainAgent",
                "source": "MAIN",
                "step_id": None,
                "agent_type": "MAIN",
                "status": "IDLE",
                "description": "Central orchestrator: planning, evaluation, verification & synthesis",
                "requires_gui": False,
                "attempt": 1,
                "llm_calls": 0,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "completion_tokens": 0,
                "meta": {},
                "event_count": 0,
            }
        }
        self._plan_steps = {}
        self._run_to_channel = {}
        self._allowed_paths = set()
        self._status = "IDLE"
        self._objective = ""
        self._session_id = None
        self._final_result = None
        self._run_error = None
        self._started_at = None
        self._finished_at = None
        self._rulebook_meta: Dict[str, Any] = {
            "version": None,
            "hash": None,
            "pack_ids": [],
        }
        self._totals = {
            "llm_calls": 0,
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "cached_tokens_known": False,
            "cache_status": "unknown",
            "completion_tokens": 0,
            "front_door_tokens": 0,
            "total_tokens": 0,
            "planner_avoided": 0,
        }
        self._pending_hitl = None
        self._front_door_last_decision = None
        self._hitl_reply = None
        self._hitl_event.clear()

    def reset_session(self) -> Dict[str, Any]:
        with self._lock:
            if self._running:
                raise RuntimeError("Cannot reset while a task is actively running.")
            self._agent = None
            self._reset_state_locked()
            snap = self.snapshot()
            self._broadcast_locked({"type": "reset", "snapshot": snap})
            return snap

    def start_task(
        self,
        objective: str,
        *,
        temporary_session: Optional[bool] = None,
        workspace_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        prompt = (objective or "").strip()
        if not prompt:
            raise ValueError("Task prompt cannot be empty.")

        with self._lock:
            if self._running:
                raise RuntimeError("A task is already running. Wait for completion or reset.")
            if workspace_id:
                self._workspace_id = workspace_id.strip() or self._workspace_id
            if temporary_session is not None:
                self._temporary_session = bool(temporary_session)
                self._retention_mode = "temporary" if self._temporary_session else "normal"
            is_fresh = self._agent is None or self._status in {"IDLE"}
            if is_fresh:
                if not self._custom_agent_factory and (
                    self._memory_service is not None
                    or os.environ.get("ATLAS_MEMORY_ENABLED", "").strip().lower() in {"1", "true", "yes"}
                ):
                    svc = self.get_memory_service()
                    principal = self.trusted_principal(temporary_session=self._temporary_session)
                    self._agent = MainAgent(
                        browser_agent=BrowserAgent(),
                        desktop_agent=DesktopAgent(),
                        human_handler=self._handle_human_intervention,
                        memory_service=svc,
                        principal=principal,
                    )
                else:
                    self._agent = self._agent_factory(self._handle_human_intervention)
            if hasattr(self._agent, "set_memory_principal") and self._memory_service is not None:
                try:
                    self._agent.set_memory_principal(
                        self.trusted_principal(temporary_session=self._temporary_session)
                    )
                except Exception:
                    pass
            if self._memory_service is not None and not self._custom_agent_factory:
                gw_ov = self._front_door_overrides.get("enabled")
                sh_ov = self._front_door_overrides.get("shadow")
                dr_ov = self._front_door_overrides.get("allow_drafts")
                fa_ov = self._front_door_overrides.get("fastpath")
                if gw_ov is True or sh_ov is True:
                    from memory.front_door import FrontDoor

                    eff_shadow = (sh_ov if sh_ov is not None else False) or (gw_ov is False)
                    self._agent._front_door = FrontDoor(
                        self._memory_service,
                        default_shadow_mode=eff_shadow if sh_ov is not None or gw_ov is not True else None,
                        default_allow_drafts=dr_ov,
                        default_deterministic_fastpath=fa_ov,
                    )
                    self._agent._front_door_explicitly_provided = True
                elif gw_ov is False and sh_ov is not True:
                    self._agent._front_door = None
                    self._agent._front_door_explicitly_provided = False
            if hasattr(self._agent, "reset_cancel"):
                self._agent.reset_cancel()
            if is_fresh and hasattr(self._agent, "get_state"):
                from agent.benchmark_presets import record_submission
                record_submission(prompt, self._agent.get_state().session_id)
            self._running = True
            self._status = "RUNNING"
            self._objective = prompt
            self._final_result = None
            self._run_error = None
            self._pending_hitl = None
            self._hitl_reply = None
            self._hitl_event.clear()
            self._started_at = time.time()
            self._finished_at = None
            self._channels["main"]["status"] = "RUNNING"
            self._broadcast_locked({"type": "snapshot", "snapshot": self.snapshot()})

            thread = threading.Thread(
                target=self._run_worker,
                args=(self._agent, prompt),
                name="AtlasLiveRun",
                daemon=True,
            )
            self._run_thread = thread
            thread.start()
            return {"started": True, "objective": prompt}

    def stop_task(self) -> Dict[str, Any]:
        with self._lock:
            if not self._running:
                raise RuntimeError("No task is currently running.")
            self._status = "CANCELLING"
            self._channels["main"]["status"] = "CANCELLING"
            agent = self._agent
            if agent is not None and hasattr(agent, "cancel"):
                agent.cancel()
            if self._pending_hitl is not None:
                self._hitl_reply = "Cancel"
                self._hitl_event.set()
            self._publish_synthetic_locked(
                channel_id="main",
                source="MAIN",
                phase="STATE",
                event="cancel_requested",
                data={"reason": "Stop requested from frontend."},
            )
            self._broadcast_locked({"type": "snapshot", "snapshot": self.snapshot()})
            return {"stopping": True, "status": self._status}

    def _run_worker(self, agent: Any, prompt: str) -> None:
        try:
            result = agent.run(prompt)
            with self._lock:
                self._running = False
                self._finished_at = time.time()
                raw_status = getattr(getattr(result, "status", None), "value", None) or str(
                    getattr(result, "status", "COMPLETED")
                )
                self._status = raw_status
                self._session_id = getattr(result, "session_id", self._session_id)
                if hasattr(result, "model_dump"):
                    dumped = result.model_dump(mode="json")
                else:
                    raw_hitl = getattr(result, "human_intervention", None)
                    hitl_dict = (
                        raw_hitl.model_dump(mode="json")
                        if hasattr(raw_hitl, "model_dump")
                        else (raw_hitl if isinstance(raw_hitl, dict) else None)
                    )
                    dumped = {"summary": str(result), "human_intervention": hitl_dict}
                for art in dumped.get("artifacts") or []:
                    if isinstance(art, dict) and art.get("path"):
                        self._register_path_locked(art["path"])
                for p in (dumped.get("trace_path"), dumped.get("trace_html_path")):
                    if p:
                        self._register_path_locked(p)
                self._final_result = dumped
                for rcpt in dumped.get("memory_receipts") or []:
                    if isinstance(rcpt, dict) and rcpt not in self._memory_receipts:
                        self._memory_receipts.append(rcpt)
                if self._agent is not None and hasattr(self._agent, "get_state"):
                    try:
                        st_obj = self._agent.get_state()
                        gw_dec = getattr(st_obj, "front_door_decision", None)
                        if gw_dec is not None and self._front_door_last_decision is None:
                            gw_d = gw_dec.model_dump(mode="json") if hasattr(gw_dec, "model_dump") else gw_dec
                            if isinstance(gw_d, dict):
                                self._front_door_last_decision = {
                                    "disposition": str(gw_d.get("disposition") or ""),
                                    "policy_reason_codes": list(gw_d.get("policy_reason_codes") or []),
                                    "required_capabilities": list(gw_d.get("required_capabilities") or []),
                                    "bundle_generation": gw_d.get("bundle_generation"),
                                    "model_used": bool(gw_d.get("model_used")),
                                    "model_name": gw_d.get("model_name"),
                                }
                    except Exception:
                        pass
                res_tu = dumped.get("token_usage") if isinstance(dumped.get("token_usage"), dict) else {}
                if res_tu:
                    res_pt = int(res_tu.get("prompt_tokens") or 0)
                    res_ct = int(res_tu.get("completion_tokens") or 0)
                    res_tot = int(res_tu.get("total_tokens") or (res_pt + res_ct))
                    if res_pt > self._totals["prompt_tokens"]:
                        self._totals["prompt_tokens"] = res_pt
                    if res_ct > self._totals["completion_tokens"]:
                        self._totals["completion_tokens"] = res_ct
                    if res_tot > self._totals["total_tokens"]:
                        self._totals["total_tokens"] = res_tot
                self._channels["main"]["status"] = raw_status
                if raw_status == "WAITING_FOR_HUMAN" and isinstance(dumped.get("human_intervention"), dict):
                    self._pending_hitl = dumped["human_intervention"]
                    self._broadcast_locked(
                        {"type": "hitl_request", "request": self._pending_hitl, "snapshot": self.snapshot()}
                    )
                else:
                    self._pending_hitl = None
                    self._broadcast_locked({"type": "snapshot", "snapshot": self.snapshot()})
        except RunCancelledError:
            with self._lock:
                self._running = False
                self._finished_at = time.time()
                self._status = "CANCELLED"
                self._final_result = {"status": "CANCELLED", "summary": "Task cancelled by user."}
                self._channels["main"]["status"] = "CANCELLED"
                self._broadcast_locked({"type": "snapshot", "snapshot": self.snapshot()})
        except Exception as exc:
            with self._lock:
                self._running = False
                self._finished_at = time.time()
                self._status = "FAILED"
                self._run_error = f"{type(exc).__name__}: {exc}"
                self._channels["main"]["status"] = "FAILED"
                self._publish_synthetic_locked(
                    channel_id="main",
                    source="MAIN",
                    phase="ERROR",
                    event="run_exception",
                    data={"error_type": type(exc).__name__, "error": str(exc)},
                )
                self._broadcast_locked({"type": "snapshot", "snapshot": self.snapshot()})

    def _handle_human_intervention(self, request: HumanInterventionRequest) -> str:
        with self._lock:
            self._hitl_event.clear()
            self._hitl_reply = None
            req_data = request.model_dump(mode="json") if hasattr(request, "model_dump") else {"prompt": str(request)}
            self._pending_hitl = req_data
            self._status = "WAITING_FOR_HUMAN"
            self._broadcast_locked({"type": "hitl_request", "request": req_data, "snapshot": self.snapshot()})

        self._hitl_event.wait()
        with self._lock:
            reply = self._hitl_reply or ""
            self._pending_hitl = None
            self._status = "RUNNING"
            self._broadcast_locked({"type": "hitl_cleared", "reply": reply, "snapshot": self.snapshot()})
            return reply

    def submit_hitl_reply(self, reply: str) -> Dict[str, Any]:
        with self._lock:
            if self._pending_hitl is None:
                raise RuntimeError("No pending human intervention request.")
            clean_reply = (reply or "").strip()
            if self._running:
                self._hitl_reply = clean_reply
                self._hitl_event.set()
                return {"accepted": True, "reply": clean_reply}
            if self._agent is None:
                raise RuntimeError("No active session to resume.")
            if hasattr(self._agent, "reset_cancel"):
                self._agent.reset_cancel()
            self._pending_hitl = None
            self._hitl_reply = None
            self._hitl_event.clear()
            self._running = True
            self._status = "RUNNING"
            self._finished_at = None
            self._channels["main"]["status"] = "RUNNING"
            self._broadcast_locked({"type": "hitl_cleared", "reply": clean_reply, "snapshot": self.snapshot()})
            thread = threading.Thread(
                target=self._run_worker,
                args=(self._agent, clean_reply or "Approved, continue."),
                name="AtlasLiveRun",
                daemon=True,
            )
            self._run_thread = thread
            thread.start()
            return {"accepted": True, "reply": clean_reply}

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=2000)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subscribers[:] = [sub for sub in self._subscribers if sub is not q]

    def get_events_since(self, after_seq: int = 0) -> List[Dict[str, Any]]:
        with self._lock:
            return [ev for ev in self._events if ev["seq"] > after_seq]

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            active_workers = [
                ch["id"]
                for ch in self._channels.values()
                if ch["id"] != "main" and ch.get("status") == "RUNNING"
            ]
            mem_status: Dict[str, Any] = {
                "available": self._memory_service is not None,
                "temporary_session": self._temporary_session,
                "retention_mode": self._retention_mode,
                "memory_used": False,
                "memory_bundle_id": None,
                "memory_generation": 0,
                "receipts": list(self._memory_receipts[-5:]),
            }
            if self._agent is not None and hasattr(self._agent, "get_state"):
                st = self._agent.get_state()
                mem_status["temporary_session"] = bool(
                    self._temporary_session or getattr(st, "temporary_session", False)
                )
                mem_status["retention_mode"] = getattr(st, "retention_mode", self._retention_mode)
                mem_status["memory_bundle_id"] = getattr(st, "memory_bundle_id", None)
                mem_status["memory_generation"] = getattr(st, "memory_generation", 0)
                deps = getattr(st, "memory_dependencies", None) or []
                mem_status["memory_used"] = bool(deps)
                if getattr(st, "memory_receipts", None):
                    mem_status["receipts"] = list(st.memory_receipts[-5:])
            front_door_status = self.front_door_status_snapshot()
            return {
                "running": self._running,
                "status": self._status,
                "objective": self._objective,
                "session_id": self._session_id,
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "totals": dict(self._totals),
                "channels": list(self._channels.values()),
                "active_worker_channels": active_workers,
                "parallel_active": len(active_workers) >= 2,
                "plan_steps": list(self._plan_steps.values()),
                "final_result": self._final_result,
                "run_error": self._run_error,
                "pending_hitl": self._pending_hitl,
                "last_seq": self._next_seq,
                "memory_status": mem_status,
                "front_door_status": front_door_status,
                "rulebook": dict(self._rulebook_meta),
            }

    def front_door_status_snapshot(self) -> Dict[str, Any]:
        from memory.front_door import (
            front_door_allow_drafts,
            front_door_deterministic_fastpath,
            front_door_enabled,
            front_door_shadow_enabled,
        )

        enabled = (
            self._front_door_overrides["enabled"]
            if self._front_door_overrides["enabled"] is not None
            else front_door_enabled()
        )
        shadow = (
            self._front_door_overrides["shadow"]
            if self._front_door_overrides["shadow"] is not None
            else front_door_shadow_enabled()
        )
        allow_drafts = (
            self._front_door_overrides["allow_drafts"]
            if self._front_door_overrides["allow_drafts"] is not None
            else front_door_allow_drafts()
        )
        fastpath = (
            self._front_door_overrides["fastpath"]
            if self._front_door_overrides["fastpath"] is not None
            else front_door_deterministic_fastpath()
        )
        svc = self._memory_service
        metrics = getattr(svc, "metrics", None) if svc is not None else None
        return {
            "enabled": bool(enabled),
            "shadow": bool(shadow),
            "allow_drafts": bool(allow_drafts),
            "fastpath_enabled": bool(fastpath),
            "calls_total": int(getattr(metrics, "front_door_calls_total", 0) or 0),
            "model_calls_total": int(getattr(metrics, "front_door_model_calls_total", 0) or 0),
            "fastpath_total": int(getattr(metrics, "front_door_deterministic_fastpath_total", 0) or 0),
            "handoff_total": int(getattr(metrics, "front_door_handoff_total", 0) or 0),
            "planner_calls_avoided": int(getattr(metrics, "main_planner_calls_avoided", 0) or 0),
            "unsupported_claim_total": int(getattr(metrics, "front_door_unsupported_claim_total", 0) or 0),
            "invalid_model_output_total": int(getattr(metrics, "front_door_invalid_model_output_total", 0) or 0),
            "generation_mismatch_total": int(getattr(metrics, "front_door_bundle_generation_mismatch_total", 0) or 0),
            "route_counts": dict(getattr(metrics, "front_door_route_counts", {}) or {}),
            "last_decision": dict(self._front_door_last_decision) if self._front_door_last_decision else None,
        }

    def is_allowed_artifact(self, path_str: str) -> Optional[Path]:
        if not path_str:
            return None
        try:
            target = Path(path_str).resolve()
        except OSError:
            return None
        if not target.is_file():
            return None
        with self._lock:
            if str(target) in self._allowed_paths:
                return target
        allowed_roots = [
            (ROOT_DIR / "data").resolve(),
            (ROOT_DIR / "desktop_agent" / "traces").resolve(),
        ]
        for root in allowed_roots:
            try:
                target.relative_to(root)
                return target
            except ValueError:
                continue
        return None

    def _register_path_locked(self, raw_path: Any) -> None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return
        try:
            resolved = str(Path(raw_path).resolve())
            self._allowed_paths.add(resolved)
        except OSError:
            pass

    def _ensure_step_channel_locked(
        self,
        step_id: str,
        agent_type: str,
        description: str = "",
        requires_gui: bool = True,
        attempt: int = 1,
    ) -> Dict[str, Any]:
        cid = f"step:{step_id}"
        channel = self._channels.get(cid)
        if channel is None:
            source = agent_type if agent_type in {"BROWSER", "DESKTOP", "MAIN"} else "MAIN"
            channel = {
                "id": cid,
                "title": f"{step_id} · {self._pretty_agent(agent_type)}",
                "source": source,
                "step_id": step_id,
                "agent_type": agent_type,
                "status": "RUNNING",
                "description": description,
                "requires_gui": requires_gui,
                "attempt": attempt,
                "llm_calls": 0,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "completion_tokens": 0,
                "meta": {},
                "event_count": 0,
            }
            self._channels[cid] = channel
        else:
            if description:
                channel["description"] = description
            channel["attempt"] = max(channel.get("attempt", 1), attempt)
            channel["requires_gui"] = requires_gui
        return channel

    @staticmethod
    def _pretty_agent(agent_type: str) -> str:
        mapping = {"BROWSER": "BrowserAgent", "DESKTOP": "DesktopAgent", "MAIN": "MainStep"}
        return mapping.get(agent_type, agent_type or "Worker")

    def _resolve_channel_locked(self, source: str, record: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        phase = str(record.get("phase") or "")
        event = str(record.get("event") or "")
        data = record.get("data") or {}
        worker_ctx = record.get("worker_context") or get_worker_context()

        if source == "MAIN":
            if phase == "SCHEDULER" and event == "step_dispatched":
                step_id = str(data.get("step_id") or "")
                agent_type = str(data.get("agent_type") or "")
                task_meta = data.get("task") or {}
                ch = self._ensure_step_channel_locked(
                    step_id=step_id,
                    agent_type=agent_type,
                    description=str(data.get("description") or ""),
                    requires_gui=bool(task_meta.get("requires_gui", True)),
                    attempt=int(task_meta.get("attempt") or 1),
                )
                ch["status"] = "RUNNING"
                return "main", self._channels["main"]

            if phase == "WORKER" and event == "worker_started":
                step_id = str(data.get("step_id") or "")
                agent_type = str(data.get("agent_type") or "")
                ch = self._ensure_step_channel_locked(
                    step_id=step_id,
                    agent_type=agent_type,
                    description=str(data.get("description") or ""),
                    requires_gui=bool(data.get("requires_gui", True)),
                    attempt=int(data.get("attempt") or 1),
                )
                ch["status"] = "RUNNING"
                return "main", self._channels["main"]

            if phase == "WORKER" and event == "worker_report_extracted":
                step_id = str(data.get("step_id") or "")
                cid = f"step:{step_id}"
                if cid in self._channels:
                    ch = self._channels[cid]
                    st = str(data.get("status") or "COMPLETED")
                    ch["status"] = st
                    if data.get("summary"):
                        ch["meta"]["summary"] = str(data["summary"])[:300]
                return "main", self._channels["main"]

            if worker_ctx and worker_ctx.get("step_id"):
                sid = str(worker_ctx["step_id"])
                atype = str(worker_ctx.get("agent_type") or "MAIN")
                if atype == "MAIN":
                    ch = self._ensure_step_channel_locked(
                        step_id=sid,
                        agent_type="MAIN",
                        description=str(worker_ctx.get("description") or ""),
                        requires_gui=False,
                    )
                    return ch["id"], ch

            return "main", self._channels["main"]

        # BROWSER or DESKTOP trace event
        run_id = str(record.get("run_id") or "")
        cache_key = (source, run_id)
        if worker_ctx and worker_ctx.get("step_id"):
            step_id = str(worker_ctx["step_id"])
            ch = self._ensure_step_channel_locked(
                step_id=step_id,
                agent_type=source,
                description=str(worker_ctx.get("description") or ""),
            )
            if run_id:
                self._run_to_channel[cache_key] = ch["id"]
            return ch["id"], ch

        if cache_key in self._run_to_channel:
            cid = self._run_to_channel[cache_key]
            if cid in self._channels:
                return cid, self._channels[cid]

        fallback_id = f"worker:{source}:{run_id[:8] or 'live'}"
        ch = self._channels.get(fallback_id)
        if ch is None:
            ch = {
                "id": fallback_id,
                "title": f"{self._pretty_agent(source)} ({run_id[:6] or 'live'})",
                "source": source,
                "step_id": None,
                "agent_type": source,
                "status": "RUNNING",
                "description": "",
                "requires_gui": True,
                "attempt": 1,
                "llm_calls": 0,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "completion_tokens": 0,
                "meta": {},
                "event_count": 0,
            }
            self._channels[fallback_id] = ch
            self._run_to_channel[cache_key] = fallback_id
        return fallback_id, ch

    def _update_channel_metrics_locked(
        self,
        source: str,
        channel: Dict[str, Any],
        record: Dict[str, Any],
    ) -> None:
        phase = str(record.get("phase") or "")
        event = str(record.get("event") or "")
        data = record.get("data") or {}

        if source == "MAIN":
            if phase == "SESSION" and event == "task_started":
                self._session_id = record.get("session_id") or self._session_id
                self._objective = str(data.get("objective") or self._objective)
            elif phase == "PLANNING" and event in {"plan_created", "continuation_planned", "replanned"}:
                raw_steps = data.get("steps") or data.get("new_steps") or []
                if event in {"plan_created", "replanned"}:
                    self._plan_steps = {}
                for step in raw_steps:
                    if isinstance(step, dict) and step.get("id"):
                        sid = str(step["id"])
                        self._plan_steps[sid] = {
                            "id": sid,
                            "agent_type": str(step.get("agent_type") or ""),
                            "description": str(step.get("description") or ""),
                            "status": str(step.get("status") or "PENDING"),
                            "dependencies": list(step.get("dependencies") or []),
                            "requires_gui": bool(step.get("requires_gui", True)),
                            "summary": str(step.get("result_summary") or ""),
                        }
            elif phase == "PLANNING" and event == "step_evaluated":
                sid = str(data.get("step_id") or "")
                new_status = str(data.get("status") or "")
                if sid in self._plan_steps:
                    self._plan_steps[sid]["status"] = new_status
                    if data.get("summary"):
                        self._plan_steps[sid]["summary"] = str(data["summary"])[:240]
                cid = f"step:{sid}"
                if cid in self._channels and new_status:
                    self._channels[cid]["status"] = new_status

        if phase == "LLM" and event in {"request_started", "response_received"}:
            rb_ver = data.get("rulebook_version")
            rb_hash = data.get("rulebook_hash")
            if rb_ver:
                self._rulebook_meta["version"] = rb_ver
            if rb_hash:
                self._rulebook_meta["hash"] = rb_hash
            if data.get("pack_ids"):
                self._rulebook_meta["pack_ids"] = list(data.get("pack_ids") or [])

        if phase == "LLM" and event == "response_received":
            usage = data.get("usage") or {}
            pt = int(usage.get("prompt_tokens") or 0)
            ct = int(usage.get("completion_tokens") or 0)
            cached = int(usage.get("cached_tokens") or 0)
            known = (
                bool(usage["cached_tokens_known"])
                if isinstance(usage.get("cached_tokens_known"), bool)
                else cached > 0
            )
            self._totals["llm_calls"] += 1
            self._totals["prompt_tokens"] += pt
            self._totals["cached_tokens"] += cached
            if known:
                self._totals["cached_tokens_known"] = True
            self._totals["cache_status"] = (
                "hit"
                if self._totals["cached_tokens"] > 0
                else ("miss" if self._totals["cached_tokens_known"] else "unknown")
            )
            self._totals["completion_tokens"] += ct
            self._totals["total_tokens"] = (
                self._totals["prompt_tokens"]
                + self._totals["completion_tokens"]
                + self._totals["front_door_tokens"]
            )
            channel["llm_calls"] += 1
            channel["prompt_tokens"] += pt
            channel["cached_tokens"] += cached
            channel["completion_tokens"] += ct

        if source == "MAIN" and phase == "FRONT_DOOR" and event == "front_door_evaluated":
            gw_tok = max(0, int(data.get("tokens_used") or 0))
            disp = str(data.get("disposition") or "")
            self._front_door_last_decision = {
                "disposition": disp,
                "shadow_disposition": data.get("shadow_disposition"),
                "policy_reason_codes": list(data.get("policy_reason_codes") or []),
                "required_capabilities": list(data.get("required_capabilities") or []),
                "bundle_id": data.get("bundle_id"),
                "bundle_generation": data.get("bundle_generation"),
                "model_used": bool(data.get("model_used")),
                "model_name": data.get("model_name"),
                "fact_count": int(data.get("fact_count") or 0),
                "conflict_count": int(data.get("conflict_count") or 0),
                "missing_slot_count": int(data.get("missing_slot_count") or 0),
                "latency_ms": float(data.get("latency_ms") or 0.0),
                "tokens_used": gw_tok,
            }
            if gw_tok > 0:
                self._totals["front_door_tokens"] += gw_tok
                if data.get("model_used"):
                    self._totals["llm_calls"] += 1
                self._totals["total_tokens"] = (
                    self._totals["prompt_tokens"]
                    + self._totals["completion_tokens"]
                    + self._totals["front_door_tokens"]
                )
            if disp == "respond":
                self._totals["planner_avoided"] += 1

        if phase == "OBSERVATION":
            if source == "BROWSER":
                if data.get("url"):
                    channel["meta"]["url"] = str(data["url"])
                if data.get("title"):
                    channel["meta"]["title"] = str(data["title"])
                if data.get("page_capability"):
                    channel["meta"]["capability"] = str(data["page_capability"])
                if data.get("screenshot_path"):
                    self._register_path_locked(data["screenshot_path"])
            elif source == "DESKTOP":
                obs = data.get("observation") or {}
                if isinstance(obs, dict):
                    active = obs.get("active_window") or {}
                    if isinstance(active, dict) and active.get("title"):
                        channel["meta"]["active_window"] = str(active["title"])
                    if obs.get("screenshot_path"):
                        self._register_path_locked(obs["screenshot_path"])

        if source in {"BROWSER", "DESKTOP"} and phase in {"RESULT", "TASK"} and event in {
            "task_finished",
            "task_failed",
        }:
            raw_st = str(data.get("status") or ("FAILED" if event == "task_failed" else "COMPLETED"))
            channel["status"] = raw_st

        if data.get("screenshot_path"):
            self._register_path_locked(data["screenshot_path"])
        if data.get("trace_path"):
            self._register_path_locked(data["trace_path"])
        artifacts = data.get("artifacts")
        if isinstance(artifacts, dict):
            for p in artifacts.values():
                self._register_path_locked(p)

    def _on_trace_event(self, source: str, record: Dict[str, Any]) -> None:
        try:
            from memory.retention import get_retention_context, scrub_diagnostic_payload

            rctx = get_retention_context()
            live_allowed = not (
                self._temporary_session
                or self._retention_mode == "no_save"
                or (rctx is not None and rctx.content_suppressed)
            )
            safe_data = scrub_diagnostic_payload(
                record.get("data") or {},
                rctx,
                live_display=live_allowed,
            )
        except Exception:
            live_allowed = not (self._temporary_session or self._retention_mode == "no_save")
            safe_data = record.get("data") or {}
        with self._lock:
            safe_rec = {**record, "data": safe_data}
            channel_id, channel = self._resolve_channel_locked(source, safe_rec)
            self._update_channel_metrics_locked(source, channel, safe_rec)
            channel["event_count"] += 1
            self._next_seq += 1
            payload = {
                "seq": self._next_seq,
                "source": source,
                "channel_id": channel_id,
                "timestamp": record.get("timestamp"),
                "phase": record.get("phase"),
                "event": record.get("event"),
                "step": record.get("step"),
                "data": safe_data,
            }
            if live_allowed:
                self._events.append(payload)
                if len(self._events) > 5000:
                    self._events = self._events[-4000:]
            snap = self.snapshot()
            self._broadcast_locked({"type": "event", "event": payload, "snapshot": snap})

    def _publish_synthetic_locked(
        self,
        channel_id: str,
        source: str,
        phase: str,
        event: str,
        data: Dict[str, Any],
    ) -> None:
        channel = self._channels.get(channel_id) or self._channels["main"]
        channel["event_count"] += 1
        self._next_seq += 1
        payload = {
            "seq": self._next_seq,
            "source": source,
            "channel_id": channel["id"],
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "phase": phase,
            "event": event,
            "step": None,
            "data": data,
        }
        self._events.append(payload)
        self._broadcast_locked({"type": "event", "event": payload, "snapshot": self.snapshot()})

    def _broadcast_locked(self, msg: Dict[str, Any]) -> None:
        encoded = json.dumps(msg, ensure_ascii=False, default=str)
        dead: List[queue.Queue] = []
        for q in self._subscribers:
            try:
                q.put_nowait(encoded)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(encoded)
                except Exception:
                    dead.append(q)
        if dead:
            self._subscribers[:] = [q for q in self._subscribers if q not in dead]


def _make_handler(
    manager: LiveRunManager,
    *,
    boot_id: str = "",
    on_restart: Optional[Callable[[bool], None]] = None,
):
    class LiveFrontendHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # pragma: no cover
            return

        def _send_json(self, status: int, body: Any) -> None:
            raw = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            self.close_connection = True

        def _check_same_origin(self) -> bool:
            sec_site = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site == "cross-site":
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-site mutation rejected."})
                return False
            host_hdr = str(self.headers.get("Host") or "").split(":", 1)[0].strip().lower()
            origin_hdr = str(self.headers.get("Origin") or "").strip()
            referer_hdr = str(self.headers.get("Referer") or "").strip()
            allowed_hosts = {"127.0.0.1", "localhost", "::1", "[::1]", ""}
            if host_hdr:
                allowed_hosts.add(host_hdr)
            for hdr in (origin_hdr, referer_hdr):
                if not hdr:
                    continue
                hp = urlparse(hdr)
                hdr_host = (hp.hostname or "").strip().lower()
                if hdr_host not in allowed_hosts:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin request rejected."})
                    return False
            return True

        def _handle_memory_error(self, exc: Exception) -> None:
            from memory.models import (
                AmbiguousTargetError,
                MemoryUnavailableError,
                PolicyRejectedError,
                ScopeViolationError,
                StaleRevisionError,
            )

            if isinstance(exc, ScopeViolationError):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc), "code": exc.code})
            elif isinstance(exc, (StaleRevisionError, AmbiguousTargetError)):
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc), "code": exc.code})
            elif isinstance(exc, PolicyRejectedError):
                self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc), "code": exc.code})
            elif isinstance(exc, MemoryUnavailableError):
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc), "code": exc.code})
            else:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return parsed if isinstance(parsed, dict) else {}

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/memory":
                try:
                    from urllib.parse import unquote
                    from memory.models import InspectRequest

                    qs = parse_qs(parsed.query)
                    req_owner = (qs.get("owner_id") or [None])[0]
                    ws = (qs.get("workspace_id") or [None])[0]
                    principal = manager.trusted_principal(
                        workspace_id=ws,
                        requested_owner_id=req_owner,
                    )
                    svc = manager.get_memory_service()
                    limit = max(1, min(200, int((qs.get("limit") or ["50"])[0] or "50")))
                    cursor = (qs.get("cursor") or [None])[0]
                    ctx_kind = (qs.get("context_kind") or [None])[0]
                    lifecycle = (qs.get("lifecycle") or [None])[0]
                    page = svc.inspect(
                        InspectRequest(
                            principal=principal,
                            limit=limit,
                            cursor=unquote(cursor) if cursor else None,
                            context_kind=ctx_kind,  # type: ignore[arg-type]
                            lifecycle=lifecycle,  # type: ignore[arg-type]
                        )
                    )
                    out = page.model_dump(mode="json")
                    out["owner_id"] = principal.owner_id
                    out["metrics"] = svc.metrics.model_dump(mode="json")
                    out["front_door"] = manager.front_door_status_snapshot()
                    self._send_json(HTTPStatus.OK, out)
                except Exception as exc:
                    self._handle_memory_error(exc)
                return

            if path.startswith("/benchmark/"):
                self._serve_fixture()
                return

            if path == "/" or path == "/index.html":
                html_bytes = _FRONTEND_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)
                self.close_connection = True
                return

            if path == "/api/history":
                self._send_json(HTTPStatus.OK, {"runs": _list_run_history()})
                return

            if path == "/api/history/trace":
                qs = parse_qs(parsed.query)
                sid = (qs.get("session_id") or [""])[0]
                trace_path = _resolve_history_trace(sid)
                if trace_path is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Trace HTML not found"})
                    return
                html_bytes = trace_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)
                self.close_connection = True
                return

            if path == "/api/state":
                qs = parse_qs(parsed.query)
                after = int((qs.get("after") or ["0"])[0] or "0")
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "boot_id": boot_id,
                        "snapshot": manager.snapshot(),
                        "events": manager.get_events_since(after),
                        "benchmarks": _load_benchmarks(),
                    },
                )
                return

            if path == "/api/artifact":
                qs = parse_qs(parsed.query)
                req_path = (qs.get("path") or [""])[0]
                file_path = manager.is_allowed_artifact(req_path)
                if file_path is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Artifact not accessible"})
                    return
                mime, _ = mimetypes.guess_type(str(file_path))
                data = file_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", mime or "application/octet-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                self.close_connection = True
                return

            if path == "/api/events":
                qs = parse_qs(parsed.query)
                after = int((qs.get("after") or ["0"])[0] or "0")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()

                sub_q = manager.subscribe()
                try:
                    init_msg = json.dumps(
                        {
                            "type": "init",
                            "snapshot": manager.snapshot(),
                            "events": manager.get_events_since(after),
                        },
                        ensure_ascii=False,
                        default=str,
                    )
                    self.wfile.write(f"data: {init_msg}\n\n".encode("utf-8"))
                    self.wfile.flush()

                    while True:
                        try:
                            msg = sub_q.get(timeout=15.0)
                            self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": heartbeat\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
                    pass
                finally:
                    manager.unsubscribe(sub_q)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def _serve_fixture(self) -> None:
            from agent.benchmark_presets import fixture_response
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if self.command == "POST" else b""
            status, mime, data = fixture_response(self.path, self.command, body)
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if path.startswith("/benchmark/"):
                self._serve_fixture()
                return
            if not self._check_same_origin():
                return
            try:
                body = self._read_json()
                if path == "/api/memory":
                    from memory.models import CaptureRequest, ExtractionProposal, ProposedAssertion, ProposedEntity, Qualifiers

                    principal = manager.trusted_principal(
                        workspace_id=body.get("workspace_id"),
                        requested_owner_id=body.get("owner_id"),
                    )
                    svc = manager.get_memory_service()
                    predicate = str(body.get("predicate") or "").strip()
                    person_name = str(body.get("person_name") or "").strip()
                    value_text = str(body.get("value_text") or "").strip()
                    org_name = str(body.get("organization_name") or "").strip() or None
                    contact_label = str(body.get("contact_label") or "work").strip()
                    if not predicate:
                        raise ValueError("predicate is required")
                    if predicate in {"contact.email", "contact.phone"}:
                        rcpt = svc.save_explicit_contact(
                            principal,
                            person_name=person_name or "Me",
                            predicate=predicate,
                            value=value_text,
                            contact_label=contact_label,
                            organization_name=org_name,
                            source_text=str(body.get("source_text") or f"{person_name} {predicate}: {value_text}"),
                        )
                    elif predicate.startswith("relationship.") and person_name:
                        rcpt = svc.save_explicit_relationship(
                            principal,
                            person_name=person_name,
                            predicate=predicate,
                            organization_name=org_name,
                            source_text=str(body.get("source_text") or f"{person_name} ({predicate})"),
                        )
                    else:
                        ents = []
                        subj_ref = "self"
                        if person_name and person_name.lower() not in {"self", "me"}:
                            ents.append(ProposedEntity(temp_ref="e1", entity_type="person", display_name=person_name))
                            subj_ref = "e1"
                        prop = ExtractionProposal(
                            proposed_entities=ents,
                            proposed_assertions=[
                                ProposedAssertion(
                                    subject_ref=subj_ref,
                                    predicate=predicate,
                                    value_text=value_text,
                                    qualifiers=Qualifiers(organization_name=org_name),
                                    capture_mode="explicit",
                                    retention_intent="keep",
                                    evidence_kind="self_report",
                                )
                            ],
                        )
                        rcpt = svc.capture(
                            CaptureRequest(
                                principal=principal,
                                conversation_id="ui_explicit",
                                message_pos=0,
                                source_text=str(body.get("source_text") or f"{predicate}: {value_text}"),
                                precomputed_proposal=prop,
                            )
                        )
                    manager._memory_receipts.append(rcpt.model_dump(mode="json"))
                    self._send_json(HTTPStatus.OK, rcpt.model_dump(mode="json"))
                    return
                if path.startswith("/api/memory/") and path.endswith("/reveal"):
                    from urllib.parse import unquote

                    mem_id = unquote(path[len("/api/memory/"):-len("/reveal")].strip("/"))
                    principal = manager.trusted_principal(
                        workspace_id=body.get("workspace_id"),
                        requested_owner_id=body.get("owner_id"),
                    )
                    svc = manager.get_memory_service()
                    val = svc.reveal_contact(principal, mem_id)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "memory_id": mem_id,
                            "value": val,
                            "audit": "Revealed explicitly upon authenticated owner UI action.",
                        },
                    )
                    return
                if path == "/api/memory/settings":
                    from memory.models import ControlRequest, MemorySettingsUpdate

                    principal = manager.trusted_principal(
                        workspace_id=body.get("workspace_id"),
                        requested_owner_id=body.get("owner_id"),
                    )
                    svc = manager.get_memory_service()
                    upd = MemorySettingsUpdate.model_validate(
                        {k: v for k, v in body.items() if k in MemorySettingsUpdate.model_fields}
                    )
                    rcpt = svc.process_controls(
                        ControlRequest(
                            principal=principal,
                            conversation_id="ui_settings",
                            control_kind="update_settings",
                            settings_update=upd,
                        )
                    )
                    settings_out = svc.get_settings(principal).model_dump(mode="json")
                    self._send_json(
                        HTTPStatus.OK,
                        {"receipt": rcpt.model_dump(mode="json"), "settings": settings_out},
                    )
                    return
                if path == "/api/memory/forget":
                    from memory.models import ControlRequest, ProposedForget

                    principal = manager.trusted_principal(
                        workspace_id=body.get("workspace_id"),
                        requested_owner_id=body.get("owner_id"),
                    )
                    svc = manager.get_memory_service()
                    selector = ProposedForget(
                        scope_kind=body.get("scope_kind") or "full_scope",  # type: ignore[arg-type]
                        target_memory_ids=([str(body["memory_id"])] if body.get("memory_id") else list(body.get("target_memory_ids") or [])),
                        target_entity_names=list(body.get("target_entity_names") or []),
                        target_predicates=list(body.get("target_predicates") or []),
                        target_description=str(body.get("target_description") or ""),
                        target_conversation_id=body.get("conversation_id"),
                        explicit_broad_confirm=bool(body.get("explicit_broad_confirm", body.get("scope_kind") == "full_scope")),
                    )
                    rcpt = svc.process_controls(
                        ControlRequest(
                            principal=principal,
                            conversation_id=str(body.get("conversation_id") or manager.snapshot().get("session_id") or "ui_forget"),
                            control_kind="forget",
                            forget_selector=selector,
                        )
                    )
                    rcpt_dict = rcpt.model_dump(mode="json")
                    manager._memory_receipts.append(rcpt_dict)
                    manager.invalidate_transient_ui(
                        conversation_id=body.get("conversation_id"),
                        affected_ids=list(rcpt.affected_ids),
                        reason="forget",
                    )
                    self._send_json(HTTPStatus.OK, rcpt_dict)
                    return
                if path == "/api/memory/rules":
                    from memory.models import ControlRequest, ProposedLearningRule

                    principal = manager.trusted_principal(
                        workspace_id=body.get("workspace_id"),
                        requested_owner_id=body.get("owner_id"),
                    )
                    svc = manager.get_memory_service()
                    rule = ProposedLearningRule(
                        action="create",
                        rule_scope=body.get("rule_scope") or "topic",  # type: ignore[arg-type]
                        target_predicate=body.get("target_predicate"),
                        target_selector_text=body.get("target_selector_text"),
                    )
                    rcpt = svc.process_controls(
                        ControlRequest(
                            principal=principal,
                            conversation_id="ui_rules",
                            control_kind="add_learning_rule",
                            learning_rule=rule,
                        )
                    )
                    rcpt_dict = rcpt.model_dump(mode="json")
                    manager._memory_receipts.append(rcpt_dict)
                    self._send_json(HTTPStatus.OK, rcpt_dict)
                    return
                if path == "/api/memory/no-save":
                    if "temporary_session" in body and body.get("temporary_session") is not None and not body.get("conversation_id"):
                        out = manager.set_temporary_session(bool(body.get("temporary_session")))
                        self._send_json(HTTPStatus.OK, out)
                        return
                    from memory.models import ControlRequest

                    principal = manager.trusted_principal(
                        workspace_id=body.get("workspace_id"),
                        requested_owner_id=body.get("owner_id"),
                    )
                    svc = manager.get_memory_service()
                    conv_id = str(body.get("conversation_id") or manager.snapshot().get("session_id") or "ui_session")
                    kind = "one_turn_no_save" if body.get("one_turn_only") else "no_save"
                    rcpt = svc.process_controls(
                        ControlRequest(
                            principal=principal,
                            conversation_id=conv_id,
                            control_kind=kind,
                        )
                    )
                    rcpt_dict = rcpt.model_dump(mode="json")
                    manager._memory_receipts.append(rcpt_dict)
                    manager.invalidate_transient_ui(conversation_id=conv_id, affected_ids=list(rcpt.affected_ids), reason=kind)
                    self._send_json(HTTPStatus.OK, rcpt_dict)
                    return
                if path == "/api/benchmark/prepare":
                    from agent.benchmark_presets import prepare
                    # Use the bound local server port, never an untrusted Host header.
                    origin = f"http://127.0.0.1:{self.server.server_address[1]}"
                    out = prepare(str(body.get("id") or ""), origin)
                    self._send_json(HTTPStatus.OK, out)
                    return
                if path == "/api/run":
                    out = manager.start_task(
                        str(body.get("objective") or ""),
                        temporary_session=body.get("temporary_session"),
                        workspace_id=body.get("workspace_id"),
                    )
                    self._send_json(HTTPStatus.OK, out)
                    return
                if path == "/api/stop":
                    out = manager.stop_task()
                    self._send_json(HTTPStatus.OK, out)
                    return
                if path == "/api/hitl":
                    out = manager.submit_hitl_reply(str(body.get("reply") or ""))
                    self._send_json(HTTPStatus.OK, out)
                    return
                if path == "/api/reset":
                    out = manager.reset_session()
                    self._send_json(HTTPStatus.OK, out)
                    return
                if path == "/api/restart":
                    force = bool(body.get("force", False))
                    if manager.snapshot().get("running") and not force:
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {"error": "A task is currently running. Confirm to force restart."},
                        )
                        return
                    if on_restart is None:
                        self._send_json(
                            HTTPStatus.NOT_IMPLEMENTED,
                            {"error": "Restart is not enabled for this server instance."},
                        )
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {"restarting": True, "boot_id": boot_id, "pid": os.getpid()},
                    )
                    on_restart(force)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except RuntimeError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            except Exception as exc:
                self._handle_memory_error(exc)

        def do_PATCH(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if not self._check_same_origin():
                return
            try:
                body = self._read_json()
                if path == "/api/memory/settings":
                    from memory.models import ControlRequest, MemorySettingsUpdate

                    principal = manager.trusted_principal(
                        workspace_id=body.get("workspace_id"),
                        requested_owner_id=body.get("owner_id"),
                    )
                    svc = manager.get_memory_service()
                    upd = MemorySettingsUpdate.model_validate(
                        {k: v for k, v in body.items() if k in MemorySettingsUpdate.model_fields}
                    )
                    rcpt = svc.process_controls(
                        ControlRequest(
                            principal=principal,
                            conversation_id="ui_settings",
                            control_kind="update_settings",
                            settings_update=upd,
                        )
                    )
                    for body_k, ov_k in (
                        ("front_door_enabled", "enabled"),
                        ("front_door_shadow", "shadow"),
                        ("front_door_allow_drafts", "allow_drafts"),
                        ("front_door_fastpath", "fastpath"),
                    ):
                        if body_k in body:
                            manager._front_door_overrides[ov_k] = bool(body[body_k])
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "receipt": rcpt.model_dump(mode="json"),
                            "settings": svc.get_settings(principal).model_dump(mode="json"),
                            "front_door": manager.front_door_status_snapshot(),
                        },
                    )
                    return
                if path.startswith("/api/memory/"):
                    from urllib.parse import unquote
                    from memory.models import ControlRequest

                    mem_id = unquote(path[len("/api/memory/"):].strip("/"))
                    principal = manager.trusted_principal(
                        workspace_id=body.get("workspace_id"),
                        requested_owner_id=body.get("owner_id"),
                    )
                    svc = manager.get_memory_service()
                    exp_rev = body.get("expected_revision")
                    rcpt = svc.process_controls(
                        ControlRequest(
                            principal=principal,
                            conversation_id="ui_edit",
                            control_kind="edit",
                            memory_id=mem_id,
                            expected_revision=int(exp_rev) if exp_rev is not None else None,
                            new_value_text=str(body.get("value_text") or ""),
                        )
                    )
                    rcpt_dict = rcpt.model_dump(mode="json")
                    manager._memory_receipts.append(rcpt_dict)
                    manager.invalidate_transient_ui(affected_ids=list(rcpt.affected_ids), reason="edit")
                    self._send_json(HTTPStatus.OK, rcpt_dict)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._handle_memory_error(exc)

        def do_DELETE(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if not self._check_same_origin():
                return
            try:
                from urllib.parse import unquote
                from memory.models import ControlRequest, ProposedForget, ProposedLearningRule

                qs = parse_qs(parsed.query)
                ws = (qs.get("workspace_id") or [None])[0]
                req_owner = (qs.get("owner_id") or [None])[0]
                principal = manager.trusted_principal(workspace_id=ws, requested_owner_id=req_owner)
                svc = manager.get_memory_service()

                if path.startswith("/api/memory/rules/"):
                    rule_id = unquote(path[len("/api/memory/rules/"):].strip("/"))
                    rcpt = svc.process_controls(
                        ControlRequest(
                            principal=principal,
                            conversation_id="ui_rules",
                            control_kind="remove_learning_rule",
                            learning_rule=ProposedLearningRule(action="remove", target_selector_text=rule_id),
                        )
                    )
                    rcpt_dict = rcpt.model_dump(mode="json")
                    manager._memory_receipts.append(rcpt_dict)
                    self._send_json(HTTPStatus.OK, rcpt_dict)
                    return
                if path.startswith("/api/memory/"):
                    mem_id = unquote(path[len("/api/memory/"):].strip("/"))
                    rcpt = svc.process_controls(
                        ControlRequest(
                            principal=principal,
                            conversation_id="ui_forget",
                            control_kind="forget",
                            forget_selector=ProposedForget(scope_kind="item", target_memory_ids=[mem_id]),
                        )
                    )
                    rcpt_dict = rcpt.model_dump(mode="json")
                    manager._memory_receipts.append(rcpt_dict)
                    manager.invalidate_transient_ui(affected_ids=list(rcpt.affected_ids), reason="delete")
                    self._send_json(HTTPStatus.OK, rcpt_dict)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._handle_memory_error(exc)
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    return LiveFrontendHandler


class AtlasThreadingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _build_restart_command(host: str, port: int) -> List[str]:
    entry = Path(sys.argv[0]) if sys.argv else ROOT_DIR / "frontend.py"
    if entry.name == "__main__.py" or not entry.is_file():
        cmd = [sys.executable, "-m", "agent.live_frontend"]
    else:
        cmd = [sys.executable, str(entry.resolve())]
    cmd.extend(["--host", host, "--port", str(port), "--no-open"])
    return cmd


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    manager: Optional[LiveRunManager] = None,
    boot_id: Optional[str] = None,
    on_restart: Optional[Callable[[bool], None]] = None,
) -> Tuple[AtlasThreadingServer, LiveRunManager]:
    live_manager = manager or LiveRunManager()
    server_boot_id = boot_id or uuid.uuid4().hex[:12]
    handler = _make_handler(live_manager, boot_id=server_boot_id, on_restart=on_restart)
    server = AtlasThreadingServer((host, port), handler)
    server.boot_id = server_boot_id  # type: ignore[attr-defined]
    return server, live_manager


def serve_live_frontend(
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> None:
    restart_requested = threading.Event()
    server_holder: List[AtlasThreadingServer] = []

    def _request_restart(_force: bool) -> None:
        if restart_requested.is_set():
            return
        restart_requested.set()
        def _stop() -> None:
            time.sleep(0.2)
            if server_holder:
                server_holder[0].shutdown()
        threading.Thread(target=_stop, name="AtlasRestartTrigger", daemon=True).start()

    server, manager = create_server(host=host, port=port, on_restart=_request_restart)
    server_holder.append(server)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}/"
    print(f"Atlas Live Test Console running at: {url}")
    print("Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Atlas Live Test Console...")
    finally:
        if not restart_requested.is_set():
            server.shutdown()
        server.server_close()
        manager.close()

    if restart_requested.is_set():
        cmd = _build_restart_command(host=host, port=actual_port)
        print(f"Restarting Atlas Live Test Console: {' '.join(cmd)}")
        subprocess.Popen(cmd, cwd=str(ROOT_DIR))


_FRONTEND_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Atlas · Live Test Console</title>
<style>
  :root {
    --bg: #0b0f17;
    --panel: #111827;
    --panel-2: #161f31;
    --border: #243047;
    --text: #e5ecf6;
    --muted: #8b9bb4;
    --accent: #38bdf8;
    --main: #818cf8;
    --browser: #22d3ee;
    --desktop: #a78bfa;
    --ok: #34d399;
    --warn: #fbbf24;
    --err: #f87171;
    --prompt: #a855f7;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; background: var(--bg); color: var(--text); font-family: var(--sans); font-size: 13px; }
  .app { display: flex; flex-direction: column; height: 100vh; overflow: hidden; }

  /* Header */
  header {
    display: flex; align-items: center; gap: 12px; padding: 10px 16px;
    background: var(--panel); border-bottom: 1px solid var(--border); flex-shrink: 0; flex-wrap: wrap;
  }
  .brand { font-weight: 700; font-size: 15px; letter-spacing: 0.2px; display: flex; align-items: center; gap: 8px; }
  .badge {
    display: inline-flex; align-items: center; gap: 5px; padding: 3px 8px; border-radius: 999px;
    font-size: 11px; font-weight: 600; background: #1e293b; border: 1px solid var(--border); color: var(--text);
  }
  .status-IDLE { color: var(--muted); }
  .status-RUNNING { color: var(--browser); border-color: rgba(34,211,238,0.4); background: rgba(34,211,238,0.08); }
  .status-WAITING_FOR_HUMAN, .status-CANCELLING { color: var(--warn); border-color: rgba(251,191,36,0.45); background: rgba(251,191,36,0.1); }
  .status-COMPLETED { color: var(--ok); border-color: rgba(52,211,153,0.4); background: rgba(52,211,153,0.08); }
  .status-FAILED, .status-CANCELLED { color: var(--err); border-color: rgba(248,113,113,0.4); background: rgba(248,113,113,0.08); }
  .metrics { display: flex; align-items: center; gap: 8px; margin-left: auto; flex-wrap: wrap; }
  .metric-chip { background: var(--panel-2); border: 1px solid var(--border); border-radius: 6px; padding: 4px 8px; font-size: 11px; color: var(--muted); }
  .metric-chip b { color: var(--text); font-family: var(--mono); }

  /* Task bar */
  .taskbar {
    display: flex; flex-direction: column; gap: 8px; padding: 10px 16px;
    background: var(--panel); border-bottom: 1px solid var(--border); flex-shrink: 0;
  }
  .composer-row { display: flex; gap: 8px; align-items: stretch; }
  textarea {
    flex: 1; min-height: 46px; max-height: 120px; resize: vertical; padding: 8px 10px;
    border-radius: 8px; border: 1px solid var(--border); background: #0c1220; color: var(--text);
    font-family: var(--sans); font-size: 13px; line-height: 1.4;
  }
  textarea:focus, select:focus, input:focus { outline: none; border-color: var(--accent); }
  button {
    cursor: pointer; border-radius: 8px; border: 1px solid var(--border); background: var(--panel-2);
    color: var(--text); padding: 7px 12px; font-size: 12px; font-weight: 600; transition: 0.12s;
  }
  button:hover:not(:disabled) { border-color: var(--accent); }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  button.primary { background: #0284c7; border-color: #38bdf8; color: #fff; }
  button.primary:hover:not(:disabled) { background: #0369a1; }

  /* History modal */
  .modal-backdrop {
    display: none; position: fixed; inset: 0; background: rgba(5, 8, 15, 0.72);
    z-index: 1000; align-items: center; justify-content: center; padding: 20px;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    width: min(860px, 100%); max-height: 82vh; display: flex; flex-direction: column;
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    overflow: hidden; box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
  }
  .modal-head {
    display: flex; align-items: center; justify-content: space-between;
    padding: 12px 16px; border-bottom: 1px solid var(--border); font-weight: 700;
  }
  .modal-body { padding: 12px 16px; overflow-y: auto; display: flex; flex-direction: column; gap: 8px; }
  .history-row {
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--panel-2);
  }
  .history-meta { min-width: 0; flex: 1; display: flex; flex-direction: column; gap: 4px; }
  .history-top { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 11px; color: var(--muted); }
  .history-sid { font-family: var(--mono); color: var(--text); }
  .history-obj { font-size: 12px; color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .history-link {
    text-decoration: none; white-space: nowrap; padding: 6px 10px; border-radius: 6px;
    border: 1px solid var(--accent); color: var(--accent); font-size: 12px; font-weight: 600;
  }
  .history-link:hover { background: rgba(56, 189, 248, 0.12); }
  button.warn { background: rgba(251,191,36,0.16); border-color: var(--warn); color: var(--warn); }
  button.danger { background: rgba(248,113,113,0.16); border-color: var(--err); color: var(--err); }
  button.danger:hover:not(:disabled) { background: rgba(248,113,113,0.28); border-color: var(--err); }
  select {
    border-radius: 8px; border: 1px solid var(--border); background: #0c1220; color: var(--text);
    padding: 6px 8px; font-size: 12px; max-width: 340px;
  }
  .controls-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

  .hitl-banner {
    display: none; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--warn);
    background: rgba(251,191,36,0.1); gap: 10px; flex-direction: column;
  }
  .hitl-banner.open { display: flex; }
  .hitl-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .hitl-actions input {
    flex: 1; min-width: 200px; padding: 6px 9px; border-radius: 6px; border: 1px solid var(--border);
    background: #0b101b; color: var(--text); font-size: 12px;
  }

  /* Main body */
  .workspace { display: flex; flex: 1; min-height: 0; overflow: hidden; }
  aside {
    width: 315px; flex-shrink: 0; background: var(--panel); border-right: 1px solid var(--border);
    display: flex; flex-direction: column; overflow-y: auto; padding: 12px; gap: 14px;
  }
  .side-title { font-size: 11px; text-transform: uppercase; letter-spacing: 0.7px; color: var(--muted); font-weight: 700; margin-bottom: 6px; display: flex; justify-content: space-between; align-items: center; }
  .plan-card {
    padding: 8px 10px; border-radius: 8px; border: 1px solid var(--border); background: var(--panel-2);
    margin-bottom: 6px; cursor: pointer;
  }
  .plan-card:hover { border-color: var(--accent); }
  .plan-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; margin-bottom: 4px; }
  .step-desc { font-size: 12px; line-height: 1.35; color: var(--text); }
  .step-meta { font-size: 11px; color: var(--muted); margin-top: 4px; font-family: var(--mono); }
  .result-box {
    padding: 8px 10px; border-radius: 8px; border: 1px solid var(--border); background: #0c1322;
    font-size: 12px; line-height: 1.45; white-space: pre-wrap; word-break: break-word; max-height: 240px; overflow-y: auto;
  }

  /* Right log panes */
  .logs-shell { flex: 1; display: flex; flex-direction: column; min-width: 0; min-height: 0; }
  .tabs-bar {
    display: flex; align-items: center; gap: 6px; padding: 8px 12px;
    background: var(--panel); border-bottom: 1px solid var(--border); overflow-x: auto; flex-shrink: 0;
  }
  .tab-btn {
    display: inline-flex; align-items: center; gap: 6px; padding: 6px 10px; border-radius: 8px;
    border: 1px solid var(--border); background: var(--panel-2); color: var(--muted); font-size: 12px;
    white-space: nowrap;
  }
  .tab-btn.active { background: #1e293b; color: #fff; border-color: var(--accent); }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); display: inline-block; }
  .dot.RUNNING { background: var(--browser); box-shadow: 0 0 8px var(--browser); animation: pulse 1.2s infinite; }
  .dot.COMPLETED { background: var(--ok); }
  .dot.FAILED, .dot.CANCELLED { background: var(--err); }
  .dot.WAITING_FOR_HUMAN { background: var(--warn); }
  @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.35; } }

  .toolbar {
    display: flex; align-items: center; gap: 8px; padding: 7px 12px;
    background: #0e1524; border-bottom: 1px solid var(--border); flex-shrink: 0; flex-wrap: wrap;
  }
  .filter-chip { padding: 4px 8px; border-radius: 6px; font-size: 11px; background: var(--panel-2); border: 1px solid var(--border); color: var(--muted); cursor: pointer; }
  .filter-chip.on { background: rgba(56,189,248,0.14); border-color: var(--accent); color: var(--text); }
  .search-box {
    margin-left: auto; padding: 4px 8px; border-radius: 6px; border: 1px solid var(--border);
    background: #0a101b; color: var(--text); font-size: 12px; width: 200px;
  }

  .panes-grid { flex: 1; display: grid; grid-template-columns: 1fr; min-height: 0; overflow: hidden; }
  .panes-grid.split { grid-template-columns: 1fr 1fr; }
  .pane { display: flex; flex-direction: column; min-width: 0; min-height: 0; border-right: 1px solid var(--border); }
  .pane:last-child { border-right: none; }
  .pane-header {
    padding: 7px 12px; background: #131b2c; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 12px;
  }
  .pane-events { flex: 1; overflow-y: auto; padding: 10px 12px; display: flex; flex-direction: column; gap: 8px; }

  .ev-card {
    border: 1px solid var(--border); border-left-width: 4px; border-radius: 8px; background: var(--panel);
    padding: 8px 10px; display: flex; flex-direction: column; gap: 5px;
  }
  .ev-PLAN { border-left-color: var(--main); }
  .ev-PROMPT { border-left-color: var(--prompt); }
  .ev-RESP { border-left-color: var(--ok); }
  .ev-OBS { border-left-color: var(--browser); }
  .ev-TOOL { border-left-color: var(--warn); }
  .ev-ERR { border-left-color: var(--err); }
  .ev-SYS { border-left-color: var(--muted); }

  .ev-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 12px; }
  .ev-tag {
    font-family: var(--mono); font-size: 10px; font-weight: 700; padding: 2px 6px; border-radius: 4px;
    background: #1e293b; color: var(--text);
  }
  .ev-time { color: var(--muted); font-family: var(--mono); font-size: 11px; margin-left: auto; }
  .ev-summary { font-size: 12px; color: #dbe7f6; line-height: 1.4; white-space: pre-wrap; word-break: break-word; }
  .ev-meta { font-size: 11px; color: var(--muted); font-family: var(--mono); white-space: pre-wrap; word-break: break-word; margin-bottom: 3px; }
  .ev-preview { font-size: 12px; color: #dbe7f6; line-height: 1.45; white-space: pre-wrap; word-break: break-word; }
  details { margin-top: 2px; }
  summary { cursor: pointer; font-size: 11px; color: var(--accent); user-select: none; }
  .more-dropdown { margin-top: 4px; }
  .more-toggle {
    display: inline-flex; align-items: center; gap: 4px; cursor: pointer; font-size: 11px;
    font-weight: 600; color: var(--accent); user-select: none; list-style: none;
    padding: 2px 7px; border-radius: 5px; background: rgba(56,189,248,0.08);
    border: 1px solid rgba(56,189,248,0.24);
  }
  .more-toggle::-webkit-details-marker { display: none; }
  .more-toggle:hover { background: rgba(56,189,248,0.16); border-color: var(--accent); }
  .more-dropdown[open] > .more-toggle .more-closed { display: none; }
  .more-dropdown:not([open]) > .more-toggle .more-open { display: none; }
  .retention-note {
    display: inline-block; font-family: var(--mono); font-size: 11px; color: var(--warn);
    background: rgba(251,191,36,0.1); border: 1px solid rgba(251,191,36,0.3);
    border-radius: 4px; padding: 1px 6px;
  }
  pre {
    margin: 5px 0 0; padding: 8px; border-radius: 6px; background: #090e18; border: 1px solid #1e293b;
    font-family: var(--mono); font-size: 11px; line-height: 1.4; color: #cbd5e1;
    white-space: pre-wrap; word-break: break-word; max-height: 360px; overflow-y: auto;
  }
  .shot-thumb {
    max-width: 100%; max-height: 220px; border-radius: 6px; border: 1px solid var(--border);
    margin-top: 4px; cursor: zoom-in; background: #000;
  }
  .empty-state { color: var(--muted); text-align: center; margin-top: 32px; font-size: 13px; }
</style>
</head>
<body>
<div class="app">
  <header>
    <div class="brand">
      <span>Atlas Live Test Console</span>
      <span id="globalStatus" class="badge status-IDLE">IDLE</span>
      <span id="memoryBadge" class="badge" style="color:var(--muted);border-color:var(--border)">Memory: OFF</span>
      <span id="front_doorBadge" class="badge" style="color:var(--muted);border-color:var(--border)">FrontDoor: OFF</span>
      <span id="parallelBadge" class="badge" style="display:none;color:var(--warn);border-color:var(--warn)">PARALLEL ACTIVE</span>
    </div>
    <div class="metrics">
      <div class="metric-chip">Session: <b id="mSession">-</b></div>
      <div class="metric-chip">Elapsed: <b id="mElapsed">0.0s</b></div>
      <div class="metric-chip">LLM Calls: <b id="mCalls">0</b></div>
      <div class="metric-chip">Prompt Tok: <b id="mPromptTok">0</b></div>
      <div class="metric-chip">Cached: <b id="mCache">0%</b></div>
      <div class="metric-chip">Compl Tok: <b id="mCompTok">0</b></div>
      <div class="metric-chip">Total Tok: <b id="mTotalTok">0</b></div>
      <div class="metric-chip">GW Saved: <b id="mGwSaved">0</b></div>
    </div>
  </header>

  <section class="taskbar">
    <div class="composer-row">
      <textarea id="taskInput" placeholder="Enter a task for MainAgent (Ctrl+Enter to run, or enter follow-up after completion)..."></textarea>
      <button id="runBtn" class="primary">Run Task</button>
      <button id="stopBtn" class="danger" disabled title="Cancel the active run and interrupt in-flight LLM/tool calls">Stop Run</button>
    </div>
    <div class="controls-row">
      <select id="benchSelect"><option value="">-- Choose benchmark preset --</option></select>
      <button id="loadBenchBtn">Load Preset</button>
      <button id="splitBtn">Split Parallel View: OFF</button>
      <button id="autoScrollBtn">Auto-scroll: ON</button>
      <button id="memoryBtn">Memory</button>
      <button id="tempChatBtn">Temporary Chat: OFF</button>
      <button id="historyBtn">History</button>
      <button id="resetBtn">New Session / Clear</button>
      <button id="restartBtn" class="warn" title="Restart the Python frontend server process to load updated code">Restart Server</button>
    </div>
    <div id="benchmarkInfo" style="white-space:pre-wrap;padding:8px;font-size:13px" aria-live="polite"></div>
    <div id="hitlBanner" class="hitl-banner">
      <div style="font-weight:700;color:var(--warn)">Human Intervention Required <span id="hitlMeta" style="font-weight:400;font-size:11px;color:var(--muted)"></span></div>
      <div id="hitlPrompt" style="font-size:12px;"></div>
      <div class="hitl-actions">
        <button class="primary" onclick="sendHitl('Done / Approved, please continue.')">Approve / Done</button>
        <button class="warn" onclick="sendHitl('Deny this action.')">Deny</button>
        <button onclick="sendHitl('Cancel')">Cancel</button>
        <input id="hitlReplyInput" type="text" placeholder="Or type custom instruction / clarification and press Enter..." />
        <button onclick="sendCustomHitl()">Send Reply</button>
      </div>
    </div>
  </section>

  <div class="workspace">
    <aside>
      <div>
        <div class="side-title"><span>Execution Plan</span><span id="planCount">0 steps</span></div>
        <div id="planList"><div class="empty-state" style="margin-top:8px">No plan yet</div></div>
      </div>
      <div>
        <div class="side-title"><span>Final Result &amp; Artifacts</span></div>
        <div id="finalBox" class="result-box">Waiting for run...</div>
      </div>
    </aside>

    <div class="logs-shell">
      <div id="tabsBar" class="tabs-bar"></div>
      <div class="toolbar">
        <span class="filter-chip on" data-cat="ALL">All</span>
        <span class="filter-chip" data-cat="PROMPT">Prompts</span>
        <span class="filter-chip" data-cat="RESP">Responses</span>
        <span class="filter-chip" data-cat="OBS">Observations</span>
        <span class="filter-chip" data-cat="TOOL">Tools</span>
        <span class="filter-chip" data-cat="PLAN">Plan &amp; State</span>
        <input id="searchBox" class="search-box" type="text" placeholder="Filter text / tool / url..." />
      </div>
      <div id="panesGrid" class="panes-grid"></div>
    </div>
  </div>
</div>

<div id="historyModal" class="modal-backdrop">
  <div class="modal">
    <div class="modal-head">
      <span>MainAgent Run History</span>
      <button id="closeHistoryBtn">Close</button>
    </div>
    <div id="historyList" class="modal-body">
      <div class="empty-state">Loading runs...</div>
    </div>
  </div>
</div>

<div id="memoryModal" class="modal-backdrop">
  <div class="modal" style="width:min(880px,95vw)">
    <div class="modal-head">
      <span>Personal Memory Controls &amp; Receipts</span>
      <div style="display:flex;gap:8px;align-items:center">
        <select id="memWorkspace" style="padding:4px 8px">
          <option value="default">Workspace: default</option>
          <option value="personal">Workspace: personal</option>
          <option value="work">Workspace: work</option>
        </select>
        <button id="memRefreshBtn">Refresh</button>
        <button id="closeMemoryBtn">Close</button>
      </div>
    </div>
    <div class="modal-body">
      <div style="display:flex;gap:14px;flex-wrap:wrap;padding:8px;border:1px solid var(--border);border-radius:8px;background:var(--panel-2);font-size:12px">
        <label><input type="checkbox" id="chkMemEnabled" /> Memory Enabled</label>
        <label><input type="checkbox" id="chkCapEnabled" /> Auto Capture</label>
        <label><input type="checkbox" id="chkRetEnabled" /> Retrieval Enabled</label>
        <label><input type="checkbox" id="chkPersonalScope" /> Include Personal Scope</label>
        <button id="memNoSaveBtn" class="warn" style="margin-left:auto;padding:4px 10px">Mark Session No-Save</button>
        <button id="memForgetAllBtn" class="danger" style="padding:4px 10px">Forget Workspace</button>
      </div>
      <div style="display:flex;gap:14px;flex-wrap:wrap;align-items:center;padding:8px;border:1px solid var(--border);border-radius:8px;background:var(--panel-2);font-size:12px">
        <strong style="color:var(--accent)">Memory FrontDoor</strong>
        <label><input type="checkbox" id="chkGwEnabled" /> FrontDoor Enabled</label>
        <label><input type="checkbox" id="chkGwShadow" /> Shadow Mode</label>
        <label><input type="checkbox" id="chkGwDrafts" /> Allow Drafts</label>
        <span id="gwModalStats" style="margin-left:auto;font-family:var(--mono);font-size:11px;color:var(--muted)">FrontDoor stats: -</span>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;padding:8px;border:1px solid var(--border);border-radius:8px;background:#0c1322;font-size:12px">
        <input id="memRuleInput" type="text" placeholder="Never remember topic / rule..." style="flex:1;min-width:180px;padding:5px 8px;border-radius:6px;border:1px solid var(--border);background:#0a101b;color:var(--text)" />
        <button id="memAddRuleBtn">Add Rule</button>
      </div>
      <div id="memStatusNote" style="font-size:11px;color:var(--muted)"></div>
      <div class="side-title"><span>Saved Memories</span><span id="memCount">0 items</span></div>
      <div id="memItemsList" style="display:flex;flex-direction:column;gap:6px"></div>
      <div class="side-title"><span>Learning Rules</span></div>
      <div id="memRulesList" style="display:flex;flex-direction:column;gap:6px"></div>
      <div class="side-title"><span>Recent Receipts</span></div>
      <div id="memReceiptsList" style="display:flex;flex-direction:column;gap:4px;font-size:11px;font-family:var(--mono)"></div>
    </div>
  </div>
</div>

<script>
const state = {
  bootId: null,
  restarting: false,
  snapshot: null,
  events: [],
  seenSeq: 0,
  activeTab: "main",
  secondTab: null,
  splitView: false,
  manualSplit: false,
  manualTab: false,
  autoScroll: true,
  filterCat: "ALL",
  search: "",
  benchmarks: [],
  es: null,
};

const el = (id) => document.getElementById(id);

function esc(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function clip(s, n = 1200) {
  const str = String(s ?? "");
  return str.length > n ? str.slice(0, n) + "\n...[truncated " + (str.length - n) + " chars]" : str;
}

function formatMaybeJson(value) {
  if (value == null) return "";
  if (typeof value !== "string") {
    try { return JSON.stringify(value, null, 2); } catch (_e) { return String(value); }
  }
  const trimmed = value.trim();
  if ((trimmed.startsWith("{") && trimmed.endsWith("}")) || (trimmed.startsWith("[") && trimmed.endsWith("]"))) {
    try { return JSON.stringify(JSON.parse(trimmed), null, 2); } catch (_e) {}
  }
  return value;
}

function extractMessageText(content) {
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content.map((part) => {
      if (part && typeof part === "object" && part.type === "text") return part.text || "";
      if (part && typeof part === "object" && part.type === "image_url") {
        return `[image: ${(part.image_url && part.image_url.url) || ""}]`;
      }
      return JSON.stringify(part);
    }).join("\n");
  }
  if (content == null) return "";
  return typeof content === "object" ? JSON.stringify(content, null, 2) : String(content);
}

function makePreview(text, maxChars = 240, maxLines = 4) {
  const str = String(text ?? "");
  if (!str) return { truncated: false, preview: "", full: str, remaining: 0, total: 0 };
  const lines = str.split("\n");
  let cut = lines.slice(0, maxLines).join("\n");
  let wasCut = lines.length > maxLines;
  if (cut.length > maxChars) {
    cut = cut.slice(0, maxChars);
    wasCut = true;
  }
  if (!wasCut) {
    return { truncated: false, preview: str, full: str, remaining: 0, total: str.length };
  }
  const trimmed = cut.replace(/\s+$/, "");
  return {
    truncated: true,
    preview: trimmed + "…",
    full: str,
    remaining: Math.max(0, str.length - trimmed.length),
    total: str.length,
  };
}

function renderMoreBlock(label, fullText, opts = {}) {
  const { stopProp = false, prettyJson = false, openLabel = "Show less" } = opts;
  const text = prettyJson ? formatMaybeJson(fullText) : String(fullText ?? "");
  if (!text) return "";
  const stopAttr = stopProp ? ` onclick="event.stopPropagation()"` : "";
  return `
    <details class="more-dropdown"${stopAttr}>
      <summary class="more-toggle">
        <span class="more-closed">▸ ${esc(label)}</span>
        <span class="more-open">▾ ${esc(openLabel)}</span>
      </summary>
      <pre>${esc(text)}</pre>
    </details>
  `;
}

function renderPreviewWithMore(text, opts = {}) {
  const { maxChars = 240, maxLines = 4, label = "Read more", prettyJson = false, stopProp = false } = opts;
  if (text == null || text === "") return "";
  const rawStr = typeof text === "string" ? text : JSON.stringify(text, null, 2);
  if (!rawStr) return "";
  if (rawStr === "<minimized>" || rawStr === "<omitted_by_retention>" || rawStr === "<omitted_ephemeral_memory>") {
    return `<span class="retention-note" title="Content redacted by active retention/diagnostic policy">${esc(rawStr)}</span>`;
  }
  const p = makePreview(rawStr, maxChars, maxLines);
  if (!p.truncated) {
    return `<div class="ev-preview">${esc(p.preview)}</div>`;
  }
  const moreTitle = `${label} (+${p.remaining.toLocaleString()} chars · ${p.total.toLocaleString()} total)`;
  return `<div class="ev-preview">${esc(p.preview)}</div>` + renderMoreBlock(moreTitle, p.full, {
    stopProp,
    prettyJson,
    openLabel: "Show less",
  });
}

function classifyEvent(ev) {
  const p = ev.phase || "";
  const e = ev.event || "";
  if (p === "LLM" && e === "request_started") return { cat: "PROMPT", css: "ev-PROMPT", label: "PROMPT -> LLM" };
  if (p === "LLM" && (e === "response_received" || e === "decision_parsed")) return { cat: "RESP", css: "ev-RESP", label: e === "decision_parsed" ? "PARSED DECISION" : "LLM RESPONSE" };
  if (p === "OBSERVATION") return { cat: "OBS", css: "ev-OBS", label: "OBSERVATION" };
  if (p === "TOOL") return { cat: "TOOL", css: "ev-TOOL", label: e === "tool_call_started" ? "TOOL CALL" : "TOOL RESULT" };
  if (p === "ERROR" || e.includes("failed") || e.includes("rejected")) return { cat: "ERR", css: "ev-ERR", label: `${p}:${e}` };
  if (p === "FRONT_DOOR") return { cat: "PLAN", css: "ev-PLAN", label: "MEMORY FRONT_DOOR" };
  if (p === "PLANNING" || p === "SCHEDULER" || p === "WORKER" || p === "VERIFICATION" || p === "RESULT" || p === "HITL" || p === "SESSION") {
    return { cat: "PLAN", css: "ev-PLAN", label: `${p}:${e}` };
  }
  return { cat: "PLAN", css: "ev-SYS", label: `${p}:${e}` };
}

function summarizeEvent(ev) {
  const p = ev.phase || "";
  const e = ev.event || "";
  const d = ev.data || {};
  if (p === "FRONT_DOOR") {
    const codes = Array.isArray(d.policy_reason_codes) ? d.policy_reason_codes.join(", ") : "";
    const caps = Array.isArray(d.required_capabilities) && d.required_capabilities.length ? ` | caps=[${d.required_capabilities.join(",")}]` : "";
    const sh = d.shadow_disposition ? ` (shadow: ${d.shadow_disposition})` : "";
    return `Disposition: ${d.disposition || "?"}${sh}${caps} | gen=${d.bundle_generation ?? "?"} | facts=${d.fact_count || 0} | tokens=${d.tokens_used || 0} | ${d.latency_ms || 0}ms${codes ? "\nReasons: " + codes : ""}`;
  }
  if (p === "FRONT_DOOR") {
    const codes = Array.isArray(d.policy_reason_codes) ? d.policy_reason_codes.join(", ") : "";
    const caps = Array.isArray(d.required_capabilities) && d.required_capabilities.length ? ` | caps=${d.required_capabilities.join(",")}` : "";
    const sh = d.shadow_disposition ? ` (shadow=${d.shadow_disposition})` : "";
    return `<div class="ev-meta">Disposition: <b>${esc(d.disposition || "?")}</b>${esc(sh)}${esc(caps)} | Gen: ${esc(d.bundle_generation ?? "?")} | Facts: ${esc(d.fact_count || 0)} | Conflicts: ${esc(d.conflict_count || 0)} | Latency: ${esc(d.latency_ms || 0)} ms | Tokens: ${esc(d.tokens_used || 0)}</div>` +
      (codes ? `<div class="ev-preview">Reasons: ${esc(codes)}</div>` : "");
  }
  if (p === "SESSION" && e === "message_received") {
    return String(d.content || "");
  }
  if (p === "SESSION" && e === "task_started") {
    return `Objective: ${d.objective || ""}`;
  }
  if (p === "LLM" && e === "request_started") {
    const msgs = Array.isArray(d.messages) ? d.messages : [];
    const lastMsg = msgs.length ? extractMessageText(msgs[msgs.length - 1].content) : String(d.prompt || "");
    const chars = d.total_prompt_chars || d.prompt_chars || lastMsg.length;
    return `Model: ${d.model || "?"} | Role: ${d.role || "execution"} | Attempt: ${d.attempt || 1} | Chars: ${chars}\n` + clip(lastMsg, 900);
  }
  if (p === "LLM" && e === "response_received") {
    const u = d.usage || {};
    const tok = `in=${u.prompt_tokens || 0} cached=${u.cached_tokens || 0} out=${u.completion_tokens || 0}`;
    return `Model: ${d.model || "?"} | ${d.duration_ms || 0} ms | ${tok}\n` + clip(d.raw || "", 900);
  }
  if (p === "LLM" && e === "decision_parsed") {
    if (d.actions && Array.isArray(d.actions)) {
      const acts = d.actions.map((a) => `${a.tool_name}(${JSON.stringify(a.arguments || {})})`).join(", ");
      return `Type: ${d.response_type} | Goal: ${d.next_goal || ""}\nActions: ${acts || "(none)"}`;
    }
    return `Type: ${d.response_type}${d.reason ? " | Reason: " + d.reason : ""}${d.intent ? " | Intent: " + d.intent : ""}`;
  }
  if (p === "OBSERVATION") {
    if (ev.source === "BROWSER") {
      return `URL: ${d.url || ""}\nTitle: ${d.title || ""} | Capability: ${d.page_capability || ""} | Interactive: ${d.included_interactive_elements ?? "?"}/${d.total_interactive_elements ?? "?"}\n` + clip(d.page_text || "", 450);
    }
    const obs = d.observation || {};
    const win = obs.active_window ? `${obs.active_window.title || ""} (${obs.active_window.process_name || ""})` : "";
    const wCount = Array.isArray(obs.windows) ? obs.windows.length : 0;
    return `Scope: ${d.scope || obs.scope || ""} | Active Window: ${win || "N/A"} | Windows: ${wCount}`;
  }
  if (p === "TOOL") {
    if (e === "tool_call_started") return `${d.tool_name}(${clip(JSON.stringify(d.arguments || {}), 350)})`;
    const status = d.success === false ? "FAILED" : "OK";
    const dur = d.duration_ms != null ? `${d.duration_ms}ms` : (d.elapsed_seconds != null ? `${Number(d.elapsed_seconds).toFixed(2)}s` : "");
    const out = d.error ? JSON.stringify(d.error) : clip(typeof d.output === "string" ? d.output : JSON.stringify(d.output), 500);
    return `${d.tool_name} [${status}] ${dur}\n${out}`;
  }
  if (p === "SCHEDULER" && e === "step_dispatched") {
    return `Dispatching ${d.step_id} -> ${d.agent_type} (attempt ${(d.task && d.task.attempt) || 1}): ${d.description || ""}`;
  }
  if (p === "WORKER") {
    if (e === "worker_started") return `Started ${d.step_id} (${d.agent_type}, requires_gui=${d.requires_gui}): ${d.description || ""}`;
    if (e === "worker_report_extracted") return `Finished ${d.step_id} [${d.status}]: ${clip(d.summary || d.answer || "", 500)}`;
  }
  if (p === "PLANNING" && (d.steps || d.new_steps)) {
    const arr = d.steps || d.new_steps || [];
    return arr.map((s) => `[${s.id}] ${s.agent_type}${s.requires_gui === false ? " (no-GUI)" : ""}: ${s.description}`).join("\n");
  }
  if (p === "PLANNING" && e === "step_evaluated") {
    return `Step ${d.step_id} -> ${d.status}: ${d.summary || d.rejection_reason || ""}`;
  }
  return clip(JSON.stringify(d, null, 2), 600);
}

function buildEventSummaryHtml(ev) {
  const p = ev.phase || "";
  const e = ev.event || "";
  const d = ev.data || {};

  if (p === "FRONT_DOOR") {
    const codes = Array.isArray(d.policy_reason_codes) ? d.policy_reason_codes.join(", ") : "";
    const caps = Array.isArray(d.required_capabilities) && d.required_capabilities.length ? ` | caps=${d.required_capabilities.join(",")}` : "";
    const sh = d.shadow_disposition ? ` (shadow=${d.shadow_disposition})` : "";
    return `<div class="ev-meta">Disposition: <b>${esc(d.disposition || "?")}</b>${esc(sh)}${esc(caps)} | Gen: ${esc(d.bundle_generation ?? "?")} | Facts: ${esc(d.fact_count || 0)} | Conflicts: ${esc(d.conflict_count || 0)} | Latency: ${esc(d.latency_ms || 0)} ms | Tokens: ${esc(d.tokens_used || 0)}</div>` +
      (codes ? `<div class="ev-preview">Reasons: ${esc(codes)}</div>` : "");
  }
  if (p === "SESSION" && e === "message_received") {
    return renderPreviewWithMore(d.content, { maxChars: 240, maxLines: 4, label: "Read more (Message)" });
  }
  if (p === "SESSION" && e === "task_started") {
    const meta = `<div class="ev-meta">Status: ${esc(d.status || "IDLE")}</div>`;
    const objHtml = renderPreviewWithMore(d.objective || "", { maxChars: 240, maxLines: 4, label: "Read more (Objective)" });
    const hasConstraints = d.constraints && ((Array.isArray(d.constraints) && d.constraints.length) || (typeof d.constraints === "string" && d.constraints !== "<minimized>" && d.constraints !== "<omitted_by_retention>"));
    const conHtml = hasConstraints
      ? renderMoreBlock("More · Constraints", typeof d.constraints === "string" ? d.constraints : JSON.stringify(d.constraints, null, 2))
      : (typeof d.constraints === "string" && d.constraints ? renderPreviewWithMore(d.constraints) : "");
    return meta + objHtml + conHtml;
  }
  if (p === "LLM" && e === "request_started") {
    const msgs = Array.isArray(d.messages) ? d.messages : [];
    const lastMsg = msgs.length ? extractMessageText(msgs[msgs.length - 1].content) : (d.prompt ?? "");
    const chars = d.total_prompt_chars || d.prompt_chars || String(lastMsg || "").length;
    const meta = `<div class="ev-meta">Model: ${esc(d.model || "?")} | Role: ${esc(d.role || "execution")} | Attempt: ${esc(d.attempt || 1)} | Chars: ${esc(chars)}</div>`;
    return meta + renderPreviewWithMore(lastMsg, { maxChars: 240, maxLines: 4, label: "Read more (Prompt)", prettyJson: true });
  }
  if (p === "LLM" && e === "response_received") {
    const u = d.usage || {};
    const tok = `in=${u.prompt_tokens || 0} cached=${u.cached_tokens || 0} out=${u.completion_tokens || 0}`;
    const meta = `<div class="ev-meta">Model: ${esc(d.model || "?")} | ${esc(d.duration_ms || 0)} ms | ${esc(tok)}</div>`;
    return meta + renderPreviewWithMore(d.raw ?? "", { maxChars: 240, maxLines: 4, label: "Read more (Response)", prettyJson: true });
  }
  if (p === "LLM" && e === "decision_parsed") {
    if (d.actions && Array.isArray(d.actions)) {
      const meta = `<div class="ev-meta">Type: ${esc(d.response_type)} | Goal: ${esc(d.next_goal || "")}</div>`;
      const actsText = d.actions.map((a) => `${a.tool_name}(${JSON.stringify(a.arguments || {})})`).join("\n") || "(none)";
      return meta + renderPreviewWithMore(actsText, { maxChars: 220, maxLines: 4, label: "Read more (Actions)" });
    }
    const meta = `Type: ${d.response_type}${d.reason ? " | Reason: " + d.reason : ""}${d.intent ? " | Intent: " + d.intent : ""}`;
    return renderPreviewWithMore(meta, { maxChars: 240, maxLines: 4, label: "Read more" });
  }
  if (p === "OBSERVATION") {
    if (ev.source === "BROWSER") {
      const meta = `<div class="ev-meta">URL: ${esc(d.url || "")}\nTitle: ${esc(d.title || "")} | Capability: ${esc(d.page_capability || "")} | Interactive: ${esc(d.included_interactive_elements ?? "?")}/${esc(d.total_interactive_elements ?? "?")}</div>`;
      return meta + renderPreviewWithMore(d.page_text || "", { maxChars: 220, maxLines: 4, label: "Read more (Page text)" });
    }
    const obs = d.observation || {};
    const win = obs && typeof obs === "object" && obs.active_window ? `${obs.active_window.title || ""} (${obs.active_window.process_name || ""})` : "";
    const wCount = obs && typeof obs === "object" && Array.isArray(obs.windows) ? obs.windows.length : 0;
    const meta = `<div class="ev-meta">Scope: ${esc(d.scope || (obs && obs.scope) || "")} | Active Window: ${esc(win || "N/A")} | Windows: ${esc(wCount)}</div>`;
    if (typeof d.observation === "string") {
      return meta + renderPreviewWithMore(d.observation, { maxChars: 220, maxLines: 4, label: "Read more (Observation)" });
    }
    return meta + (obs && typeof obs === "object" && Object.keys(obs).length ? renderMoreBlock("More · Observation Details", obs, { prettyJson: true }) : "");
  }
  if (p === "TOOL") {
    if (e === "tool_call_started") {
      const meta = `<div class="ev-meta">Tool: ${esc(d.tool_name || "")}</div>`;
      return meta + renderPreviewWithMore(d.arguments ?? {}, { maxChars: 220, maxLines: 4, label: "Read more (Arguments)", prettyJson: true });
    }
    const status = d.success === false ? "FAILED" : "OK";
    const dur = d.duration_ms != null ? `${d.duration_ms}ms` : (d.elapsed_seconds != null ? `${Number(d.elapsed_seconds).toFixed(2)}s` : "");
    const meta = `<div class="ev-meta">${esc(d.tool_name || "")} [${esc(status)}] ${esc(dur)}</div>`;
    const outVal = d.error ? d.error : (d.output ?? "");
    return meta + renderPreviewWithMore(outVal, { maxChars: 220, maxLines: 4, label: d.error ? "Read more (Error)" : "Read more (Output)", prettyJson: true });
  }
  if (p === "SCHEDULER" && e === "step_dispatched") {
    const attempt = (d.task && typeof d.task === "object" && d.task.attempt) || 1;
    const meta = `<div class="ev-meta">Dispatching ${esc(d.step_id)} -> ${esc(d.agent_type)} (attempt ${esc(attempt)})</div>`;
    const descHtml = renderPreviewWithMore(d.description || "", { maxChars: 220, maxLines: 3, label: "Read more (Description)" });
    const extraHtml = d.task && typeof d.task === "object" ? renderMoreBlock("More · Task Details", d.task, { prettyJson: true }) : "";
    return meta + descHtml + extraHtml;
  }
  if (p === "WORKER") {
    if (e === "worker_started") {
      const meta = `<div class="ev-meta">Started ${esc(d.step_id)} (${esc(d.agent_type)}, requires_gui=${esc(d.requires_gui)})</div>`;
      return meta + renderPreviewWithMore(d.description || "", { maxChars: 220, maxLines: 3, label: "Read more (Description)" });
    }
    if (e === "worker_report_extracted") {
      const meta = `<div class="ev-meta">Finished ${esc(d.step_id)} [${esc(d.status)}]</div>`;
      const primary = d.summary || d.answer || "";
      const bodyHtml = renderPreviewWithMore(primary, { maxChars: 220, maxLines: 4, label: "Read more (Summary)" });
      const ansHtml = d.answer && d.answer !== d.summary
        ? renderPreviewWithMore(d.answer, { maxChars: 180, maxLines: 3, label: "Read more (Answer)" })
        : "";
      return meta + bodyHtml + ansHtml;
    }
  }
  if (p === "PLANNING" && (d.steps || d.new_steps)) {
    const arr = d.steps || d.new_steps || [];
    const previewLines = arr.map((s) => {
      const desc = makePreview(String(s.description || ""), 120, 2).preview;
      return `[${s.id}] ${s.agent_type}${s.requires_gui === false ? " (no-GUI)" : ""}: ${desc}`;
    }).join("\n");
    const fullPlan = arr.map((s) => {
      const parts = [`[${s.id}] ${s.agent_type}${s.requires_gui === false ? " (no-GUI)" : ""}`, `Description: ${s.description || ""}`];
      if (s.expected_outcome) parts.push(`Expected: ${s.expected_outcome}`);
      if (Array.isArray(s.instructions) && s.instructions.length) parts.push(`Instructions:\n- ${s.instructions.join("\n- ")}`);
      if (Array.isArray(s.constraints) && s.constraints.length) parts.push(`Constraints:\n- ${s.constraints.join("\n- ")}`);
      return parts.join("\n");
    }).join("\n\n");
    const needsMore = arr.some((s) => String(s.description || "").length > 120 || (Array.isArray(s.instructions) && s.instructions.length) || (Array.isArray(s.constraints) && s.constraints.length) || s.expected_outcome);
    return `<div class="ev-preview">${esc(previewLines)}</div>` + (needsMore ? renderMoreBlock(`More · Full Plan (${arr.length} steps)`, fullPlan) : "");
  }
  if (p === "PLANNING" && e === "step_evaluated") {
    const meta = `<div class="ev-meta">Step ${esc(d.step_id)} -> ${esc(d.status)}</div>`;
    return meta + renderPreviewWithMore(d.summary || d.rejection_reason || "", { maxChars: 220, maxLines: 4, label: "Read more (Evaluation)" });
  }
  return renderPreviewWithMore(d, { maxChars: 240, maxLines: 5, label: "Read more", prettyJson: true });
}

function buildDetailBlocks(ev) {
  const d = ev.data || {};
  const parts = [];
  if (d.screenshot_path && d.screenshot_path !== "<minimized>" && d.screenshot_path !== "<omitted_by_retention>") {
    parts.push(`<div><a href="/api/artifact?path=${encodeURIComponent(d.screenshot_path)}" target="_blank" style="color:var(--accent);font-size:11px">Open Screenshot</a><br/><img class="shot-thumb" src="/api/artifact?path=${encodeURIComponent(d.screenshot_path)}&t=${ev.seq}" onclick="window.open(this.src,'_blank')" /></div>`);
  }
  if (d.observation && typeof d.observation === "object" && d.observation.screenshot_path && d.observation.screenshot_path !== "<minimized>" && d.observation.screenshot_path !== "<omitted_by_retention>") {
    const p = d.observation.screenshot_path;
    parts.push(`<div><img class="shot-thumb" src="/api/artifact?path=${encodeURIComponent(p)}&t=${ev.seq}" onclick="window.open(this.src,'_blank')" /></div>`);
  }
  if (d.reasoning_content && d.reasoning_content !== "<minimized>" && d.reasoning_content !== "<omitted_by_retention>") {
    parts.push(renderMoreBlock(`More · Reasoning (${d.reasoning_content.length.toLocaleString()} chars)`, d.reasoning_content));
  }
  if (d.system_prompt && d.system_prompt !== "<minimized>" && d.system_prompt !== "<omitted_by_retention>") {
    parts.push(renderMoreBlock(`More · System Prompt (${d.system_prompt.length.toLocaleString()} chars)`, d.system_prompt));
  }
  if (Array.isArray(d.messages)) {
    parts.push(renderMoreBlock(`More · Full Messages (${d.messages.length})`, d.messages, { prettyJson: true }));
  }
  parts.push(renderMoreBlock("More · Raw Event JSON", ev, { prettyJson: true }));
  return parts.join("");
}

function renderHeader() {
  const snap = state.snapshot;
  if (!snap) return;
  const st = snap.status || "IDLE";
  const gs = el("globalStatus");
  gs.textContent = st;
  gs.className = "badge status-" + st;
  el("parallelBadge").style.display = snap.parallel_active ? "inline-flex" : "none";
  const ms = snap.memory_status || {};
  const mb = el("memoryBadge");
  if (mb) {
    if (ms.temporary_session) {
      mb.textContent = "Memory: TEMPORARY";
      mb.style.color = "var(--warn)";
    } else if (ms.retention_mode === "no_save") {
      mb.textContent = "Memory: NO-SAVE";
      mb.style.color = "var(--warn)";
    } else if (ms.memory_used) {
      mb.textContent = "Memory Used (gen " + (ms.memory_generation || 0) + ")";
      mb.style.color = "var(--ok)";
    } else if (ms.available) {
      mb.textContent = "Memory Ready";
      mb.style.color = "var(--accent)";
    } else {
      mb.textContent = "Memory: OFF";
      mb.style.color = "var(--muted)";
    }
  }
  const tbtn = el("tempChatBtn");
  if (tbtn) {
    tbtn.textContent = "Temporary Chat: " + (ms.temporary_session ? "ON" : "OFF");
  }
  const gw = snap.front_door_status || {};
  const gb = el("front_doorBadge");
  if (gb) {
    const last = gw.last_decision;
    if (gw.shadow && !gw.enabled) {
      gb.textContent = last && last.shadow_disposition ? ("FrontDoor: SHADOW (" + last.shadow_disposition + ")") : "FrontDoor: SHADOW";
      gb.style.color = "var(--accent)";
    } else if (last && last.disposition === "respond") {
      gb.textContent = "FrontDoor: FASTPATH";
      gb.style.color = "var(--ok)";
    } else if (last && last.disposition === "clarify") {
      gb.textContent = "FrontDoor: CLARIFY";
      gb.style.color = "var(--warn)";
    } else if (last && last.disposition === "handoff") {
      gb.textContent = "FrontDoor: HANDOFF";
      gb.style.color = "var(--accent)";
    } else if (gw.enabled) {
      gb.textContent = "FrontDoor: ON";
      gb.style.color = "var(--ok)";
    } else {
      gb.textContent = "FrontDoor: OFF";
      gb.style.color = "var(--muted)";
    }
  }
  el("mSession").textContent = snap.session_id ? snap.session_id.slice(0, 8) : "-";
  const t = snap.totals || {};
  el("mCalls").textContent = t.llm_calls || 0;
  el("mPromptTok").textContent = (t.prompt_tokens || 0).toLocaleString();
  el("mCompTok").textContent = (t.completion_tokens || 0).toLocaleString();
  const totalTok = t.total_tokens != null ? t.total_tokens : ((t.prompt_tokens || 0) + (t.completion_tokens || 0) + (t.front_door_tokens || 0));
  if (el("mTotalTok")) el("mTotalTok").textContent = Number(totalTok || 0).toLocaleString();
  if (el("mGwSaved")) el("mGwSaved").textContent = (gw.planner_calls_avoided || t.planner_avoided || 0).toLocaleString();
  const pct = t.prompt_tokens ? (((t.cached_tokens || 0) / t.prompt_tokens) * 100).toFixed(1) : "0.0";
  el("mCache").textContent = pct + "%";

  el("runBtn").disabled = !!snap.running;
  el("resetBtn").disabled = !!snap.running;
  const stopBtn = el("stopBtn");
  const isCancelling = st === "CANCELLING";
  stopBtn.disabled = !snap.running || isCancelling;
  stopBtn.textContent = isCancelling ? "Stopping..." : "Stop Run";

  const hb = el("hitlBanner");
  if (snap.pending_hitl) {
    hb.classList.add("open");
    el("hitlMeta").textContent = `(${snap.pending_hitl.source_agent || "AGENT"}${snap.pending_hitl.step_id ? " · " + snap.pending_hitl.step_id : ""})`;
    el("hitlPrompt").textContent = `${snap.pending_hitl.reason || ""} — ${snap.pending_hitl.prompt || ""}`;
  } else {
    hb.classList.remove("open");
  }

  // Auto-enable side-by-side split view once when >=2 parallel workers run concurrently
  const activeWorkers = snap.active_worker_channels || [];
  if (snap.parallel_active && activeWorkers.length >= 2 && !state.manualSplit && !state.manualTab) {
    if (!state.splitView) {
      state.splitView = true;
      el("splitBtn").textContent = "Split Parallel View: ON";
    }
    state.activeTab = activeWorkers[0];
    state.secondTab = activeWorkers[1];
  } else if (!state.secondTab) {
    const subs = (snap.channels || []).filter((c) => c.id !== "main");
    if (subs.length >= 2) {
      state.secondTab = subs[1].id;
    } else if (subs.length === 1) {
      state.secondTab = subs[0].id;
    }
  }
}

function renderSidebar() {
  const snap = state.snapshot;
  if (!snap) return;
  const steps = snap.plan_steps || [];
  el("planCount").textContent = `${steps.length} steps`;
  if (!steps.length) {
    el("planList").innerHTML = `<div class="empty-state" style="margin-top:8px">No plan yet</div>`;
  } else {
    el("planList").innerHTML = steps.map((s) => `
      <div class="plan-card" onclick="focusStepTab('${esc(s.id)}')">
        <div class="plan-top">
          <span style="font-weight:700;font-family:var(--mono)">${esc(s.id)} · ${esc(s.agent_type)}</span>
          <span class="badge status-${esc(s.status)}">${esc(s.status)}</span>
        </div>
        <div class="step-desc">${renderPreviewWithMore(s.description || "", { maxChars: 120, maxLines: 3, label: "Read more", stopProp: true })}</div>
        <div class="step-meta">${s.requires_gui ? "GUI" : "no-GUI"}${s.dependencies && s.dependencies.length ? " | after: " + esc(s.dependencies.join(",")) : ""}</div>
        ${s.summary ? `<div class="step-meta" style="color:#93c5fd">${renderPreviewWithMore(s.summary, { maxChars: 110, maxLines: 2, label: "More", stopProp: true })}</div>` : ""}
      </div>
    `).join("");
  }

  const fb = el("finalBox");
  if (snap.run_error) {
    fb.textContent = "ERROR: " + snap.run_error;
  } else if (snap.final_result) {
    const r = snap.final_result;
    let txt = `Status: ${r.status}\nSummary: ${r.summary || ""}\n`;
    if (r.answer) txt += `\nAnswer:\n${r.answer}\n`;
    if (Array.isArray(r.artifacts) && r.artifacts.length) {
      txt += `\nArtifacts:\n` + r.artifacts.map((a) => `- ${a.alias}: ${a.path}`).join("\n");
    }
    if (r.trace_path) txt += `\n\nTrace: ${r.trace_path}`;
    fb.textContent = txt;
  } else if (snap.running) {
    fb.textContent = `Running: ${snap.objective || ""}`;
  } else {
    fb.textContent = "Waiting for run...";
  }
}

function renderTabsBar() {
  const snap = state.snapshot;
  if (!snap) return;
  const channels = snap.channels || [];
  if (!channels.find((c) => c.id === state.activeTab)) {
    state.activeTab = "main";
  }
  el("tabsBar").innerHTML = channels.map((ch) => {
    const active = ch.id === state.activeTab || (state.splitView && ch.id === state.secondTab);
    return `
      <button class="tab-btn ${active ? "active" : ""}" onclick="selectTab('${esc(ch.id)}')">
        <span class="dot ${esc(ch.status)}"></span>
        <span>${esc(ch.title)}</span>
        <span style="font-family:var(--mono);font-size:10px;opacity:0.8">(${ch.event_count || 0})</span>
      </button>
    `;
  }).join("");
}

function createEventElement(ev) {
  const info = classifyEvent(ev);
  const summary = summarizeEvent(ev);
  const div = document.createElement("div");
  div.className = `ev-card ${info.css}`;
  div.dataset.seq = String(ev.seq);
  div.dataset.cat = info.cat;
  div.dataset.searchText = (info.label + " " + summary).toLowerCase();
  const ts = ev.timestamp ? ev.timestamp.split("T").pop().slice(0, 12) : "";
  div.innerHTML = `
    <div class="ev-head">
      <span class="ev-tag">${esc(info.label)}</span>
      ${ev.step != null ? `<span class="badge">step ${esc(ev.step)}</span>` : ""}
      <span style="color:var(--muted);font-size:11px">#${ev.seq}</span>
      <span class="ev-time">${esc(ts)}</span>
    </div>
    ${buildEventSummaryHtml(ev)}
    ${buildDetailBlocks(ev)}
  `;
  return div;
}

function eventMatchesFilter(ev) {
  const info = classifyEvent(ev);
  if (state.filterCat !== "ALL" && info.cat !== state.filterCat) return false;
  if (state.search) {
    const hay = (info.label + " " + summarizeEvent(ev) + " " + JSON.stringify(ev.data || {})).toLowerCase();
    if (!hay.includes(state.search)) return false;
  }
  return true;
}

function renderPanesFull() {
  const snap = state.snapshot;
  if (!snap) return;
  const grid = el("panesGrid");
  const channels = snap.channels || [];
  const paneIds = state.splitView
    ? [state.activeTab, state.secondTab || (channels[1] ? channels[1].id : "main")]
    : [state.activeTab];
  grid.className = "panes-grid" + (paneIds.length > 1 ? " split" : "");

  grid.innerHTML = paneIds.map((cid, idx) => {
    const ch = channels.find((c) => c.id === cid) || channels[0] || { id: "main", title: "MainAgent", status: "IDLE", meta: {} };
    const options = channels.map((c) => `<option value="${esc(c.id)}" ${c.id === ch.id ? "selected" : ""}>${esc(c.title)} [${esc(c.status)}]</option>`).join("");
    const metaParts = [];
    if (ch.meta && ch.meta.url) metaParts.push(ch.meta.url);
    if (ch.meta && ch.meta.active_window) metaParts.push("Window: " + ch.meta.active_window);
    if (ch.llm_calls) metaParts.push(`LLM: ${ch.llm_calls}`);
    return `
      <div class="pane" data-pane-idx="${idx}" data-channel-id="${esc(ch.id)}">
        <div class="pane-header">
          <span class="dot ${esc(ch.status)}"></span>
          <select onchange="changePaneChannel(${idx}, this.value)">${options}</select>
          <span style="color:var(--muted);font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:460px">${esc(ch.description || "")}</span>
          <span style="margin-left:auto;color:var(--accent);font-size:11px">${esc(metaParts.join(" · "))}</span>
        </div>
        <div class="pane-events" id="paneEvents-${idx}"></div>
      </div>
    `;
  }).join("");

  paneIds.forEach((cid, idx) => {
    const container = el(`paneEvents-${idx}`);
    const list = state.events.filter((ev) => ev.channel_id === cid && eventMatchesFilter(ev));
    if (!list.length) {
      container.innerHTML = `<div class="empty-state">No matching events in this tab yet.</div>`;
    } else {
      const frag = document.createDocumentFragment();
      for (const ev of list) frag.appendChild(createEventElement(ev));
      container.appendChild(frag);
      if (state.autoScroll) container.scrollTop = container.scrollHeight;
    }
  });
}

function appendEventIncremental(ev) {
  if (!eventMatchesFilter(ev)) return;
  document.querySelectorAll(".pane").forEach((pane) => {
    if (pane.dataset.channelId !== ev.channel_id) return;
    const container = pane.querySelector(".pane-events");
    if (!container) return;
    const empty = container.querySelector(".empty-state");
    if (empty) empty.remove();
    container.appendChild(createEventElement(ev));
    if (state.autoScroll) container.scrollTop = container.scrollHeight;
  });
}

function selectTab(cid) {
  state.manualTab = true;
  state.activeTab = cid;
  renderTabsBar();
  renderPanesFull();
}

function focusStepTab(stepId) {
  const target = "step:" + stepId;
  if ((state.snapshot.channels || []).some((c) => c.id === target)) {
    selectTab(target);
  }
}

function changePaneChannel(idx, cid) {
  state.manualTab = true;
  if (idx === 0) state.activeTab = cid;
  else state.secondTab = cid;
  renderTabsBar();
  renderPanesFull();
}

async function postJson(url, payload) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload || {}),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "Request failed");
  return data;
}

async function runTask() {
  const obj = el("taskInput").value.trim();
  if (!obj) return;
  try {
    await postJson("/api/run", { objective: obj });
  } catch (err) {
    alert(err.message);
  }
}

async function stopTask() {
  const btn = el("stopBtn");
  btn.disabled = true;
  btn.textContent = "Stopping...";
  try {
    await postJson("/api/stop", {});
  } catch (err) {
    alert(err.message);
    renderHeader();
  }
}

async function sendHitl(reply) {
  try {
    await postJson("/api/hitl", { reply });
    el("hitlReplyInput").value = "";
  } catch (err) {
    alert(err.message);
  }
}

function sendCustomHitl() {
  sendHitl(el("hitlReplyInput").value);
}

function applyEvents(list) {
  const newOnes = [];
  for (const ev of list || []) {
    if (ev.seq > state.seenSeq) {
      state.seenSeq = ev.seq;
      state.events.push(ev);
      newOnes.push(ev);
    }
  }
  return newOnes;
}

function connectStream() {
  if (state.es) state.es.close();
  const es = new EventSource(`/api/events?after=${state.seenSeq}`);
  state.es = es;
  es.onmessage = (msg) => {
    const data = JSON.parse(msg.data);
    if (data.type === "reset" || data.type === "memory_invalidated") {
      state.events = [];
      state.seenSeq = 0;
      if (data.type === "reset") {
        state.activeTab = "main";
        state.secondTab = null;
        state.splitView = false;
        state.manualSplit = false;
        state.manualTab = false;
        el("splitBtn").textContent = "Split Parallel View: OFF";
      }
      state.snapshot = data.snapshot;
      renderHeader();
      renderSidebar();
      renderTabsBar();
      renderPanesFull();
      if (el("memoryModal") && el("memoryModal").classList.contains("open")) {
        loadMemoryPanel();
      }
      return;
    }
    const prevChannels = (state.snapshot && state.snapshot.channels ? state.snapshot.channels.length : 0);
    if (data.snapshot) state.snapshot = data.snapshot;
    if (data.type === "snapshot" && el("memoryModal") && el("memoryModal").classList.contains("open")) {
      loadMemoryPanel();
    }
    if (data.type === "init") {
      applyEvents(data.events);
      renderHeader();
      renderSidebar();
      renderTabsBar();
      renderPanesFull();
      return;
    }
    if (data.type === "event") {
      const added = applyEvents([data.event]);
      const newCount = (state.snapshot && state.snapshot.channels ? state.snapshot.channels.length : 0);
      renderHeader();
      renderSidebar();
      renderTabsBar();
      if (newCount !== prevChannels) {
        renderPanesFull();
      } else {
        added.forEach(appendEventIncremental);
      }
      return;
    }
    renderHeader();
    renderSidebar();
    renderTabsBar();
  };
  es.onerror = () => {
    es.close();
    setTimeout(connectStream, 1500);
  };
}

setInterval(() => {
  const snap = state.snapshot;
  if (!snap || !snap.started_at) {
    el("mElapsed").textContent = "0.0s";
    return;
  }
  const end = snap.finished_at || (Date.now() / 1000);
  el("mElapsed").textContent = Math.max(0, end - snap.started_at).toFixed(1) + "s";
}, 250);

async function bootstrap() {
  const res = await fetch("/api/state?after=0");
  const data = await res.json();
  state.bootId = data.boot_id || null;
  state.snapshot = data.snapshot;
  state.benchmarks = data.benchmarks || [];
  applyEvents(data.events);
  const sel = el("benchSelect");
  state.benchmarks.forEach((b) => {
    const opt = document.createElement("option");
    opt.value = b.id;
    opt.textContent = `[#${b.id}] ${b.title} (${b.domains})`;
    sel.appendChild(opt);
  });
  renderHeader();
  renderSidebar();
  renderTabsBar();
  renderPanesFull();
  connectStream();
}

el("runBtn").onclick = runTask;
el("stopBtn").onclick = stopTask;
el("taskInput").addEventListener("keydown", (e) => { if (e.ctrlKey && e.key === "Enter") runTask(); });
el("hitlReplyInput").addEventListener("keydown", (e) => { if (e.key === "Enter") sendCustomHitl(); });
el("loadBenchBtn").onclick = async () => {
  const selected = state.benchmarks.find(b => String(b.id) === el("benchSelect").value);
  if (!selected) return;
  el("loadBenchBtn").disabled = true;
  try {
    // Reset first: an active run must not be interrupted by loading another task.
    await postJson("/api/reset", {});
    const preset = String(selected.id).startsWith("legacy-") ? selected : await postJson("/api/benchmark/prepare", {id:selected.id});
    el("taskInput").value = preset.objective;
    el("benchmarkInfo").textContent = [preset.comment, preset.setup_note || "Legacy preset: existing external setup requirements apply.", preset.root ? "Run folder: " + preset.root : "", preset.follow_up ? "Follow-up (send at the stated checkpoint in this same session): " + preset.follow_up : ""].filter(Boolean).join("\n");
  } catch (err) {
    el("benchmarkInfo").textContent = "Preset setup failed: " + err.message;
  } finally { el("loadBenchBtn").disabled = false; }
};
el("splitBtn").onclick = () => {
  state.manualSplit = true;
  state.splitView = !state.splitView;
  el("splitBtn").textContent = "Split Parallel View: " + (state.splitView ? "ON" : "OFF");
  renderTabsBar();
  renderPanesFull();
};
el("autoScrollBtn").onclick = () => {
  state.autoScroll = !state.autoScroll;
  el("autoScrollBtn").textContent = "Auto-scroll: " + (state.autoScroll ? "ON" : "OFF");
};
async function openHistory() {
  const modal = el("historyModal");
  const list = el("historyList");
  modal.classList.add("open");
  list.innerHTML = '<div class="empty-state">Loading runs...</div>';
  try {
    const res = await fetch("/api/history");
    const data = await res.json();
    const runs = data.runs || [];
    if (!runs.length) {
      list.innerHTML = '<div class="empty-state">No MainAgent runs found yet.</div>';
      return;
    }
    list.innerHTML = runs.map((r) => {
      const sid = esc(r.session_id);
      const shortSid = esc((r.session_id || "").slice(0, 8));
      const status = esc(r.status || "UNKNOWN");
      const obj = esc(r.objective || "(no objective)");
      const steps = `${r.steps_completed || 0}/${r.steps_total || 0}`;
      const time = esc(r.updated_at || "");
      const action = r.has_trace_html
        ? `<a class="history-link" href="/api/history/trace?session_id=${encodeURIComponent(r.session_id)}" target="_blank">Open Trace</a>`
        : `<span style="font-size:11px;color:var(--muted)">No HTML trace</span>`;
      return `
        <div class="history-row">
          <div class="history-meta">
            <div class="history-top">
              <span class="badge status-${status}">${status}</span>
              <span class="history-sid" title="${sid}">${shortSid}</span>
              <span>${steps} steps</span>
              <span>${time}</span>
            </div>
            <div class="history-obj" title="${obj}">${obj}</div>
          </div>
          ${action}
        </div>
      `;
    }).join("");
  } catch (err) {
    list.innerHTML = `<div class="empty-state">Failed to load history: ${esc(err.message)}</div>`;
  }
}

async function apiJson(url, method, body) {
  const res = await fetch(url, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
  return data;
}

async function loadMemoryPanel() {
  const ws = (el("memWorkspace") && el("memWorkspace").value) || "default";
  try {
    const data = await apiJson(`/api/memory?workspace_id=${encodeURIComponent(ws)}&limit=50`, "GET");
    const s = data.settings || {};
    el("chkMemEnabled").checked = !!s.memory_enabled;
    el("chkCapEnabled").checked = !!s.capture_enabled;
    el("chkRetEnabled").checked = !!s.retrieval_enabled;
    el("chkPersonalScope").checked = !!s.include_personal_scope;
    const gw = data.front_door || {};
    if (el("chkGwEnabled")) el("chkGwEnabled").checked = !!gw.enabled;
    if (el("chkGwShadow")) el("chkGwShadow").checked = !!gw.shadow;
    if (el("chkGwDrafts")) el("chkGwDrafts").checked = !!gw.allow_drafts;
    if (el("gwModalStats")) {
      el("gwModalStats").textContent = `calls=${gw.calls_total || 0} | fastpath=${gw.fastpath_total || 0} | handoffs=${gw.handoff_total || 0} | avoided=${gw.planner_calls_avoided || 0}`;
    }
    el("memCount").textContent = `${data.total_count || 0} items (gen ${data.mutation_generation || 0}/${data.deletion_generation || 0})`;
    const items = data.items || [];
    el("memItemsList").innerHTML = items.length ? items.map((it) => {
      const mid = esc(it.memory_id);
      const rev = Number(it.revision || 1);
      const revealBtn = it.is_contact_masked
        ? `<button onclick="revealMem('${mid}')">Reveal</button>`
        : "";
      return `<div class="history-row">
        <div class="history-meta">
          <div class="history-top">
            <span class="badge">${esc(it.context_kind)}</span>
            <span>${esc(it.lifecycle)}</span>
            <span>${esc(it.predicate || it.kind)}</span>
            <span>rev ${rev}</span>
          </div>
          <div class="history-obj">${esc(it.subject_name)} — <span id="val_${mid}">${esc(it.display_value)}</span></div>
        </div>
        ${revealBtn}
        <button onclick="editMem('${mid}', ${rev}, '${esc(it.display_value)}')">Edit</button>
        <button class="danger" onclick="forgetMem('${mid}')">Forget</button>
      </div>`;
    }).join("") : '<div class="empty-state" style="margin:8px 0">No saved memories in this workspace.</div>';

    const rules = data.learning_rules || [];
    el("memRulesList").innerHTML = rules.length ? rules.map((r) => `
      <div class="history-row">
        <div class="history-meta">
          <div class="history-obj">${esc(r.rule_scope)}: ${esc(r.target_predicate || r.target_selector_text || r.target_entity_id)}</div>
        </div>
        <button class="danger" onclick="deleteRule('${esc(r.rule_id)}')">Remove</button>
      </div>
    `).join("") : '<div style="font-size:11px;color:var(--muted)">No learning rules set.</div>';

    const receipts = (state.snapshot && state.snapshot.memory_status && state.snapshot.memory_status.receipts) || [];
    el("memReceiptsList").innerHTML = receipts.length ? receipts.map((r) =>
      `<div>[${esc(r.control_kind || "capture")}] ${esc(r.status)} ${esc(r.reply_text || "")}</div>`
    ).join("") : '<div style="color:var(--muted)">No receipts recorded yet.</div>';
  } catch (err) {
    el("memStatusNote").textContent = "Memory error: " + err.message;
  }
}

async function saveMemSettings() {
  const ws = (el("memWorkspace") && el("memWorkspace").value) || "default";
  try {
    const out = await apiJson("/api/memory/settings", "PATCH", {
      workspace_id: ws,
      memory_enabled: el("chkMemEnabled").checked,
      capture_enabled: el("chkCapEnabled").checked,
      retrieval_enabled: el("chkRetEnabled").checked,
      include_personal_scope: el("chkPersonalScope").checked,
      front_door_enabled: el("chkGwEnabled") ? el("chkGwEnabled").checked : undefined,
      front_door_shadow: el("chkGwShadow") ? el("chkGwShadow").checked : undefined,
      front_door_allow_drafts: el("chkGwDrafts") ? el("chkGwDrafts").checked : undefined,
    });
    el("memStatusNote").textContent = (out.receipt && out.receipt.reply_text) || "Settings saved.";
    loadMemoryPanel();
  } catch (err) {
    el("memStatusNote").textContent = "Settings error: " + err.message;
  }
}

window.revealMem = async (mid) => {
  const ws = (el("memWorkspace") && el("memWorkspace").value) || "default";
  try {
    const out = await apiJson(`/api/memory/${encodeURIComponent(mid)}/reveal`, "POST", { workspace_id: ws });
    const node = el("val_" + mid);
    if (node) node.textContent = out.value;
    el("memStatusNote").textContent = out.audit || "Contact revealed.";
  } catch (err) {
    el("memStatusNote").textContent = "Reveal failed: " + err.message;
  }
};

window.editMem = async (mid, rev, currentVal) => {
  const nextVal = prompt("Enter updated value:", currentVal || "");
  if (nextVal === null) return;
  const ws = (el("memWorkspace") && el("memWorkspace").value) || "default";
  try {
    const out = await apiJson(`/api/memory/${encodeURIComponent(mid)}`, "PATCH", {
      workspace_id: ws,
      expected_revision: rev,
      value_text: nextVal,
    });
    el("memStatusNote").textContent = out.reply_text || "Updated.";
    loadMemoryPanel();
  } catch (err) {
    el("memStatusNote").textContent = "Edit failed: " + err.message;
    loadMemoryPanel();
  }
};

window.forgetMem = async (mid) => {
  const ws = (el("memWorkspace") && el("memWorkspace").value) || "default";
  try {
    const out = await apiJson(`/api/memory/${encodeURIComponent(mid)}?workspace_id=${encodeURIComponent(ws)}`, "DELETE");
    el("memStatusNote").textContent = out.reply_text || "Forgotten.";
    loadMemoryPanel();
  } catch (err) {
    el("memStatusNote").textContent = "Forget failed: " + err.message;
  }
};

window.deleteRule = async (rid) => {
  const ws = (el("memWorkspace") && el("memWorkspace").value) || "default";
  try {
    const out = await apiJson(`/api/memory/rules/${encodeURIComponent(rid)}?workspace_id=${encodeURIComponent(ws)}`, "DELETE");
    el("memStatusNote").textContent = out.reply_text || "Rule removed.";
    loadMemoryPanel();
  } catch (err) {
    el("memStatusNote").textContent = "Remove rule failed: " + err.message;
  }
};

el("memoryBtn").onclick = () => {
  el("memoryModal").classList.add("open");
  loadMemoryPanel();
};
el("closeMemoryBtn").onclick = () => el("memoryModal").classList.remove("open");
el("memoryModal").addEventListener("click", (e) => {
  if (e.target === el("memoryModal")) el("memoryModal").classList.remove("open");
});
el("memRefreshBtn").onclick = loadMemoryPanel;
el("memWorkspace").onchange = loadMemoryPanel;
["chkMemEnabled", "chkCapEnabled", "chkRetEnabled", "chkPersonalScope", "chkGwEnabled", "chkGwShadow", "chkGwDrafts"].forEach((id) => {
  if (el(id)) el(id).onchange = saveMemSettings;
});
el("memNoSaveBtn").onclick = async () => {
  const ws = (el("memWorkspace") && el("memWorkspace").value) || "default";
  try {
    const out = await apiJson("/api/memory/no-save", "POST", { workspace_id: ws });
    el("memStatusNote").textContent = out.reply_text || "Session marked no-save.";
    loadMemoryPanel();
  } catch (err) {
    el("memStatusNote").textContent = "No-save failed: " + err.message;
  }
};
el("memForgetAllBtn").onclick = async () => {
  if (!confirm("Forget ALL memories in this workspace?")) return;
  const ws = (el("memWorkspace") && el("memWorkspace").value) || "default";
  try {
    const out = await apiJson("/api/memory/forget", "POST", { workspace_id: ws, scope_kind: "full_scope", explicit_broad_confirm: true });
    el("memStatusNote").textContent = out.reply_text || "Workspace cleared.";
    loadMemoryPanel();
  } catch (err) {
    el("memStatusNote").textContent = "Forget workspace failed: " + err.message;
  }
};
el("memAddRuleBtn").onclick = async () => {
  const txt = (el("memRuleInput").value || "").trim();
  if (!txt) return;
  const ws = (el("memWorkspace") && el("memWorkspace").value) || "default";
  try {
    const out = await apiJson("/api/memory/rules", "POST", { workspace_id: ws, rule_scope: "topic", target_selector_text: txt });
    el("memRuleInput").value = "";
    el("memStatusNote").textContent = out.reply_text || "Rule added.";
    loadMemoryPanel();
  } catch (err) {
    el("memStatusNote").textContent = "Add rule failed: " + err.message;
  }
};
el("tempChatBtn").onclick = async () => {
  const cur = !!(state.snapshot && state.snapshot.memory_status && state.snapshot.memory_status.temporary_session);
  try {
    const out = await apiJson("/api/memory/no-save", "POST", { temporary_session: !cur });
    state.snapshot = out.snapshot;
    renderHeader();
  } catch (err) {
    alert("Failed toggling temporary chat: " + err.message);
  }
};

el("historyBtn").onclick = openHistory;
el("closeHistoryBtn").onclick = () => el("historyModal").classList.remove("open");
el("historyModal").addEventListener("click", (e) => {
  if (e.target === el("historyModal")) el("historyModal").classList.remove("open");
});
el("resetBtn").onclick = async () => {
  try { await postJson("/api/reset", {}); } catch (err) { alert(err.message); }
};
async function restartServer() {
  if (state.restarting) return;
  const isRunning = !!(state.snapshot && state.snapshot.running);
  if (isRunning && !confirm("A task is currently running. Restart the frontend server anyway?")) {
    return;
  }
  const btn = el("restartBtn");
  const origLabel = btn.textContent;
  state.restarting = true;
  btn.disabled = true;
  btn.textContent = "Restarting...";
  const oldBootId = state.bootId;
  if (state.es) { state.es.close(); state.es = null; }
  try {
    await postJson("/api/restart", { force: isRunning });
  } catch (err) {
    state.restarting = false;
    btn.disabled = false;
    btn.textContent = origLabel;
    connectStream();
    alert("Restart failed: " + err.message);
    return;
  }
  const deadline = Date.now() + 20000;
  const poll = async () => {
    if (Date.now() > deadline) {
      state.restarting = false;
      btn.disabled = false;
      btn.textContent = origLabel;
      connectStream();
      alert("Server did not come back within 20 seconds. Check the terminal.");
      return;
    }
    try {
      const res = await fetch("/api/state?after=0", { cache: "no-store" });
      if (res.ok) {
        const data = await res.json();
        if (data.boot_id && data.boot_id !== oldBootId) {
          window.location.reload();
          return;
        }
      }
    } catch (_err) {
      // Expected while the server is restarting.
    }
    setTimeout(poll, 400);
  };
  setTimeout(poll, 500);
}
el("restartBtn").onclick = restartServer;
document.querySelectorAll(".filter-chip").forEach((chip) => {
  chip.onclick = () => {
    document.querySelectorAll(".filter-chip").forEach((c) => c.classList.remove("on"));
    chip.classList.add("on");
    state.filterCat = chip.dataset.cat;
    renderPanesFull();
  };
});
el("searchBox").addEventListener("input", (e) => {
  state.search = (e.target.value || "").trim().toLowerCase();
  renderPanesFull();
});

bootstrap();
</script>
</body>
</html>
"""


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Atlas Live Test Frontend")
    parser.add_argument("--host", default="127.0.0.1", help="Host interface to bind")
    parser.add_argument("--port", type=int, default=8765, help="HTTP port (0 for ephemeral)")
    parser.add_argument("--no-open", action="store_true", help="Do not auto-open browser")
    args = parser.parse_args(argv)
    serve_live_frontend(host=args.host, port=args.port, open_browser=not args.no_open)


if __name__ == "__main__":
    main()
