import base64
import json
from pathlib import Path
from types import SimpleNamespace
import threading
import time
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from agent import HumanInterventionKind, HumanInterventionRequest, MainAgent, MainTaskResult
from agent.llm import MainLLMEngine
from agent.user_frontend import UserChatManager, create_user_server


def _http_json(url: str, payload=None, method: str | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_method = method or ("POST" if data is not None else "GET")
    req = Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method=req_method,
    )
    with urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_user_frontend_serves_clean_ui_and_chat_crud(tmp_path):
    manager = UserChatManager(agent_factory=lambda _h: None, chats_dir=tmp_path, attach_tracers=False)
    server, _ = create_user_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        with urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "<title>Atlas</title>" in html
            assert "New chat" in html
            # Ensure tester-only controls are absent from the end-user UI
            assert "Atlas Live Test Console" not in html
            assert "benchSelect" not in html
            assert "restartBtn" not in html

        code, created = _http_json(f"http://127.0.0.1:{port}/api/chats", {"title": "Initial Title"})
        assert code == 200
        cid = created["chat"]["chat_id"]
        assert created["chat"]["title"] == "Initial Title"

        code, renamed = _http_json(
            f"http://127.0.0.1:{port}/api/chats/{cid}",
            {"title": "Renamed Chat"},
            method="PATCH",
        )
        assert code == 200
        assert renamed["chat"]["title"] == "Renamed Chat"

        code, listing = _http_json(f"http://127.0.0.1:{port}/api/chats")
        assert code == 200
        assert len(listing["chats"]) == 1
        assert listing["chats"][0]["title"] == "Renamed Chat"

        code, deleted = _http_json(f"http://127.0.0.1:{port}/api/chats/{cid}", method="DELETE")
        assert code == 200
        assert deleted["deleted"] is True
        assert deleted["chats"] == []
    finally:
        server.shutdown()
        server.server_close()
        manager.close()


def test_user_frontend_in_chat_hitl_reprompt_artifacts_and_sse(tmp_path):
    report_file = tmp_path / "summary.txt"
    report_file.write_text("Final summary report", encoding="utf-8")
    plumbing_file = tmp_path / "browser_result.json"
    plumbing_file.write_text('{"ok": true}', encoding="utf-8")

    class FakeBrowser:
        def execute_task(self, objective, **kwargs):
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary=f"Completed: {objective}",
                answer=f"Done: {objective}",
                outcome=None,
                errors=[],
                execution_metadata=None,
                artifacts=[
                    SimpleNamespace(path=str(report_file), alias="report"),
                    SimpleNamespace(path=str(plumbing_file), alias="browser_result.json"),
                ],
            )

    def fake_llm(prompt: str, *args, **kwargs) -> str:
        if "Interpret the user's reply" in prompt:
            if "whats happening" in prompt.lower():
                return json.dumps({"action": "PROGRESS_QUERY", "message": "Checking progress"})
            return json.dumps({"action": "APPROVE", "message": "Approved"})
        if "Determine how a new user message relates" in prompt:
            return json.dumps({"intent": "CONTINUATION", "updated_objective": "", "additional_requirements": [], "additional_constraints": []})
        if "planning a multi-agent execution DAG" in prompt:
            return json.dumps({
                "steps": [
                    {
                        "id": "s1",
                        "description": "Collect info from website",
                        "agent_type": "BROWSER",
                        "dependencies": [],
                    },
                    {
                        "id": "s2",
                        "description": "Send confirmation email",
                        "agent_type": "BROWSER",
                        "dependencies": ["s1"],
                        "requires_human_approval": True,
                        "approval_prompt": "Should I send the confirmation email now?",
                    },
                ]
            })
        if "Audit whether the delegated sub-task" in prompt:
            return json.dumps({"step_succeeded": True, "summary": "Step OK", "rejection_reason": "", "needs_replanning": False})
        if "Verify whether the entire user objective" in prompt:
            return json.dumps({
                "objective_achieved": True,
                "answer": "All done! Email sent and summary saved.",
                "evidence": ["s1", "s2"],
                "unmet_conditions": [],
            })
        return "{}"

    manager = UserChatManager(
        agent_factory=lambda h: MainAgent(browser_agent=FakeBrowser(), human_handler=h),
        chats_dir=tmp_path / "chats",
    )
    server, _ = create_user_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    sse_events = []
    sse_stop = threading.Event()
    sse_resp = urlopen(f"http://127.0.0.1:{port}/api/events", timeout=10)

    def _read_sse():
        try:
            while not sse_stop.is_set():
                line = sse_resp.readline().decode("utf-8", errors="replace").strip()
                if line.startswith("data: "):
                    sse_events.append(json.loads(line[6:]))
        except Exception:
            pass

    sse_thread = threading.Thread(target=_read_sse, daemon=True)
    sse_thread.start()

    try:
        with patch.object(MainLLMEngine, "call", side_effect=fake_llm), patch(
            "agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "main-runs"
        ):
            # Start chat directly via /api/chats/new/messages
            code, started = _http_json(
                f"http://127.0.0.1:{port}/api/chats/new/messages",
                {"content": "Collect details and send confirmation email"},
            )
            assert code == 200
            cid = started["chat"]["chat_id"]
            assert started["chat"]["title"].startswith("Collect details")

            # Wait for in-chat HITL question message
            deadline = time.time() + 6.0
            chat = None
            while time.time() < deadline:
                _, data = _http_json(f"http://127.0.0.1:{port}/api/chats/{cid}")
                chat = data["chat"]
                if chat["status"] == "WAITING_FOR_HUMAN" and chat["pending_hitl"] is not None:
                    break
                time.sleep(0.03)
            assert chat is not None and chat["status"] == "WAITING_FOR_HUMAN"
            hitl_msgs = [m for m in chat["messages"] if m["kind"] == "hitl_question"]
            assert len(hitl_msgs) == 1
            assert "Should I send the confirmation email now?" in hitl_msgs[0]["content"]
            assert hitl_msgs[0]["hitl"]["resolved"] is False

            # Send ambiguous/progress reply inside chat -> should reprompt in chat cleanly
            code, _ = _http_json(
                f"http://127.0.0.1:{port}/api/chats/{cid}/messages",
                {"content": "Wait, whats happening?"},
            )
            assert code == 200
            deadline = time.time() + 5.0
            while time.time() < deadline:
                _, data = _http_json(f"http://127.0.0.1:{port}/api/chats/{cid}")
                chat = data["chat"]
                hitl_msgs = [m for m in chat["messages"] if m["kind"] == "hitl_question"]
                if chat["status"] == "WAITING_FOR_HUMAN" and len(hitl_msgs) == 2 and not hitl_msgs[-1]["hitl"]["resolved"]:
                    break
                time.sleep(0.03)
            assert len(hitl_msgs) == 2
            assert hitl_msgs[0]["hitl"]["resolved"] is True
            assert hitl_msgs[1]["hitl"]["resolved"] is False

            # Reply with approval right in the chat box
            code, reply_res = _http_json(
                f"http://127.0.0.1:{port}/api/chats/{cid}/messages",
                {"content": "Yes, approve"},
            )
            assert code == 200
            assert reply_res["mode"] == "hitl_reply"

            deadline = time.time() + 6.0
            while time.time() < deadline:
                _, data = _http_json(f"http://127.0.0.1:{port}/api/chats/{cid}")
                chat = data["chat"]
                if chat["status"] == "COMPLETED":
                    break
                time.sleep(0.03)
            assert chat["status"] == "COMPLETED"
            assert chat["pending_hitl"] is None

            last_msg = chat["messages"][-1]
            assert last_msg["role"] == "assistant"
            assert last_msg["kind"] == "answer"
            assert "All done!" in last_msg["content"]

            # Plumbing artifacts excluded; user deliverable included & downloadable
            art_names = [a["name"] for a in last_msg["artifacts"]]
            assert "summary.txt" in art_names
            assert "browser_result.json" not in art_names

            art_path = next(a["path"] for a in last_msg["artifacts"] if a["name"] == "summary.txt")
            with urlopen(
                f"http://127.0.0.1:{port}/api/artifact?chat_id={cid}&path={quote(art_path, safe='')}&download=1",
                timeout=5,
            ) as dl:
                assert dl.status == 200
                assert dl.read().decode("utf-8") == "Final summary report"

            assert any(ev.get("type") == "chat_updated" for ev in sse_events)
    finally:
        sse_stop.set()
        try:
            sse_resp.close()
        except Exception:
            pass
        sse_thread.join(timeout=2)
        server.shutdown()
        server.server_close()
        manager.close()


def test_user_frontend_headless_hitl_and_persistence_across_restart(tmp_path):
    class TwoTurnAgent:
        def __init__(self, human_handler):
            self.calls = 0

        def reset_cancel(self):
            return None

        def run(self, msg: str):
            self.calls += 1
            if self.calls == 1:
                return MainTaskResult(
                    session_id="sess-user-1",
                    status="WAITING_FOR_HUMAN",
                    summary="Waiting for user choice",
                    answer="",
                    objective=msg,
                    human_intervention=HumanInterventionRequest(
                        source_agent="MAIN",
                        kind=HumanInterventionKind.INPUT_REQUIRED,
                        reason="Multiple contacts found",
                        prompt="Which Alex should I email: Alex Chen or Alex Patel?",
                        options=["Alex Chen", "Alex Patel", "Cancel"],
                    ),
                )
            return MainTaskResult(
                session_id="sess-user-1",
                status="COMPLETED",
                summary="Finished",
                answer=f"Emailed {msg}.",
                objective=msg,
            )

    chats_dir = tmp_path / "persisted-chats"
    manager1 = UserChatManager(agent_factory=TwoTurnAgent, chats_dir=chats_dir, attach_tracers=False)
    server1, _ = create_user_server(host="127.0.0.1", port=0, manager=manager1)
    port1 = server1.server_address[1]
    t1 = threading.Thread(target=server1.serve_forever, daemon=True)
    t1.start()

    try:
        code, res = _http_json(f"http://127.0.0.1:{port1}/api/chats/new/messages", {"content": "Email Alex"})
        assert code == 200
        cid = res["chat"]["chat_id"]

        deadline = time.time() + 5.0
        chat = None
        while time.time() < deadline:
            _, d = _http_json(f"http://127.0.0.1:{port1}/api/chats/{cid}")
            chat = d["chat"]
            if chat["status"] == "WAITING_FOR_HUMAN":
                break
            time.sleep(0.03)
        assert chat["status"] == "WAITING_FOR_HUMAN"
        assert chat["pending_hitl"]["options"] == ["Alex Chen", "Alex Patel", "Cancel"]

        code, _ = _http_json(f"http://127.0.0.1:{port1}/api/chats/{cid}/messages", {"content": "Alex Patel"})
        assert code == 200

        deadline = time.time() + 5.0
        while time.time() < deadline:
            _, d = _http_json(f"http://127.0.0.1:{port1}/api/chats/{cid}")
            chat = d["chat"]
            if chat["status"] == "COMPLETED":
                break
            time.sleep(0.03)
        assert chat["status"] == "COMPLETED"
        assert chat["messages"][-1]["content"] == "Emailed Alex Patel."
    finally:
        server1.shutdown()
        server1.server_close()
        manager1.close()

    # Simulate restart with a fresh UserChatManager reading from the same chats_dir
    def restored_factory(_h):
        return MainAgent(human_handler=_h)

    manager2 = UserChatManager(agent_factory=restored_factory, chats_dir=chats_dir, attach_tracers=False)
    try:
        chats = manager2.list_chats()
        assert len(chats) == 1
        assert chats[0]["chat_id"] == cid
        loaded = manager2.get_chat(cid)
        assert loaded["messages"][-1]["content"] == "Emailed Alex Patel."
    finally:
        manager2.close()


def test_user_frontend_upload_stop_and_concurrency_guard(tmp_path):
    started_evt = threading.Event()
    unblock_evt = threading.Event()
    seen_prompts = []

    class SlowOrPromptAgent:
        def __init__(self, human_handler):
            self._cancelled = threading.Event()

        def cancel(self):
            self._cancelled.set()
            unblock_evt.set()

        def reset_cancel(self):
            self._cancelled.clear()

        def run(self, msg: str):
            seen_prompts.append(msg)
            started_evt.set()
            unblock_evt.wait(timeout=5.0)
            if self._cancelled.is_set():
                return MainTaskResult(session_id="s-stop", status="CANCELLED", summary="Cancelled")
            return MainTaskResult(session_id="s-stop", status="COMPLETED", summary="OK", answer="Done")

    manager = UserChatManager(agent_factory=SlowOrPromptAgent, chats_dir=tmp_path, attach_tracers=False)
    server, _ = create_user_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        # Upload file to a new chat via JSON base64
        payload = {
            "filename": "notes.csv",
            "content_base64": base64.b64encode(b"col1,col2\n1,2\n").decode("ascii"),
        }
        code, up = _http_json(f"http://127.0.0.1:{port}/api/chats/new/upload", payload)
        assert code == 200
        cid1 = up["chat_id"]
        assert up["name"] == "notes.csv"
        assert Path(up["path"]).is_file()

        # Start slow run in chat 1 with attachment
        code, _ = _http_json(
            f"http://127.0.0.1:{port}/api/chats/{cid1}/messages",
            {"content": "Analyze this file", "attachments": [up]},
        )
        assert code == 200
        assert started_evt.wait(timeout=4.0)
        assert up["path"] in seen_prompts[0]

        # Creating a second chat works while chat 1 is running, but sending a run there returns 409
        _, c2 = _http_json(f"http://127.0.0.1:{port}/api/chats", {"title": "Second Chat"})
        cid2 = c2["chat"]["chat_id"]
        try:
            _http_json(f"http://127.0.0.1:{port}/api/chats/{cid2}/messages", {"content": "Another task"})
            raise AssertionError("Expected 409 while chat 1 is actively running")
        except HTTPError as err:
            assert err.code == 409

        # Deleting running chat 1 also returns 409
        try:
            _http_json(f"http://127.0.0.1:{port}/api/chats/{cid1}", method="DELETE")
            raise AssertionError("Expected 409 when deleting active chat")
        except HTTPError as err:
            assert err.code == 409

        # Stop chat 1 cleanly
        code, stop_res = _http_json(f"http://127.0.0.1:{port}/api/chats/{cid1}/stop", {})
        assert code == 200 and stop_res["stopping"] is True

        deadline = time.time() + 5.0
        while time.time() < deadline:
            _, d = _http_json(f"http://127.0.0.1:{port}/api/chats/{cid1}")
            if d["chat"]["status"] == "CANCELLED":
                break
            time.sleep(0.03)
        assert d["chat"]["status"] == "CANCELLED"
        assert d["chat"]["messages"][-1]["kind"] == "cancelled"
    finally:
        unblock_evt.set()
        server.shutdown()
        server.server_close()
        manager.close()


def test_frontend_cli_routes_user_and_tester():
    import frontend

    with patch("frontend.serve_user_frontend") as mock_user, patch("frontend.serve_live_frontend") as mock_live:
        frontend.main(["--user", "--no-open"])
        mock_user.assert_called_once_with(host="127.0.0.1", port=8766, open_browser=False)
        mock_live.assert_not_called()

    with patch("frontend.serve_user_frontend") as mock_user, patch("frontend.serve_live_frontend") as mock_live:
        frontend.main(["--no-open"])
        mock_live.assert_called_once_with(host="127.0.0.1", port=8765, open_browser=False)
        mock_user.assert_not_called()
