"""Tests for live token indicator and FrontDoor support in both user and live frontends."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import threading
import time
from unittest.mock import patch
from urllib.request import Request, urlopen

from agent import MainAgent
from agent.llm import MainLLMEngine
from agent.live_frontend import LiveRunManager, create_server
from agent.planner import MainPlanner
from agent.tracer import record_event
from agent.user_frontend import UserChatManager, create_user_server
from browser_agent.trace_viewer import trace_run as browser_trace_run
from desktop_agent.tracer import trace_task as desktop_trace_task
from memory import (
    CaptureRequest,
    ExtractionProposal,
    FrontDoorPolicyContext,
    MemoryAnswer,
    FrontDoor,
    FrontDoorDisposition,
    FrontDoorModelOutput,
    MemoryService,
    MemorySettingsUpdate,
    ProposedAssertion,
)


def _req_json(url: str, payload=None, method: str | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_method = method or ("POST" if data is not None else "GET")
    req = Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method=req_method,
    )
    with urlopen(req, timeout=5) as resp:
        raw = resp.read().decode("utf-8")
        return resp.status, (json.loads(raw) if raw.strip() else {})


def _setup_mem(tmp_path: Path, name: str = "fe_mem.sqlite3") -> MemoryService:
    svc = MemoryService(db_path=tmp_path / name, clock=lambda: "2026-06-01T12:00:00+00:00")
    p = svc.default_principal(include_personal_scope=True)
    svc.update_settings(
        p,
        MemorySettingsUpdate(
            memory_enabled=True,
            capture_enabled=True,
            retrieval_enabled=True,
            include_personal_scope=True,
        ),
    )
    svc.capture(
        CaptureRequest(
            principal=p,
            conversation_id="seed_fe",
            message_pos=1,
            source_text="I live in Austin and my name is Om Jain.",
            precomputed_proposal=ExtractionProposal(
                proposed_assertions=[
                    ProposedAssertion(
                        subject_ref="self",
                        predicate="location.residence_city",
                        value_text="Austin",
                        capture_mode="explicit",
                    ),
                    ProposedAssertion(
                        subject_ref="self",
                        predicate="person.name",
                        value_text="Om Jain",
                        capture_mode="explicit",
                    ),
                ]
            ),
        )
    )
    return svc


def test_user_frontend_live_token_streaming_multi_turn_and_static_ui(tmp_path: Path) -> None:
    turn_idx = {"n": 0}
    worker_started = threading.Event()
    allow_worker_finish = threading.Event()

    class LiveBrowserWorker:
        def execute_task(self, objective, **kwargs):
            worker_started.set()
            with browser_trace_run("b-tok-1", objective, tmp_path / "b-run") as rec:
                rec.emit(
                    "LLM",
                    "response_received",
                    model="browser-test",
                    duration_ms=25.0,
                    raw="{}",
                    usage={"prompt_tokens": 120, "cached_tokens": 40, "completion_tokens": 30},
                )
                allow_worker_finish.wait(timeout=5.0)
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary="Browser checked site",
                answer="Browser checked site.",
                outcome=SimpleNamespace(
                    objective_achieved=True,
                    verification_level="VERIFIED",
                    evidence=["Browser checked site."],
                    unmet_conditions=[],
                ),
                errors=[],
                execution_metadata=None,
                artifacts=[],
            )

    class LiveDesktopWorker:
        def execute_task(self, objective, **kwargs):
            with desktop_trace_task("d-tok-1", objective) as rec:
                rec.emit(
                    "LLM",
                    "response_received",
                    model="desktop-test",
                    duration_ms=15.0,
                    raw="{}",
                    usage={"prompt_tokens": 80, "cached_tokens": 0, "completion_tokens": 20},
                )
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary="Desktop done",
                answer="Desktop done.",
                outcome=SimpleNamespace(
                    objective_achieved=True,
                    verification_level="VERIFIED",
                    evidence=["Desktop done."],
                    unmet_conditions=[],
                ),
                errors=[],
                execution_metadata=None,
                artifacts=[],
            )

    def fake_decide(prompt: str, response_type, **kwargs):
        from agent.llm import MainLLMResponse, MainLLMResponseType

        # Emit synthetic MAIN LLM response trace usage as real MainLLMEngine does
        record_event(
            "LLM",
            "response_received",
            agent="main",
            llm_phase=str(getattr(response_type, "value", response_type)),
            model="main-test",
            duration_ms=10.0,
            usage={"prompt_tokens": 50, "cached_tokens": 10, "completion_tokens": 25},
        )
        if response_type == MainLLMResponseType.TASK_INTERPRETATION:
            return MainLLMResponse(type=response_type, data={"intent": "NEW_TASK"})
        if response_type == MainLLMResponseType.PLAN:
            turn_idx["n"] += 1
            if turn_idx["n"] == 1:
                return MainLLMResponse(
                    type=response_type,
                    data={
                        "steps": [
                            {
                                "id": "sb",
                                "description": "Browse example site",
                                "agent_type": "BROWSER",
                                "expected_outcome": "Checked",
                            }
                        ]
                    },
                )
            return MainLLMResponse(
                type=response_type,
                data={
                    "steps": [
                        {
                            "id": "sd",
                            "description": "Open local notepad",
                            "agent_type": "DESKTOP",
                            "expected_outcome": "Opened",
                        }
                    ]
                },
            )
        if response_type == MainLLMResponseType.EVALUATION:
            return MainLLMResponse(type=response_type, data={"step_succeeded": True, "summary": "OK"})
        if response_type == MainLLMResponseType.VERIFICATION:
            ev = ["sb"] if turn_idx["n"] == 1 else ["sd"]
            return MainLLMResponse(
                type=response_type,
                data={"objective_achieved": True, "answer": "Task finished.", "evidence": ev},
            )
        return MainLLMResponse(type=response_type, data={})

    def factory(human_handler):
        return MainAgent(
            browser_agent=LiveBrowserWorker(),
            desktop_agent=LiveDesktopWorker(),
            human_handler=human_handler,
        )

    tok_svc = _setup_mem(tmp_path, "tok_mem.sqlite3")
    manager = UserChatManager(
        agent_factory=factory,
        chats_dir=tmp_path / "chats",
        attach_tracers=True,
        memory_service=tok_svc,
        auto_enable_memory=False,
    )
    server, _ = create_user_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    sse_events = []
    stop_sse = threading.Event()

    def _read_sse():
        try:
            with urlopen(f"{base}/api/events", timeout=8) as resp:
                while not stop_sse.is_set():
                    line = resp.readline()
                    if not line:
                        break
                    txt = line.decode("utf-8", errors="replace").strip()
                    if txt.startswith("data: "):
                        sse_events.append(json.loads(txt[6:]))
        except Exception:
            pass

    sse_thread = threading.Thread(target=_read_sse, daemon=True)
    sse_thread.start()

    try:
        # Verify static frontend bundles include live token indicator & front_door UI
        for asset, needle in [
            ("/static/components.js", "TokenIndicator"),
            ("/static/pages.js", "front_door_enabled"),
            ("/static/app.js", "token_usage"),
            ("/static/styles.css", ".token-pill.live"),
        ]:
            with urlopen(f"{base}{asset}", timeout=5) as resp:
                body = resp.read().decode("utf-8")
                assert needle in body

        with patch.object(MainLLMEngine, "decide", side_effect=fake_decide), patch(
            "agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "runs"
        ):
            _, created = _req_json(f"{base}/api/chats", {"title": "Live Tokens Test"})
            cid = created["chat"]["chat_id"]

            _, start_res = _req_json(
                f"{base}/api/chats/{cid}/messages",
                {"content": "Browse example site"},
            )
            assert start_res["mode"] == "started"
            assert worker_started.wait(timeout=5.0)

            # Wait briefly while worker is still paused so live mid-run SSE token_usage event arrives!
            deadline = time.time() + 4.0
            mid_run_tok = []
            while time.time() < deadline:
                mid_run_tok = [
                    ev for ev in list(sse_events)
                    if ev.get("type") == "token_usage" and ev.get("running") is True
                ]
                if any(ev["turn_tokens"]["total_tokens"] >= 150 for ev in mid_run_tok):
                    break
                time.sleep(0.02)
            assert mid_run_tok, "Expected live token_usage SSE events before worker completion"
            assert any(
                ev["turn_tokens"]["by_agent"].get("BROWSER", 0) == 150
                for ev in mid_run_tok
            )

            allow_worker_finish.set()
            deadline = time.time() + 5.0
            while time.time() < deadline:
                _, chat_res = _req_json(f"{base}/api/chats/{cid}")
                if chat_res["chat"]["status"] == "COMPLETED":
                    break
                time.sleep(0.03)

            chat1 = chat_res["chat"]
            assert chat1["status"] == "COMPLETED"
            turn1_tokens = chat1["token_usage"]["total_tokens"]
            assert turn1_tokens >= 300  # 150 browser + >=2 MAIN calls (150+)
            assert chat1["token_usage"]["by_agent"].get("BROWSER", 0) == 150
            assert chat1["messages"][-1]["token_usage"]["total_tokens"] == turn1_tokens

            # Turn 2: resets turn_tokens while accumulating chat total_tokens across Desktop + Main
            allow_worker_finish.set()
            _req_json(f"{base}/api/chats/{cid}/messages", {"content": "Open local notepad"})
            deadline = time.time() + 5.0
            while time.time() < deadline:
                _, chat_res2 = _req_json(f"{base}/api/chats/{cid}")
                if chat_res2["chat"]["status"] == "COMPLETED" and len(chat_res2["chat"]["messages"]) >= 4:
                    break
                time.sleep(0.03)
            chat2 = chat_res2["chat"]
            assert chat2["token_usage"]["total_tokens"] > turn1_tokens
            assert chat2["token_usage"]["by_agent"].get("DESKTOP", 0) == 100
    finally:
        allow_worker_finish.set()
        stop_sse.set()
        server.shutdown()
        server.server_close()
        manager.close()
        tok_svc.store.close()


def test_user_and_live_frontends_reflect_front_door(tmp_path: Path) -> None:
    svc = _setup_mem(tmp_path, "both_gw.sqlite3")

    # 1. UserFrontend with front_door toggled ON answers memory lookup skipping MainPlanner
    u_mgr = UserChatManager(
        chats_dir=tmp_path / "uchats",
        attach_tracers=True,
        memory_service=svc,
    )
    u_srv, _ = create_user_server(host="127.0.0.1", port=0, manager=u_mgr)
    u_port = u_srv.server_address[1]
    threading.Thread(target=u_srv.serve_forever, daemon=True).start()
    u_base = f"http://127.0.0.1:{u_port}"

    # 2. LiveFrontend with front_door toggled ON exposes front_door metrics, badge, and telemetry events
    l_mgr = LiveRunManager(attach_tracers=True, memory_service=svc)
    l_srv, _ = create_server(host="127.0.0.1", port=0, manager=l_mgr)
    l_port = l_srv.server_address[1]
    threading.Thread(target=l_srv.serve_forever, daemon=True).start()
    l_base = f"http://127.0.0.1:{l_port}"

    try:
        # Enable front_door on user frontend via settings API
        code, upd_u = _req_json(
            f"{u_base}/api/memory/settings",
            {"memory_enabled": True, "capture_enabled": True, "retrieval_enabled": True, "front_door_enabled": True},
        )
        assert code == 200 and upd_u["front_door"]["enabled"] is True

        # Enable front_door on live frontend via PATCH settings API
        code, upd_l = _req_json(
            f"{l_base}/api/memory/settings",
            {"memory_enabled": True, "front_door_enabled": True},
            method="PATCH",
        )
        assert code == 200 and upd_l["front_door"]["enabled"] is True

        # UserFrontend memory-only fastpath query does NOT invoke MainPlanner
        with patch.object(MainPlanner, "create_plan", side_effect=AssertionError("Planner must not run in UserFrontend")), patch(
            "agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "uruns"
        ):
            _, uc = _req_json(f"{u_base}/api/chats", {"title": "GW Chat"})
            ucid = uc["chat"]["chat_id"]
            _req_json(f"{u_base}/api/chats/{ucid}/messages", {"content": "What city do I live in?"})
            deadline = time.time() + 5.0
            while time.time() < deadline:
                _, ud = _req_json(f"{u_base}/api/chats/{ucid}")
                if ud["chat"]["status"] == "COMPLETED":
                    break
                time.sleep(0.03)
            assert ud["chat"]["status"] == "COMPLETED"
            assert "Austin" in ud["chat"]["messages"][-1]["content"]
            assert ud["chat"]["front_door_status"]["disposition"] == "respond"
            assert ud["chat"]["front_door_status"]["fastpath"] is True
            assert ud["chat"]["token_usage"]["planner_avoided"] >= 1

            _, umem = _req_json(f"{u_base}/api/memory")
            assert umem["front_door"]["enabled"] is True
            assert umem["front_door"]["fastpath_total"] >= 1

        # LiveFrontend memory-only query & UI inspection
        with urlopen(f"{l_base}/", timeout=5) as resp:
            live_html = resp.read().decode("utf-8")
            assert "front_doorBadge" in live_html
            assert "mTotalTok" in live_html
            assert "mGwSaved" in live_html
            assert "chkGwEnabled" in live_html
            assert "chkGwShadow" in live_html
            assert "chkGwDrafts" in live_html

        with patch.object(MainPlanner, "create_plan", side_effect=AssertionError("Planner must not run in LiveFrontend")), patch(
            "agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "lruns"
        ):
            code_run, run_res = _req_json(f"{l_base}/api/run", {"objective": "What is my name?"})
            assert code_run == 200 and run_res["started"] is True
            deadline = time.time() + 5.0
            snap = {}
            while time.time() < deadline:
                _, st_res = _req_json(f"{l_base}/api/state")
                snap = st_res["snapshot"]
                if not snap.get("running") and snap.get("status") != "RUNNING":
                    break
                time.sleep(0.03)
            assert snap["status"] == "COMPLETED"
            assert "Om Jain" in (snap["final_result"]["answer"] or "")
            assert snap["front_door_status"]["last_decision"]["disposition"] == "respond"
            assert snap["totals"]["planner_avoided"] >= 1

            events = l_mgr.get_events_since(0)
            assert any(e.get("phase") == "FRONT_DOOR" for e in events)
    finally:
        u_srv.shutdown()
        u_srv.server_close()
        u_mgr.close()
        l_srv.shutdown()
        l_srv.server_close()
        l_mgr.close()
        svc.store.close()
