"""Isolated offline fixtures. Never open the real profile, a browser, or a provider."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import socket

import pytest

from memory import (CaptureRequest, ExtractionProposal, InspectRequest, MemoryService,
                    MemorySettingsUpdate, PrincipalScope, ProposedAssertion)


@dataclass
class Clock:
    now: datetime = datetime(2026, 12, 24, tzinfo=timezone.utc)

    def __call__(self):
        return self.now.isoformat()

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class Harness:
    def __init__(self, root):
        self.root = root
        self.clock = Clock()
        self.service = MemoryService(db_path=root / "memory.sqlite3", owner_id="alice", clock=self.clock)
        self.principal = self.enable("alice", "work")

    def enable(self, owner="alice", workspace="work"):
        p = PrincipalScope(owner_id=owner, workspace_id=workspace)
        self.service.update_settings(p, MemorySettingsUpdate(
            memory_enabled=True, capture_enabled=True, retrieval_enabled=True))
        return p

    def request(self, value="concise", predicate="preference.response_style", principal=None, **kwargs):
        assertion_options = kwargs.pop("assertion_options", {})
        return CaptureRequest(
            principal=principal or self.principal, conversation_id=kwargs.pop("conversation_id", "seed"),
            message_pos=kwargs.pop("message_pos", 1), source_time=self.clock(),
            source_text=f"Remember my {predicate}: {value}",
            precomputed_proposal=ExtractionProposal(proposed_assertions=[ProposedAssertion(
                subject_ref="self", predicate=predicate, value_text=value,
                capture_mode="explicit", **assertion_options)]), **kwargs)

    def save(self, *args, **kwargs):
        return self.service.capture(self.request(*args, **kwargs))

    def items(self, principal=None):
        return self.service.inspect(InspectRequest(principal=principal or self.principal, limit=1000)).items

    def contact(self):
        receipt = self.service.save_explicit_contact(self.principal, person_name="Priya Rao",
            predicate="contact.email", value="priya.synthetic@example.com", organization_name="Acme")
        assert receipt.status == "committed", receipt
        return next(x for x in self.items() if x.predicate == "contact.email")


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def blocked(*args, **kwargs):
        raise AssertionError("Network access is forbidden in memory_regression")
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setenv("ATLAS_MEMORY_OWNER_ID", "regression-only")
    monkeypatch.setenv("MAIN_AGENT_TRACE_DIR", str(tmp_path / "traces"))


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path)
    yield harness
    harness.service.store.close()
