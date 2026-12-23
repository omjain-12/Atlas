"""Durable action outcome ledger and write-reconciliation state machine."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
import json
from pathlib import Path
import threading
import uuid
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class ActionOutcomeStatus(str, Enum):
    PREPARED = "prepared"
    ATTEMPTED = "attempted"
    CONFIRMED = "confirmed"
    UNCERTAIN = "uncertain"
    CONFIRMED_ABSENT = "confirmed_absent"
    HALTED = "halted"


class ActionOutcomeRecord(BaseModel):
    action_id: str = Field(default_factory=lambda: f"act_{uuid.uuid4().hex[:10]}")
    step_id: str = ""
    operation_key: str = ""
    tool_name: str = ""
    object_key: str = ""
    target_account: str = ""
    target_url: str = ""
    starting_state: Dict[str, Any] = Field(default_factory=dict)
    intended_change: Dict[str, Any] = Field(default_factory=dict)
    status: ActionOutcomeStatus = ActionOutcomeStatus.PREPARED
    evidence: str = ""
    unresolved_condition: str = ""
    reconciliation_attempts: int = 0
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ActionOutcomeLedger:
    """Thread-safe persisted ledger tracking consequential mutations across retries."""

    def __init__(self, path: Optional[str | Path] = None) -> None:
        self._path = Path(path) if path else None
        self._lock = threading.RLock()
        self._records: Dict[str, ActionOutcomeRecord] = {}
        if self._path and self._path.is_file():
            self._load()

    def _load(self) -> None:
        if not self._path or not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    rec = ActionOutcomeRecord.model_validate(item)
                    self._records[rec.action_id] = rec
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        if not self._path:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = [rec.model_dump(mode="json") for rec in self._records.values()]
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._path)

    def prepare(
        self,
        *,
        step_id: str = "",
        operation_key: str = "",
        tool_name: str = "",
        object_key: str = "",
        target_account: str = "",
        target_url: str = "",
        starting_state: Optional[Dict[str, Any]] = None,
        intended_change: Optional[Dict[str, Any]] = None,
    ) -> ActionOutcomeRecord:
        with self._lock:
            rec = ActionOutcomeRecord(
                step_id=step_id,
                operation_key=operation_key,
                tool_name=tool_name,
                object_key=object_key,
                target_account=target_account,
                target_url=target_url,
                starting_state=dict(starting_state or {}),
                intended_change=dict(intended_change or {}),
                status=ActionOutcomeStatus.PREPARED,
            )
            self._records[rec.action_id] = rec
            self._save()
            return rec

    def mark_attempted(self, action_id: str) -> Optional[ActionOutcomeRecord]:
        return self._transition(action_id, ActionOutcomeStatus.ATTEMPTED)

    def mark_confirmed(self, action_id: str, evidence: str = "") -> Optional[ActionOutcomeRecord]:
        return self._transition(action_id, ActionOutcomeStatus.CONFIRMED, evidence=evidence)

    def mark_uncertain(
        self,
        action_id: str,
        unresolved_condition: str,
        *,
        target_url: str = "",
    ) -> Optional[ActionOutcomeRecord]:
        return self._transition(
            action_id,
            ActionOutcomeStatus.UNCERTAIN,
            unresolved_condition=unresolved_condition,
            target_url=target_url,
        )

    def reconcile(
        self,
        action_id: str,
        *,
        present: Optional[bool],
        evidence: str = "",
        unresolved_condition: str = "",
    ) -> Optional[ActionOutcomeRecord]:
        with self._lock:
            rec = self._records.get(action_id)
            if rec is None:
                return None
            rec.reconciliation_attempts += 1
            rec.updated_at = datetime.now(timezone.utc)
            if present is True:
                rec.status = ActionOutcomeStatus.CONFIRMED
                rec.evidence = evidence or "Reconciled as already present on target object."
                rec.unresolved_condition = ""
            elif present is False:
                rec.status = ActionOutcomeStatus.CONFIRMED_ABSENT
                rec.evidence = evidence or "Reconciled as absent on target object."
                rec.unresolved_condition = ""
            else:
                rec.status = ActionOutcomeStatus.HALTED
                rec.unresolved_condition = (
                    unresolved_condition
                    or "Target object state remained uncertain after reconciliation."
                )
            self._save()
            return rec

    def _transition(
        self,
        action_id: str,
        status: ActionOutcomeStatus,
        *,
        evidence: str = "",
        unresolved_condition: str = "",
        target_url: str = "",
    ) -> Optional[ActionOutcomeRecord]:
        with self._lock:
            rec = self._records.get(action_id)
            if rec is None:
                return None
            rec.status = status
            if evidence:
                rec.evidence = evidence
            if unresolved_condition:
                rec.unresolved_condition = unresolved_condition
            if target_url:
                rec.target_url = target_url
            rec.updated_at = datetime.now(timezone.utc)
            self._save()
            return rec

    def upsert_many(self, raw_records: List[Dict[str, Any]]) -> None:
        with self._lock:
            changed = False
            for item in raw_records or []:
                if not isinstance(item, dict):
                    continue
                rec = ActionOutcomeRecord.model_validate(item)
                self._records[rec.action_id] = rec
                changed = True
            if changed:
                self._save()

    def pending_reconciliations(
        self,
        *,
        operation_key: str = "",
        object_key: str = "",
    ) -> List[ActionOutcomeRecord]:
        with self._lock:
            return [
                rec
                for rec in self._records.values()
                if rec.status == ActionOutcomeStatus.UNCERTAIN
                and (not operation_key or rec.operation_key == operation_key)
                and (not object_key or rec.object_key == object_key)
            ]

    def halted_objects(self) -> set[str]:
        with self._lock:
            return {
                rec.object_key or rec.target_url or rec.operation_key
                for rec in self._records.values()
                if rec.status == ActionOutcomeStatus.HALTED
                and (rec.object_key or rec.target_url or rec.operation_key)
            }

    def is_object_blocked(self, object_key: str = "", operation_key: str = "") -> Optional[ActionOutcomeRecord]:
        with self._lock:
            for rec in reversed(list(self._records.values())):
                if rec.status in {ActionOutcomeStatus.UNCERTAIN, ActionOutcomeStatus.HALTED}:
                    if (object_key and rec.object_key == object_key) or (
                        operation_key and rec.operation_key == operation_key
                    ):
                        return rec
            return None

    def serialize(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [rec.model_dump(mode="json") for rec in self._records.values()]
