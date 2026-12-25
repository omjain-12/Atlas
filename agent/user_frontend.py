"""End-user conversational web frontend for Atlas MainAgent.

Starts a local HTTP + SSE server providing a simple, clean chat experience:
- Sidebar with New Chat, search, chat history, rename, and delete
- Persistent multi-chat storage and multi-turn conversation continuity
- In-chat Human-in-the-Loop (questions, approvals, login/action prompts, and
  clarifications rendered directly in the chat stream with quick-reply pills
  and normal chat box input)
- Collapsible high-level task progress, file attachments, markdown answers,
  and downloadable deliverables without developer/tester debug clutter
"""

from __future__ import annotations

import argparse
import base64
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import queue
import re
import shutil
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse
import uuid
import webbrowser

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agent import AgentState, AgentStatus, HumanInterventionRequest, MainAgent
from agent.frontend_services import AuthService, CalendarService, SettingsStore, TaskStore
from agent.tracer import (
    add_live_listener as add_main_listener,
    remove_live_listener as remove_main_listener,
)
from browser_agent import BrowserAgent
from browser_agent.trace_viewer import (
    add_live_listener as add_browser_listener,
    remove_live_listener as remove_browser_listener,
)
from capabilities.cancellation import RunCancelledError
from desktop_agent import DesktopAgent
from desktop_agent.tracer import (
    add_live_listener as add_desktop_listener,
    remove_live_listener as remove_desktop_listener,
)
from memory.extraction import AtlasMemoryLLM
from memory.models import (
    ControlRequest,
    InspectRequest,
    MemorySettingsUpdate,
    PrincipalScope,
    ProposedForget,
    ProposedLearningRule,
)
from memory.service import DEFAULT_MEMORY_ROOT, MemoryService, resolve_local_owner_id

load_dotenv()

DEFAULT_CHATS_ROOT = ROOT_DIR / "data" / "user-chats"
_MAX_UPLOAD_BYTES = 20 * 1024 * 1024
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_PLUMBING_FILENAMES = {
    "observations.jsonl",
    "actions.jsonl",
    "trace.jsonl",
    "trace.html",
    "result.json",
    "manifest.json",
    "action_ledger.json",
    "browser_result.json",
}
_PLUMBING_DIR_NAMES = {"screenshots", "retained", "staged", "handoffs", "attempts"}
_PLUMBING_ALIAS_SUFFIXES = (
    ":records",
    ":merged_records",
    ":synthesis",
    ":browser_result",
    ":browser_result.json",
)


def _empty_token_usage() -> Dict[str, Any]:
    return {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cached_tokens": 0,
        "total_tokens": 0,
        "llm_calls": 0,
        "front_door_tokens": 0,
        "planner_avoided": 0,
        "by_agent": {},
    }


def _normalize_token_usage(raw: Any) -> Dict[str, Any]:
    base = _empty_token_usage()
    if not isinstance(raw, dict):
        return base
    for key in ("prompt_tokens", "completion_tokens", "cached_tokens", "total_tokens", "llm_calls", "front_door_tokens", "planner_avoided"):
        try:
            base[key] = max(0, int(raw.get(key) or 0))
        except (TypeError, ValueError):
            base[key] = 0
    if isinstance(raw.get("by_agent"), dict):
        base["by_agent"] = {
            str(k): max(0, int(v or 0))
            for k, v in raw["by_agent"].items()
            if isinstance(k, str)
        }
    return base


def _extract_front_door_status(decision: Any, *, tokens_used: int = 0) -> Optional[Dict[str, Any]]:
    if decision is None:
        return None
    if hasattr(decision, "model_dump"):
        d = decision.model_dump(mode="json")
    elif isinstance(decision, dict):
        d = decision
    else:
        return None
    codes = [str(c) for c in (d.get("policy_reason_codes") or []) if c]
    return {
        "disposition": str(getattr(d.get("disposition"), "value", d.get("disposition")) or ""),
        "shadow_disposition": (
            str(getattr(d.get("shadow_disposition"), "value", d.get("shadow_disposition")))
            if d.get("shadow_disposition") is not None
            else None
        ),
        "model_used": bool(d.get("model_used")),
        "fastpath": "deterministic_fastpath" in codes,
        "reason_codes": codes,
        "required_capabilities": [str(c) for c in (d.get("required_capabilities") or []) if c],
        "bundle_generation": d.get("bundle_generation"),
        "tokens_used": max(0, int(tokens_used or 0)),
    }


def _default_agent_factory(human_handler: Callable[[HumanInterventionRequest], Any]) -> MainAgent:
    return MainAgent(
        browser_agent=BrowserAgent(),
        desktop_agent=DesktopAgent(),
        human_handler=human_handler,
    )


def _safe_filename(name: str, fallback: str = "attachment.bin") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", Path(str(name or fallback)).name).strip(" .")
    return cleaned or fallback


def _derive_chat_title(text: str, max_len: int = 48) -> str:
    clean = " ".join(str(text or "").split())
    if not clean:
        return "New Chat"
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


def _is_valid_chat_id(chat_id: str) -> bool:
    return bool(chat_id) and bool(re.fullmatch(r"[A-Za-z0-9_-]{4,64}", chat_id))


def _is_plumbing_artifact(alias: str, raw_path: str) -> bool:
    alias_lower = str(alias or "").lower()
    if alias_lower.startswith("user:") or any(alias_lower.endswith(sfx) for sfx in _PLUMBING_ALIAS_SUFFIXES):
        return True
    p = Path(raw_path)
    name_lower = p.name.lower()
    if (
        name_lower in _PLUMBING_FILENAMES
        or name_lower.endswith("_browser_result.json")
        or name_lower.endswith("_synthesis.md")
        or (name_lower.startswith("run_") and name_lower.endswith(".jsonl"))
    ):
        return True
    parts_lower = {part.lower() for part in p.parts}
    return bool(parts_lower & _PLUMBING_DIR_NAMES)


def _atomic_write_json(target: Path, data: Dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _serialize_hitl(request: Any) -> Dict[str, Any]:
    if hasattr(request, "model_dump"):
        data = request.model_dump(mode="json")
    elif isinstance(request, dict):
        data = dict(request)
    else:
        data = {"prompt": str(request)}
    kind_val = data.get("kind")
    if hasattr(kind_val, "value"):
        kind_val = kind_val.value
    source_val = data.get("source_agent")
    if hasattr(source_val, "value"):
        source_val = source_val.value
    return {
        "request_id": str(data.get("request_id") or uuid.uuid4().hex[:8]),
        "step_id": data.get("step_id"),
        "source_agent": str(source_val or "MAIN"),
        "kind": str(kind_val or "INPUT_REQUIRED"),
        "reason": str(data.get("reason") or ""),
        "prompt": str(data.get("prompt") or data.get("reason") or "Please confirm how to proceed."),
        "options": [str(opt) for opt in (data.get("options") or []) if str(opt).strip()],
        "context": data.get("context") if isinstance(data.get("context"), dict) else {},
        "resolved": False,
        "chosen_reply": None,
    }


def _agent_label(agent_type: str) -> str:
    return {
        "BROWSER": "Browser",
        "DESKTOP": "Desktop",
        "MAIN": "Reasoning",
    }.get(str(agent_type or "").upper(), "Assistant")


class UserChatManager:
    """Thread-safe coordinator managing user chats, persistence, in-chat HITL, and SSE streams."""

    def __init__(
        self,
        agent_factory: Optional[Callable[[Callable[[HumanInterventionRequest], Any]], Any]] = None,
        chats_dir: Optional[Path] = None,
        attach_tracers: bool = True,
        *,
        memory_service: Optional[Any] = None,
        memory_root: Optional[Path] = None,
        workspace_id: str = "default",
        auto_enable_memory: Optional[bool] = None,
        data_dir: Optional[Path] = None,
        require_auth: Optional[bool] = None,
    ) -> None:
        self._agent_factory = agent_factory or _default_agent_factory
        self._chats_dir = (chats_dir or DEFAULT_CHATS_ROOT).resolve()
        self._chats_dir.mkdir(parents=True, exist_ok=True)
        self._data_dir = (data_dir or (self._chats_dir.parent / "workspace")).resolve()
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._subscribers: List[queue.Queue] = []

        self._auth_service = AuthService(self._data_dir, require_auth=require_auth)
        self._task_store = TaskStore(self._data_dir)
        self._calendar_service = CalendarService(self._data_dir, self._auth_service)
        self._settings_store = SettingsStore(self._data_dir)
        self._reminder_stop = threading.Event()
        self._reminder_thread: Optional[threading.Thread] = None

        self._memory_workspace_id = (workspace_id or "default").strip() or "default"
        self._memory_service = self._init_memory_service(
            memory_service=memory_service,
            memory_root=memory_root,
            chats_dir=chats_dir,
            workspace_id=self._memory_workspace_id,
            auto_enable=(memory_service is None if auto_enable_memory is None else bool(auto_enable_memory)),
        )

        self._chats: Dict[str, Dict[str, Any]] = {}
        self._allowed_paths: Dict[str, set[str]] = {}
        self._agents: Dict[str, Any] = {}
        self._front_door_overrides: Dict[str, Optional[bool]] = {
            "enabled": None,
            "shadow": None,
            "allow_drafts": None,
            "fastpath": None,
        }

        self._running = False
        self._active_chat_id: Optional[str] = None
        self._active_msg_id: Optional[str] = None
        self._active_user_msg_id: Optional[str] = None
        self._run_started_at: Optional[float] = None
        self._active_turn_tokens: Dict[str, Any] = _empty_token_usage()
        self._last_front_door_status: Optional[Dict[str, Any]] = None
        self._pending_hitl: Optional[Dict[str, Any]] = None
        self._hitl_event = threading.Event()
        self._hitl_reply: Optional[str] = None
        self._run_thread: Optional[threading.Thread] = None
        self._tracers_attached = False

        self._load_persisted_chats()
        if attach_tracers:
            self.attach_tracers()
            self._start_reminder_loop()

    @property
    def memory_service(self) -> Any:
        return self._memory_service

    @property
    def auth_service(self) -> AuthService:
        return self._auth_service

    @property
    def task_store(self) -> TaskStore:
        return self._task_store

    @property
    def calendar_service(self) -> CalendarService:
        return self._calendar_service

    @property
    def settings_store(self) -> SettingsStore:
        return self._settings_store

    def _start_reminder_loop(self) -> None:
        if self._reminder_thread is not None:
            return

        def _loop() -> None:
            while not self._reminder_stop.wait(15.0):
                try:
                    due = self._task_store.check_due_reminders()
                    for task in due:
                        with self._lock:
                            self._broadcast_locked({"type": "task_reminder", "task": task})
                except Exception:
                    pass

        self._reminder_thread = threading.Thread(target=_loop, daemon=True)
        self._reminder_thread.start()

    def _init_memory_service(
        self,
        *,
        memory_service: Optional[Any],
        memory_root: Optional[Path],
        chats_dir: Optional[Path],
        workspace_id: str,
        auto_enable: bool,
    ) -> Any:
        try:
            if memory_service is not None:
                svc = memory_service
            elif chats_dir is None and memory_root is None:
                owner_id = resolve_local_owner_id()
                svc = MemoryService(
                    owner_id=owner_id,
                    workspace_id=workspace_id,
                    llm=AtlasMemoryLLM(),
                )
            else:
                eff_root = (memory_root or (self._chats_dir.parent / "memory")).resolve()
                owner_id = resolve_local_owner_id(profile_dir=eff_root)
                db_path = eff_root / owner_id / "memory.sqlite3"
                svc = MemoryService(
                    db_path=db_path,
                    owner_id=owner_id,
                    workspace_id=workspace_id,
                    llm=AtlasMemoryLLM(),
                )

            if auto_enable:
                principal = svc.default_principal(
                    workspace_id=workspace_id,
                    include_personal_scope=True,
                )
                svc.update_settings(
                    principal,
                    MemorySettingsUpdate(
                        memory_enabled=True,
                        capture_enabled=True,
                        retrieval_enabled=True,
                        include_personal_scope=True,
                    ),
                )
            return svc
        except Exception:
            return None

    def memory_snapshot(
        self,
        *,
        query: str = "",
        context_kind: Optional[str] = None,
        lifecycle: Optional[str] = None,
        use_scope: Optional[str] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        svc = self._memory_service
        if svc is None:
            return {
                "available": False,
                "settings": None,
                "count": 0,
                "total_count": 0,
                "items": [],
                "learning_rules": [],
                "no_save_conversations": [],
            }
        principal = PrincipalScope(
            owner_id=svc.default_owner_id,
            workspace_id=self._memory_workspace_id,
            include_personal_scope=True,
        )
        settings = svc.get_settings(principal)
        req_kwargs: Dict[str, Any] = {"principal": principal, "limit": max(1, min(200, int(limit or 100)))}
        if context_kind:
            req_kwargs["context_kind"] = context_kind
        if lifecycle:
            req_kwargs["lifecycle"] = lifecycle
        page = svc.inspect(InspectRequest(**req_kwargs))
        items = [it.model_dump(mode="json") for it in page.items]
        q = (query or "").strip().lower()
        if q:
            items = [
                it
                for it in items
                if q in str(it.get("subject_name") or "").lower()
                or q in str(it.get("display_value") or "").lower()
                or q in str(it.get("predicate") or "").lower()
                or q in str(it.get("context_kind") or "").lower()
            ]
        if use_scope:
            items = [it for it in items if it.get("use_scope") == use_scope]
        rules = [
            r.model_dump(mode="json") if hasattr(r, "model_dump") else r
            for r in (getattr(page, "learning_rules", None) or [])
        ]
        return {
            "available": True,
            "owner_id": svc.default_owner_id,
            "workspace_id": self._memory_workspace_id,
            "settings": settings.model_dump(mode="json") if hasattr(settings, "model_dump") else {},
            "front_door": self._front_door_status_snapshot(),
            "count": len(items),
            "total_count": getattr(page, "total_count", len(items)),
            "items": items,
            "learning_rules": rules,
            "no_save_conversations": list(getattr(page, "no_save_conversations", None) or []),
        }

    def _front_door_status_snapshot(self) -> Dict[str, Any]:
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
        metrics_obj = getattr(svc, "metrics", None) if svc is not None else None
        return {
            "enabled": bool(enabled),
            "shadow": bool(shadow),
            "allow_drafts": bool(allow_drafts),
            "deterministic_fastpath": bool(fastpath),
            "calls_total": int(getattr(metrics_obj, "front_door_calls_total", 0) or 0),
            "model_calls_total": int(getattr(metrics_obj, "front_door_model_calls_total", 0) or 0),
            "fastpath_total": int(getattr(metrics_obj, "front_door_deterministic_fastpath_total", 0) or 0),
            "handoff_total": int(getattr(metrics_obj, "front_door_handoff_total", 0) or 0),
            "planner_calls_avoided": int(getattr(metrics_obj, "main_planner_calls_avoided", 0) or 0),
            "unsupported_claim_total": int(getattr(metrics_obj, "front_door_unsupported_claim_total", 0) or 0),
            "invalid_model_output_total": int(getattr(metrics_obj, "front_door_invalid_model_output_total", 0) or 0),
            "generation_mismatch_total": int(getattr(metrics_obj, "front_door_bundle_generation_mismatch_total", 0) or 0),
            "route_counts": dict(getattr(metrics_obj, "front_door_route_counts", {}) or {}),
            "last_decision": dict(self._last_front_door_status) if self._last_front_door_status else None,
        }

    def _memory_principal(self) -> PrincipalScope:
        svc = self._memory_service
        if svc is None:
            raise RuntimeError("Memory service is not available.")
        return PrincipalScope(
            owner_id=svc.default_owner_id,
            workspace_id=self._memory_workspace_id,
            include_personal_scope=True,
        )

    def memory_edit(self, memory_id: str, expected_revision: int, new_value_text: str) -> Dict[str, Any]:
        principal = self._memory_principal()
        receipt = self._memory_service.process_controls(
            ControlRequest(
                principal=principal,
                conversation_id="memory-ui",
                control_kind="edit",
                memory_id=memory_id,
                expected_revision=int(expected_revision),
                new_value_text=str(new_value_text),
            )
        )
        return receipt.model_dump(mode="json")

    def memory_forget(
        self,
        *,
        memory_id: Optional[str] = None,
        forget_all: bool = False,
        confirm_text: str = "",
    ) -> Dict[str, Any]:
        principal = self._memory_principal()
        if forget_all:
            if confirm_text.strip().upper() != "FORGET ALL":
                raise ValueError('Type "FORGET ALL" to confirm forgetting all memories.')
            receipt = self._memory_service.process_controls(
                ControlRequest(
                    principal=principal,
                    conversation_id="memory-ui",
                    control_kind="forget",
                    forget_selector=ProposedForget(
                        scope_kind="full_scope",
                        target_description="all memories",
                        explicit_broad_confirm=True,
                    ),
                )
            )
            return receipt.model_dump(mode="json")
        if not memory_id:
            raise ValueError("memory_id is required.")
        receipt = self._memory_service.process_controls(
            ControlRequest(
                principal=principal,
                conversation_id="memory-ui",
                control_kind="forget",
                memory_id=memory_id,
                forget_selector=ProposedForget(
                    scope_kind="item",
                    target_memory_ids=[memory_id],
                    target_description="selected memory item",
                ),
            )
        )
        return receipt.model_dump(mode="json")

    def memory_reveal(self, memory_id: str) -> Dict[str, Any]:
        principal = self._memory_principal()
        val = self._memory_service.reveal_contact(principal, memory_id)
        return {"memory_id": memory_id, "revealed_value": val}

    def memory_manage_rule(self, action: str, rule_text: str) -> Dict[str, Any]:
        principal = self._memory_principal()
        clean_text = str(rule_text or "").strip()
        if not clean_text:
            raise ValueError("Rule text is required.")
        is_add = action == "add"
        kind = "add_learning_rule" if is_add else "remove_learning_rule"
        receipt = self._memory_service.process_controls(
            ControlRequest(
                principal=principal,
                conversation_id="memory-ui",
                control_kind=kind,
                learning_rule=ProposedLearningRule(
                    action="create" if is_add else "remove",
                    rule_scope="topic",
                    target_selector_text=clean_text,
                ),
            )
        )
        return receipt.model_dump(mode="json")

    def memory_update_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        principal = self._memory_principal()
        allowed = {
            k: bool(patch[k])
            for k in ("memory_enabled", "capture_enabled", "retrieval_enabled", "include_personal_scope")
            if k in patch
        }
        updated = self._memory_service.update_settings(principal, MemorySettingsUpdate(**allowed))
        for field_key, ov_key in (
            ("front_door_enabled", "enabled"),
            ("front_door_shadow", "shadow"),
            ("front_door_allow_drafts", "allow_drafts"),
            ("front_door_fastpath", "fastpath"),
        ):
            if field_key in patch:
                self._front_door_overrides[ov_key] = bool(patch[field_key])
        return {
            "settings": updated.model_dump(mode="json"),
            "front_door": self._front_door_status_snapshot(),
        }

    def memory_set_chat_no_save(self, chat_id: str, no_save: bool) -> Dict[str, Any]:
        with self._lock:
            chat = self._chats.get(chat_id)
            if chat is None:
                raise KeyError(f"Chat '{chat_id}' not found.")
            chat["no_save"] = bool(no_save)
            self._save_chat_locked(chat)
            pub = self._public_chat(chat)
            self._broadcast_chat_updated_locked(pub)
        if no_save and self._memory_service is not None:
            try:
                principal = self._memory_principal()
                self._memory_service.process_controls(
                    ControlRequest(
                        principal=principal,
                        conversation_id=chat_id,
                        control_kind="no_save",
                    )
                )
            except Exception:
                pass
        return {"chat": pub}

    def export_all_data(self) -> Dict[str, Any]:
        return {
            "exported_at": time.time(),
            "chats": self.list_chats(),
            "tasks": self._task_store.list_tasks(filter_mode="all"),
            "calendar_events": self._calendar_service.list_events(),
            "memory": self.memory_snapshot(limit=200),
            "settings": self._settings_store.get(),
        }

    def dashboard_snapshot(self) -> Dict[str, Any]:
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        start_today = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat().replace("+00:00", "Z")
        end_today = (now.replace(hour=23, minute=59, second=59, microsecond=0) + timedelta(days=1)).isoformat().replace("+00:00", "Z")
        events = self._calendar_service.list_events(from_iso=start_today, to_iso=end_today)
        return {
            "today_events": events[:3],
            "tasks": self._task_store.dashboard_summary(),
            "recent_chats": self.list_chats()[:5],
            "memory": self.memory_snapshot(limit=20),
            "calendar_status": self._calendar_service.get_status(),
        }

    def resolve_chat_action(self, chat_id: str, action_id: str, decision: str) -> Dict[str, Any]:
        with self._lock:
            chat = self._chats.get(chat_id)
            if chat is None:
                raise KeyError(f"Chat '{chat_id}' not found.")
            target_action = None
            for msg in chat.get("messages", []):
                for act in msg.get("proposed_actions") or []:
                    if act.get("id") == action_id:
                        target_action = act
                        break
                if target_action is not None:
                    break
            if target_action is None:
                raise KeyError(f"Action '{action_id}' not found.")
            if decision == "dismiss":
                target_action["status"] = "dismissed"
                target_action["result_text"] = "Dismissed"
            else:
                kind = target_action.get("kind")
                payload = dict(target_action.get("payload") or {})
                if kind in {"create_task", "schedule_reminder"}:
                    payload.setdefault("source", "chat")
                    payload.setdefault("source_chat_id", chat_id)
                    created = self._task_store.create_task(payload)
                    target_action["status"] = "confirmed"
                    target_action["result_id"] = created["id"]
                    target_action["result_text"] = f"Created task: {created['title']}"
                elif kind == "add_to_calendar":
                    payload.setdefault("source_chat_id", chat_id)
                    ev = self._calendar_service.create_event(payload)
                    target_action["status"] = "confirmed"
                    target_action["result_id"] = ev["id"]
                    target_action["result_text"] = f"Added event: {ev['title']}"
                elif kind == "forget" and self._memory_service is not None:
                    res = self.memory_forget(memory_id=payload.get("memory_id"))
                    target_action["status"] = "confirmed"
                    target_action["result_text"] = res.get("reply_text") or "Memory forgotten."
                elif kind == "remember" and self._memory_service is not None:
                    from memory.models import CaptureRequest

                    principal = self._memory_principal()
                    self._memory_service.capture(
                        CaptureRequest(
                            principal=principal,
                            conversation_id=chat_id,
                            message_pos=len(chat.get("messages", [])),
                            source_text=str(payload.get("text") or target_action.get("title") or ""),
                        )
                    )
                    target_action["status"] = "confirmed"
                    target_action["result_text"] = "Saved to memory."
                else:
                    target_action["status"] = "confirmed"
                    target_action["result_text"] = "Confirmed"
            chat["updated_at"] = time.time()
            self._save_chat_locked(chat)
            pub = self._public_chat(chat)
            self._broadcast_chat_updated_locked(pub)
            return {"chat": pub, "action": target_action}

    def attach_tracers(self) -> None:
        if self._tracers_attached:
            return
        add_main_listener(self._on_trace_event, live_display=True)
        add_browser_listener(self._on_trace_event, live_display=True)
        add_desktop_listener(self._on_trace_event, live_display=True)
        self._tracers_attached = True

    def close(self) -> None:
        self._reminder_stop.set()
        if self._tracers_attached:
            remove_main_listener(self._on_trace_event)
            remove_browser_listener(self._on_trace_event)
            remove_desktop_listener(self._on_trace_event)
            self._tracers_attached = False
        with self._lock:
            if self._active_chat_id and self._active_chat_id in self._agents:
                agent = self._agents[self._active_chat_id]
                if hasattr(agent, "cancel"):
                    try:
                        agent.cancel()
                    except Exception:
                        pass
            self._hitl_reply = "Cancel"
            self._hitl_event.set()

    def _chat_file(self, chat_id: str) -> Path:
        return self._chats_dir / f"{chat_id}.json"

    def _chat_uploads_dir(self, chat_id: str) -> Path:
        return self._chats_dir / chat_id / "uploads"

    def _load_persisted_chats(self) -> None:
        with self._lock:
            for path in sorted(self._chats_dir.glob("*.json")):
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        continue
                    cid = str(raw.get("chat_id") or path.stem)
                    if not _is_valid_chat_id(cid):
                        continue
                    self._normalize_loaded_chat(raw, cid)
                    self._chats[cid] = raw
                except Exception:
                    continue

    def _normalize_loaded_chat(self, chat: Dict[str, Any], cid: str) -> None:
        chat["chat_id"] = cid
        chat.setdefault("title", "New Chat")
        chat.setdefault("created_at", time.time())
        chat.setdefault("updated_at", chat["created_at"])
        chat.setdefault("messages", [])
        chat["token_usage"] = _normalize_token_usage(chat.get("token_usage"))
        allowed: set[str] = set()

        for msg in chat["messages"]:
            for att in msg.get("attachments") or []:
                if isinstance(att, dict) and att.get("path"):
                    self._try_add_allowed(allowed, att["path"])
            for art in msg.get("artifacts") or []:
                if isinstance(art, dict) and art.get("path"):
                    self._try_add_allowed(allowed, art["path"])

        st = str(chat.get("status") or "IDLE")
        if st in {"RUNNING", "CANCELLING"}:
            chat["status"] = "CANCELLED"
            for msg in chat["messages"]:
                if msg.get("role") == "assistant" and msg.get("status") in {"RUNNING", "CANCELLING"}:
                    msg["status"] = "CANCELLED"
                    msg["kind"] = "cancelled"
                    if not msg.get("content"):
                        msg["content"] = "This task was interrupted when the app closed."
            if isinstance(chat.get("agent_state"), dict):
                chat["agent_state"]["status"] = "CANCELLED"
        elif st == "WAITING_FOR_HUMAN" and not chat.get("pending_hitl"):
            chat["status"] = "CANCELLED"

        if isinstance(chat.get("agent_state"), dict):
            for lock_key in ("gui_locked_by", "browser_locked_by", "desktop_locked_by"):
                chat["agent_state"][lock_key] = None
            chat["agent_state"]["active_browser_readers"] = []

        self._allowed_paths[cid] = allowed

    @staticmethod
    def _try_add_allowed(allowed: set[str], raw_path: str) -> None:
        try:
            allowed.add(str(Path(raw_path).resolve()))
        except OSError:
            pass

    def _save_chat_locked(self, chat: Dict[str, Any]) -> None:
        cid = chat["chat_id"]
        target = self._chat_file(cid)
        if chat.get("no_save"):
            if target.is_file():
                target.unlink(missing_ok=True)
            return
        msgs = chat.get("messages") or []
        if any(isinstance(m, dict) and m.get("ephemeral_no_save") for m in msgs):
            sanitized_msgs: List[Dict[str, Any]] = []
            redacted_count = 0
            for m in msgs:
                if isinstance(m, dict) and m.get("ephemeral_no_save"):
                    if m.get("role") == "user":
                        redacted_count += 1
                    sanitized_msgs.append(
                        {
                            "id": m.get("id"),
                            "role": m.get("role"),
                            "kind": m.get("kind", "text"),
                            "status": m.get("status", "COMPLETED"),
                            "content": "[Not saved per your privacy request]",
                            "attachments": [],
                            "steps": [],
                            "artifacts": [],
                            "hitl": None,
                            "duration_seconds": None,
                            "token_usage": None,
                            "created_at": m.get("created_at"),
                            "ephemeral_no_save": True,
                        }
                    )
                else:
                    sanitized_msgs.append(m)
            disk_chat = dict(chat)
            disk_chat["messages"] = sanitized_msgs
            disk_chat["token_usage"] = _empty_token_usage()
            if isinstance(disk_chat.get("agent_state"), dict) and redacted_count:
                disk_state = dict(disk_chat["agent_state"])
                hist = list(disk_state.get("chat_history") or [])
                if hist:
                    disk_state["chat_history"] = hist[:-redacted_count] if redacted_count < len(hist) else []
                disk_state["trace_path"] = None
                disk_chat["agent_state"] = disk_state
            _atomic_write_json(target, disk_chat)
            return
        _atomic_write_json(target, chat)

    @staticmethod
    def _public_chat(chat: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "chat_id": chat["chat_id"],
            "title": chat.get("title") or "New Chat",
            "created_at": chat.get("created_at"),
            "updated_at": chat.get("updated_at"),
            "status": chat.get("status") or "IDLE",
            "session_id": chat.get("session_id"),
            "pending_hitl": chat.get("pending_hitl"),
            "token_usage": _normalize_token_usage(chat.get("token_usage")),
            "front_door_status": chat.get("front_door_status"),
            "messages": list(chat.get("messages") or []),
        }

    @staticmethod
    def _chat_summary(chat: Dict[str, Any]) -> Dict[str, Any]:
        msgs = chat.get("messages") or []
        return {
            "chat_id": chat["chat_id"],
            "title": chat.get("title") or "New Chat",
            "created_at": chat.get("created_at"),
            "updated_at": chat.get("updated_at"),
            "status": chat.get("status") or "IDLE",
            "message_count": len(msgs),
            "has_pending_hitl": chat.get("pending_hitl") is not None,
            "token_usage": _normalize_token_usage(chat.get("token_usage")),
        }

    def list_chats(self) -> List[Dict[str, Any]]:
        with self._lock:
            items = [self._chat_summary(c) for c in self._chats.values()]
        items.sort(key=lambda item: float(item.get("updated_at") or 0.0), reverse=True)
        return items

    def get_chat(self, chat_id: str) -> Dict[str, Any]:
        with self._lock:
            chat = self._chats.get(chat_id)
            if chat is None:
                raise KeyError(f"Chat '{chat_id}' not found.")
            return self._public_chat(chat)

    def snapshot(self, chat_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            chats = self.list_chats()
            active_chat = None
            if chat_id and chat_id in self._chats:
                active_chat = self._public_chat(self._chats[chat_id])
            return {
                "chats": chats,
                "active_chat": active_chat,
                "running": self._running,
                "running_chat_id": self._active_chat_id,
                "token_usage": dict(self._active_turn_tokens),
                "front_door": self._front_door_status_snapshot(),
            }

    def create_chat(self, title: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            cid = f"chat_{uuid.uuid4().hex[:12]}"
            now = time.time()
            chat = {
                "chat_id": cid,
                "title": _derive_chat_title(title) if title else "New Chat",
                "created_at": now,
                "updated_at": now,
                "status": "IDLE",
                "session_id": None,
                "pending_hitl": None,
                "token_usage": _empty_token_usage(),
                "front_door_status": None,
                "messages": [],
                "agent_state": None,
            }
            self._chats[cid] = chat
            self._allowed_paths[cid] = set()
            self._save_chat_locked(chat)
            pub = self._public_chat(chat)
            self._broadcast_chat_updated_locked(pub)
            return pub

    def rename_chat(self, chat_id: str, title: str) -> Dict[str, Any]:
        clean = _derive_chat_title(title, max_len=80)
        if not title or not title.strip():
            raise ValueError("Chat title cannot be empty.")
        with self._lock:
            chat = self._chats.get(chat_id)
            if chat is None:
                raise KeyError(f"Chat '{chat_id}' not found.")
            chat["title"] = clean
            chat["updated_at"] = time.time()
            self._save_chat_locked(chat)
            pub = self._public_chat(chat)
            self._broadcast_chat_updated_locked(pub)
            return pub

    def delete_chat(self, chat_id: str) -> Dict[str, Any]:
        with self._lock:
            chat = self._chats.get(chat_id)
            if chat is None:
                raise KeyError(f"Chat '{chat_id}' not found.")
            if self._running and self._active_chat_id == chat_id:
                raise RuntimeError("Stop the active task before deleting this chat.")
            self._chats.pop(chat_id, None)
            self._agents.pop(chat_id, None)
            self._allowed_paths.pop(chat_id, None)
            chat_file = self._chat_file(chat_id)
            if chat_file.is_file():
                chat_file.unlink(missing_ok=True)
            upload_root = self._chats_dir / chat_id
            if upload_root.is_dir():
                shutil.rmtree(upload_root, ignore_errors=True)
            chats = self.list_chats()
            self._broadcast_locked({
                "type": "chat_deleted",
                "chat_id": chat_id,
                "chats": chats,
                "running": self._running,
                "running_chat_id": self._active_chat_id,
            })
            return {"deleted": True, "chat_id": chat_id, "chats": chats}

    def save_upload(self, chat_id: str, filename: str, raw_bytes: bytes) -> Dict[str, Any]:
        if len(raw_bytes) > _MAX_UPLOAD_BYTES:
            raise ValueError("Uploaded file exceeds 20 MB limit.")
        with self._lock:
            if chat_id not in self._chats:
                raise KeyError(f"Chat '{chat_id}' not found.")
            uploads_dir = self._chat_uploads_dir(chat_id)
            uploads_dir.mkdir(parents=True, exist_ok=True)
            safe_name = _safe_filename(filename, fallback="upload.bin")
            target = uploads_dir / safe_name
            if target.exists():
                stem = target.stem
                suffix = target.suffix
                idx = 1
                while (uploads_dir / f"{stem}_{idx}{suffix}").exists():
                    idx += 1
                target = uploads_dir / f"{stem}_{idx}{suffix}"
            target.write_bytes(raw_bytes)
            resolved = str(target.resolve())
            self._allowed_paths.setdefault(chat_id, set()).add(resolved)
            return {
                "name": target.name,
                "path": resolved,
                "size": len(raw_bytes),
                "is_image": target.suffix.lower() in _IMAGE_EXTENSIONS,
            }

    def send_message(
        self,
        chat_id: str,
        content: str,
        attachments: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        clean_text = (content or "").strip()
        clean_attachments = self._sanitize_attachments(chat_id, attachments or [])
        if not clean_text and not clean_attachments:
            raise ValueError("Message cannot be empty.")

        agent_prompt = clean_text or "Please review and help with the attached file(s)."
        if clean_attachments:
            lines = "\n".join(f"- {att['path']}" for att in clean_attachments)
            agent_prompt = f"{agent_prompt}\n\nAttached files:\n{lines}"

        with self._lock:
            chat = self._chats.get(chat_id)
            if chat is None:
                raise KeyError(f"Chat '{chat_id}' not found.")

            # Case 1: Active blocking HITL question in this exact chat -> answer in chat!
            if self._running and self._active_chat_id == chat_id and self._pending_hitl is not None:
                self._resolve_hitl_messages_locked(chat, clean_text or "Sent attachment")
                self._append_user_message_locked(chat, clean_text, clean_attachments)
                progress_msg = self._append_progress_message_locked(chat, phase_label="Continuing…")
                self._active_msg_id = progress_msg["id"]
                chat["pending_hitl"] = None
                chat["status"] = "RUNNING"
                chat["updated_at"] = time.time()
                self._save_chat_locked(chat)
                pub = self._public_chat(chat)
                self._broadcast_chat_updated_locked(pub)

                self._hitl_reply = agent_prompt
                self._hitl_event.set()
                return {"chat": pub, "mode": "hitl_reply"}

            # Case 2: Busy running a task in this or another chat
            if self._running:
                active_title = (self._chats.get(self._active_chat_id or "") or {}).get("title") or "another chat"
                raise RuntimeError(
                    f"Atlas is currently working in '{active_title}'. Please wait or stop it first."
                )

            # Case 3: Idle / completed / failed / cancelled / headless WAITING_FOR_HUMAN
            was_waiting_headless = chat.get("pending_hitl") is not None
            if was_waiting_headless:
                self._resolve_hitl_messages_locked(chat, clean_text or "Sent attachment")

            if (not chat.get("messages")) and (chat.get("title") or "New Chat") == "New Chat":
                title_seed = clean_text or (clean_attachments[0]["name"] if clean_attachments else "New Chat")
                chat["title"] = _derive_chat_title(title_seed)

            user_msg = self._append_user_message_locked(chat, clean_text, clean_attachments)
            progress_msg = self._append_progress_message_locked(
                chat,
                phase_label="Continuing…" if was_waiting_headless else "Understanding your request…",
            )

            agent = self._get_or_restore_agent_locked(chat)
            if hasattr(agent, "reset_cancel"):
                agent.reset_cancel()
            if hasattr(agent, "get_state"):
                try:
                    chat["session_id"] = agent.get_state().session_id
                except Exception:
                    pass

            self._running = True
            self._active_chat_id = chat_id
            self._active_msg_id = progress_msg["id"]
            self._active_user_msg_id = user_msg["id"]
            self._run_started_at = time.time()
            self._active_turn_tokens = _empty_token_usage()
            self._pending_hitl = None
            self._hitl_reply = None
            self._hitl_event.clear()

            chat["pending_hitl"] = None
            chat["status"] = "RUNNING"
            chat["updated_at"] = time.time()
            self._save_chat_locked(chat)
            pub = self._public_chat(chat)
            self._broadcast_chat_updated_locked(pub)

            thread = threading.Thread(
                target=self._run_worker,
                args=(chat_id, agent, agent_prompt),
                name=f"AtlasUserChat-{chat_id[:8]}",
                daemon=True,
            )
            self._run_thread = thread
            thread.start()
            return {"chat": pub, "mode": "started"}

    def stop_chat(self, chat_id: str) -> Dict[str, Any]:
        with self._lock:
            chat = self._chats.get(chat_id)
            if chat is None:
                raise KeyError(f"Chat '{chat_id}' not found.")
            if not self._running or self._active_chat_id != chat_id:
                raise RuntimeError("No task is currently running in this chat.")
            chat["status"] = "CANCELLING"
            chat["updated_at"] = time.time()
            agent = self._agents.get(chat_id)
            if agent is not None and hasattr(agent, "cancel"):
                agent.cancel()
            if self._pending_hitl is not None:
                self._resolve_hitl_messages_locked(chat, "Cancel")
                self._hitl_reply = "Cancel"
                self._hitl_event.set()
            pub = self._public_chat(chat)
            self._broadcast_chat_updated_locked(pub)
            return {"stopping": True, "chat": pub}

    def is_allowed_artifact(self, chat_id: str, path_str: str) -> Optional[Path]:
        if not path_str:
            return None
        try:
            target = Path(path_str).resolve()
        except OSError:
            return None
        if not target.is_file():
            return None

        with self._lock:
            allowed_set = self._allowed_paths.get(chat_id, set())
            if str(target) in allowed_set:
                return target
            for s in self._allowed_paths.values():
                if str(target) in s:
                    return target

        allowed_roots = [self._chats_dir, (ROOT_DIR / "data").resolve()]
        for root in allowed_roots:
            try:
                target.relative_to(root)
                if _is_plumbing_artifact("", str(target)):
                    return None
                return target
            except ValueError:
                continue
        return None

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=1000)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subscribers[:] = [sub for sub in self._subscribers if sub is not q]

    def _sanitize_attachments(self, chat_id: str, raw_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        clean: List[Dict[str, Any]] = []
        allowed = self._allowed_paths.get(chat_id, set())
        uploads_dir = self._chat_uploads_dir(chat_id).resolve()
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            raw_path = str(item.get("path") or "").strip()
            if not raw_path:
                continue
            try:
                resolved = Path(raw_path).resolve()
            except OSError:
                continue
            if not resolved.is_file():
                continue
            in_uploads = False
            try:
                resolved.relative_to(uploads_dir)
                in_uploads = True
            except ValueError:
                in_uploads = False
            if str(resolved) not in allowed and not in_uploads:
                continue
            clean.append(
                {
                    "name": str(item.get("name") or resolved.name),
                    "path": str(resolved),
                    "is_image": resolved.suffix.lower() in _IMAGE_EXTENSIONS,
                }
            )
        return clean

    def _bind_agent_memory_locked(self, agent: Any, chat: Dict[str, Any]) -> None:
        if self._memory_service is None:
            return
        st = getattr(agent, "_state", None)
        is_temp = bool(getattr(st, "temporary_session", False) or chat.get("no_save"))
        principal = PrincipalScope(
            owner_id=self._memory_service.default_owner_id,
            workspace_id=self._memory_workspace_id,
            temporary_session=is_temp,
            include_personal_scope=True,
        )
        if hasattr(agent, "set_memory_context"):
            if getattr(agent, "_memory_service", None) is None or getattr(st, "memory_service", None) is None:
                agent.set_memory_context(self._memory_service, principal)
            elif hasattr(agent, "set_memory_principal"):
                agent.set_memory_principal(principal)
        elif hasattr(agent, "set_memory_principal"):
            agent.set_memory_principal(principal)
        gw_ov = self._front_door_overrides.get("enabled")
        shadow_ov = self._front_door_overrides.get("shadow")
        drafts_ov = self._front_door_overrides.get("allow_drafts")
        fast_ov = self._front_door_overrides.get("fastpath")
        if (gw_ov is True or shadow_ov is True) and self._memory_service is not None:
            try:
                from memory.front_door import FrontDoor

                eff_shadow = (shadow_ov if shadow_ov is not None else False) or (gw_ov is False)
                agent._front_door = FrontDoor(
                    self._memory_service,
                    default_shadow_mode=eff_shadow if shadow_ov is not None or gw_ov is not True else None,
                    default_allow_drafts=drafts_ov,
                    default_deterministic_fastpath=fast_ov,
                )
                agent._front_door_explicitly_provided = True
            except Exception:
                pass
        elif gw_ov is False and shadow_ov is not True and getattr(agent, "_front_door_explicitly_provided", False):
            agent._front_door = None
            agent._front_door_explicitly_provided = False

    def _sync_retention_locked(
        self,
        chat: Dict[str, Any],
        agent: Any,
        assistant_msg: Optional[Dict[str, Any]],
    ) -> None:
        st = None
        if hasattr(agent, "get_state"):
            try:
                st = agent.get_state()
            except Exception:
                st = None
        if st is None:
            st = getattr(agent, "_state", None)
        if st is None:
            return
        temp_mode = bool(getattr(st, "temporary_session", False) or getattr(st, "retention_mode", "") == "temporary")
        ret_mode = str(getattr(st, "retention_mode", "normal") or "normal")
        conv_no_save = False
        sid = getattr(st, "session_id", None) or chat.get("session_id")
        if self._memory_service is not None and sid:
            try:
                with self._memory_service.store.read_connection() as con:
                    row = con.execute(
                        """
                        SELECT no_save FROM conversation_controls
                        WHERE owner_id = ? AND workspace_id = ? AND conversation_id = ?;
                        """,
                        (self._memory_service.default_owner_id, self._memory_workspace_id, sid),
                    ).fetchone()
                    if row and row["no_save"] == 1:
                        conv_no_save = True
            except Exception:
                pass
        if temp_mode or conv_no_save:
            chat["no_save"] = True
            chat["agent_state"] = None
        elif ret_mode == "no_save":
            user_msg = self._find_message_locked(chat, self._active_user_msg_id)
            if user_msg is not None:
                user_msg["ephemeral_no_save"] = True
            if assistant_msg is not None:
                assistant_msg["ephemeral_no_save"] = True

    def _get_or_restore_agent_locked(self, chat: Dict[str, Any]) -> Any:
        cid = chat["chat_id"]
        agent = self._agents.get(cid)
        if agent is None:
            agent = self._agent_factory(self._make_human_handler(cid))
            saved_state = chat.get("agent_state")
            if hasattr(agent, "_state") and isinstance(saved_state, dict):
                try:
                    restored = AgentState.model_validate(saved_state)
                    restored.gui_locked_by = None
                    restored.browser_locked_by = None
                    restored.active_browser_readers = []
                    restored.desktop_locked_by = None
                    if restored.status not in {
                        AgentStatus.IDLE,
                        AgentStatus.COMPLETED,
                        AgentStatus.FAILED,
                        AgentStatus.CANCELLED,
                        AgentStatus.WAITING_FOR_HUMAN,
                    }:
                        restored.status = AgentStatus.CANCELLED
                    agent._state = restored
                except Exception:
                    pass
            self._bind_agent_memory_locked(agent, chat)
            self._agents[cid] = agent
        else:
            self._bind_agent_memory_locked(agent, chat)
        return agent

    def _make_human_handler(self, chat_id: str) -> Callable[[HumanInterventionRequest], str]:
        def _handle(request: HumanInterventionRequest) -> str:
            req_data = _serialize_hitl(request)
            with self._lock:
                chat = self._chats.get(chat_id)
                if chat is None:
                    return "Cancel"
                self._hitl_event.clear()
                self._hitl_reply = None
                self._pending_hitl = req_data
                chat["pending_hitl"] = req_data
                chat["status"] = "WAITING_FOR_HUMAN"
                chat["updated_at"] = time.time()
                self._place_hitl_question_message_locked(chat, req_data)
                self._save_chat_locked(chat)
                pub = self._public_chat(chat)
                self._broadcast_chat_updated_locked(pub)

            self._hitl_event.wait()

            with self._lock:
                reply = self._hitl_reply or ""
                self._pending_hitl = None
                chat = self._chats.get(chat_id)
                if chat is not None:
                    chat["pending_hitl"] = None
                    if chat.get("status") not in {"CANCELLED", "CANCELLING"}:
                        chat["status"] = "RUNNING"
                    chat["updated_at"] = time.time()
                    self._save_chat_locked(chat)
                    self._broadcast_chat_updated_locked(self._public_chat(chat))
                return reply

        return _handle

    def _place_hitl_question_message_locked(self, chat: Dict[str, Any], req_data: Dict[str, Any]) -> None:
        msg = self._find_message_locked(chat, self._active_msg_id)
        if msg is not None and not (msg.get("steps") or []):
            # Reuse the empty live placeholder directly as the question bubble.
            msg["kind"] = "hitl_question"
            msg["status"] = "WAITING_FOR_HUMAN"
            msg["phase_label"] = ""
            msg["content"] = req_data["prompt"]
            msg["hitl"] = dict(req_data)
        else:
            if msg is not None:
                msg["kind"] = "progress_checkpoint"
                msg["status"] = "PAUSED"
                msg["phase_label"] = "Paused for your input"
            chat["messages"].append(
                {
                    "id": f"msg_{uuid.uuid4().hex[:10]}",
                    "role": "assistant",
                    "kind": "hitl_question",
                    "status": "WAITING_FOR_HUMAN",
                    "phase_label": "",
                    "content": req_data["prompt"],
                    "steps": [],
                    "artifacts": [],
                    "attachments": [],
                    "hitl": dict(req_data),
                    "duration_seconds": None,
                    "created_at": time.time(),
                }
            )
        self._active_msg_id = None

    @staticmethod
    def _resolve_hitl_messages_locked(chat: Dict[str, Any], reply_text: str) -> None:
        for msg in reversed(chat.get("messages") or []):
            hitl = msg.get("hitl")
            if msg.get("kind") == "hitl_question" and isinstance(hitl, dict) and not hitl.get("resolved"):
                hitl["resolved"] = True
                hitl["chosen_reply"] = reply_text
                msg["status"] = "COMPLETED"
                break

    @staticmethod
    def _append_user_message_locked(
        chat: Dict[str, Any],
        content: str,
        attachments: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        msg = {
            "id": f"msg_{uuid.uuid4().hex[:10]}",
            "role": "user",
            "kind": "text",
            "status": "COMPLETED",
            "content": content,
            "attachments": attachments,
            "steps": [],
            "artifacts": [],
            "hitl": None,
            "duration_seconds": None,
            "token_usage": _empty_token_usage(),
            "front_door": None,
            "created_at": time.time(),
        }
        chat["messages"].append(msg)
        return msg

    @staticmethod
    def _append_progress_message_locked(chat: Dict[str, Any], phase_label: str) -> Dict[str, Any]:
        msg = {
            "id": f"msg_{uuid.uuid4().hex[:10]}",
            "role": "assistant",
            "kind": "progress",
            "status": "RUNNING",
            "phase_label": phase_label,
            "content": "",
            "steps": [],
            "artifacts": [],
            "attachments": [],
            "hitl": None,
            "duration_seconds": None,
            "token_usage": _empty_token_usage(),
            "front_door": None,
            "created_at": time.time(),
        }
        chat["messages"].append(msg)
        return msg

    @staticmethod
    def _find_message_locked(chat: Dict[str, Any], msg_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not msg_id:
            return None
        for msg in reversed(chat.get("messages") or []):
            if msg.get("id") == msg_id:
                return msg
        return None

    def _run_worker(self, chat_id: str, agent: Any, prompt: str) -> None:
        try:
            result = agent.run(prompt)
            with self._lock:
                chat = self._chats.get(chat_id)
                if chat is None:
                    return
                raw_status = getattr(getattr(result, "status", None), "value", None) or str(
                    getattr(result, "status", "COMPLETED")
                )
                session_id = getattr(result, "session_id", None)
                if session_id:
                    chat["session_id"] = session_id

                if hasattr(result, "model_dump"):
                    dumped = result.model_dump(mode="json")
                else:
                    raw_hitl = getattr(result, "human_intervention", None)
                    hitl_dict = (
                        raw_hitl.model_dump(mode="json")
                        if hasattr(raw_hitl, "model_dump")
                        else (raw_hitl if isinstance(raw_hitl, dict) else None)
                    )
                    dumped = {
                        "status": raw_status,
                        "summary": str(getattr(result, "summary", result)),
                        "answer": str(getattr(result, "answer", "") or ""),
                        "errors": list(getattr(result, "errors", []) or []),
                        "artifacts": list(getattr(result, "artifacts", []) or []),
                        "human_intervention": hitl_dict,
                        "memory_receipts": list(getattr(result, "memory_receipts", []) or []),
                    }

                self._save_agent_state_locked(chat, agent)
                # Reconcile token_usage from MainTaskResult if live tracer didn't capture calls
                res_tu = dumped.get("token_usage") if isinstance(dumped.get("token_usage"), dict) else {}
                if res_tu:
                    msg_ref = self._find_message_locked(chat, self._active_msg_id)
                    cur_chat_tu = _normalize_token_usage(chat.get("token_usage"))
                    res_pt = int(res_tu.get("prompt_tokens") or 0)
                    res_ct = int(res_tu.get("completion_tokens") or 0)
                    res_cached = int(res_tu.get("cached_tokens") or 0)
                    res_tot = int(res_tu.get("total_tokens") or (res_pt + res_ct))
                    if res_tot > int(self._active_turn_tokens.get("total_tokens") or 0):
                        delta_pt = max(0, res_pt - int(self._active_turn_tokens.get("prompt_tokens") or 0))
                        delta_ct = max(0, res_ct - int(self._active_turn_tokens.get("completion_tokens") or 0))
                        delta_ca = max(0, res_cached - int(self._active_turn_tokens.get("cached_tokens") or 0))
                        delta_tot = max(0, res_tot - int(self._active_turn_tokens.get("total_tokens") or 0))
                        self._active_turn_tokens["prompt_tokens"] += delta_pt
                        self._active_turn_tokens["completion_tokens"] += delta_ct
                        self._active_turn_tokens["cached_tokens"] += delta_ca
                        self._active_turn_tokens["total_tokens"] += delta_tot
                        cur_chat_tu["prompt_tokens"] += delta_pt
                        cur_chat_tu["completion_tokens"] += delta_ct
                        cur_chat_tu["cached_tokens"] += delta_ca
                        cur_chat_tu["total_tokens"] += delta_tot
                        chat["token_usage"] = cur_chat_tu
                        if msg_ref is not None:
                            mtu = _normalize_token_usage(msg_ref.get("token_usage"))
                            mtu["prompt_tokens"] += delta_pt
                            mtu["completion_tokens"] += delta_ct
                            mtu["cached_tokens"] += delta_ca
                            mtu["total_tokens"] += delta_tot
                            msg_ref["token_usage"] = mtu

                if hasattr(agent, "get_state"):
                    try:
                        st_obj = agent.get_state()
                        gw_dec = getattr(st_obj, "front_door_decision", None)
                        if gw_dec is not None and not chat.get("front_door_status"):
                            gw_stat = _extract_front_door_status(gw_dec)
                            if gw_stat is not None:
                                chat["front_door_status"] = gw_stat
                                self._last_front_door_status = gw_stat
                                msg_ref2 = self._find_message_locked(chat, self._active_msg_id)
                                if msg_ref2 is not None and msg_ref2.get("front_door") is None:
                                    msg_ref2["front_door"] = gw_stat
                    except Exception:
                        pass

                active_assistant_msg = None
                if raw_status == "WAITING_FOR_HUMAN" and isinstance(dumped.get("human_intervention"), dict):
                    req_data = _serialize_hitl(dumped["human_intervention"])
                    summary_text = str(dumped.get("summary") or "").strip()
                    if summary_text.startswith("Task:"):
                        msg = self._find_message_locked(chat, self._active_msg_id)
                        if msg is not None:
                            msg["kind"] = "answer"
                            msg["status"] = "COMPLETED"
                            msg["phase_label"] = ""
                            msg["content"] = summary_text
                            self._active_msg_id = None
                    chat["status"] = "WAITING_FOR_HUMAN"
                    chat["pending_hitl"] = req_data
                    self._place_hitl_question_message_locked(chat, req_data)
                else:
                    deliverables = self._collect_user_artifacts_locked(chat_id, dumped, agent)
                    duration = round(max(0.0, time.time() - (self._run_started_at or time.time())), 1)
                    msg = self._find_message_locked(chat, self._active_msg_id)
                    if msg is None:
                        msg = self._append_progress_message_locked(chat, phase_label="")
                    active_assistant_msg = msg

                    msg["status"] = raw_status
                    msg["phase_label"] = ""
                    msg["duration_seconds"] = duration
                    msg["artifacts"] = deliverables

                    answer_text = str(dumped.get("answer") or "").strip()
                    summary_text = str(dumped.get("summary") or "").strip()
                    errors = [str(e) for e in (dumped.get("errors") or []) if str(e).strip()]

                    if raw_status == "CANCELLED":
                        msg["kind"] = "cancelled"
                        msg["content"] = "Stopped by user."
                    elif raw_status == "FAILED":
                        msg["kind"] = "error"
                        if answer_text:
                            msg["content"] = answer_text
                        elif errors:
                            msg["content"] = f"{summary_text or 'I ran into an issue while working on this.'}\n\nDetails: {errors[-1]}"
                        else:
                            msg["content"] = summary_text or "I couldn't complete that task."
                    else:
                        msg["kind"] = "answer"
                        msg["content"] = answer_text or summary_text or "Done."

                    receipts = dumped.get("memory_receipts") or []
                    if receipts:
                        msg["memory_receipts"] = receipts

                    chat["status"] = raw_status
                    chat["pending_hitl"] = None
                    self._active_msg_id = None

                self._sync_retention_locked(chat, agent, active_assistant_msg)
                if chat.get("no_save") and active_assistant_msg is not None:
                    active_assistant_msg.pop("memory_receipts", None)

                chat["updated_at"] = time.time()
                self._running = False
                self._active_chat_id = None
                self._active_user_msg_id = None
                self._pending_hitl = None
                self._save_chat_locked(chat)
                self._broadcast_chat_updated_locked(self._public_chat(chat))
        except RunCancelledError:
            self._finish_with_error_or_cancel(chat_id, agent, cancelled=True, message="Stopped by user.")
        except Exception as exc:
            self._finish_with_error_or_cancel(
                chat_id,
                agent,
                cancelled=False,
                message=f"Something went wrong: {exc}",
            )

    def _finish_with_error_or_cancel(
        self,
        chat_id: str,
        agent: Any,
        *,
        cancelled: bool,
        message: str,
    ) -> None:
        with self._lock:
            chat = self._chats.get(chat_id)
            if chat is None:
                self._running = False
                self._active_chat_id = None
                self._active_msg_id = None
                self._pending_hitl = None
                return
            self._save_agent_state_locked(chat, agent)
            status = "CANCELLED" if cancelled else "FAILED"
            duration = round(max(0.0, time.time() - (self._run_started_at or time.time())), 1)
            msg = self._find_message_locked(chat, self._active_msg_id)
            if msg is None:
                msg = self._append_progress_message_locked(chat, phase_label="")
            msg["status"] = status
            msg["kind"] = "cancelled" if cancelled else "error"
            msg["phase_label"] = ""
            msg["content"] = message
            msg["duration_seconds"] = duration
            chat["status"] = status
            chat["pending_hitl"] = None
            chat["updated_at"] = time.time()
            self._running = False
            self._active_chat_id = None
            self._active_msg_id = None
            self._active_user_msg_id = None
            self._pending_hitl = None
            self._save_chat_locked(chat)
            self._broadcast_chat_updated_locked(self._public_chat(chat))

    @staticmethod
    def _save_agent_state_locked(chat: Dict[str, Any], agent: Any) -> None:
        if hasattr(agent, "get_state"):
            try:
                st = agent.get_state()
                if hasattr(st, "model_dump"):
                    chat["agent_state"] = st.model_dump(mode="json")
                    chat["session_id"] = st.session_id
            except Exception:
                pass

    def _collect_user_artifacts_locked(
        self,
        chat_id: str,
        dumped: Dict[str, Any],
        agent: Any,
    ) -> List[Dict[str, Any]]:
        candidates: List[Tuple[str, str]] = []
        for art in dumped.get("artifacts") or []:
            if isinstance(art, dict) and art.get("path"):
                candidates.append((str(art.get("alias") or ""), str(art["path"])))
        if hasattr(agent, "get_state"):
            try:
                reg = getattr(agent.get_state(), "artifact_registry", None) or {}
                for alias, raw_path in reg.items():
                    if raw_path:
                        candidates.append((str(alias), str(raw_path)))
            except Exception:
                pass

        allowed = self._allowed_paths.setdefault(chat_id, set())
        seen_paths: set[str] = set()
        deliverables: List[Dict[str, Any]] = []
        for alias, raw_path in candidates:
            if _is_plumbing_artifact(alias, raw_path):
                continue
            try:
                resolved = Path(raw_path).resolve()
            except OSError:
                continue
            if not resolved.is_file():
                continue
            res_str = str(resolved)
            allowed.add(res_str)
            if res_str in seen_paths:
                continue
            seen_paths.add(res_str)
            ext = resolved.suffix.lower()
            deliverables.append(
                {
                    "name": resolved.name,
                    "path": res_str,
                    "ext": ext.lstrip(".").upper() or "FILE",
                    "size": resolved.stat().st_size,
                    "is_image": ext in _IMAGE_EXTENSIONS,
                }
            )
        return deliverables

    def _on_trace_event(self, source: str, record: Dict[str, Any]) -> None:
        if source not in {"MAIN", "BROWSER", "DESKTOP"}:
            return
        with self._lock:
            if not self._running or not self._active_chat_id:
                return
            chat = self._chats.get(self._active_chat_id)
            if chat is None:
                return
            rec_sid = record.get("session_id")
            if source == "MAIN" and chat.get("session_id") and rec_sid and rec_sid != chat.get("session_id"):
                return
            msg = self._find_message_locked(chat, self._active_msg_id)
            if msg is None:
                return

            phase = str(record.get("phase") or "")
            event = str(record.get("event") or "")
            data = record.get("data") or {}
            changed = False
            token_changed = False

            if phase == "LLM" and event == "response_received":
                usage = data.get("usage") or {}
                pt = max(0, int(usage.get("prompt_tokens") or 0))
                ct = max(0, int(usage.get("completion_tokens") or 0))
                cached = max(0, int(usage.get("cached_tokens") or 0))
                tot = max(0, int(usage.get("total_tokens") or (pt + ct)))

                self._active_turn_tokens["prompt_tokens"] += pt
                self._active_turn_tokens["completion_tokens"] += ct
                self._active_turn_tokens["cached_tokens"] += cached
                self._active_turn_tokens["total_tokens"] += tot
                self._active_turn_tokens["llm_calls"] += 1
                by_agent = self._active_turn_tokens.setdefault("by_agent", {})
                by_agent[source] = int(by_agent.get(source, 0)) + tot

                chat_tu = _normalize_token_usage(chat.get("token_usage"))
                chat_tu["prompt_tokens"] += pt
                chat_tu["completion_tokens"] += ct
                chat_tu["cached_tokens"] += cached
                chat_tu["total_tokens"] += tot
                chat_tu["llm_calls"] += 1
                c_by = chat_tu.setdefault("by_agent", {})
                c_by[source] = int(c_by.get(source, 0)) + tot
                chat["token_usage"] = chat_tu

                msg_tu = _normalize_token_usage(msg.get("token_usage"))
                msg_tu["prompt_tokens"] += pt
                msg_tu["completion_tokens"] += ct
                msg_tu["cached_tokens"] += cached
                msg_tu["total_tokens"] += tot
                msg_tu["llm_calls"] += 1
                m_by = msg_tu.setdefault("by_agent", {})
                m_by[source] = int(m_by.get(source, 0)) + tot
                msg["token_usage"] = msg_tu
                token_changed = True

            elif source == "MAIN" and phase == "FRONT_DOOR" and event == "front_door_evaluated":
                gw_tok = max(0, int(data.get("tokens_used") or 0))
                disp = str(data.get("disposition") or "")
                gw_stat = _extract_front_door_status(data, tokens_used=gw_tok)
                if gw_stat is not None:
                    self._last_front_door_status = gw_stat
                    chat["front_door_status"] = gw_stat
                    msg["front_door"] = gw_stat
                if gw_tok > 0:
                    self._active_turn_tokens["front_door_tokens"] += gw_tok
                    self._active_turn_tokens["total_tokens"] += gw_tok
                    if data.get("model_used"):
                        self._active_turn_tokens["llm_calls"] += 1
                    chat_tu = _normalize_token_usage(chat.get("token_usage"))
                    chat_tu["front_door_tokens"] += gw_tok
                    chat_tu["total_tokens"] += gw_tok
                    if data.get("model_used"):
                        chat_tu["llm_calls"] += 1
                    chat["token_usage"] = chat_tu
                    msg_tu = _normalize_token_usage(msg.get("token_usage"))
                    msg_tu["front_door_tokens"] += gw_tok
                    msg_tu["total_tokens"] += gw_tok
                    if data.get("model_used"):
                        msg_tu["llm_calls"] += 1
                    msg["token_usage"] = msg_tu
                    token_changed = True
                if disp == "respond":
                    self._active_turn_tokens["planner_avoided"] += 1
                    chat_tu = _normalize_token_usage(chat.get("token_usage"))
                    chat_tu["planner_avoided"] += 1
                    chat["token_usage"] = chat_tu
                    msg["phase_label"] = "Answered from saved memory"
                elif disp == "clarify":
                    msg["phase_label"] = "Clarifying memory request…"
                elif disp == "handoff":
                    msg["phase_label"] = "Planning task…"
                changed = True

            elif source == "MAIN" and phase == "PLANNING" and event in {"plan_created", "continuation_planned", "replanned"}:
                raw_steps = data.get("steps") or data.get("new_steps") or []
                existing = {s["id"]: s for s in (msg.get("steps") or []) if isinstance(s, dict) and s.get("id")}
                if event in {"plan_created", "replanned"}:
                    steps_list: List[Dict[str, Any]] = []
                    for s in raw_steps:
                        if isinstance(s, dict) and s.get("id"):
                            steps_list.append(
                                {
                                    "id": str(s["id"]),
                                    "description": str(s.get("description") or ""),
                                    "agent": _agent_label(str(s.get("agent_type") or "")),
                                    "status": str(s.get("status") or "PENDING"),
                                    "summary": str(s.get("result_summary") or ""),
                                }
                            )
                    msg["steps"] = steps_list
                else:
                    steps_list = list(msg.get("steps") or [])
                    for s in raw_steps:
                        if isinstance(s, dict) and s.get("id") and str(s["id"]) not in existing:
                            steps_list.append(
                                {
                                    "id": str(s["id"]),
                                    "description": str(s.get("description") or ""),
                                    "agent": _agent_label(str(s.get("agent_type") or "")),
                                    "status": str(s.get("status") or "PENDING"),
                                    "summary": str(s.get("result_summary") or ""),
                                }
                            )
                    msg["steps"] = steps_list
                if msg["steps"]:
                    msg["phase_label"] = f"Working on {len(msg['steps'])} step{'s' if len(msg['steps']) != 1 else ''}…"
                changed = True

            elif source == "MAIN" and phase in {"SCHEDULER", "WORKER"} and event in {"step_dispatched", "worker_started"}:
                sid = str(data.get("step_id") or "")
                desc = str(data.get("description") or "")
                agent_lbl = _agent_label(str(data.get("agent_type") or ""))
                if sid:
                    step_obj = self._upsert_step(msg, sid, desc, agent_lbl)
                    step_obj["status"] = "RUNNING"
                    msg["phase_label"] = f"{step_obj['agent']}: {step_obj['description']}"
                    changed = True

            elif source == "MAIN" and phase == "EVALUATION" and event == "step_evaluated":
                sid = str(data.get("step_id") or "")
                st = str(data.get("status") or "")
                if sid:
                    step_obj = self._upsert_step(msg, sid, "", _agent_label(str(data.get("agent_type") or "")))
                    if st:
                        step_obj["status"] = st
                    if data.get("summary"):
                        step_obj["summary"] = str(data["summary"])[:220]
                    changed = True

            elif source == "MAIN" and phase == "VERIFICATION" and event in {"objective_verified", "objective_rejected"}:
                msg["phase_label"] = "Finalizing response…"
                changed = True

            if token_changed:
                self._broadcast_locked(
                    {
                        "type": "token_usage",
                        "chat_id": chat["chat_id"],
                        "running": self._running,
                        "turn_tokens": dict(self._active_turn_tokens),
                        "chat_tokens": _normalize_token_usage(chat.get("token_usage")),
                        "front_door_status": chat.get("front_door_status"),
                    }
                )
            if changed:
                self._broadcast_chat_updated_locked(self._public_chat(chat))

    @staticmethod
    def _upsert_step(msg: Dict[str, Any], step_id: str, description: str, agent: str) -> Dict[str, Any]:
        steps = msg.setdefault("steps", [])
        for s in steps:
            if s.get("id") == step_id:
                if description and not s.get("description"):
                    s["description"] = description
                if agent and not s.get("agent"):
                    s["agent"] = agent
                return s
        obj = {
            "id": step_id,
            "description": description or f"Step {step_id}",
            "agent": agent or "Assistant",
            "status": "RUNNING",
            "summary": "",
        }
        steps.append(obj)
        return obj

    def _broadcast_chat_updated_locked(self, pub_chat: Dict[str, Any]) -> None:
        self._broadcast_locked(
            {
                "type": "chat_updated",
                "chat": pub_chat,
                "chats": self.list_chats(),
                "running": self._running,
                "running_chat_id": self._active_chat_id,
                "token_usage": dict(self._active_turn_tokens),
                "front_door": self._front_door_status_snapshot(),
            }
        )

    def _broadcast_locked(self, payload: Dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, default=str)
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


_STATIC_DIR = Path(__file__).resolve().parent / "static"
_SPA_ROUTES = {
    "/",
    "/index.html",
    "/home",
    "/chat",
    "/calendar",
    "/tasks",
    "/memory",
    "/settings",
    "/settings/profile",
    "/settings/integrations",
    "/settings/privacy",
    "/login",
    "/signup",
    "/privacy",
}


def _is_spa_route(path: str) -> bool:
    if path in _SPA_ROUTES:
        return True
    if re.fullmatch(r"/chat/[A-Za-z0-9_-]+", path):
        return True
    if re.fullmatch(r"/tasks/[A-Za-z0-9_-]+", path):
        return True
    return False


def _make_user_handler(manager: UserChatManager, *, boot_id: str = ""):
    class UserFrontendHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # pragma: no cover
            return

        def _send_bytes(
            self,
            status: int,
            content_type: str,
            raw: bytes,
            extra_headers: Optional[Dict[str, str]] = None,
            cookie_headers: Optional[List[Tuple[str, str]]] = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            if cookie_headers:
                for k, v in cookie_headers:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            self.close_connection = True

        def _send_json(
            self,
            status: int,
            body: Any,
            cookie_headers: Optional[List[Tuple[str, str]]] = None,
        ) -> None:
            raw = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", raw, cookie_headers=cookie_headers)

        def _send_redirect(
            self,
            location: str,
            cookie_headers: Optional[List[Tuple[str, str]]] = None,
        ) -> None:
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            if cookie_headers:
                for k, v in cookie_headers:
                    self.send_header(k, v)
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.close_connection = True

        def _base_url(self) -> str:
            host = self.headers.get("Host") or "127.0.0.1:8766"
            proto = self.headers.get("X-Forwarded-Proto") or "http"
            return f"{proto}://{host}"

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return b""
            if length > _MAX_UPLOAD_BYTES + 8 * 1024 * 1024:
                raise ValueError("Request body too large.")
            return self.rfile.read(length)

        def _read_json(self) -> Dict[str, Any]:
            raw = self._read_body().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return parsed if isinstance(parsed, dict) else {}

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path.startswith("/static/"):
                rel = unquote(path[len("/static/"):]).lstrip("/")
                target = (_STATIC_DIR / rel).resolve()
                try:
                    target.relative_to(_STATIC_DIR.resolve())
                except ValueError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return
                if not target.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return
                mime, _ = mimetypes.guess_type(str(target))
                self._send_bytes(HTTPStatus.OK, mime or "application/octet-stream", target.read_bytes())
                return

            if _is_spa_route(path):
                index_file = _STATIC_DIR / "index.html"
                if index_file.is_file():
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", index_file.read_bytes())
                else:
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", _USER_FRONTEND_HTML.encode("utf-8"))
                return

            if path == "/auth/callback":
                qs = parse_qs(parsed.query)
                err = (qs.get("error") or [""])[0]
                code = (qs.get("code") or [""])[0]
                state = (qs.get("state") or [""])[0]
                if err:
                    self._send_redirect(f"/login?error={quote(err)}")
                    return
                entry = manager.auth_service.consume_oauth_state(state)
                if not entry or not code:
                    self._send_redirect("/login?error=invalid_state")
                    return
                purpose = entry.get("purpose")
                redirect_uri = (entry.get("extra") or {}).get("redirect_uri") or f"{self._base_url()}/auth/callback"
                try:
                    if purpose == "calendar":
                        manager.calendar_service.complete_connect(code, redirect_uri)
                        self._send_redirect("/settings/integrations?connected=1")
                    else:
                        _, cookies = manager.auth_service.complete_google_login(code, redirect_uri)
                        self._send_redirect("/", cookie_headers=cookies)
                except Exception as exc:
                    dest = "/settings/integrations" if purpose == "calendar" else "/login"
                    self._send_redirect(f"{dest}?error={quote(str(exc))}")
                return

            if path == "/api/auth/session":
                sess = manager.auth_service.get_session(self.headers.get("Cookie"))
                self._send_json(HTTPStatus.OK, sess)
                return

            if path == "/api/dashboard":
                self._send_json(HTTPStatus.OK, manager.dashboard_snapshot())
                return

            if path == "/api/state":
                qs = parse_qs(parsed.query)
                cid = (qs.get("chat_id") or [""])[0] or None
                snap = manager.snapshot(cid)
                snap["boot_id"] = boot_id
                snap["session"] = manager.auth_service.get_session(self.headers.get("Cookie"))
                snap["settings"] = manager.settings_store.get()
                self._send_json(HTTPStatus.OK, snap)
                return

            if path == "/api/chats":
                self._send_json(HTTPStatus.OK, {"chats": manager.list_chats()})
                return

            if path == "/api/tasks":
                qs = parse_qs(parsed.query)
                flt = (qs.get("filter") or ["all"])[0]
                sort_by = (qs.get("sort") or ["due_at"])[0]
                q = (qs.get("q") or [""])[0]
                self._send_json(
                    HTTPStatus.OK,
                    {"tasks": manager.task_store.list_tasks(filter_mode=flt, sort_by=sort_by, query=q)},
                )
                return

            task_match = re.fullmatch(r"/api/tasks/([A-Za-z0-9_-]+)", path)
            if task_match:
                try:
                    self._send_json(HTTPStatus.OK, {"task": manager.task_store.get_task(task_match.group(1))})
                except KeyError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return

            if path == "/api/integrations/google/status":
                self._send_json(HTTPStatus.OK, manager.calendar_service.get_status())
                return

            if path == "/api/calendar/calendars":
                self._send_json(HTTPStatus.OK, {"calendars": manager.calendar_service.list_calendars()})
                return

            if path == "/api/calendar/events":
                qs = parse_qs(parsed.query)
                from_iso = (qs.get("from") or [""])[0] or None
                to_iso = (qs.get("to") or [""])[0] or None
                cal_id = (qs.get("calendar_id") or [""])[0] or None
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "events": manager.calendar_service.list_events(
                            from_iso=from_iso, to_iso=to_iso, calendar_id=cal_id
                        ),
                        "status": manager.calendar_service.get_status(),
                    },
                )
                return

            if path == "/api/memory":
                qs = parse_qs(parsed.query)
                q = (qs.get("q") or [""])[0]
                ck = (qs.get("context_kind") or [""])[0] or None
                lc = (qs.get("lifecycle") or [""])[0] or None
                us = (qs.get("use_scope") or [""])[0] or None
                lim = int((qs.get("limit") or ["100"])[0] or 100)
                self._send_json(
                    HTTPStatus.OK,
                    manager.memory_snapshot(query=q, context_kind=ck, lifecycle=lc, use_scope=us, limit=lim),
                )
                return

            if path == "/api/memory/export":
                data = manager.export_all_data()
                raw = json.dumps(data, ensure_ascii=False, indent=2, default=str).encode("utf-8")
                self._send_bytes(
                    HTTPStatus.OK,
                    "application/json; charset=utf-8",
                    raw,
                    extra_headers={"Content-Disposition": 'attachment; filename="atlas-export.json"'},
                )
                return

            if path == "/api/settings":
                self._send_json(HTTPStatus.OK, {"settings": manager.settings_store.get()})
                return

            chat_match = re.fullmatch(r"/api/chats/([A-Za-z0-9_-]+)", path)
            if chat_match:
                cid = chat_match.group(1)
                try:
                    self._send_json(HTTPStatus.OK, {"chat": manager.get_chat(cid)})
                except KeyError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return

            if path == "/api/artifact":
                qs = parse_qs(parsed.query)
                cid = (qs.get("chat_id") or [""])[0]
                req_path = (qs.get("path") or [""])[0]
                download = (qs.get("download") or ["0"])[0] == "1"
                file_path = manager.is_allowed_artifact(cid, req_path)
                if file_path is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "File not accessible"})
                    return
                mime, _ = mimetypes.guess_type(str(file_path))
                headers: Dict[str, str] = {}
                if download:
                    headers["Content-Disposition"] = f'attachment; filename="{_safe_filename(file_path.name)}"'
                self._send_bytes(HTTPStatus.OK, mime or "application/octet-stream", file_path.read_bytes(), headers)
                return

            if path == "/api/events":
                qs = parse_qs(parsed.query)
                cid = (qs.get("chat_id") or [""])[0] or None
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()

                sub_q = manager.subscribe()
                try:
                    init_snap = manager.snapshot(cid)
                    init_msg = json.dumps(
                        {
                            "type": "init",
                            "chats": init_snap["chats"],
                            "active_chat": init_snap["active_chat"],
                            "running": init_snap["running"],
                            "running_chat_id": init_snap["running_chat_id"],
                            "token_usage": init_snap.get("token_usage") or _empty_token_usage(),
                            "front_door": init_snap.get("front_door"),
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

        def do_PATCH(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()

                chat_match = re.fullmatch(r"/api/chats/([A-Za-z0-9_-]+)", path)
                if chat_match:
                    chat = manager.rename_chat(chat_match.group(1), str(body.get("title") or ""))
                    self._send_json(HTTPStatus.OK, {"chat": chat})
                    return

                if path == "/api/auth/profile":
                    out = manager.auth_service.update_profile(body)
                    self._send_json(HTTPStatus.OK, out)
                    return

                task_match = re.fullmatch(r"/api/tasks/([A-Za-z0-9_-]+)", path)
                if task_match:
                    task = manager.task_store.update_task(task_match.group(1), body)
                    self._send_json(HTTPStatus.OK, {"task": task})
                    return

                cal_match = re.fullmatch(r"/api/calendar/calendars/([^/]+)", path)
                if cal_match:
                    cal = manager.calendar_service.set_calendar_selected(
                        unquote(cal_match.group(1)), bool(body.get("selected", True))
                    )
                    self._send_json(HTTPStatus.OK, {"calendar": cal})
                    return

                ev_match = re.fullmatch(r"/api/calendar/events/([A-Za-z0-9_.-]+)", path)
                if ev_match:
                    ev = manager.calendar_service.update_event(ev_match.group(1), body)
                    self._send_json(HTTPStatus.OK, {"event": ev})
                    return

                if path == "/api/settings":
                    updated = manager.settings_store.update(body)
                    self._send_json(HTTPStatus.OK, {"settings": updated})
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            except KeyError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except RuntimeError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        def do_DELETE(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                chat_match = re.fullmatch(r"/api/chats/([A-Za-z0-9_-]+)", path)
                if chat_match:
                    out = manager.delete_chat(chat_match.group(1))
                    self._send_json(HTTPStatus.OK, out)
                    return

                task_match = re.fullmatch(r"/api/tasks/([A-Za-z0-9_-]+)", path)
                if task_match:
                    out = manager.task_store.delete_task(task_match.group(1))
                    self._send_json(HTTPStatus.OK, out)
                    return

                ev_match = re.fullmatch(r"/api/calendar/events/([A-Za-z0-9_.-]+)", path)
                if ev_match:
                    out = manager.calendar_service.delete_event(ev_match.group(1))
                    self._send_json(HTTPStatus.OK, out)
                    return

                if path == "/api/auth/account":
                    out, cookies = manager.auth_service.reset_account()
                    self._send_json(HTTPStatus.OK, out, cookie_headers=cookies)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            except KeyError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except RuntimeError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                if path == "/api/auth/login":
                    body = self._read_json()
                    out, cookies = manager.auth_service.login_local(
                        email=body.get("email"),
                        display_name=body.get("display_name"),
                        timezone_name=body.get("timezone"),
                        first_run=bool(body.get("first_run", False)),
                    )
                    self._send_json(HTTPStatus.OK, out, cookie_headers=cookies)
                    return

                if path == "/api/auth/google":
                    redirect_uri = f"{self._base_url()}/auth/callback"
                    auth_url = manager.auth_service.build_google_login_url(redirect_uri)
                    self._send_json(HTTPStatus.OK, {"auth_url": auth_url})
                    return

                if path == "/api/auth/logout":
                    out, cookies = manager.auth_service.logout(self.headers.get("Cookie"))
                    self._send_json(HTTPStatus.OK, out, cookie_headers=cookies)
                    return

                if path == "/api/integrations/google/connect":
                    body = self._read_json()
                    redirect_uri = f"{self._base_url()}/auth/callback"
                    auth_url = manager.calendar_service.build_connect_url(
                        redirect_uri, write_access=bool(body.get("write_access", True))
                    )
                    self._send_json(HTTPStatus.OK, {"auth_url": auth_url})
                    return

                if path == "/api/integrations/google/disconnect":
                    status = manager.calendar_service.disconnect()
                    self._send_json(HTTPStatus.OK, status)
                    return

                if path == "/api/calendar/events":
                    body = self._read_json()
                    ev = manager.calendar_service.create_event(body)
                    self._send_json(HTTPStatus.OK, {"event": ev})
                    return

                if path == "/api/calendar/sync":
                    body = self._read_json()
                    res = manager.calendar_service.sync_now(
                        from_iso=body.get("from"), to_iso=body.get("to")
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/tasks":
                    body = self._read_json()
                    task = manager.task_store.create_task(body)
                    self._send_json(HTTPStatus.OK, {"task": task})
                    return

                task_complete_match = re.fullmatch(r"/api/tasks/([A-Za-z0-9_-]+)/complete", path)
                if task_complete_match:
                    body = self._read_json()
                    task = manager.task_store.complete_task(
                        task_complete_match.group(1), bool(body.get("completed", True))
                    )
                    self._send_json(HTTPStatus.OK, {"task": task})
                    return

                task_snooze_match = re.fullmatch(r"/api/tasks/([A-Za-z0-9_-]+)/snooze", path)
                if task_snooze_match:
                    body = self._read_json()
                    task = manager.task_store.snooze_task(
                        task_snooze_match.group(1),
                        minutes=int(body.get("minutes") or 30),
                        until_iso=body.get("until"),
                    )
                    self._send_json(HTTPStatus.OK, {"task": task})
                    return

                task_retry_match = re.fullmatch(r"/api/tasks/([A-Za-z0-9_-]+)/retry-reminder", path)
                if task_retry_match:
                    task = manager.task_store.retry_reminder(task_retry_match.group(1))
                    self._send_json(HTTPStatus.OK, {"task": task})
                    return

                if path == "/api/memory/edit":
                    body = self._read_json()
                    out = manager.memory_edit(
                        str(body.get("memory_id") or ""),
                        int(body.get("expected_revision") or 0),
                        str(body.get("new_value_text") or ""),
                    )
                    self._send_json(HTTPStatus.OK, out)
                    return

                if path == "/api/memory/forget":
                    body = self._read_json()
                    out = manager.memory_forget(
                        memory_id=body.get("memory_id"),
                        forget_all=bool(body.get("forget_all", False)),
                        confirm_text=str(body.get("confirm_text") or ""),
                    )
                    self._send_json(HTTPStatus.OK, out)
                    return

                if path == "/api/memory/reveal":
                    body = self._read_json()
                    out = manager.memory_reveal(str(body.get("memory_id") or ""))
                    self._send_json(HTTPStatus.OK, out)
                    return

                if path == "/api/memory/rules":
                    body = self._read_json()
                    out = manager.memory_manage_rule(
                        str(body.get("action") or "add"),
                        str(body.get("rule_text") or ""),
                    )
                    self._send_json(HTTPStatus.OK, out)
                    return

                if path == "/api/memory/settings":
                    body = self._read_json()
                    out = manager.memory_update_settings(body)
                    self._send_json(HTTPStatus.OK, out)
                    return

                if path == "/api/memory/no-save":
                    body = self._read_json()
                    out = manager.memory_set_chat_no_save(
                        str(body.get("chat_id") or ""),
                        bool(body.get("no_save", True)),
                    )
                    self._send_json(HTTPStatus.OK, out)
                    return

                if path == "/api/chats":
                    body = self._read_json()
                    chat = manager.create_chat(title=body.get("title"))
                    self._send_json(HTTPStatus.OK, {"chat": chat})
                    return

                action_match = re.fullmatch(r"/api/chats/([A-Za-z0-9_-]+)/actions", path)
                if action_match:
                    body = self._read_json()
                    out = manager.resolve_chat_action(
                        action_match.group(1),
                        str(body.get("action_id") or ""),
                        str(body.get("decision") or "confirm"),
                    )
                    self._send_json(HTTPStatus.OK, out)
                    return

                msg_match = re.fullmatch(r"/api/chats/([A-Za-z0-9_-]+)/messages", path)
                if msg_match:
                    cid = msg_match.group(1)
                    body = self._read_json()
                    content = str(body.get("content") or "")
                    atts = body.get("attachments") if isinstance(body.get("attachments"), list) else None
                    if cid == "new":
                        if not content.strip() and not atts:
                            raise ValueError("Message cannot be empty.")
                        cid = manager.create_chat()["chat_id"]
                    out = manager.send_message(cid, content, attachments=atts)
                    self._send_json(HTTPStatus.OK, out)
                    return

                stop_match = re.fullmatch(r"/api/chats/([A-Za-z0-9_-]+)/stop", path)
                if stop_match:
                    out = manager.stop_chat(stop_match.group(1))
                    self._send_json(HTTPStatus.OK, out)
                    return

                rename_match = re.fullmatch(r"/api/chats/([A-Za-z0-9_-]+)/rename", path)
                if rename_match:
                    body = self._read_json()
                    chat = manager.rename_chat(rename_match.group(1), str(body.get("title") or ""))
                    self._send_json(HTTPStatus.OK, {"chat": chat})
                    return

                del_match = re.fullmatch(r"/api/chats/([A-Za-z0-9_-]+)/delete", path)
                if del_match:
                    out = manager.delete_chat(del_match.group(1))
                    self._send_json(HTTPStatus.OK, out)
                    return

                upload_match = re.fullmatch(r"/api/chats/([A-Za-z0-9_-]+)/upload", path)
                if upload_match:
                    cid = upload_match.group(1)
                    if cid == "new":
                        cid = manager.create_chat()["chat_id"]
                    ctype = (self.headers.get("Content-Type") or "").lower()
                    if "application/json" in ctype:
                        body = self._read_json()
                        filename = str(body.get("filename") or "upload.bin")
                        b64 = str(body.get("content_base64") or "")
                        raw_bytes = base64.b64decode(b64, validate=True)
                    else:
                        qs = parse_qs(parsed.query)
                        filename = unquote((qs.get("filename") or [self.headers.get("X-Filename") or "upload.bin"])[0])
                        raw_bytes = self._read_body()
                    saved = manager.save_upload(cid, filename, raw_bytes)
                    saved["chat_id"] = cid
                    self._send_json(HTTPStatus.OK, saved)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            except KeyError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except RuntimeError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    return UserFrontendHandler


class AtlasUserServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_user_server(
    host: str = "127.0.0.1",
    port: int = 8766,
    manager: Optional[UserChatManager] = None,
    boot_id: Optional[str] = None,
) -> Tuple[AtlasUserServer, UserChatManager]:
    chat_manager = manager or UserChatManager()
    server_boot_id = boot_id or uuid.uuid4().hex[:12]
    handler = _make_user_handler(chat_manager, boot_id=server_boot_id)
    server = AtlasUserServer((host, port), handler)
    server.boot_id = server_boot_id  # type: ignore[attr-defined]
    return server, chat_manager


def serve_user_frontend(
    host: str = "127.0.0.1",
    port: int = 8766,
    open_browser: bool = True,
) -> None:
    server, manager = create_user_server(host=host, port=port)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}/"
    print(f"Atlas Assistant running at: {url}")
    print("Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Atlas Assistant...")
    finally:
        server.shutdown()
        server.server_close()
        manager.close()


_USER_FRONTEND_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Atlas</title>
<style>
  :root {
    --bg: #f8f9fb;
    --sidebar: #f0f2f6;
    --surface: #ffffff;
    --surface-2: #f3f5f9;
    --border: #e2e6ee;
    --border-strong: #cfd6e4;
    --text: #141821;
    --text-2: #4b5565;
    --muted: #6c7789;
    --accent: #2563eb;
    --accent-hover: #1d4ed8;
    --accent-soft: rgba(37, 99, 235, 0.1);
    --user-bubble: #2563eb;
    --user-text: #ffffff;
    --ok: #059669;
    --ok-soft: rgba(5, 150, 105, 0.11);
    --warn: #d97706;
    --warn-soft: rgba(217, 119, 6, 0.12);
    --err: #dc2626;
    --err-soft: rgba(220, 38, 38, 0.1);
    --code-bg: #111827;
    --code-text: #e5e7eb;
    --shadow: 0 4px 20px rgba(16, 24, 40, 0.06);
    --sans: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  }

  [data-theme="dark"] {
    --bg: #111318;
    --sidebar: #161920;
    --surface: #1b1f28;
    --surface-2: #222734;
    --border: #2b3140;
    --border-strong: #3b4358;
    --text: #eef1f6;
    --text-2: #c2c9d6;
    --muted: #8b95a7;
    --accent: #3b82f6;
    --accent-hover: #60a5fa;
    --accent-soft: rgba(59, 130, 246, 0.15);
    --user-bubble: #2563eb;
    --user-text: #ffffff;
    --ok: #34d399;
    --ok-soft: rgba(52, 211, 153, 0.14);
    --warn: #fbbf24;
    --warn-soft: rgba(251, 191, 36, 0.13);
    --err: #f87171;
    --err-soft: rgba(248, 113, 113, 0.14);
    --code-bg: #0c0e13;
    --code-text: #e2e8f0;
    --shadow: 0 8px 28px rgba(0, 0, 0, 0.35);
  }

  * { box-sizing: border-box; }
  html, body {
    height: 100%;
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 14px;
    line-height: 1.55;
    -webkit-font-smoothing: antialiased;
  }

  .app {
    display: flex;
    height: 100vh;
    width: 100vw;
    overflow: hidden;
  }

  /* Sidebar */
  .sidebar {
    width: 272px;
    flex-shrink: 0;
    background: var(--sidebar);
    border-right: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    transition: width 0.2s ease, transform 0.2s ease;
    z-index: 30;
  }
  .sidebar.collapsed {
    width: 0;
    border-right: none;
    overflow: hidden;
  }
  .sidebar-top {
    padding: 14px 12px 10px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .brand-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 2px 4px;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 9px;
    font-weight: 700;
    font-size: 15px;
    letter-spacing: -0.01em;
  }
  .brand-mark {
    width: 28px;
    height: 28px;
    border-radius: 8px;
    background: linear-gradient(135deg, #2563eb, #0ea5e9);
    color: #fff;
    display: grid;
    place-items: center;
    font-weight: 800;
    font-size: 14px;
    box-shadow: 0 2px 8px rgba(37, 99, 235, 0.28);
  }
  .icon-btn {
    border: none;
    background: transparent;
    color: var(--muted);
    width: 32px;
    height: 32px;
    border-radius: 8px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    transition: background 0.14s, color 0.14s;
  }
  .icon-btn:hover { background: var(--surface-2); color: var(--text); }

  .new-chat-btn {
    width: 100%;
    padding: 9px 12px;
    border-radius: 10px;
    border: 1px solid var(--border-strong);
    background: var(--surface);
    color: var(--text);
    font-family: var(--sans);
    font-size: 13px;
    font-weight: 600;
    display: flex;
    align-items: center;
    gap: 8px;
    cursor: pointer;
    transition: border-color 0.14s, background 0.14s, transform 0.08s;
  }
  .new-chat-btn:hover { border-color: var(--accent); background: var(--surface-2); }
  .new-chat-btn:active { transform: scale(0.99); }

  .search-wrap {
    position: relative;
  }
  .search-input {
    width: 100%;
    padding: 7px 10px 7px 30px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text);
    font-family: var(--sans);
    font-size: 12.5px;
    outline: none;
  }
  .search-input:focus { border-color: var(--accent); }
  .search-icon {
    position: absolute;
    left: 9px;
    top: 50%;
    transform: translateY(-50%);
    color: var(--muted);
    pointer-events: none;
  }

  .chat-list {
    flex: 1;
    overflow-y: auto;
    padding: 4px 8px 12px;
    display: flex;
    flex-direction: column;
    gap: 2px;
  }
  .group-label {
    font-size: 11px;
    font-weight: 600;
    color: var(--muted);
    padding: 10px 8px 4px;
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }
  .chat-item {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 8px 9px;
    border-radius: 9px;
    cursor: pointer;
    color: var(--text-2);
    position: relative;
    transition: background 0.12s, color 0.12s;
  }
  .chat-item:hover { background: var(--surface-2); color: var(--text); }
  .chat-item.active {
    background: var(--surface);
    color: var(--text);
    font-weight: 600;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.05);
  }
  .chat-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    flex-shrink: 0;
    display: none;
  }
  .chat-dot.RUNNING, .chat-dot.CANCELLING {
    display: block;
    background: var(--accent);
    animation: pulse 1.2s infinite;
  }
  .chat-dot.WAITING_FOR_HUMAN {
    display: block;
    background: var(--warn);
    animation: pulse 1.4s infinite;
  }
  .chat-title-text {
    flex: 1;
    min-width: 0;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    font-size: 13px;
  }
  .chat-actions {
    display: none;
    align-items: center;
    gap: 2px;
    flex-shrink: 0;
  }
  .chat-item:hover .chat-actions,
  .chat-item.editing .chat-actions { display: flex; }
  .mini-btn {
    border: none;
    background: transparent;
    color: var(--muted);
    width: 24px;
    height: 24px;
    border-radius: 6px;
    display: grid;
    place-items: center;
    cursor: pointer;
  }
  .mini-btn:hover { background: var(--border); color: var(--text); }
  .mini-btn.danger:hover { color: var(--err); }
  .rename-input {
    flex: 1;
    min-width: 0;
    border: 1px solid var(--accent);
    border-radius: 6px;
    padding: 2px 6px;
    font-size: 12.5px;
    font-family: var(--sans);
    background: var(--surface);
    color: var(--text);
    outline: none;
  }

  .sidebar-footer {
    padding: 10px 12px;
    border-top: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    font-size: 12px;
    color: var(--muted);
  }
  .conn-pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  .conn-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--ok);
  }
  .conn-dot.offline { background: var(--warn); }

  /* Main Chat Column */
  .main {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    height: 100%;
    position: relative;
  }
  .topbar {
    height: 54px;
    flex-shrink: 0;
    padding: 0 16px;
    border-bottom: 1px solid var(--border);
    background: var(--bg);
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .topbar-title {
    font-weight: 600;
    font-size: 14px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .status-pill {
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 11.5px;
    font-weight: 600;
    display: none;
    align-items: center;
    gap: 6px;
    flex-shrink: 0;
  }
  .status-pill.RUNNING, .status-pill.CANCELLING {
    display: inline-flex;
    background: var(--accent-soft);
    color: var(--accent);
  }
  .status-pill.WAITING_FOR_HUMAN {
    display: inline-flex;
    background: var(--warn-soft);
    color: var(--warn);
  }
  .topbar-right {
    margin-left: auto;
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .ghost-btn {
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text-2);
    border-radius: 8px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  .ghost-btn:hover { border-color: var(--border-strong); color: var(--text); }

  /* Messages Area */
  .messages-scroll {
    flex: 1;
    overflow-y: auto;
    padding: 24px 16px 18px;
  }
  .messages-inner {
    max-width: 780px;
    margin: 0 auto;
    display: flex;
    flex-direction: column;
    gap: 18px;
  }

  /* Empty / Welcome State */
  .welcome {
    max-width: 680px;
    margin: 7vh auto 0;
    text-align: center;
    padding: 16px;
  }
  .welcome-badge {
    width: 48px;
    height: 48px;
    margin: 0 auto 14px;
    border-radius: 14px;
    background: linear-gradient(135deg, #2563eb, #0ea5e9);
    color: #fff;
    display: grid;
    place-items: center;
    font-size: 22px;
    font-weight: 800;
    box-shadow: 0 8px 24px rgba(37, 99, 235, 0.25);
  }
  .welcome h1 {
    margin: 0 0 8px;
    font-size: 24px;
    font-weight: 700;
    letter-spacing: -0.02em;
  }
  .welcome p {
    margin: 0 0 26px;
    color: var(--muted);
    font-size: 14px;
  }
  .suggestions {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px;
    text-align: left;
  }
  .suggestion-card {
    padding: 13px 14px;
    border-radius: 12px;
    border: 1px solid var(--border);
    background: var(--surface);
    cursor: pointer;
    transition: border-color 0.14s, transform 0.12s, box-shadow 0.14s;
  }
  .suggestion-card:hover {
    border-color: var(--accent);
    transform: translateY(-1px);
    box-shadow: var(--shadow);
  }
  .suggestion-title {
    font-weight: 600;
    font-size: 13px;
    margin-bottom: 3px;
    color: var(--text);
  }
  .suggestion-desc {
    font-size: 12px;
    color: var(--muted);
    line-height: 1.4;
  }

  /* Message Bubbles */
  .msg-row {
    display: flex;
    gap: 12px;
    align-items: flex-start;
  }
  .msg-row.user {
    justify-content: flex-end;
  }
  .avatar {
    width: 30px;
    height: 30px;
    border-radius: 9px;
    background: linear-gradient(135deg, #2563eb, #0ea5e9);
    color: #fff;
    display: grid;
    place-items: center;
    font-size: 13px;
    font-weight: 800;
    flex-shrink: 0;
    margin-top: 2px;
  }
  .user-bubble {
    max-width: min(76%, 560px);
    background: var(--user-bubble);
    color: var(--user-text);
    padding: 10px 15px;
    border-radius: 16px 16px 4px 16px;
    font-size: 14px;
    white-space: pre-wrap;
    word-break: break-word;
    box-shadow: 0 2px 10px rgba(37, 99, 235, 0.18);
  }
  .user-attachments {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-top: 8px;
  }
  .user-att-chip {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 3px 8px;
    border-radius: 7px;
    background: rgba(255, 255, 255, 0.18);
    font-size: 12px;
    color: #fff;
  }

  .assistant-col {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }

  /* Activity / Step Progress */
  .activity-card {
    border: 1px solid var(--border);
    background: var(--surface);
    border-radius: 12px;
    overflow: hidden;
  }
  .activity-header {
    padding: 9px 12px;
    display: flex;
    align-items: center;
    gap: 8px;
    cursor: pointer;
    user-select: none;
    font-size: 12.5px;
    color: var(--text-2);
    font-weight: 500;
  }
  .activity-header:hover { background: var(--surface-2); }
  .spinner {
    width: 14px;
    height: 14px;
    border: 2px solid var(--border-strong);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: spin 0.75s linear infinite;
    flex-shrink: 0;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.35; } }
  .activity-chevron {
    margin-left: auto;
    color: var(--muted);
    font-size: 11px;
  }
  .activity-steps {
    border-top: 1px solid var(--border);
    padding: 8px 12px;
    display: flex;
    flex-direction: column;
    gap: 7px;
    background: var(--surface-2);
  }
  .activity-steps.collapsed { display: none; }
  .step-line {
    display: flex;
    align-items: flex-start;
    gap: 8px;
    font-size: 12.5px;
    color: var(--text-2);
  }
  .step-icon {
    width: 16px;
    text-align: center;
    flex-shrink: 0;
    margin-top: 1px;
    font-weight: 700;
  }
  .step-icon.COMPLETED { color: var(--ok); }
  .step-icon.FAILED, .step-icon.CANCELLED { color: var(--err); }
  .step-icon.RUNNING { color: var(--accent); }
  .step-tag {
    font-size: 11px;
    padding: 1px 6px;
    border-radius: 5px;
    background: var(--surface);
    border: 1px solid var(--border);
    color: var(--muted);
    flex-shrink: 0;
  }

  /* In-Chat HITL Question Card */
  .hitl-card {
    border: 1px solid var(--warn);
    background: var(--surface);
    border-radius: 14px;
    padding: 14px 16px;
    box-shadow: var(--shadow);
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .hitl-card.resolved {
    border-color: var(--border);
    box-shadow: none;
  }
  .hitl-badge {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    width: fit-content;
    padding: 3px 9px;
    border-radius: 999px;
    font-size: 11.5px;
    font-weight: 600;
    background: var(--warn-soft);
    color: var(--warn);
  }
  .hitl-card.resolved .hitl-badge {
    background: var(--ok-soft);
    color: var(--ok);
  }
  .hitl-question-text {
    font-size: 14px;
    color: var(--text);
    line-height: 1.55;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .hitl-reason {
    font-size: 12.5px;
    color: var(--muted);
  }
  .hitl-buttons {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin-top: 2px;
  }
  .hitl-btn {
    border: 1px solid var(--border-strong);
    background: var(--surface-2);
    color: var(--text);
    border-radius: 9px;
    padding: 7px 14px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.12s;
  }
  .hitl-btn:hover { border-color: var(--accent); color: var(--accent); }
  .hitl-btn.primary {
    background: var(--accent);
    border-color: var(--accent);
    color: #fff;
  }
  .hitl-btn.primary:hover { background: var(--accent-hover); color: #fff; }
  .hitl-btn.danger:hover { border-color: var(--err); color: var(--err); }
  .hitl-hint {
    font-size: 12px;
    color: var(--muted);
  }
  .hitl-answered {
    font-size: 12.5px;
    color: var(--muted);
  }

  /* Answer Markdown Content */
  .answer-body {
    color: var(--text);
    font-size: 14.5px;
    line-height: 1.65;
    word-break: break-word;
  }
  .answer-body.error-box {
    padding: 11px 14px;
    border-radius: 12px;
    background: var(--err-soft);
    border: 1px solid rgba(220, 38, 38, 0.28);
    color: var(--text);
  }
  .answer-body.cancelled-box {
    padding: 9px 13px;
    border-radius: 10px;
    background: var(--surface-2);
    color: var(--muted);
    font-style: italic;
  }
  .answer-body p { margin: 0 0 10px; }
  .answer-body p:last-child { margin-bottom: 0; }
  .answer-body h1, .answer-body h2, .answer-body h3 {
    margin: 14px 0 6px;
    line-height: 1.3;
    font-weight: 700;
  }
  .answer-body h1 { font-size: 18px; }
  .answer-body h2 { font-size: 16px; }
  .answer-body h3 { font-size: 14.5px; }
  .answer-body ul, .answer-body ol {
    margin: 6px 0 10px;
    padding-left: 22px;
  }
  .answer-body li { margin: 3px 0; }
  .answer-body code {
    font-family: var(--mono);
    font-size: 12.5px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    padding: 1px 5px;
    border-radius: 5px;
  }
  .code-block {
    margin: 10px 0;
    border-radius: 10px;
    overflow: hidden;
    background: var(--code-bg);
    border: 1px solid var(--border);
  }
  .code-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 6px 12px;
    font-size: 11px;
    color: #9ca3af;
    border-bottom: 1px solid rgba(255, 255, 255, 0.08);
    font-family: var(--mono);
  }
  .code-copy {
    border: none;
    background: transparent;
    color: #cbd5e1;
    cursor: pointer;
    font-size: 11px;
    padding: 2px 6px;
    border-radius: 4px;
  }
  .code-copy:hover { background: rgba(255, 255, 255, 0.12); }
  .code-block pre {
    margin: 0;
    padding: 11px 12px;
    overflow-x: auto;
    color: var(--code-text);
    font-family: var(--mono);
    font-size: 12.5px;
    line-height: 1.5;
  }
  .answer-body blockquote {
    margin: 8px 0;
    padding: 4px 12px;
    border-left: 3px solid var(--border-strong);
    color: var(--text-2);
  }
  .answer-body table {
    width: 100%;
    border-collapse: collapse;
    margin: 10px 0;
    font-size: 13px;
  }
  .answer-body th, .answer-body td {
    border: 1px solid var(--border);
    padding: 7px 10px;
    text-align: left;
  }
  .answer-body th {
    background: var(--surface-2);
    font-weight: 600;
  }
  .answer-body a {
    color: var(--accent);
    text-decoration: none;
  }
  .answer-body a:hover { text-decoration: underline; }

  /* Deliverables */
  .artifacts-wrap {
    display: flex;
    flex-direction: column;
    gap: 8px;
    margin-top: 4px;
  }
  .artifact-row {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .artifact-card {
    display: inline-flex;
    align-items: center;
    gap: 9px;
    padding: 8px 12px;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text);
    text-decoration: none;
    font-size: 13px;
    transition: border-color 0.12s, box-shadow 0.12s;
  }
  .artifact-card:hover { border-color: var(--accent); box-shadow: var(--shadow); }
  .ext-badge {
    font-family: var(--mono);
    font-size: 10.5px;
    font-weight: 700;
    padding: 3px 6px;
    border-radius: 6px;
    background: var(--accent-soft);
    color: var(--accent);
  }
  .artifact-img {
    max-width: 340px;
    max-height: 240px;
    border-radius: 10px;
    border: 1px solid var(--border);
    cursor: zoom-in;
  }

  .msg-footer {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .copy-msg-btn {
    border: none;
    background: transparent;
    color: var(--muted);
    font-size: 12px;
    padding: 3px 7px;
    border-radius: 6px;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }
  .copy-msg-btn:hover { background: var(--surface-2); color: var(--text); }

  /* Composer */
  .composer-outer {
    padding: 10px 16px 18px;
    background: var(--bg);
    flex-shrink: 0;
  }
  .composer-box {
    max-width: 780px;
    margin: 0 auto;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .hitl-waiting-strip {
    display: none;
    align-items: center;
    justify-content: space-between;
    padding: 6px 12px;
    border-radius: 10px;
    background: var(--warn-soft);
    color: var(--warn);
    font-size: 12.5px;
    font-weight: 600;
  }
  .hitl-waiting-strip.open { display: flex; }
  .error-banner {
    display: none;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 8px 12px;
    border-radius: 10px;
    background: var(--err-soft);
    color: var(--err);
    font-size: 12.5px;
  }
  .error-banner.open { display: flex; }
  .composer-card {
    border: 1px solid var(--border-strong);
    background: var(--surface);
    border-radius: 16px;
    padding: 8px 10px 8px 12px;
    box-shadow: var(--shadow);
    display: flex;
    flex-direction: column;
    gap: 6px;
    transition: border-color 0.15s;
  }
  .composer-card:focus-within { border-color: var(--accent); }
  .pending-atts {
    display: none;
    flex-wrap: wrap;
    gap: 6px;
    padding: 2px 2px 4px;
  }
  .pending-atts.open { display: flex; }
  .att-chip {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 9px;
    border-radius: 8px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    font-size: 12px;
    color: var(--text-2);
  }
  .att-remove {
    border: none;
    background: transparent;
    color: var(--muted);
    cursor: pointer;
    padding: 0 2px;
    font-size: 14px;
    line-height: 1;
  }
  .att-remove:hover { color: var(--err); }
  .composer-row {
    display: flex;
    align-items: flex-end;
    gap: 8px;
  }
  .composer-input {
    flex: 1;
    border: none;
    background: transparent;
    color: var(--text);
    font-family: var(--sans);
    font-size: 14.5px;
    line-height: 1.45;
    resize: none;
    max-height: 180px;
    min-height: 26px;
    padding: 4px 0;
    outline: none;
  }
  .composer-input::placeholder { color: var(--muted); }
  .send-btn, .stop-btn {
    width: 36px;
    height: 36px;
    border-radius: 10px;
    border: none;
    display: grid;
    place-items: center;
    cursor: pointer;
    flex-shrink: 0;
    transition: background 0.14s, opacity 0.14s;
  }
  .send-btn {
    background: var(--accent);
    color: #fff;
  }
  .send-btn:hover:not(:disabled) { background: var(--accent-hover); }
  .send-btn:disabled { opacity: 0.4; cursor: not-allowed; }
  .stop-btn {
    background: var(--err);
    color: #fff;
    display: none;
  }
  .stop-btn.open { display: grid; }
  .composer-hint {
    text-align: center;
    font-size: 11.5px;
    color: var(--muted);
  }

  @media (max-width: 820px) {
    .sidebar {
      position: fixed;
      top: 0;
      bottom: 0;
      left: 0;
      box-shadow: var(--shadow);
    }
    .sidebar.collapsed { transform: translateX(-100%); width: 272px; }
    .suggestions { grid-template-columns: 1fr; }
    .user-bubble { max-width: 88%; }
  }
</style>
</head>
<body>
<div class="app">
  <aside id="sidebar" class="sidebar">
    <div class="sidebar-top">
      <div class="brand-row">
        <div class="brand">
          <div class="brand-mark">A</div>
          <span>Atlas</span>
        </div>
        <button id="collapseSidebarBtn" class="icon-btn" title="Hide sidebar" aria-label="Hide sidebar">
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="9" y1="3" x2="9" y2="21"/></svg>
        </button>
      </div>
      <button id="newChatBtn" class="new-chat-btn">
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
        <span>New chat</span>
      </button>
      <div class="search-wrap">
        <svg class="search-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
        <input id="chatSearch" class="search-input" type="text" placeholder="Search chats..." />
      </div>
    </div>

    <div id="chatList" class="chat-list"></div>

    <div class="sidebar-footer">
      <span class="conn-pill"><span id="connDot" class="conn-dot"></span><span id="connText">Ready</span></span>
      <button id="themeToggleBtn" class="icon-btn" title="Switch theme" aria-label="Switch theme"></button>
    </div>
  </aside>

  <main class="main">
    <header class="topbar">
      <button id="openSidebarBtn" class="icon-btn" title="Show sidebar" aria-label="Show sidebar" style="display:none">
        <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="9" y1="3" x2="9" y2="21"/></svg>
      </button>
      <div id="topbarTitle" class="topbar-title">New Chat</div>
      <span id="topbarStatus" class="status-pill"></span>
      <div class="topbar-right">
        <button id="exportBtn" class="ghost-btn" title="Download conversation as Markdown" style="display:none">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
          <span>Export</span>
        </button>
      </div>
    </header>

    <div id="messagesScroll" class="messages-scroll">
      <div id="messagesInner" class="messages-inner"></div>
    </div>

    <div class="composer-outer">
      <div class="composer-box">
        <div id="hitlStrip" class="hitl-waiting-strip">
          <span>Atlas is waiting for your reply in chat above</span>
        </div>
        <div id="errorBanner" class="error-banner">
          <span id="errorText"></span>
          <button id="jumpActiveBtn" class="ghost-btn" style="display:none;padding:3px 9px;font-size:11.5px">Open active chat</button>
        </div>
        <div class="composer-card">
          <div id="pendingAtts" class="pending-atts"></div>
          <div class="composer-row">
            <input id="fileInput" type="file" multiple hidden />
            <button id="attachBtn" class="icon-btn" title="Attach file" aria-label="Attach file">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>
            </button>
            <textarea id="chatInput" class="composer-input" rows="1" placeholder="Ask Atlas to do something..."></textarea>
            <button id="stopBtn" class="stop-btn" title="Stop task" aria-label="Stop task">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><rect x="5" y="5" width="14" height="14" rx="2"/></svg>
            </button>
            <button id="sendBtn" class="send-btn" title="Send message" aria-label="Send message">
              <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/></svg>
            </button>
          </div>
        </div>
        <div class="composer-hint">Atlas can control your browser and desktop apps — it will ask you in chat before sensitive actions.</div>
      </div>
    </div>
  </main>
</div>

<script>
const appState = {
  chats: [],
  chatCache: {},
  activeChatId: null,
  activeChat: null,
  running: false,
  runningChatId: null,
  search: "",
  editingChatId: null,
  confirmDeleteId: null,
  pendingAttachments: [],
  expandedActivityIds: new Set(),
  autoScroll: true,
  es: null,
};

const el = (id) => document.getElementById(id);

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function initTheme() {
  const saved = localStorage.getItem("atlas_user_theme");
  const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  const theme = saved || (prefersDark ? "dark" : "light");
  applyTheme(theme);
}

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  localStorage.setItem("atlas_user_theme", theme);
  el("themeToggleBtn").innerHTML = theme === "dark"
    ? '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>'
    : '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';
}

el("themeToggleBtn").onclick = () => {
  const cur = document.documentElement.getAttribute("data-theme") || "light";
  applyTheme(cur === "dark" ? "light" : "dark");
};

function renderInlineMarkdown(text) {
  let out = esc(text);
  const inlineCode = [];
  out = out.replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = inlineCode.length;
    inlineCode.push(`<code>${code}</code>`);
    return `\u0000IC${idx}\u0000`;
  });
  out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/(^|[^\*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
  out = out.replace(/\u0000IC(\d+)\u0000/g, (_, idx) => inlineCode[Number(idx)] || "");
  return out;
}

function renderMarkdown(raw) {
  const src = String(raw || "").replace(/\r\n/g, "\n");
  if (!src.trim()) return "";

  const codeBlocks = [];
  const withPlaceholders = src.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
    const idx = codeBlocks.length;
    const cleanLang = esc(lang || "code");
    const cleanCode = esc(code.replace(/\n$/, ""));
    codeBlocks.push(
      `<div class="code-block"><div class="code-head"><span>${cleanLang}</span><button class="code-copy" onclick="copyCodeBlock(this)">Copy</button></div><pre><code>${cleanCode}</code></pre></div>`
    );
    return `\n\u0000CB${idx}\u0000\n`;
  });

  const lines = withPlaceholders.split("\n");
  const htmlParts = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) { i++; continue; }

    const cbMatch = trimmed.match(/^\u0000CB(\d+)\u0000$/);
    if (cbMatch) {
      htmlParts.push(codeBlocks[Number(cbMatch[1])] || "");
      i++;
      continue;
    }

    const hMatch = trimmed.match(/^(#{1,3})\s+(.+)$/);
    if (hMatch) {
      const lvl = hMatch[1].length;
      htmlParts.push(`<h${lvl}>${renderInlineMarkdown(hMatch[2])}</h${lvl}>`);
      i++;
      continue;
    }

    // Markdown table
    if (trimmed.includes("|") && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(lines[i + 1])) {
      const parseRow = (r) => r.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => renderInlineMarkdown(c.trim()));
      const headers = parseRow(line);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim().includes("|")) {
        bodyRows.push(parseRow(lines[i]));
        i++;
      }
      htmlParts.push(
        `<table><thead><tr>${headers.map((h) => `<th>${h}</th>`).join("")}</tr></thead><tbody>${bodyRows.map((row) => `<tr>${row.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table>`
      );
      continue;
    }

    // Blockquote
    if (trimmed.startsWith(">")) {
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        qLines.push(renderInlineMarkdown(lines[i].trim().replace(/^>\s?/, "")));
        i++;
      }
      htmlParts.push(`<blockquote>${qLines.join("<br>")}</blockquote>`);
      continue;
    }

    // Unordered list
    if (/^[-*]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^[-*]\s+/.test(lines[i].trim())) {
        items.push(`<li>${renderInlineMarkdown(lines[i].trim().replace(/^[-*]\s+/, ""))}</li>`);
        i++;
      }
      htmlParts.push(`<ul>${items.join("")}</ul>`);
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(`<li>${renderInlineMarkdown(lines[i].trim().replace(/^\d+\.\s+/, ""))}</li>`);
        i++;
      }
      htmlParts.push(`<ol>${items.join("")}</ol>`);
      continue;
    }

    // Paragraph
    const pLines = [];
    while (i < lines.length) {
      const t = lines[i].trim();
      if (!t || /^\u0000CB\d+\u0000$/.test(t) || /^(#{1,3})\s+/.test(t) || /^[-*]\s+/.test(t) || /^\d+\.\s+/.test(t) || t.startsWith(">")) {
        break;
      }
      pLines.push(renderInlineMarkdown(lines[i]));
      i++;
    }
    htmlParts.push(`<p>${pLines.join("<br>")}</p>`);
  }

  return htmlParts.join("");
}

window.copyCodeBlock = (btn) => {
  const pre = btn.closest(".code-block")?.querySelector("pre");
  if (!pre) return;
  navigator.clipboard?.writeText(pre.textContent || "");
  btn.textContent = "Copied";
  setTimeout(() => { btn.textContent = "Copy"; }, 1400);
};

window.copyMessage = (msgId, btn) => {
  const chat = appState.activeChat;
  const msg = (chat?.messages || []).find((m) => m.id === msgId);
  if (!msg) return;
  navigator.clipboard?.writeText(msg.content || "");
  const label = btn.querySelector("span");
  if (label) {
    label.textContent = "Copied";
    setTimeout(() => { label.textContent = "Copy"; }, 1400);
  }
};

function dateGroupLabel(ts) {
  if (!ts) return "Earlier";
  const d = new Date(ts * 1000);
  const now = new Date();
  const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startTarget = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const diffDays = Math.round((startToday - startTarget) / 86400000);
  if (diffDays <= 0) return "Today";
  if (diffDays === 1) return "Yesterday";
  if (diffDays <= 7) return "Previous 7 days";
  return "Older";
}

function renderSidebar() {
  const list = el("chatList");
  const q = appState.search.trim().toLowerCase();
  const filtered = (appState.chats || []).filter((c) => !q || (c.title || "").toLowerCase().includes(q));
  if (!filtered.length) {
    list.innerHTML = `<div style="padding:18px 12px;text-align:center;color:var(--muted);font-size:12.5px">${q ? "No matching chats" : "No chats yet"}</div>`;
    return;
  }

  let currentGroup = "";
  const parts = [];
  for (const c of filtered) {
    const grp = dateGroupLabel(c.updated_at);
    if (grp !== currentGroup) {
      currentGroup = grp;
      parts.push(`<div class="group-label">${esc(grp)}</div>`);
    }
    const isActive = c.chat_id === appState.activeChatId;
    const isEditing = c.chat_id === appState.editingChatId;
    const dotStatus = c.has_pending_hitl ? "WAITING_FOR_HUMAN" : (c.status || "");
    if (isEditing) {
      parts.push(`
        <div class="chat-item ${isActive ? "active" : ""} editing">
          <input class="rename-input" id="renameInput-${esc(c.chat_id)}" value="${esc(c.title)}"
            onkeydown="handleRenameKey(event, '${esc(c.chat_id)}')" onblur="commitRename('${esc(c.chat_id)}')" />
        </div>
      `);
    } else {
      parts.push(`
        <div class="chat-item ${isActive ? "active" : ""}" onclick="selectChat('${esc(c.chat_id)}')">
          <span class="chat-dot ${esc(dotStatus)}"></span>
          <span class="chat-title-text" title="${esc(c.title)}">${esc(c.title)}</span>
          <span class="chat-actions" onclick="event.stopPropagation()">
            <button class="mini-btn" title="Rename" onclick="startRename('${esc(c.chat_id)}')">
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
            </button>
            ${appState.confirmDeleteId === c.chat_id
              ? `<button class="mini-btn danger" title="Click again to confirm delete" onclick="deleteChat('${esc(c.chat_id)}')" style="font-size:11px;font-weight:700;width:auto;padding:0 5px">Delete?</button>`
              : `<button class="mini-btn danger" title="Delete" onclick="askDeleteChat('${esc(c.chat_id)}')">
                  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg>
                </button>`
            }
          </span>
        </div>
      `);
    }
  }
  list.innerHTML = parts.join("");
  if (appState.editingChatId) {
    const inp = el(`renameInput-${appState.editingChatId}`);
    if (inp) { inp.focus(); inp.select(); }
  }
}

function buildQuickReplies(hitl) {
  const kind = (hitl.kind || "").toUpperCase();
  const opts = Array.isArray(hitl.options) ? hitl.options : [];

  if (kind === "APPROVAL") {
    return [
      { label: "Approve", reply: "Approve", cls: "primary" },
      { label: "Deny", reply: "Deny", cls: "danger" },
      { label: "Cancel", reply: "Cancel", cls: "" },
    ];
  }
  if (kind === "ACTION_REQUIRED") {
    return [
      { label: "I'm done — continue", reply: "Done, please continue.", cls: "primary" },
      { label: "Cancel", reply: "Cancel", cls: "danger" },
    ];
  }
  if (kind === "RECOVERY") {
    return [
      { label: "Retry", reply: "Retry", cls: "primary" },
      { label: "Cancel", reply: "Cancel", cls: "danger" },
    ];
  }

  // INPUT_REQUIRED: surface non-generic concrete choices if provided, plus Cancel
  const generic = new Set(["approve", "deny", "cancel", "provide input", "modify", "done / approve", "approve retry", "retry"]);
  const concrete = opts.filter((o) => !generic.has(o.trim().toLowerCase()));
  const buttons = concrete.map((o, idx) => ({
    label: o,
    reply: o,
    cls: idx === 0 ? "primary" : "",
  }));
  buttons.push({ label: "Cancel", reply: "Cancel", cls: "" });
  return buttons;
}

function hitlBadgeText(hitl) {
  if (hitl.resolved) return "Answered";
  const kind = (hitl.kind || "").toUpperCase();
  if (kind === "APPROVAL") return "Confirmation needed";
  if (kind === "ACTION_REQUIRED") return "Action needed from you";
  if (kind === "RECOVERY") return "Needs your guidance";
  return "Question for you";
}

function renderStepsBlock(msg) {
  const steps = msg.steps || [];
  const isRunning = msg.status === "RUNNING" || msg.status === "CANCELLING";
  if (!steps.length && !isRunning) return "";

  const expanded = isRunning ? true : appState.expandedActivityIds.has(msg.id);
  let headerText = msg.phase_label || "Working on your request…";
  if (!isRunning) {
    const doneCount = steps.filter((s) => s.status === "COMPLETED").length;
    const dur = msg.duration_seconds != null ? ` · ${msg.duration_seconds}s` : "";
    headerText = `${msg.status === "PAUSED" ? "Paused after" : "Completed"} ${doneCount}/${steps.length} step${steps.length === 1 ? "" : "s"}${dur}`;
  }

  const iconFor = (st) => {
    if (st === "COMPLETED") return "✓";
    if (st === "FAILED") return "✕";
    if (st === "CANCELLED") return "■";
    if (st === "RUNNING") return "◌";
    return "•";
  };

  return `
    <div class="activity-card">
      <div class="activity-header" onclick="toggleActivity('${esc(msg.id)}')">
        ${isRunning ? '<span class="spinner"></span>' : '<span style="color:var(--ok);font-weight:700">✓</span>'}
        <span>${esc(headerText)}</span>
        ${steps.length ? `<span class="activity-chevron">${expanded ? "Hide steps ▴" : "View steps ▾"}</span>` : ""}
      </div>
      ${steps.length ? `
        <div class="activity-steps ${expanded ? "" : "collapsed"}">
          ${steps.map((s) => `
            <div class="step-line">
              <span class="step-icon ${esc(s.status)}">${iconFor(s.status)}</span>
              <span class="step-tag">${esc(s.agent || "Step")}</span>
              <span>${esc(s.description || "")}</span>
            </div>
          `).join("")}
        </div>
      ` : ""}
    </div>
  `;
}

function renderArtifacts(chatId, artifacts) {
  if (!Array.isArray(artifacts) || !artifacts.length) return "";
  const images = artifacts.filter((a) => a.is_image);
  const filesHtml = artifacts.map((a) => {
    const url = `/api/artifact?chat_id=${encodeURIComponent(chatId)}&path=${encodeURIComponent(a.path)}&download=1`;
    return `
      <a class="artifact-card" href="${url}" download="${esc(a.name)}">
        <span class="ext-badge">${esc(a.ext || "FILE")}</span>
        <span>${esc(a.name)}</span>
      </a>
    `;
  }).join("");
  const imgsHtml = images.map((a) => {
    const url = `/api/artifact?chat_id=${encodeURIComponent(chatId)}&path=${encodeURIComponent(a.path)}`;
    return `<a href="${url}" target="_blank" rel="noopener noreferrer"><img class="artifact-img" src="${url}" alt="${esc(a.name)}" /></a>`;
  }).join("");
  return `<div class="artifacts-wrap"><div class="artifact-row">${filesHtml}</div>${imgsHtml ? `<div class="artifact-row">${imgsHtml}</div>` : ""}</div>`;
}

function renderMessages() {
  const container = el("messagesInner");
  const chat = appState.activeChat;
  const msgs = chat?.messages || [];

  if (!msgs.length) {
    container.innerHTML = `
      <div class="welcome">
        <div class="welcome-badge">A</div>
        <h1>How can I help you today?</h1>
        <p>Ask me to browse websites, work with apps or files on your computer, or put together clean reports. I'll ask you right here in chat whenever I need your input.</p>
        <div class="suggestions">
          <div class="suggestion-card" onclick="useSuggestion('Research the top 5 open-source PDF libraries for Python and summarize their pros and cons in a clean table.')">
            <div class="suggestion-title">Research &amp; summarize</div>
            <div class="suggestion-desc">Compare options online and get a structured summary.</div>
          </div>
          <div class="suggestion-card" onclick="useSuggestion('Create a monthly budget Excel spreadsheet on my Desktop with Income, Expenses, and Savings formulas.')">
            <div class="suggestion-title">Create an Excel workbook</div>
            <div class="suggestion-desc">Generate spreadsheets with formulas and clean layout.</div>
          </div>
          <div class="suggestion-card" onclick="useSuggestion('Open my browser to check my inbox and draft a reply, asking me before sending anything.')">
            <div class="suggestion-title">Draft with confirmation</div>
            <div class="suggestion-desc">Pause for your approval in chat before sending or submitting.</div>
          </div>
          <div class="suggestion-card" onclick="useSuggestion('Inspect the attached file and organize the key action items into a neat PDF report.')">
            <div class="suggestion-title">Analyze attached files</div>
            <div class="suggestion-desc">Upload CSVs, docs, or spreadsheets to extract and format insights.</div>
          </div>
        </div>
      </div>
    `;
    return;
  }

  const chatId = chat.chat_id;
  container.innerHTML = msgs.map((msg) => {
    if (msg.role === "user") {
      const atts = (msg.attachments || []).map((a) => `<span class="user-att-chip">📎 ${esc(a.name)}</span>`).join("");
      return `
        <div class="msg-row user">
          <div class="user-bubble">
            ${msg.content ? `<div>${esc(msg.content)}</div>` : ""}
            ${atts ? `<div class="user-attachments">${atts}</div>` : ""}
          </div>
        </div>
      `;
    }

    if (msg.kind === "hitl_question" && msg.hitl) {
      const hitl = msg.hitl;
      const resolved = !!hitl.resolved;
      const btns = resolved ? [] : buildQuickReplies(hitl);
      const showReason = hitl.reason && hitl.reason.trim().toLowerCase() !== (hitl.prompt || "").trim().toLowerCase();
      return `
        <div class="msg-row assistant">
          <div class="avatar">A</div>
          <div class="assistant-col">
            <div class="hitl-card ${resolved ? "resolved" : ""}">
              <span class="hitl-badge">${esc(hitlBadgeText(hitl))}</span>
              ${showReason ? `<div class="hitl-reason">${esc(hitl.reason)}</div>` : ""}
              <div class="hitl-question-text">${renderMarkdown(hitl.prompt || msg.content)}</div>
              ${resolved
                ? `<div class="hitl-answered">Your reply: <strong>${esc(hitl.chosen_reply || "Replied")}</strong></div>`
                : `
                  <div class="hitl-buttons">
                    ${btns.map((b) => `<button class="hitl-btn ${b.cls}" data-reply="${esc(b.reply)}" onclick="sendQuickHitl(this.dataset.reply)">${esc(b.label)}</button>`).join("")}
                  </div>
                  <div class="hitl-hint">You can click a button above or type your answer in the chat box below.</div>
                `
              }
            </div>
          </div>
        </div>
      `;
    }

    const stepsHtml = renderStepsBlock(msg);
    let bodyHtml = "";
    if (msg.kind === "error") {
      bodyHtml = `<div class="answer-body error-box">${renderMarkdown(msg.content)}</div>`;
    } else if (msg.kind === "cancelled") {
      bodyHtml = `<div class="answer-body cancelled-box">${esc(msg.content || "Stopped.")}</div>`;
    } else if (msg.content) {
      bodyHtml = `<div class="answer-body">${renderMarkdown(msg.content)}</div>`;
    }
    const artHtml = renderArtifacts(chatId, msg.artifacts);
    const footerHtml = msg.content && msg.kind === "answer"
      ? `<div class="msg-footer"><button class="copy-msg-btn" onclick="copyMessage('${esc(msg.id)}', this)"><span>Copy</span></button></div>`
      : "";

    return `
      <div class="msg-row assistant">
        <div class="avatar">A</div>
        <div class="assistant-col">
          ${stepsHtml}
          ${bodyHtml}
          ${artHtml}
          ${footerHtml}
        </div>
      </div>
    `;
  }).join("");

  if (appState.autoScroll) {
    const scroller = el("messagesScroll");
    scroller.scrollTop = scroller.scrollHeight;
  }
}

function renderTopbarAndComposer() {
  const chat = appState.activeChat;
  el("topbarTitle").textContent = chat ? (chat.title || "New Chat") : "New Chat";

  const st = chat?.status || "IDLE";
  const pill = el("topbarStatus");
  pill.className = "status-pill " + st;
  if (st === "RUNNING") pill.textContent = "Working…";
  else if (st === "CANCELLING") pill.textContent = "Stopping…";
  else if (st === "WAITING_FOR_HUMAN") pill.textContent = "Needs your reply";
  else pill.textContent = "";

  el("exportBtn").style.display = chat && (chat.messages || []).length ? "inline-flex" : "none";

  const isThisChatRunning = !!(appState.running && chat && appState.runningChatId === chat.chat_id);
  const waitingHitlHere = !!(chat && chat.pending_hitl);
  const busyElsewhere = !!(appState.running && (!chat || appState.runningChatId !== chat.chat_id));

  el("hitlStrip").classList.toggle("open", waitingHitlHere);
  el("stopBtn").classList.toggle("open", isThisChatRunning);
  el("sendBtn").style.display = (isThisChatRunning && !waitingHitlHere) ? "none" : "grid";
  el("sendBtn").disabled = busyElsewhere;

  const input = el("chatInput");
  if (waitingHitlHere) {
    input.placeholder = "Type your answer to Atlas's question above…";
  } else if (busyElsewhere) {
    input.placeholder = "Another chat is currently running…";
  } else {
    input.placeholder = (chat && (chat.messages || []).length)
      ? "Reply or ask a follow-up…"
      : "Ask Atlas to do something...";
  }

  const errBanner = el("errorBanner");
  if (busyElsewhere && !errBanner.dataset.manualErr) {
    errBanner.classList.add("open");
    el("errorText").textContent = "Atlas is currently working in another chat.";
    el("jumpActiveBtn").style.display = "inline-flex";
  } else if (!errBanner.dataset.manualErr) {
    errBanner.classList.remove("open");
    el("jumpActiveBtn").style.display = "none";
  }

  renderPendingAttachments();
}

function showErrorBanner(msg) {
  const b = el("errorBanner");
  b.dataset.manualErr = "1";
  b.classList.add("open");
  el("errorText").textContent = msg;
  el("jumpActiveBtn").style.display = appState.running && appState.runningChatId ? "inline-flex" : "none";
  setTimeout(() => {
    delete b.dataset.manualErr;
    renderTopbarAndComposer();
  }, 5000);
}

function renderPendingAttachments() {
  const wrap = el("pendingAtts");
  if (!appState.pendingAttachments.length) {
    wrap.classList.remove("open");
    wrap.innerHTML = "";
    return;
  }
  wrap.classList.add("open");
  wrap.innerHTML = appState.pendingAttachments.map((a, idx) => `
    <span class="att-chip">
      <span>📎 ${esc(a.name)}</span>
      <button class="att-remove" onclick="removePendingAtt(${idx})" title="Remove">&times;</button>
    </span>
  `).join("");
}

window.removePendingAtt = (idx) => {
  appState.pendingAttachments.splice(idx, 1);
  renderPendingAttachments();
};

window.toggleActivity = (msgId) => {
  if (appState.expandedActivityIds.has(msgId)) appState.expandedActivityIds.delete(msgId);
  else appState.expandedActivityIds.add(msgId);
  renderMessages();
};

window.useSuggestion = (text) => {
  const input = el("chatInput");
  input.value = text;
  autoSizeInput();
  input.focus();
};

function renderAll() {
  renderSidebar();
  renderTopbarAndComposer();
  renderMessages();
}

async function apiJson(url, method = "GET", body = null) {
  const opts = { method, headers: {} };
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(url, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "Request failed");
  return data;
}

window.selectChat = async (chatId) => {
  try {
    const data = await apiJson(`/api/chats/${encodeURIComponent(chatId)}`);
    appState.chatCache[chatId] = data.chat;
    appState.activeChatId = chatId;
    appState.activeChat = data.chat;
    appState.pendingAttachments = [];
    appState.autoScroll = true;
    renderAll();
    if (window.innerWidth <= 820) toggleSidebar(true);
  } catch (err) {
    showErrorBanner(err.message);
  }
};

window.startRename = (chatId) => {
  appState.editingChatId = chatId;
  renderSidebar();
};

window.handleRenameKey = (e, chatId) => {
  if (e.key === "Enter") {
    e.preventDefault();
    commitRename(chatId);
  } else if (e.key === "Escape") {
    appState.editingChatId = null;
    renderSidebar();
  }
};

window.commitRename = async (chatId) => {
  if (appState.editingChatId !== chatId) return;
  const inp = el(`renameInput-${chatId}`);
  const val = (inp?.value || "").trim();
  appState.editingChatId = null;
  if (!val) { renderSidebar(); return; }
  try {
    const data = await apiJson(`/api/chats/${encodeURIComponent(chatId)}`, "PATCH", { title: val });
    if (appState.activeChatId === chatId) appState.activeChat = data.chat;
    renderAll();
  } catch (err) {
    showErrorBanner(err.message);
    renderSidebar();
  }
};

window.askDeleteChat = (chatId) => {
  appState.confirmDeleteId = chatId;
  renderSidebar();
  setTimeout(() => {
    if (appState.confirmDeleteId === chatId) {
      appState.confirmDeleteId = null;
      renderSidebar();
    }
  }, 3500);
};

window.deleteChat = async (chatId) => {
  appState.confirmDeleteId = null;
  try {
    const data = await apiJson(`/api/chats/${encodeURIComponent(chatId)}`, "DELETE");
    delete appState.chatCache[chatId];
    appState.chats = data.chats || [];
    if (appState.activeChatId === chatId) {
      appState.activeChatId = null;
      appState.activeChat = null;
      appState.pendingAttachments = [];
    }
    renderAll();
  } catch (err) {
    showErrorBanner(err.message);
  }
};

function startNewChat() {
  appState.activeChatId = null;
  appState.activeChat = null;
  appState.pendingAttachments = [];
  appState.autoScroll = true;
  renderAll();
  el("chatInput").focus();
  if (window.innerWidth <= 820) toggleSidebar(true);
}

async function sendChatMessage(overrideText = null) {
  const input = el("chatInput");
  const text = overrideText !== null ? String(overrideText).trim() : input.value.trim();
  const atts = overrideText !== null ? [] : [...appState.pendingAttachments];
  if (!text && !atts.length) return;

  if (overrideText === null) {
    input.value = "";
    autoSizeInput();
    appState.pendingAttachments = [];
    renderPendingAttachments();
  }

  try {
    if (!appState.activeChatId) {
      const created = await apiJson("/api/chats", "POST", {});
      appState.activeChatId = created.chat.chat_id;
      appState.activeChat = created.chat;
      appState.chatCache[created.chat.chat_id] = created.chat;
    }
    const targetId = appState.activeChatId;
    appState.autoScroll = true;
    const data = await apiJson(`/api/chats/${encodeURIComponent(targetId)}/messages`, "POST", {
      content: text,
      attachments: atts,
    });
    if (data.chat) {
      const cached = appState.chatCache[data.chat.chat_id];
      const latest = (cached && (cached.updated_at || 0) > (data.chat.updated_at || 0)) ? cached : data.chat;
      appState.chatCache[data.chat.chat_id] = latest;
      appState.activeChat = latest;
      appState.activeChatId = latest.chat_id;
      if (latest.status === "RUNNING" || latest.status === "WAITING_FOR_HUMAN") {
        appState.running = true;
        appState.runningChatId = latest.chat_id;
      }
      if (!appState.chats.some((c) => c.chat_id === latest.chat_id)) {
        appState.chats.unshift({
          chat_id: latest.chat_id,
          title: latest.title,
          updated_at: latest.updated_at,
          status: latest.status,
          has_pending_hitl: !!latest.pending_hitl,
        });
      }
    }
    renderAll();
  } catch (err) {
    if (overrideText === null) {
      input.value = text;
      appState.pendingAttachments = atts;
      autoSizeInput();
    }
    showErrorBanner(err.message);
  }
}

window.sendQuickHitl = (reply) => {
  sendChatMessage(reply);
};

async function stopActiveChat() {
  if (!appState.activeChatId) return;
  try {
    await apiJson(`/api/chats/${encodeURIComponent(appState.activeChatId)}/stop`, "POST", {});
  } catch (err) {
    showErrorBanner(err.message);
  }
}

async function handleFileUpload(files) {
  if (!files || !files.length) return;
  try {
    if (!appState.activeChatId) {
      const created = await apiJson("/api/chats", "POST", {});
      appState.activeChatId = created.chat.chat_id;
      appState.activeChat = created.chat;
      renderAll();
    }
    for (const file of files) {
      const res = await fetch(`/api/chats/${encodeURIComponent(appState.activeChatId)}/upload?filename=${encodeURIComponent(file.name)}`, {
        method: "POST",
        body: file,
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Upload failed");
      appState.pendingAttachments.push(data);
    }
    renderPendingAttachments();
    el("chatInput").focus();
  } catch (err) {
    showErrorBanner(err.message);
  } finally {
    el("fileInput").value = "";
  }
}

function exportActiveChat() {
  const chat = appState.activeChat;
  if (!chat) return;
  const lines = [`# ${chat.title || "Atlas Chat"}`, ""];
  for (const m of chat.messages || []) {
    const speaker = m.role === "user" ? "You" : "Atlas";
    lines.push(`## ${speaker}`, "", m.content || "", "");
  }
  const blob = new Blob([lines.join("\n")], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `${(chat.title || "atlas-chat").replace(/[^a-z0-9_-]+/gi, "-").toLowerCase()}.md`;
  a.click();
  URL.revokeObjectURL(url);
}

function autoSizeInput() {
  const inp = el("chatInput");
  inp.style.height = "auto";
  inp.style.height = Math.min(inp.scrollHeight, 180) + "px";
}

function toggleSidebar(forceCollapse = null) {
  const sb = el("sidebar");
  const collapsed = forceCollapse !== null ? forceCollapse : !sb.classList.contains("collapsed");
  sb.classList.toggle("collapsed", collapsed);
  el("openSidebarBtn").style.display = collapsed ? "inline-flex" : "none";
}

function connectStream() {
  if (appState.es) appState.es.close();
  const q = appState.activeChatId ? `?chat_id=${encodeURIComponent(appState.activeChatId)}` : "";
  const es = new EventSource(`/api/events${q}`);
  appState.es = es;

  es.onopen = () => {
    el("connDot").classList.remove("offline");
    el("connText").textContent = "Ready";
  };

  es.onmessage = (ev) => {
    const data = JSON.parse(ev.data);
    if (data.chats) appState.chats = data.chats;
    if (typeof data.running === "boolean") appState.running = data.running;
    if ("running_chat_id" in data) appState.runningChatId = data.running_chat_id;

    if (data.type === "init") {
      if (data.active_chat) {
        appState.chatCache[data.active_chat.chat_id] = data.active_chat;
        if (!appState.activeChatId || appState.activeChatId === data.active_chat.chat_id) {
          appState.activeChat = data.active_chat;
          appState.activeChatId = data.active_chat.chat_id;
        }
      }
      renderAll();
      return;
    }

    if (data.type === "chat_updated" && data.chat) {
      appState.chatCache[data.chat.chat_id] = data.chat;
      if (appState.activeChatId === data.chat.chat_id) {
        const hadPending = !!(appState.activeChat && appState.activeChat.pending_hitl);
        appState.activeChat = data.chat;
        if (!hadPending && data.chat.pending_hitl) {
          el("chatInput").focus();
        }
      }
      renderAll();
      return;
    }

    if (data.type === "chat_deleted") {
      delete appState.chatCache[data.chat_id];
      if (appState.activeChatId === data.chat_id) {
        appState.activeChatId = null;
        appState.activeChat = null;
      }
      renderAll();
    }
  };

  es.onerror = () => {
    el("connDot").classList.add("offline");
    el("connText").textContent = "Reconnecting…";
    es.close();
    setTimeout(connectStream, 1500);
  };
}

async function bootstrap() {
  initTheme();
  try {
    const data = await apiJson("/api/state");
    appState.chats = data.chats || [];
    appState.running = !!data.running;
    appState.runningChatId = data.running_chat_id || null;
    if (appState.runningChatId) {
      await selectChat(appState.runningChatId);
    } else {
      renderAll();
    }
  } catch (err) {
    showErrorBanner("Could not connect to Atlas server: " + err.message);
  }
  connectStream();
}

el("newChatBtn").onclick = startNewChat;
el("sendBtn").onclick = () => sendChatMessage();
el("stopBtn").onclick = stopActiveChat;
el("attachBtn").onclick = () => el("fileInput").click();
el("fileInput").onchange = (e) => handleFileUpload(e.target.files);
el("exportBtn").onclick = exportActiveChat;
el("collapseSidebarBtn").onclick = () => toggleSidebar(true);
el("openSidebarBtn").onclick = () => toggleSidebar(false);
el("jumpActiveBtn").onclick = () => { if (appState.runningChatId) selectChat(appState.runningChatId); };
el("chatSearch").addEventListener("input", (e) => {
  appState.search = e.target.value || "";
  renderSidebar();
});
el("chatInput").addEventListener("input", autoSizeInput);
el("chatInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendChatMessage();
  }
});
el("messagesScroll").addEventListener("scroll", (e) => {
  const s = e.target;
  appState.autoScroll = (s.scrollHeight - s.scrollTop - s.clientHeight) < 80;
});
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === "o") {
    e.preventDefault();
    startNewChat();
  }
});

bootstrap();
</script>
</body>
</html>
"""


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Atlas User Chat Frontend")
    parser.add_argument("--host", default="127.0.0.1", help="Host interface to bind")
    parser.add_argument("--port", type=int, default=8766, help="HTTP port (0 for ephemeral)")
    parser.add_argument("--no-open", action="store_true", help="Do not auto-open browser")
    args = parser.parse_args(argv)
    serve_user_frontend(host=args.host, port=args.port, open_browser=not args.no_open)


if __name__ == "__main__":
    main()
