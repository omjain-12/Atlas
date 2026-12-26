"""Unified Attention Queue & NotificationService for Atlas."""

from __future__ import annotations

from datetime import datetime, timezone
import threading
from typing import Any, Callable, Dict, List, Optional, Set


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class NotificationService:
    """Aggregates pending HITL approvals, failed runs, due reminders, and integration alerts."""

    def __init__(
        self,
        *,
        list_chats_fn: Callable[[], List[Dict[str, Any]]],
        get_chat_fn: Callable[[str], Dict[str, Any]],
        task_store: Any,
        calendar_service: Any,
        settings_store: Any,
    ) -> None:
        self._list_chats = list_chats_fn
        self._get_chat = get_chat_fn
        self._task_store = task_store
        self._calendar_service = calendar_service
        self._settings_store = settings_store
        self._lock = threading.RLock()
        self._dismissed_ids: Set[str] = set()

    def dismiss(self, item_id: str) -> Dict[str, Any]:
        clean = str(item_id or "").strip()
        with self._lock:
            if clean:
                self._dismissed_ids.add(clean)
        return {"dismissed": clean}

    def list_attention(self, *, include_dismissed: bool = False) -> Dict[str, Any]:
        items: List[Dict[str, Any]] = []
        now_iso = _utc_iso()

        # 1. Pending HITL checkpoints & failed runs from chats
        try:
            chats = self._list_chats() or []
        except Exception:
            chats = []

        for summary in chats:
            cid = str(summary.get("chat_id") or "")
            status = str(summary.get("status") or "").upper()
            if status in {"WAITING_FOR_HUMAN", "FAILED"} and cid:
                try:
                    chat = self._get_chat(cid)
                except Exception:
                    chat = summary
                pending = chat.get("pending_intervention")
                if status == "WAITING_FOR_HUMAN" and isinstance(pending, dict):
                    item_id = f"hitl:{cid}"
                    items.append(
                        {
                            "id": item_id,
                            "kind": "approval",
                            "severity": "attention",
                            "title": chat.get("title") or "Approval needed",
                            "message": pending.get("prompt") or "ATLAS needs your input to continue.",
                            "chat_id": cid,
                            "route": f"/chat/{cid}",
                            "action_label": "Review & respond",
                            "created_at": chat.get("updated_at") or now_iso,
                            "dismissible": False,
                        }
                    )
                elif status == "FAILED":
                    item_id = f"failed:{cid}:{chat.get('updated_at') or ''}"
                    items.append(
                        {
                            "id": item_id,
                            "kind": "failed_run",
                            "severity": "error",
                            "title": f"Run failed: {chat.get('title') or 'Untitled chat'}",
                            "message": chat.get("last_error") or "The previous run did not complete.",
                            "chat_id": cid,
                            "route": f"/chat/{cid}",
                            "action_label": "Inspect run",
                            "created_at": chat.get("updated_at") or now_iso,
                            "dismissible": True,
                        }
                    )

        # 2. Due / overdue tasks and failed reminders
        try:
            all_tasks = self._task_store.list_tasks(filter_mode="all")
        except Exception:
            all_tasks = []

        for t in all_tasks:
            if t.get("completed") or str(t.get("status") or "").lower() == "completed":
                continue
            tid = str(t.get("id") or t.get("task_id") or "")
            if not tid:
                continue
            rem_status = str(t.get("reminder_status") or "").lower()
            due_at = str(t.get("due_at") or "")
            is_overdue = bool(t.get("overdue")) or (bool(due_at) and due_at < now_iso)
            if rem_status == "failed":
                items.append(
                    {
                        "id": f"rem_fail:{tid}",
                        "kind": "reminder_failed",
                        "severity": "error",
                        "title": f"Reminder failed: {t.get('title') or 'Task'}",
                        "message": "Notification delivery failed and can be retried.",
                        "task_id": tid,
                        "route": f"/tasks/{tid}",
                        "action_label": "Retry reminder",
                        "created_at": t.get("updated_at") or now_iso,
                        "dismissible": True,
                    }
                )
            elif is_overdue:
                items.append(
                    {
                        "id": f"task_overdue:{tid}",
                        "kind": "task_overdue",
                        "severity": "attention",
                        "title": t.get("title") or "Overdue task",
                        "message": f"Due {t.get('due_at') or 'earlier'}",
                        "task_id": tid,
                        "route": f"/tasks/{tid}",
                        "action_label": "Open task",
                        "created_at": t.get("due_at") or now_iso,
                        "dismissible": True,
                    }
                )

        # 3. Disconnected Google Calendar integration (if previously configured or errored)
        try:
            cal_status = self._calendar_service.get_status() or {}
            if cal_status.get("last_error") and not cal_status.get("connected"):
                items.append(
                    {
                        "id": "cal:disconnected",
                        "kind": "integration",
                        "severity": "error",
                        "title": "Google Calendar disconnected",
                        "message": str(cal_status.get("last_error")),
                        "route": "/settings/integrations",
                        "action_label": "Reconnect",
                        "created_at": now_iso,
                        "dismissible": True,
                    }
                )
        except Exception:
            pass

        with self._lock:
            dismissed = set(self._dismissed_ids)

        if not include_dismissed:
            items = [item for item in items if not (item.get("dismissible") and item.get("id") in dismissed)]

        # Sort approvals first, then errors, then overdue tasks
        priority = {"approval": 0, "reminder_failed": 1, "integration": 2, "failed_run": 3, "task_overdue": 4}
        items.sort(key=lambda x: (priority.get(str(x.get("kind")), 9), str(x.get("created_at") or "")))

        return {
            "items": items,
            "count": len(items),
            "approval_count": sum(1 for i in items if i.get("kind") == "approval"),
        }
