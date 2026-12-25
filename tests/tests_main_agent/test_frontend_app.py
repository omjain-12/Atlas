import http.cookiejar
import json
import threading
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen

from agent.user_frontend import UserChatManager, create_user_server


def _opener():
    jar = http.cookiejar.CookieJar()
    return build_opener(HTTPCookieProcessor(jar)), jar


def _req_json(opener, url: str, payload=None, method: str | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_method = method or ("POST" if data is not None else "GET")
    req = Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method=req_method,
    )
    with opener.open(req, timeout=5) as resp:
        raw = resp.read().decode("utf-8")
        return resp.status, (json.loads(raw) if raw.strip() else {})


def test_spa_routes_and_static_assets(tmp_path):
    manager = UserChatManager(agent_factory=lambda _h: None, chats_dir=tmp_path / "chats", attach_tracers=False)
    server, _ = create_user_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        for route in [
            "/",
            "/home",
            "/chat",
            "/chat/abc123",
            "/calendar",
            "/tasks",
            "/tasks/task_1",
            "/memory",
            "/settings",
            "/settings/profile",
            "/settings/integrations",
            "/settings/privacy",
            "/login",
            "/signup",
            "/privacy",
        ]:
            with urlopen(f"http://127.0.0.1:{port}{route}", timeout=5) as resp:
                assert resp.status == 200
                html = resp.read().decode("utf-8")
                assert "<title>Atlas</title>" in html

        for asset in ["/static/styles.css", "/static/components.js", "/static/pages.js", "/static/app.js"]:
            with urlopen(f"http://127.0.0.1:{port}{asset}", timeout=5) as resp:
                assert resp.status == 200
                assert len(resp.read()) > 100
    finally:
        server.shutdown()
        server.server_close()
        manager.close()


def test_auth_session_logout_login_and_profile(tmp_path):
    manager = UserChatManager(agent_factory=lambda _h: None, chats_dir=tmp_path / "chats", attach_tracers=False)
    server, _ = create_user_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    opener, _ = _opener()
    base = f"http://127.0.0.1:{port}"
    try:
        code, sess = _req_json(opener, f"{base}/api/auth/session")
        assert code == 200 and sess["authenticated"] is True

        # Sign out sets logged-out cookie
        code, out = _req_json(opener, f"{base}/api/auth/logout", {})
        assert code == 200 and out["authenticated"] is False

        code, sess2 = _req_json(opener, f"{base}/api/auth/session")
        assert code == 200 and sess2["authenticated"] is False

        # Sign back in locally
        code, login_res = _req_json(
            opener,
            f"{base}/api/auth/login",
            {"display_name": "Om", "email": "om@example.com", "timezone": "Asia/Kolkata", "first_run": True},
        )
        assert code == 200 and login_res["authenticated"] is True
        assert login_res["onboarding_completed"] is False

        # Complete onboarding profile update
        code, prof = _req_json(
            opener,
            f"{base}/api/auth/profile",
            {"display_name": "Om Jain", "timezone": "America/New_York", "onboarding_completed": True},
            method="PATCH",
        )
        assert code == 200
        assert prof["user"]["display_name"] == "Om Jain"
        assert prof["onboarding_completed"] is True
    finally:
        server.shutdown()
        server.server_close()
        manager.close()


def test_tasks_reminders_dashboard_and_settings(tmp_path):
    manager = UserChatManager(agent_factory=lambda _h: None, chats_dir=tmp_path / "chats", attach_tracers=False)
    server, _ = create_user_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    opener, _ = _opener()
    base = f"http://127.0.0.1:{port}"
    try:
        code, created = _req_json(
            opener,
            f"{base}/api/tasks",
            {
                "title": "Prepare sprint review",
                "notes": "Include calendar metrics",
                "due_at": "2026-12-25T18:00:00Z",
                "reminder_at": "2026-12-25T17:30:00Z",
                "timezone": "UTC",
                "priority": "high",
            },
        )
        assert code == 200
        tid = created["task"]["id"]
        assert created["task"]["reminder_status"] == "scheduled"

        code, listed = _req_json(opener, f"{base}/api/tasks?filter=all&q=sprint")
        assert code == 200 and len(listed["tasks"]) == 1

        code, snoozed = _req_json(opener, f"{base}/api/tasks/{tid}/snooze", {"minutes": 15})
        assert code == 200 and snoozed["task"]["reminder_status"] == "scheduled"

        code, done = _req_json(opener, f"{base}/api/tasks/{tid}/complete", {"completed": True})
        assert code == 200 and done["task"]["status"] == "completed"

        code, dash = _req_json(opener, f"{base}/api/dashboard")
        assert code == 200
        assert "today_events" in dash and "tasks" in dash and "recent_chats" in dash and "memory" in dash

        code, settings = _req_json(
            opener,
            f"{base}/api/settings",
            {"appearance": {"theme": "dark", "compact_mode": True}},
            method="PATCH",
        )
        assert code == 200
        assert settings["settings"]["appearance"]["theme"] == "dark"
        assert settings["settings"]["appearance"]["compact_mode"] is True

        code, deleted = _req_json(opener, f"{base}/api/tasks/{tid}", method="DELETE")
        assert code == 200 and deleted["deleted"] is True
    finally:
        server.shutdown()
        server.server_close()
        manager.close()


def test_calendar_local_and_google_oauth_sync_without_leaking_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "super-secret-value")

    manager = UserChatManager(agent_factory=lambda _h: None, chats_dir=tmp_path / "chats", attach_tracers=False)
    server, _ = create_user_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    opener, _ = _opener()
    base = f"http://127.0.0.1:{port}"
    try:
        # Local Atlas event works even before Google Calendar is connected
        code, ev_res = _req_json(
            opener,
            f"{base}/api/calendar/events",
            {
                "title": "Atlas Planning",
                "target": "atlas",
                "start": "2026-12-26T10:00:00Z",
                "end": "2026-12-26T11:00:00Z",
            },
        )
        assert code == 200
        ev_id = ev_res["event"]["id"]
        assert ev_res["event"]["source"] == "atlas"

        # Connect Google Calendar
        code, conn = _req_json(opener, f"{base}/api/integrations/google/connect", {"write_access": True})
        assert code == 200
        assert "accounts.google.com" in conn["auth_url"]

        # Extract state from auth_url and simulate Google OAuth callback
        from urllib.parse import parse_qs, urlparse

        state = parse_qs(urlparse(conn["auth_url"]).query)["state"][0]

        def fake_form_post(url, form, timeout=10.0):
            return 200, {
                "access_token": "ya29.fake-access",
                "refresh_token": "1//fake-refresh-secret",
                "expires_in": 3600,
                "scope": "openid email https://www.googleapis.com/auth/calendar.readonly",
            }

        def fake_json_req(url, method="GET", headers=None, payload=None, timeout=10.0):
            if "userinfo" in url:
                return 200, {"email": "user@gmail.com"}
            if "calendarList" in url:
                return 200, {"items": [{"id": "primary", "summary": "Primary", "primary": True}]}
            if "/events" in url:
                return 200, {
                    "items": [
                        {
                            "id": "g-evt-1",
                            "summary": "Google Synced Meeting",
                            "start": {"dateTime": "2026-12-26T14:00:00Z", "timeZone": "UTC"},
                            "end": {"dateTime": "2026-12-26T15:00:00Z", "timeZone": "UTC"},
                        }
                    ]
                }
            return 200, {}

        with patch("agent.frontend_services._http_form_post", side_effect=fake_form_post), patch(
            "agent.frontend_services._http_json_request", side_effect=fake_json_req
        ):
            with urlopen(f"{base}/auth/callback?code=fake-code&state={state}", timeout=5) as cb_resp:
                assert cb_resp.status == 200

        # Ensure secrets are never exposed in status or events
        code, status = _req_json(opener, f"{base}/api/integrations/google/status")
        assert code == 200
        assert status["connected"] is True
        assert status["account_email"] == "user@gmail.com"
        dumped_status = json.dumps(status)
        assert "super-secret-value" not in dumped_status
        assert "fake-refresh-secret" not in dumped_status
        assert "ya29.fake-access" not in dumped_status

        code, evs = _req_json(opener, f"{base}/api/calendar/events")
        assert code == 200
        titles = {e["title"] for e in evs["events"]}
        assert "Atlas Planning" in titles
        assert "Google Synced Meeting" in titles

        # Disconnect preserves local Atlas event
        code, disc = _req_json(opener, f"{base}/api/integrations/google/disconnect", {})
        assert code == 200 and disc["connected"] is False
        code, evs_after = _req_json(opener, f"{base}/api/calendar/events")
        assert any(e["id"] == ev_id for e in evs_after["events"])
    finally:
        server.shutdown()
        server.server_close()
        manager.close()


def test_memory_controls_and_chat_action_cards(tmp_path):
    manager = UserChatManager(agent_factory=lambda _h: None, chats_dir=tmp_path / "chats", attach_tracers=False)
    server, _ = create_user_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    opener, _ = _opener()
    base = f"http://127.0.0.1:{port}"
    try:
        # Memory rules & settings
        code, rule_res = _req_json(
            opener, f"{base}/api/memory/rules", {"action": "add", "rule_text": "Prefer concise summaries"}
        )
        assert code == 200 and rule_res["status"] == "committed"

        code, mem = _req_json(opener, f"{base}/api/memory")
        assert code == 200 and mem["available"] is True

        # Forget all requires typed confirmation
        try:
            _req_json(opener, f"{base}/api/memory/forget", {"forget_all": True, "confirm_text": "wrong"})
            raise AssertionError("Expected 400 without FORGET ALL confirmation")
        except HTTPError as err:
            assert err.code == 400

        code, forget_all = _req_json(
            opener, f"{base}/api/memory/forget", {"forget_all": True, "confirm_text": "FORGET ALL"}
        )
        assert code == 200 and forget_all["status"] in {"committed", "noop"}

        # Structured assistant action card in chat
        _, created_chat = _req_json(opener, f"{base}/api/chats", {"title": "Action Card Chat"})
        cid = created_chat["chat"]["chat_id"]
        with manager._lock:
            chat_obj = manager._chats[cid]
            chat_obj["messages"].append(
                {
                    "msg_id": "m_act",
                    "role": "assistant",
                    "kind": "answer",
                    "content": "I can create that task for you.",
                    "proposed_actions": [
                        {
                            "id": "act_1",
                            "kind": "create_task",
                            "title": "Follow up with design team",
                            "status": "pending",
                            "payload": {"title": "Follow up with design team", "priority": "high"},
                        }
                    ],
                }
            )
            manager._save_chat_locked(chat_obj)

        code, act_res = _req_json(
            opener, f"{base}/api/chats/{cid}/actions", {"action_id": "act_1", "decision": "confirm"}
        )
        assert code == 200
        assert act_res["action"]["status"] == "confirmed"
        tasks = manager.task_store.list_tasks(filter_mode="all")
        assert any(tk["title"] == "Follow up with design team" for tk in tasks)
    finally:
        server.shutdown()
        server.server_close()
        manager.close()
