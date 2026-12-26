"""Unified Global Search service across Atlas chats, tasks, events, memory, and artifacts."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Set


class SearchService:
    """Searches across all primary workspace entities for top-bar search and command palette."""

    def __init__(
        self,
        *,
        list_chats_fn: Callable[[], List[Dict[str, Any]]],
        task_store: Any,
        calendar_service: Any,
        memory_snapshot_fn: Callable[..., Dict[str, Any]],
        artifact_service: Any,
    ) -> None:
        self._list_chats = list_chats_fn
        self._task_store = task_store
        self._calendar_service = calendar_service
        self._memory_snapshot = memory_snapshot_fn
        self._artifact_service = artifact_service

    def search(
        self,
        query: str,
        *,
        types: Optional[Set[str]] = None,
        limit_per_type: int = 6,
    ) -> Dict[str, Any]:
        q = (query or "").strip()
        q_low = q.lower()
        allowed = types or {"chat", "task", "event", "memory", "artifact"}
        groups: Dict[str, List[Dict[str, Any]]] = {
            "chats": [],
            "tasks": [],
            "events": [],
            "memories": [],
            "artifacts": [],
        }

        if not q_low:
            return {"query": q, "groups": groups, "total": 0}

        if "chat" in allowed:
            for c in self._list_chats() or []:
                title = str(c.get("title") or "Untitled chat")
                preview = str(c.get("last_message_preview") or "")
                if q_low in title.lower() or q_low in preview.lower():
                    groups["chats"].append(
                        {
                            "type": "chat",
                            "id": c.get("chat_id"),
                            "title": title,
                            "subtitle": preview[:100] or str(c.get("status") or ""),
                            "route": f"/chat/{c.get('chat_id')}",
                        }
                    )
                if len(groups["chats"]) >= limit_per_type:
                    break

        if "task" in allowed:
            try:
                for t in self._task_store.list_tasks(filter_mode="all", query=q)[:limit_per_type]:
                    tid = t.get("id") or t.get("task_id")
                    done = bool(t.get("completed")) or str(t.get("status") or "").lower() == "completed"
                    groups["tasks"].append(
                        {
                            "type": "task",
                            "id": tid,
                            "title": t.get("title") or "Untitled task",
                            "subtitle": ("Completed" if done else (t.get("due_at") or "Open task")),
                            "route": f"/tasks/{tid}",
                        }
                    )
            except Exception:
                pass

        if "event" in allowed:
            try:
                for ev in self._calendar_service.list_events():
                    title = str(ev.get("title") or "")
                    loc = str(ev.get("location") or "")
                    if q_low in title.lower() or q_low in loc.lower():
                        groups["events"].append(
                            {
                                "type": "event",
                                "id": ev.get("event_id"),
                                "title": title or "Untitled event",
                                "subtitle": str(ev.get("start_at") or ""),
                                "route": "/calendar",
                            }
                        )
                    if len(groups["events"]) >= limit_per_type:
                        break
            except Exception:
                pass

        if "memory" in allowed:
            try:
                snap = self._memory_snapshot(query=q, limit=limit_per_type)
                for m in (snap.get("items") or [])[:limit_per_type]:
                    groups["memories"].append(
                        {
                            "type": "memory",
                            "id": m.get("memory_id") or m.get("id"),
                            "title": m.get("subject") or m.get("predicate") or "Saved memory",
                            "subtitle": str(m.get("object") or m.get("value") or m.get("summary") or "")[:100],
                            "route": "/memory",
                        }
                    )
            except Exception:
                pass

        if "artifact" in allowed:
            try:
                for a in self._artifact_service.list_artifacts(query=q, limit=limit_per_type):
                    groups["artifacts"].append(
                        {
                            "type": "artifact",
                            "id": a.get("artifact_id"),
                            "title": a.get("name"),
                            "subtitle": f"{a.get('kind', 'file').upper()} · {a.get('chat_title', '')}",
                            "route": f"/artifacts/{a.get('artifact_id')}",
                        }
                    )
            except Exception:
                pass

        total = sum(len(v) for v in groups.values())
        return {"query": q, "groups": groups, "total": total}
