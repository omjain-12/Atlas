"""Bounded context prepared before the conversation model runs."""

from __future__ import annotations

from datetime import datetime, timezone
import re
import threading
import time
from typing import Any, Dict, List, Literal, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field

from memory.longterm.indexing import render_memory_text
from memory.longterm.store import row_to_memory
from memory.models import ChatMessageContext, PrincipalScope


class ContextMemory(BaseModel):
    memory_id: str
    revision: int
    predicate: str
    claim: str


class PersonalizationContext(BaseModel):
    status: Literal["available", "empty", "conflicting", "unavailable", "suppressed"] = "empty"
    preferred_name: Optional[ContextMemory] = None
    response_preferences: List[ContextMemory] = Field(default_factory=list)
    recent_topics: List[str] = Field(default_factory=list)
    generation: int = 0
    deletion_generation: int = 0

    def payload(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "preferred_name": self.preferred_name.model_dump(mode="json") if self.preferred_name else None,
            "response_preferences": [item.model_dump(mode="json") for item in self.response_preferences[:6]],
            "recent_topics": list(self.recent_topics[:3]),
            "generation": self.generation,
            "deletion_generation": self.deletion_generation,
        }


class AgendaItem(BaseModel):
    item_id: str
    title: str
    status: str = "open"
    due_at: Optional[str] = None
    priority: Optional[str] = None
    source: Literal["main_task", "task", "reminder"]
    source_ref: Optional[str] = None


class AgendaContext(BaseModel):
    status: Literal["available", "empty", "unavailable", "suppressed"] = "empty"
    date: str
    timezone: str = "UTC"
    active_task: Optional[AgendaItem] = None
    tasks_due_today: List[AgendaItem] = Field(default_factory=list)
    upcoming_reminders: List[AgendaItem] = Field(default_factory=list)

    def payload(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "date": self.date,
            "timezone": self.timezone,
            "active_task": self.active_task.model_dump(mode="json") if self.active_task else None,
            "tasks_due_today": [item.model_dump(mode="json") for item in self.tasks_due_today[:5]],
            "upcoming_reminders": [item.model_dump(mode="json") for item in self.upcoming_reminders[:5]],
        }


class PreContextBuilder:
    def __init__(self, memory_service: Any = None, agenda_source: Any = None) -> None:
        self.memory_service = memory_service
        self.agenda_source = agenda_source
        self._profile_cache: Dict[Tuple[Any, ...], Tuple[PersonalizationContext, float]] = {}
        self._lock = threading.RLock()
        self._profile_ttl_seconds = 30.0

    def build(
        self,
        principal: Optional[PrincipalScope],
        recent_turns: List[ChatMessageContext],
        state: Any,
        *,
        retention_mode: str = "normal",
    ) -> Tuple[PersonalizationContext, AgendaContext]:
        return (
            self._personalization(principal, recent_turns, retention_mode=retention_mode),
            self._agenda(state),
        )

    def _personalization(
        self,
        principal: Optional[PrincipalScope],
        recent_turns: List[ChatMessageContext],
        *,
        retention_mode: str,
    ) -> PersonalizationContext:
        recent_topics = _recent_topics(recent_turns)
        if principal is None or self.memory_service is None:
            return PersonalizationContext(status="unavailable", recent_topics=recent_topics)
        if retention_mode in {"no_save", "temporary"} or principal.temporary_session:
            return PersonalizationContext(status="suppressed", recent_topics=recent_topics)
        try:
            settings = self.memory_service.get_settings(principal)
            if not settings.memory_enabled or not settings.retrieval_enabled:
                return PersonalizationContext(status="suppressed", recent_topics=recent_topics)
            store = getattr(self.memory_service, "store", None)
            if store is None:
                return PersonalizationContext(status="unavailable", recent_topics=recent_topics)
            workspaces = tuple(principal.readable_workspaces())
            if not workspaces:
                return PersonalizationContext(status="suppressed", recent_topics=recent_topics)
            states = [store.get_scope_state(principal.owner_id, ws) for ws in workspaces]
            states = [item for item in states if item is not None]
            generations = tuple(
                (item.workspace_id, item.mutation_generation, item.deletion_generation)
                for item in states
            )
            cache_key = (principal.owner_id, principal.workspace_id, workspaces, generations)
            with self._lock:
                cached_entry = self._profile_cache.get(cache_key)
                cached = (
                    cached_entry[0]
                    if cached_entry is not None and cached_entry[1] > time.monotonic()
                    else None
                )
                if cached_entry is not None and cached is None:
                    self._profile_cache.pop(cache_key, None)
            if cached is None:
                cached = self._load_profile(store, principal, workspaces, states)
                with self._lock:
                    if len(self._profile_cache) >= 32:
                        self._profile_cache.pop(next(iter(self._profile_cache)))
                    self._profile_cache[cache_key] = (cached, time.monotonic() + self._profile_ttl_seconds)
            return cached.model_copy(update={"recent_topics": recent_topics})
        except Exception:
            return PersonalizationContext(status="unavailable", recent_topics=recent_topics)

    @staticmethod
    def _load_profile(
        store: Any,
        principal: PrincipalScope,
        workspaces: Tuple[str, ...],
        states: List[Any],
    ) -> PersonalizationContext:
        names: List[ContextMemory] = []
        preferences: List[ContextMemory] = []
        with store.read_connection() as con:
            for ws in workspaces:
                scope = store._get_scope_state_in_tx(con, principal.owner_id, ws)
                if scope is None:
                    continue
                rows = con.execute(
                    """
                    SELECT * FROM memories
                    WHERE owner_id = ? AND workspace_id = ?
                      AND subject_entity_id = ?
                      AND lifecycle = 'current'
                      AND index_policy = 'normal'
                      AND (predicate = 'person.name' OR use_scope = 'response_default')
                      AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY updated_at DESC
                    LIMIT 24;
                    """,
                    (principal.owner_id, ws, scope.self_entity_id, _now_iso()),
                ).fetchall()
                entity_names = store.load_entity_names_with_revs(con, principal.owner_id, ws)
                context_labels = store.load_context_labels(con, principal.owner_id, ws)
                for row in rows:
                    memory = row_to_memory(row)
                    predicate = str(memory.predicate or "")
                    if predicate == "person.name":
                        value = _clean(memory.value_text or "", 120)
                        if value:
                            names.append(
                                ContextMemory(
                                    memory_id=memory.memory_id,
                                    revision=memory.revision,
                                    predicate=predicate,
                                    claim=f"Preferred name: {value}",
                                )
                            )
                        continue
                    if predicate.startswith("contact."):
                        continue
                    try:
                        claim, _, _ = render_memory_text(
                            memory,
                            entity_names,
                            context_labels.get(memory.context_id),
                            {},
                        )
                    except (TypeError, ValueError):
                        continue
                    claim = _clean(claim, 240)
                    if claim:
                        preferences.append(
                            ContextMemory(
                                memory_id=memory.memory_id,
                                revision=memory.revision,
                                predicate=predicate,
                                claim=claim,
                            )
                        )

        unique_names = _unique_context_memories(names)
        unique_preferences = _unique_context_memories(preferences)
        generation = max((int(item.mutation_generation) for item in states), default=0)
        deletion_generation = max((int(item.deletion_generation) for item in states), default=0)
        status = "empty"
        preferred_name = unique_names[0] if unique_names else None
        if len({item.claim for item in unique_names}) > 1:
            status = "conflicting"
            preferred_name = None
        elif preferred_name or unique_preferences:
            status = "available"
        return PersonalizationContext(
            status=status,
            preferred_name=preferred_name,
            response_preferences=unique_preferences[:6],
            generation=generation,
            deletion_generation=deletion_generation,
        )

    def _agenda(self, state: Any) -> AgendaContext:
        now = datetime.now(timezone.utc)
        timezone_name = "UTC"
        tasks: List[Dict[str, Any]] = []
        if self.agenda_source is not None:
            try:
                tasks = list(self.agenda_source.list_tasks(filter_mode="open"))[:50]
                for item in tasks:
                    candidate = str(item.get("timezone") or "").strip()
                    if candidate:
                        timezone_name = candidate
                        break
            except Exception:
                return AgendaContext(status="unavailable", date=now.date().isoformat())
        try:
            local_now = now.astimezone(_timezone(timezone_name))
        except (TypeError, ValueError):
            timezone_name = "UTC"
            local_now = now
        today = local_now.date()

        active_task = None
        task_state = getattr(state, "task", None)
        plan = list(getattr(state, "plan", []) or [])
        objective = str(getattr(task_state, "objective", "") or "").strip()
        if objective and plan:
            active_task = AgendaItem(
                item_id="active-task",
                title=_clean(objective, 180),
                status="in_progress",
                source="main_task",
                source_ref=str(getattr(state, "session_id", "") or "") or None,
            )

        due_today: List[AgendaItem] = []
        reminders: List[AgendaItem] = []
        for task in tasks:
            if str(task.get("status") or "").lower() in {"completed", "cancelled"}:
                continue
            due_dt = _parse_datetime(task.get("due_at"), timezone_name)
            if due_dt is not None and due_dt.date() <= today:
                due_today.append(_agenda_item(task, source="task"))
            reminder_dt = _parse_datetime(task.get("reminder_at"), timezone_name)
            if (
                reminder_dt is not None
                and reminder_dt >= local_now
                and str(task.get("reminder_status") or "") == "scheduled"
            ):
                reminders.append(_agenda_item(task, source="reminder"))
        status = "available" if active_task or due_today or reminders else ("empty" if self.agenda_source is not None else "unavailable")
        return AgendaContext(
            status=status,
            date=today.isoformat(),
            timezone=timezone_name,
            active_task=active_task,
            tasks_due_today=due_today[:5],
            upcoming_reminders=reminders[:5],
        )


def _agenda_item(task: Dict[str, Any], *, source: Literal["task", "reminder"]) -> AgendaItem:
    return AgendaItem(
        item_id=str(task.get("id") or ""),
        title=_clean(str(task.get("title") or "Untitled task"), 160),
        status=str(task.get("status") or "open"),
        due_at=task.get("due_at") or task.get("reminder_at"),
        priority=str(task.get("priority") or "") or None,
        source=source,
        source_ref=str(task.get("source_chat_id") or "") or None,
    )


def _recent_topics(turns: List[ChatMessageContext]) -> List[str]:
    topics: List[str] = []
    for item in reversed(turns):
        if item.role != "user":
            continue
        topic = _clean(item.content, 96)
        if topic and topic not in topics:
            topics.append(topic)
        if len(topics) == 3:
            break
    return list(reversed(topics))


def _unique_context_memories(items: List[ContextMemory]) -> List[ContextMemory]:
    result: List[ContextMemory] = []
    seen = set()
    for item in items:
        key = (item.memory_id, item.revision)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _parse_datetime(value: Any, timezone_name: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        text = str(value).replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
        tz = _timezone(timezone_name)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tz)
        return parsed.astimezone(tz)
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        return None


def _timezone(name: str):
    clean = str(name or "UTC").strip()
    if clean.upper() in {"UTC", "GMT", "Z"}:
        return timezone.utc
    try:
        return ZoneInfo(clean)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean(value: str, limit: int) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]

