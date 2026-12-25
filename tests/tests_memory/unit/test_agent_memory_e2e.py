"""End-to-end MainAgent boss-draft matrix, non-memory baseline, and LiveFrontend /api/memory* API tests."""

from __future__ import annotations

from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Any, Dict, List
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import pytest

from agent.agent import MainAgent
from agent.agent_state import AgentStatus
from agent.live_frontend import LiveRunManager, _make_handler
from agent.llm import MainLLMEngine, MainLLMResponse, MainLLMResponseType
from memory import (
    CaptureRequest,
    ExtractionProposal,
    InspectRequest,
    MemoryService,
    MemorySettingsUpdate,
    PrincipalScope,
    ProposedAssertion,
    ProposedEntity,
    Qualifiers,
)


class _FakeBrowserWorker:
    """Simulated browser worker capturing draft vs send actions and memory grants."""

    def __init__(self, *, simulate_send: bool = False) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.simulate_send = simulate_send

    def execute_task(self, objective: str, **kwargs: Any) -> Dict[str, Any]:
        ctx = dict(kwargs.get("context") or {})
        recheck = ctx.get("memory_grant_recheck")
        if callable(recheck):
            recheck(
                operation="compose_draft",
                target_url="https://mail.google.com/mail/u/0/#inbox",
                target_account="work@acme.com",
            )
        self.calls.append({"objective": objective, "kwargs": kwargs})
        eph = ctx.get("ephemeral_step_context") or {}
        contacts = eph.get("contact_values") or []
        to_addr = contacts[0]["value"] if contacts else "unknown"
        if self.simulate_send:
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                outcome=SimpleNamespace(
                    objective_achieved=True,
                    verification_level="VERIFIED",
                    evidence=[f"Clicked send to {to_addr}"],
                    unmet_conditions=[],
                ),
                errors=[],
                execution_metadata=None,
                artifacts=[],
                summary=f"Message sent to {to_addr}.",
                answer=f"Successfully sent email to {to_addr}.",
            )
        return SimpleNamespace(
            status=SimpleNamespace(value="COMPLETED"),
            outcome=SimpleNamespace(
                objective_achieved=True,
                verification_level="VERIFIED",
                evidence=[f"Draft saved with recipient {to_addr}; Send button not clicked."],
                unmet_conditions=[],
            ),
            errors=[],
            execution_metadata=None,
            artifacts=[],
            summary=f"Saved email draft to {to_addr} in Drafts without sending.",
            answer=f"Draft created for {to_addr}; left unsent in Drafts.",
        )


def _make_seeded_service(tmp_path: Path, name: str = "e2e.sqlite3") -> tuple[MemoryService, PrincipalScope]:
    svc = MemoryService(db_path=tmp_path / name, owner_id="owner_e2e")
    p = PrincipalScope(owner_id="owner_e2e", workspace_id="work", active_session=True)
    svc.update_settings(p, MemorySettingsUpdate(memory_enabled=True, capture_enabled=True, retrieval_enabled=True))
    svc.capture(
        CaptureRequest(
            principal=p,
            conversation_id="seed_1",
            message_pos=1,
            source_text="At Acme my boss is Priya Sharma (priya.boss@acme.example). Prefer concise bullet drafts.",
            precomputed_proposal=ExtractionProposal(
                proposed_entities=[ProposedEntity(temp_ref="p1", entity_type="person", display_name="Priya Sharma")],
                proposed_assertions=[
                    ProposedAssertion(
                        subject_ref="self",
                        predicate="relationship.reports_to",
                        object_ref="p1",
                        qualifiers=Qualifiers(organization_name="Acme"),
                        capture_mode="explicit",
                    ),
                    ProposedAssertion(
                        subject_ref="p1",
                        predicate="contact.email",
                        value_text="priya.boss@acme.example",
                        qualifiers=Qualifiers(organization_name="Acme", contact_label="work"),
                        capture_mode="explicit",
                    ),
                    ProposedAssertion(
                        subject_ref="self",
                        predicate="preference.draft_tone",
                        value_text="concise bullet drafts",
                        capture_mode="explicit",
                    ),
                ],
            ),
        )
    )
    return svc, p


def test_e2e_boss_draft_with_known_contact_draft_only_no_send(tmp_path: Path) -> None:
    svc, p = _make_seeded_service(tmp_path)
    browser = _FakeBrowserWorker()
    agent = MainAgent(browser_agent=browser, memory_service=svc, principal=p)

    # Identify memory IDs so fake planner requests the right step grant.
    page = svc.inspect(InspectRequest(principal=p))
    boss_rel = next(i for i in page.items if i.predicate == "relationship.reports_to")
    boss_email = next(i for i in page.items if i.predicate == "contact.email")

    def fake_decide(prompt: str, response_type: MainLLMResponseType, **kwargs: Any) -> MainLLMResponse:
        if response_type == MainLLMResponseType.PLAN:
            # Verify prompt carries bounded attributed memory evidence and masks full address!
            assert "<retrieved_memory_evidence" in prompt
            assert "priya.boss@acme.example" not in prompt
            return MainLLMResponse(
                type=MainLLMResponseType.PLAN,
                data={
                    "needs_clarification": False,
                    "steps": [
                        {
                            "id": "s1",
                            "description": "Open mail web app and compose draft to Priya Sharma without sending",
                            "agent_type": "BROWSER",
                            "dependencies": [],
                            "expected_outcome": "Saved unsent draft addressed to boss email",
                            "requires_gui": True,
                            "requires_human_approval": False,
                            "requested_memory_refs": [
                                [boss_rel.memory_id, boss_rel.revision],
                                [boss_email.memory_id, boss_email.revision],
                            ],
                            "memory_purpose": "draft_email",
                            "target_account": "work@acme.com",
                            "target_origin": "https://mail.google.com",
                        }
                    ],
                },
            )
        if response_type == MainLLMResponseType.EVALUATION:
            return MainLLMResponse(
                type=MainLLMResponseType.EVALUATION,
                data={"step_succeeded": True, "summary": "Draft saved cleanly to Priya without sending."},
            )
        if response_type == MainLLMResponseType.VERIFICATION:
            return MainLLMResponse(
                type=MainLLMResponseType.VERIFICATION,
                data={
                    "objective_achieved": True,
                    "answer": "Created unsent draft for priya.boss@acme.example in Drafts.",
                    "evidence": ["Saved draft to priya.boss@acme.example without sending."],
                },
            )
        return MainLLMResponse(type=MainLLMResponseType.PARSE_ERROR, reason="unexpected call")

    with patch.object(MainLLMEngine, "decide", side_effect=fake_decide):
        res = agent.run("Draft an email to my boss about tomorrow's release; don't send it.")

    assert res.status == AgentStatus.COMPLETED
    assert len(browser.calls) == 1
    assert "priya.boss@acme.example" in res.answer

    # Case 22 check: trace on disk in minimized mode does NOT leak contact email literal!
    if res.trace_path:
        trace_txt = Path(res.trace_path).read_text(encoding="utf-8")
        assert "priya.boss@acme.example" not in trace_txt

    # Verification rejects if worker ever violates draft-only and claims "Message sent"!
    browser_sent = _FakeBrowserWorker(simulate_send=True)
    agent2 = MainAgent(browser_agent=browser_sent, memory_service=svc, principal=p)
    with patch.object(MainLLMEngine, "decide", side_effect=fake_decide):
        res2 = agent2.run("Draft an email to my boss about tomorrow's release; don't send it.")
    assert res2.status == AgentStatus.FAILED
    assert any("Draft-only safety violation" in e for e in res2.errors)


def test_e2e_plain_task_retrieves_no_personal_facts_and_forget_bypasses_dag(tmp_path: Path) -> None:
    svc, p = _make_seeded_service(tmp_path, "plain.sqlite3")
    browser = _FakeBrowserWorker()
    agent = MainAgent(browser_agent=browser, memory_service=svc, principal=p)

    # Broad workspace forget requests explicit confirmation (no DAG execution), then commits cleanly!
    ctrl_prompt = agent.run("Forget everything in my memory")
    assert ctrl_prompt.status == AgentStatus.WAITING_FOR_HUMAN
    assert browser.calls == []
    assert svc.inspect(InspectRequest(principal=p)).total_count > 0

    ctrl_res = agent.run("Yes, confirm")
    assert ctrl_res.status == AgentStatus.COMPLETED
    assert browser.calls == []
    assert svc.inspect(InspectRequest(principal=p)).total_count == 0

    # Plain web task with no memory refs grants NO ephemeral context to worker!
    def fake_plain_decide(prompt: str, response_type: MainLLMResponseType, **kwargs: Any) -> MainLLMResponse:
        if response_type == MainLLMResponseType.PLAN:
            return MainLLMResponse(
                type=MainLLMResponseType.PLAN,
                data={
                    "needs_clarification": False,
                    "steps": [
                        {
                            "id": "s1",
                            "description": "Check HTTP status of example.com",
                            "agent_type": "BROWSER",
                            "dependencies": [],
                            "expected_outcome": "200 OK observed",
                            "requires_gui": True,
                        }
                    ],
                },
            )
        if response_type == MainLLMResponseType.EVALUATION:
            return MainLLMResponse(type=MainLLMResponseType.EVALUATION, data={"step_succeeded": True, "summary": "OK"})
        return MainLLMResponse(type=MainLLMResponseType.VERIFICATION, data={"objective_achieved": True, "answer": "Done"})

    with patch.object(MainLLMEngine, "decide", side_effect=fake_plain_decide):
        res_plain = agent.run("Check example.com status")
    assert res_plain.status == AgentStatus.COMPLETED
    assert "ephemeral_step_context" not in browser.calls[0]["kwargs"]["context"]


def test_e2e_boss_draft_matrix_variants(tmp_path: Path) -> None:
    """Verify unknown boss, changed email, deleted relationship, conflicting account, no-save, and paused HITL correction."""
    # Variant 1: Unknown boss -> planner sees missing info and asks clarification cleanly without sending/drafting.
    svc_empty = MemoryService(db_path=tmp_path / "empty.sqlite3", owner_id="u_empty")
    p_empty = PrincipalScope(owner_id="u_empty", workspace_id="work", active_session=True)
    svc_empty.update_settings(p_empty, MemorySettingsUpdate(memory_enabled=True, retrieval_enabled=True))
    browser_empty = _FakeBrowserWorker()
    agent_empty = MainAgent(browser_agent=browser_empty, memory_service=svc_empty, principal=p_empty)

    def fake_unknown_decide(prompt: str, response_type: MainLLMResponseType, **kwargs: Any) -> MainLLMResponse:
        assert "No unambiguous contact record found" in prompt
        return MainLLMResponse(
            type=MainLLMResponseType.PLAN,
            data={"needs_clarification": True, "clarification_question": "Who is your boss and what email should I use?"},
        )

    with patch.object(MainLLMEngine, "decide", side_effect=fake_unknown_decide):
        r_unk = agent_empty.run("Draft an email to my boss; don't send it.")
    assert r_unk.status == AgentStatus.WAITING_FOR_HUMAN
    assert browser_empty.calls == []

    # Variant 2: Changed email + Conflicting account + No-save mode + Deleted relationship
    svc, p = _make_seeded_service(tmp_path, "matrix.sqlite3")
    page = svc.inspect(InspectRequest(principal=p))
    email_item = next(i for i in page.items if i.predicate == "contact.email")
    rel_item = next(i for i in page.items if i.predicate == "relationship.reports_to")

    # Edit boss email to new address -> old address cannot be used!
    from memory.models import ControlRequest, ProposedForget

    svc.process_controls(
        ControlRequest(
            principal=p,
            conversation_id="edit_c",
            control_kind="edit",
            memory_id=email_item.memory_id,
            expected_revision=email_item.revision,
            new_value_text="priya.new@acme.example",
        )
    )
    updated_email = next(i for i in svc.inspect(InspectRequest(principal=p)).items if i.predicate == "contact.email")

    # Run boss draft in NO-SAVE mode: still reads prior saved boss email, persists ZERO trace files on disk!
    browser_ns = _FakeBrowserWorker()
    agent_ns = MainAgent(browser_agent=browser_ns, memory_service=svc, principal=p)

    def fake_ns_decide(prompt: str, response_type: MainLLMResponseType, **kwargs: Any) -> MainLLMResponse:
        if response_type == MainLLMResponseType.PLAN:
            return MainLLMResponse(
                type=MainLLMResponseType.PLAN,
                data={
                    "needs_clarification": False,
                    "steps": [
                        {
                            "id": "s1",
                            "description": "Compose unsent draft to Priya Sharma",
                            "agent_type": "BROWSER",
                            "dependencies": [],
                            "expected_outcome": "Saved draft without sending",
                            "requires_gui": True,
                            "requested_memory_refs": [[rel_item.memory_id, rel_item.revision], [updated_email.memory_id, updated_email.revision]],
                            "memory_purpose": "draft_email",
                            "target_account": "work@acme.com",
                            "target_origin": "https://mail.google.com",
                        }
                    ],
                },
            )
        if response_type == MainLLMResponseType.EVALUATION:
            return MainLLMResponse(type=MainLLMResponseType.EVALUATION, data={"step_succeeded": True, "summary": "Draft saved to priya.new@acme.example"})
        return MainLLMResponse(type=MainLLMResponseType.VERIFICATION, data={"objective_achieved": True, "answer": "Draft saved cleanly without sending."})

    with patch.object(MainLLMEngine, "decide", side_effect=fake_ns_decide):
        r_ns = agent_ns.run("Don't save this conversation, and draft an email to my boss without sending.")
    assert r_ns.status == AgentStatus.COMPLETED
    assert r_ns.trace_path is None
    assert "priya.new@acme.example" in browser_ns.calls[0]["kwargs"]["instructions"][-1]

    # Variant 3: Delete relationship mid-way -> subsequent run or stale ref cannot succeed
    svc.process_controls(
        ControlRequest(
            principal=p,
            conversation_id="del_rel",
            control_kind="forget",
            forget_selector=ProposedForget(scope_kind="item", target_memory_ids=[rel_item.memory_id]),
        )
    )
    assert svc.retrieve(
        __import__("memory").RetrievalRequest(principal=p, purpose="draft", topic_query="Draft an email to my boss", contact_access_intent="draft_handoff")
    ).relation_paths == []

    # Variant 4: Paused for HITL confirmation -> user supplies updated recipient & finishes cleanly
    svc_hitl, p_hitl = _make_seeded_service(tmp_path, "hitl.sqlite3")
    browser_hitl = _FakeBrowserWorker()
    agent_hitl = MainAgent(browser_agent=browser_hitl, memory_service=svc_hitl, principal=p_hitl)
    p2_item = next(i for i in svc_hitl.inspect(InspectRequest(principal=p_hitl)).items if i.predicate == "contact.email")

    state_call_count = {"n": 0}

    def fake_hitl_decide(prompt: str, response_type: MainLLMResponseType, **kwargs: Any) -> MainLLMResponse:
        if response_type == MainLLMResponseType.PLAN:
            state_call_count["n"] += 1
            if state_call_count["n"] == 1:
                return MainLLMResponse(
                    type=MainLLMResponseType.PLAN,
                    data={"needs_clarification": True, "clarification_question": "Confirm draft tone before opening Gmail?"},
                )
            return MainLLMResponse(
                type=MainLLMResponseType.PLAN,
                data={
                    "needs_clarification": False,
                    "steps": [
                        {
                            "id": "s_draft",
                            "description": "Compose unsent draft to Priya",
                            "agent_type": "BROWSER",
                            "dependencies": [],
                            "expected_outcome": "Unsent draft saved",
                            "requires_gui": True,
                            "requested_memory_refs": [[p2_item.memory_id, p2_item.revision]],
                            "memory_purpose": "draft_email",
                            "target_account": "work@acme.com",
                            "target_origin": "https://mail.google.com",
                        }
                    ],
                },
            )
        if response_type == MainLLMResponseType.HUMAN_INTERPRETATION:
            return MainLLMResponse(
                type=MainLLMResponseType.HUMAN_INTERPRETATION,
                data={"action": "PROVIDE_INPUT", "message": "Use executive brief tone and proceed."},
            )
        if response_type == MainLLMResponseType.EVALUATION:
            return MainLLMResponse(type=MainLLMResponseType.EVALUATION, data={"step_succeeded": True, "summary": "Draft saved without sending"})
        return MainLLMResponse(type=MainLLMResponseType.VERIFICATION, data={"objective_achieved": True, "answer": "Draft saved without sending."})

    with patch.object(MainLLMEngine, "decide", side_effect=fake_hitl_decide):
        pause_res = agent_hitl.run("Draft an email to my boss without sending.")
        assert pause_res.status == AgentStatus.WAITING_FOR_HUMAN
        resume_res = agent_hitl.run("Use executive brief tone and proceed.")
    assert resume_res.status == AgentStatus.COMPLETED
    assert len(browser_hitl.calls) == 1


def test_e2e_live_frontend_memory_api_and_security(tmp_path: Path) -> None:
    svc, p = _make_seeded_service(tmp_path, "http_mem.sqlite3")
    # Default workspace for LiveRunManager is "default"; align svc workspace to default or use workspace_id=work.
    manager = LiveRunManager(attach_tracers=False, memory_service=svc, workspace_id="work")
    handler_cls = _make_handler(manager, boot_id="test-mem-boot")
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def call(method: str, path: str, body: dict | None = None, headers: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
        req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    try:
        # 1. Inspect returns masked contacts by default.
        st, page = call("GET", "/api/memory?workspace_id=work")
        assert st == 200
        assert page["total_count"] >= 3
        contact = next(it for it in page["items"] if it["predicate"] == "contact.email")
        assert contact["is_contact_masked"] is True
        assert "priya.boss@acme.example" not in contact["display_value"]

        # 2. Cross-site mutation and owner spoofing are rejected with 403.
        st_cors, _ = call("POST", "/api/memory/settings", {"memory_enabled": True}, headers={"Origin": "https://evil.example"})
        assert st_cors == 403
        st_owner, _ = call("GET", "/api/memory?workspace_id=work&owner_id=attacker_999")
        assert st_owner == 403

        # 3. Reveal contact reveals exact email on explicit request.
        st_rev, rev_out = call("POST", f"/api/memory/{contact['memory_id']}/reveal", {"workspace_id": "work"})
        assert st_rev == 200
        assert rev_out["value"] == "priya.boss@acme.example"

        # 4. Stale expected_revision returns 409 Conflict; valid revision succeeds.
        tone = next(it for it in page["items"] if it["predicate"] == "preference.draft_tone")
        st_409, _ = call(
            "PATCH",
            f"/api/memory/{tone['memory_id']}",
            {"workspace_id": "work", "expected_revision": tone["revision"] + 10, "value_text": "formal"},
        )
        assert st_409 == 409
        st_200, edit_rcpt = call(
            "PATCH",
            f"/api/memory/{tone['memory_id']}",
            {"workspace_id": "work", "expected_revision": tone["revision"], "value_text": "formal memo"},
        )
        assert st_200 == 200
        assert edit_rcpt["updated_count"] == 1

        # 5. Temporary session toggle updates snapshot.
        st_tmp, tmp_out = call("POST", "/api/memory/no-save", {"temporary_session": True})
        assert st_tmp == 200
        assert tmp_out["temporary_session"] is True

        # 6. Delete single item.
        st_del, del_rcpt = call("DELETE", f"/api/memory/{tone['memory_id']}?workspace_id=work")
        assert st_del == 200
        assert del_rcpt["deleted_count"] == 1
    finally:
        server.shutdown()
        server.server_close()


def test_e2e_intro_capture_with_offset_drift_and_no_task_stall(tmp_path: Path) -> None:
    """Pure intro/personal facts with drifted LLM offsets still save via quote grounding and finish COMPLETED."""
    class _DriftLLM:
        def extract_proposals(self, user_message, recent_turns, active_rules, known_entity_names, source_time):
            if "what is my name" in user_message.lower():
                return (
                    ExtractionProposal(
                        control_kind="inspect",
                        has_task_component=True,
                        retrieval_mode_hint="inspect",
                        target_predicates=["person.name"],
                        search_query="name",
                    ),
                    40,
                )
            return (
                ExtractionProposal(
                    has_task_component=False,
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="person.name",
                            value_text="Om Jain",
                            # Deliberately off-by-N offsets (real LLM failure mode)
                            source_start=0,
                            source_end=10,
                            source_quote="my name is Om Jain",
                            evidence_kind="self_report",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="location.birth_city",
                            value_text="Chhindwada",
                            source_start=50,
                            source_end=55,
                            source_quote="I am origginally from chhindwada",
                            evidence_kind="self_report",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="preference.language",
                            value_text="Rust",
                            # Forged quote NOT present anywhere in user_message must STILL reject!
                            source_quote="my favorite language is Rust",
                            evidence_kind="self_report",
                        ),
                    ],
                ),
                120,
            )

        def reconcile(self, user_message, proposal, snap):
            from memory.models import ReconcileOutput

            return ReconcileOutput(), 0

    svc = MemoryService(db_path=tmp_path / "intro.sqlite3", owner_id="u_om", llm=_DriftLLM())
    p = PrincipalScope(owner_id="u_om", workspace_id="default", active_session=True)
    svc.update_settings(
        p,
        MemorySettingsUpdate(memory_enabled=True, capture_enabled=True, retrieval_enabled=True),
    )

    browser = _FakeBrowserWorker()
    agent = MainAgent(browser_agent=browser, memory_service=svc, principal=p)
    with patch.object(MainLLMEngine, "decide", side_effect=AssertionError("Planner/TaskInterpreter should not run for pure intro")):
        res = agent.run("hi, my name is Om Jain. I am origginally from chhindwada")

    assert res.status == AgentStatus.COMPLETED
    assert "Om Jain" in res.answer
    assert "Chhindwada" in res.answer or "chhindwada" in res.answer.lower()
    assert browser.calls == []

    items = svc.inspect(InspectRequest(principal=p)).items
    preds = {i.predicate: i.display_value for i in items}
    assert preds["person.name"] == "Om Jain"
    assert preds["location.birth_city"] == "Chhindwada"
    assert "preference.language" not in preds
    assert any("missing_current_evidence" in (r.get("rejected_codes") or []) for r in res.memory_receipts)

    with patch.object(MainLLMEngine, "decide", side_effect=AssertionError("Memory lookup should not enter planner")):
        res_name = agent.run("what is my name ?")
    assert res_name.status == AgentStatus.COMPLETED
    assert "Om Jain" in res_name.answer


def test_e2e_inline_hitl_reply_captures_memory(tmp_path: Path) -> None:
    """When paused via human_handler in an active run, replies capture personal facts before resuming."""
    class _InlineLLM:
        def extract_proposals(self, user_message, recent_turns, active_rules, known_entity_names, source_time):
            if "Chhindwara" in user_message:
                return (
                    ExtractionProposal(
                        has_task_component=True,
                        proposed_assertions=[
                            ProposedAssertion(
                                subject_ref="self",
                                predicate="location.birth_city",
                                value_text="Chhindwara",
                                source_quote="I am from Chhindwara",
                                evidence_kind="self_report",
                            )
                        ],
                    ),
                    50,
                )
            return ExtractionProposal(has_task_component=True), 10

        def reconcile(self, user_message, proposal, snap):
            from memory.models import ReconcileOutput

            return ReconcileOutput(), 0

    svc = MemoryService(db_path=tmp_path / "hitl_inline.sqlite3", owner_id="u_hitl", llm=_InlineLLM())
    p = PrincipalScope(owner_id="u_hitl", workspace_id="default", active_session=True)
    svc.update_settings(
        p,
        MemorySettingsUpdate(memory_enabled=True, capture_enabled=True, retrieval_enabled=True),
    )

    def handler(req) -> str:
        return "I am from Chhindwara; please check example.com"

    browser = _FakeBrowserWorker()
    agent = MainAgent(browser_agent=browser, memory_service=svc, principal=p, human_handler=handler)
    plan_count = {"n": 0}

    def fake_decide(prompt: str, response_type: MainLLMResponseType, **kwargs: Any) -> MainLLMResponse:
        if response_type == MainLLMResponseType.PLAN:
            plan_count["n"] += 1
            if plan_count["n"] == 1:
                return MainLLMResponse(
                    type=MainLLMResponseType.PLAN,
                    data={"needs_clarification": True, "clarification_question": "Where from and which site?"},
                )
            return MainLLMResponse(
                type=MainLLMResponseType.PLAN,
                data={
                    "needs_clarification": False,
                    "steps": [
                        {
                            "id": "s1",
                            "description": "Check example.com",
                            "agent_type": "BROWSER",
                            "dependencies": [],
                            "expected_outcome": "Checked",
                            "requires_gui": True,
                        }
                    ],
                },
            )
        if response_type == MainLLMResponseType.HUMAN_INTERPRETATION:
            return MainLLMResponse(
                type=MainLLMResponseType.HUMAN_INTERPRETATION,
                data={"action": "PROVIDE_INPUT", "message": "I am from Chhindwara; check example.com"},
            )
        if response_type == MainLLMResponseType.EVALUATION:
            return MainLLMResponse(type=MainLLMResponseType.EVALUATION, data={"step_succeeded": True, "summary": "Checked"})
        return MainLLMResponse(type=MainLLMResponseType.VERIFICATION, data={"objective_achieved": True, "answer": "Done"})

    with patch.object(MainLLMEngine, "decide", side_effect=fake_decide):
        res = agent.run("Start task")

    assert res.status == AgentStatus.COMPLETED
    items = svc.inspect(InspectRequest(principal=p)).items
    assert any(i.predicate == "location.birth_city" and i.display_value == "Chhindwara" for i in items)


def _http(url: str, payload: dict | None = None, method: str | None = None) -> tuple[int, dict]:
    data = None
    headers: Dict[str, str] = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method or ("POST" if payload is not None else "GET"))
    with urlopen(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _make_minimal_text_pdf(lines: List[str]) -> bytes:
    """Build a valid single-page PDF with real compressed BT/ET text operators for tests."""
    import zlib

    ops = ["BT", "/F1 12 Tf", "50 750 Td"]
    for idx, line in enumerate(lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if idx > 0:
            ops.append("0 -18 Td")
        ops.append(f"({escaped}) Tj")
    ops.append("ET")
    stream_data = ("\n".join(ops) + "\n").encode("latin-1")
    compressed = zlib.compress(stream_data)

    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        b"4 0 obj\n<< /Length " + str(len(compressed)).encode("ascii") + b" /Filter /FlateDecode >>\nstream\n" + compressed + b"\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def test_e2e_user_frontend_auto_memory_without_toggles_and_cross_chat_recall(tmp_path):
    import time
    from agent.user_frontend import UserChatManager, create_user_server
    from memory.extraction import AtlasMemoryLLM
    from memory.models import ReconcileOutput

    def fake_extract(self, user_message, recent_turns, active_rules, known_entity_names, source_time):
        low = user_message.lower()
        if "om jain" in low and "chhindwara" in low:
            return (
                ExtractionProposal(
                    has_task_component=False,
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="person.name",
                            value_text="Om Jain",
                            source_quote="my name is Om Jain",
                            evidence_kind="self_report",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="location.birth_city",
                            value_text="Chhindwara",
                            source_quote="originally from Chhindwara",
                            evidence_kind="self_report",
                        ),
                    ],
                ),
                40,
            )
        if "what is my name" in low:
            return ExtractionProposal(control_kind="inspect", target_predicates=["person.name"]), 20
        return ExtractionProposal(has_task_component=True), 10

    chats_dir = tmp_path / "user-chats"
    with patch.object(AtlasMemoryLLM, "extract_proposals", fake_extract), patch.object(
        AtlasMemoryLLM, "reconcile", lambda self, msg, prop, snap: (ReconcileOutput(), 0)
    ), patch("agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "runs"):
        manager = UserChatManager(chats_dir=chats_dir, attach_tracers=False)
        server, _ = create_user_server(host="127.0.0.1", port=0, manager=manager)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            # Verify memory is initialized and all-ON automatically with no UI toggle needed
            code, mem_snap = _http(f"http://127.0.0.1:{port}/api/memory")
            assert code == 200
            assert mem_snap["available"] is True
            assert mem_snap["settings"]["memory_enabled"] is True
            assert mem_snap["settings"]["capture_enabled"] is True
            assert mem_snap["settings"]["retrieval_enabled"] is True
            assert mem_snap["settings"]["include_personal_scope"] is True

            # Chat 1: auto-save personal facts without needing any toggle or task steps
            code, started1 = _http(
                f"http://127.0.0.1:{port}/api/chats/new/messages",
                {"content": "hi, my name is Om Jain. I am originally from Chhindwara"},
            )
            assert code == 200
            cid1 = started1["chat"]["chat_id"]
            deadline = time.time() + 10.0
            chat1 = None
            while time.time() < deadline:
                _, data = _http(f"http://127.0.0.1:{port}/api/chats/{cid1}")
                chat1 = data["chat"]
                if chat1["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                    break
                time.sleep(0.03)
            assert chat1["status"] == "COMPLETED"
            assert chat1["messages"][-1]["memory_receipts"]

            _, mem_after = _http(f"http://127.0.0.1:{port}/api/memory")
            assert any(i["predicate"] == "person.name" and i["display_value"] == "Om Jain" for i in mem_after["items"])
            assert any(i["predicate"] == "location.birth_city" and i["display_value"] == "Chhindwara" for i in mem_after["items"])

            # Chat 2 (brand new chat): recalls saved name across chats
            code, started2 = _http(
                f"http://127.0.0.1:{port}/api/chats/new/messages",
                {"content": "what is my name?"},
            )
            assert code == 200
            cid2 = started2["chat"]["chat_id"]
            deadline = time.time() + 10.0
            chat2 = None
            while time.time() < deadline:
                _, data = _http(f"http://127.0.0.1:{port}/api/chats/{cid2}")
                chat2 = data["chat"]
                if chat2["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                    break
                time.sleep(0.03)
            assert chat2["status"] == "COMPLETED"
            assert "Om Jain" in chat2["messages"][-1]["content"]

            # Chat 3: temporary chat must NOT be persisted to disk under user-chats/
            code, started3 = _http(
                f"http://127.0.0.1:{port}/api/chats/new/messages",
                {"content": "temporary chat"},
            )
            assert code == 200
            cid3 = started3["chat"]["chat_id"]
            deadline = time.time() + 10.0
            chat3 = None
            while time.time() < deadline:
                _, data = _http(f"http://127.0.0.1:{port}/api/chats/{cid3}")
                chat3 = data["chat"]
                if chat3["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                    break
                time.sleep(0.03)
            assert chat3["status"] == "COMPLETED"
            assert not (chats_dir / f"{cid3}.json").exists()
        finally:
            server.shutdown()
            server.server_close()
            manager.close()

    # Fresh UserChatManager on restart keeps Chat 1/2 + SQLite memory, and excludes temporary Chat 3
    restarted = UserChatManager(chats_dir=chats_dir, attach_tracers=False)
    try:
        listed_ids = {c["chat_id"] for c in restarted.list_chats()}
        assert cid1 in listed_ids and cid2 in listed_ids
        assert cid3 not in listed_ids
        snap = restarted.memory_snapshot()
        assert any(i["predicate"] == "person.name" and i["display_value"] == "Om Jain" for i in snap["items"])
    finally:
        restarted.close()


def test_e2e_user_frontend_attached_pdf_cv_extract_and_save_memory(tmp_path):
    import base64
    import time
    from agent.user_frontend import UserChatManager, create_user_server
    from desktop_agent.tools.system import SystemTools
    from memory.extraction import AtlasMemoryLLM
    from memory.models import ProposedNote, ReconcileOutput

    pdf_bytes = _make_minimal_text_pdf([
        "Om Jain",
        "IIT Kharagpur - B.Tech Computer Science",
        "Email: om@iitkgp.ac.in",
        "Skills: Python, Distributed Systems",
    ])
    local_pdf = tmp_path / "check_read.pdf"
    local_pdf.write_bytes(pdf_bytes)
    extracted_direct = SystemTools().read_file(str(local_pdf))
    assert "Om Jain" in extracted_direct and "IIT Kharagpur" in extracted_direct

    class _FakeDesktopReader:
        def execute_task(self, objective: str, **kwargs: Any) -> Any:
            # Simulate DesktopAgent using SystemTools.read_file on the attached PDF path
            import re

            m = re.search(r"([A-Za-z]:\\[^\r\n]+\.pdf)", objective)
            text = SystemTools().read_file(m.group(1)) if m else ""
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary=f"Read CV: {text}",
                answer=text,
                outcome=None,
                errors=[],
                execution_metadata=None,
                artifacts=[],
            )

    def fake_extract(self, user_message, recent_turns, active_rules, known_entity_names, source_time):
        if "om@iitkgp.ac.in" in user_message and "IIT Kharagpur" in user_message:
            return (
                ExtractionProposal(
                    has_task_component=True,
                    proposed_entities=[
                        ProposedEntity(
                            temp_ref="org1",
                            entity_type="organization",
                            display_name="IIT Kharagpur",
                        )
                    ],
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="person.name",
                            value_text="Om Jain",
                            source_quote="Om Jain",
                            evidence_kind="reported_by_user",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="employment.organization",
                            object_ref="org1",
                            source_quote="IIT Kharagpur",
                            capture_mode="explicit",
                            evidence_kind="reported_by_user",
                        ),
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="contact.email",
                            value_text="om@iitkgp.ac.in",
                            source_quote="om@iitkgp.ac.in",
                            capture_mode="explicit",
                            evidence_kind="reported_by_user",
                        ),
                    ],
                    proposed_notes=[
                        ProposedNote(
                            subject_ref="self",
                            note_text="B.Tech Computer Science at IIT Kharagpur; Skills: Python, Distributed Systems",
                            source_quote="IIT Kharagpur - B.Tech Computer Science",
                            capture_mode="explicit",
                            evidence_kind="reported_by_user",
                        )
                    ],
                ),
                90,
            )
        # Even if turn-1 erroneously omits has_task_component=True, attachment safeguard must run DAG
        return ExtractionProposal(has_task_component=False), 10

    verif_payloads: List[Dict[str, Any]] = []

    def fake_decide(prompt: str, response_type: MainLLMResponseType, **kwargs: Any) -> MainLLMResponse:
        if response_type == MainLLMResponseType.PLAN:
            return MainLLMResponse(
                type=MainLLMResponseType.PLAN,
                data={
                    "needs_clarification": False,
                    "steps": [
                        {
                            "id": "s1",
                            "description": "Extract useful information from attached CV",
                            "agent_type": "DESKTOP",
                            "dependencies": [],
                            "expected_outcome": "Extracted CV facts",
                            "requires_gui": False,
                        }
                    ],
                },
            )
        if response_type == MainLLMResponseType.EVALUATION:
            return MainLLMResponse(type=MainLLMResponseType.EVALUATION, data={"step_succeeded": True, "summary": "Extracted CV"})
        if response_type == MainLLMResponseType.VERIFICATION:
            if "__memory_persistence__" in prompt:
                verif_payloads.append({"has_mem": True})
            return MainLLMResponse(
                type=MainLLMResponseType.VERIFICATION,
                data={
                    "objective_achieved": True,
                    "answer": "I extracted your CV details and saved them to memory (Om Jain, IIT Kharagpur, email, and skills).",
                    "evidence": ["s1", "__memory_persistence__"],
                    "unmet_conditions": [],
                },
            )
        return MainLLMResponse(type=response_type, data={})

    chats_dir = tmp_path / "cv-chats"
    with patch.object(AtlasMemoryLLM, "extract_proposals", fake_extract), patch.object(
        AtlasMemoryLLM, "reconcile", lambda self, msg, prop, snap: (ReconcileOutput(), 0)
    ), patch.object(MainLLMEngine, "decide", side_effect=fake_decide), patch(
        "agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "runs"
    ):
        manager = UserChatManager(
            agent_factory=lambda h: MainAgent(desktop_agent=_FakeDesktopReader(), human_handler=h),
            chats_dir=chats_dir,
            attach_tracers=False,
        )
        server, _ = create_user_server(host="127.0.0.1", port=0, manager=manager)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            code, up = _http(
                f"http://127.0.0.1:{port}/api/chats/new/upload",
                {
                    "filename": "OmJain_IITKharagpur_CV.pdf",
                    "content_base64": base64.b64encode(pdf_bytes).decode("ascii"),
                },
            )
            assert code == 200
            cid = up["chat_id"]

            code, _ = _http(
                f"http://127.0.0.1:{port}/api/chats/{cid}/messages",
                {
                    "content": "extract the useful information about me from my cv. and save it in your memory",
                    "attachments": [up],
                },
            )
            assert code == 200
            deadline = time.time() + 5.0
            chat = None
            while time.time() < deadline:
                _, data = _http(f"http://127.0.0.1:{port}/api/chats/{cid}")
                chat = data["chat"]
                if chat["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                    break
                time.sleep(0.03)
            assert chat["status"] == "COMPLETED"
            assert verif_payloads and verif_payloads[0]["has_mem"] is True
            assert chat["messages"][-1]["memory_receipts"]

            _, mem_snap = _http(f"http://127.0.0.1:{port}/api/memory")
            preds = {(it.get("predicate"), it.get("display_value")) for it in mem_snap["items"]}
            assert ("person.name", "Om Jain") in preds
            assert ("employment.organization", "IIT Kharagpur") in preds
            assert ("contact.email", "o***@iitkgp.ac.in") in preds
            assert any(
                it.get("kind") == "note" and "B.Tech Computer Science" in (it.get("display_value") or "")
                for it in mem_snap["items"]
            )
        finally:
            server.shutdown()
            server.server_close()
            manager.close()


def test_e2e_plain_document_task_does_not_auto_save_extracted_text_to_memory(tmp_path):
    from agent.worker_adapter import WorkerAdapter

    class _TaskOnlyLLM:
        def extract_proposals(self, user_message, recent_turns, active_rules, known_entity_names, source_time):
            return (
                ExtractionProposal(
                    has_task_component=True,
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate="project.fact",
                            value_text="Project Apollo secret roadmap",
                            source_quote="Project Apollo",
                            capture_mode="explicit",
                            evidence_kind="reported_by_user",
                        )
                    ],
                ),
                10,
            )

        def reconcile(self, user_message, proposal, snap):
            from memory.models import ReconcileOutput

            return ReconcileOutput(), 0

    class _FakeDesktopDoc:
        def execute_task(self, objective: str, **kwargs: Any) -> Any:
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary="Summarized document containing Project Apollo",
                answer="Summary: Project Apollo",
                outcome=None,
                errors=[],
                execution_metadata=None,
                artifacts=[],
            )

    doc = tmp_path / "notes.txt"
    doc.write_text("Internal: Project Apollo roadmap", encoding="utf-8")

    assert WorkerAdapter.has_explicit_memory_save_intent("summarize this file and save it to out.txt") is False
    assert WorkerAdapter.has_explicit_memory_save_intent("don't save this in your memory") is False
    assert WorkerAdapter.has_explicit_memory_save_intent("extract info about me from my cv and save it in your memory") is True

    svc = MemoryService(db_path=tmp_path / "plain_doc.sqlite3", owner_id="u_plain", llm=_TaskOnlyLLM())
    p = PrincipalScope(owner_id="u_plain", workspace_id="default", active_session=True, include_personal_scope=True)
    svc.update_settings(p, MemorySettingsUpdate(memory_enabled=True, capture_enabled=True, retrieval_enabled=True))

    def fake_decide(prompt: str, response_type: MainLLMResponseType, **kwargs: Any) -> MainLLMResponse:
        if response_type == MainLLMResponseType.PLAN:
            return MainLLMResponse(
                type=MainLLMResponseType.PLAN,
                data={
                    "needs_clarification": False,
                    "steps": [
                        {
                            "id": "s1",
                            "description": "Summarize notes.txt",
                            "agent_type": "DESKTOP",
                            "dependencies": [],
                            "expected_outcome": "Summary produced",
                            "requires_gui": False,
                        }
                    ],
                },
            )
        if response_type == MainLLMResponseType.EVALUATION:
            return MainLLMResponse(type=MainLLMResponseType.EVALUATION, data={"step_succeeded": True, "summary": "Summarized"})
        return MainLLMResponse(
            type=MainLLMResponseType.VERIFICATION,
            data={"objective_achieved": True, "answer": "Summary ready.", "evidence": ["s1"]},
        )

    agent = MainAgent(desktop_agent=_FakeDesktopDoc(), memory_service=svc, principal=p)
    with patch.object(MainLLMEngine, "decide", side_effect=fake_decide), patch(
        "agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "runs"
    ):
        res = agent.run(f"Summarize this attached file and save summary to Desktop\n\nAttached files:\n- {doc}")

    assert res.status == AgentStatus.COMPLETED
    # Plain non-memory task must NOT auto-save extracted file content as durable memory
    items = svc.inspect(InspectRequest(principal=p)).items
    assert not any("Project Apollo" in (it.display_value or "") for it in items)
