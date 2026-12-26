"""Tests for Atlas workspace services (Notification, Artifact, Search, Onboarding, Sessions) and HTTP routes."""

import json
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request, urlopen

from agent.user_frontend import UserChatManager, create_user_server


def _http_json(url: str, payload=None, method: str = "GET"):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        if method == "GET":
            method = "POST"
    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=10) as resp:
        raw = resp.read().decode("utf-8")
        return resp.status, json.loads(raw) if raw.strip() else {}


def _http_text(url: str):
    with urlopen(url, timeout=10) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def test_workspace_services_and_http_routes(tmp_path):
    chats_dir = tmp_path / "chats"
    chats_dir.mkdir()

    # Create a sample text artifact and Excel artifact
    report_txt = tmp_path / "notes.txt"
    report_txt.write_text("Quarterly summary line 1\nLine 2", encoding="utf-8")

    xlsx_path = tmp_path / "budget.xlsx"
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Q1"
    ws.append(["Item", "Amount"])
    ws.append(["Cloud", 1200])
    wb.save(xlsx_path)

    class DummyAgent:
        def __init__(self, human_handler=None):
            pass

    manager = UserChatManager(
        agent_factory=DummyAgent,
        chats_dir=chats_dir,
        data_dir=tmp_path / "workspace",
        attach_tracers=False,
    )

    # Seed a chat with a completed message containing artifacts
    chat = manager.create_chat(title="Budget Review")
    cid = chat["chat_id"]
    with manager._lock:
        c_obj = manager._chats[cid]
        c_obj["status"] = "COMPLETED"
        c_obj["messages"].append(
            {
                "id": "m_1",
                "role": "assistant",
                "status": "COMPLETED",
                "content": "Here is the budget.",
                "artifacts": [
                    {"name": "notes.txt", "path": str(report_txt)},
                    {"name": "budget.xlsx", "path": str(xlsx_path)},
                ],
            }
        )
        manager._save_chat_locked(c_obj)

    # Seed an overdue task to trigger Attention Queue
    manager.task_store.create_task(
        {
            "title": "Submit expense report",
            "due_at": "2020-01-01T10:00:00Z",
            "timezone": "UTC",
        }
    )

    server, _ = create_user_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    import threading

    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        base = f"http://127.0.0.1:{port}"

        # 1. SPA routes serve index.html
        for route in ["/home", "/artifacts", "/settings/security", "/onboarding", "/session-expired"]:
            code, html = _http_text(f"{base}{route}")
            assert code == 200
            assert "atlas-root" in html

        # 2. Attention Queue
        code, att = _http_json(f"{base}/api/attention")
        assert code == 200
        assert att["count"] >= 1
        overdue_item = next(i for i in att["items"] if i["kind"] == "task_overdue")
        assert overdue_item["title"] == "Submit expense report"

        # Dismiss overdue item
        code, _ = _http_json(f"{base}/api/attention/dismiss", {"id": overdue_item["id"]})
        assert code == 200
        _, att2 = _http_json(f"{base}/api/attention")
        assert all(i["id"] != overdue_item["id"] for i in att2["items"])

        # 3. Artifacts listing & preview (txt + xlsx)
        code, arts_res = _http_json(f"{base}/api/artifacts")
        assert code == 200
        names = {a["name"] for a in arts_res["artifacts"]}
        assert {"notes.txt", "budget.xlsx"}.issubset(names)

        xlsx_art = next(a for a in arts_res["artifacts"] if a["name"] == "budget.xlsx")
        code, prev = _http_json(f"{base}/api/artifacts/{xlsx_art['artifact_id']}/preview")
        assert code == 200
        assert prev["preview_type"] == "spreadsheet"
        assert prev["sheets"][0]["name"] == "Q1"
        assert prev["sheets"][0]["rows"][1] == ["Cloud", "1200"]

        # 4. Global Search
        code, search_res = _http_json(f"{base}/api/search?q=Budget")
        assert code == 200
        assert search_res["total"] >= 2  # chat + budget.xlsx

        # 5. Cross-surface: Chat -> Task & Chat -> Event
        code, task_res = _http_json(f"{base}/api/chats/{cid}/to-task", {"title": "Follow up on budget"})
        assert code == 200
        assert task_res["task"]["title"] == "Follow up on budget"

        code, ev_res = _http_json(
            f"{base}/api/chats/{cid}/to-event",
            {"title": "Budget Sync", "start_at": "2026-12-27T10:00:00Z", "end_at": "2026-12-27T10:30:00Z"},
        )
        assert code == 200
        assert ev_res["event"]["title"] == "Budget Sync"

        # 6. Onboarding & Sessions
        code, ob_res = _http_json(
            f"{base}/api/auth/onboarding",
            {"display_name": "Alex Manager", "timezone": "Asia/Kolkata"},
            method="PATCH",
        )
        assert code == 200
        assert ob_res["onboarding_completed"] is True
        assert ob_res["user"]["display_name"] == "Alex Manager"

        code, sess_res = _http_json(f"{base}/api/auth/sessions")
        assert code == 200
        assert isinstance(sess_res["sessions"], list)
    finally:
        server.shutdown()
        server.server_close()
        manager.close()
