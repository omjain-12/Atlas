"""Backend stores and integration services for the Atlas user frontend.

Provides:
- AuthService: session cookies, Google OAuth 2.0 Web Server flow (plus local sign-in),
  profile & onboarding state, and account lifecycle.
- TaskStore: persistent tasks and reminders with timezone-aware reminder scheduling,
  recurrence metadata, and activity history.
- CalendarService: Google Calendar incremental OAuth, server-side token refresh,
  normalized event caching, and local Atlas calendar events.
- SettingsStore: appearance, notification, and privacy preferences.

All OAuth client secrets and refresh tokens remain strictly server-side.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
import uuid


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: Optional[datetime] = None) -> str:
    return (dt or _utc_now()).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(raw: Optional[str]) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _atomic_write_json(target: Path, data: Any) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _read_json_file(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _http_form_post(url: str, form: Dict[str, str], timeout: float = 10.0) -> Tuple[int, Dict[str, Any]]:
    body = urlencode(form).encode("utf-8")
    req = Request(
        url,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw) if raw.strip() else {}
        except Exception:
            data = {"error": raw or str(err)}
        return err.code, data


def _http_json_request(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, Any]]:
    req_headers = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, headers=req_headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw.strip() else {}
        except Exception:
            body = {"error": raw or str(err)}
        return err.code, body


class AuthService:
    """Server-side user session, profile, onboarding, and Google login manager."""

    SESSION_COOKIE = "atlas_session"
    LOGOUT_COOKIE = "atlas_logged_out"

    def __init__(self, data_dir: Path, *, require_auth: Optional[bool] = None) -> None:
        self._data_dir = data_dir.resolve()
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._path = self._data_dir / "auth.json"
        self._lock = threading.RLock()
        if require_auth is None:
            env_val = (os.getenv("ATLAS_REQUIRE_AUTH") or "").strip().lower()
            self._require_auth = env_val in {"1", "true", "yes"}
        else:
            self._require_auth = bool(require_auth)
        self._state = self._load()

    def _default_state(self) -> Dict[str, Any]:
        return {
            "user": {
                "id": "local-user",
                "email": "local@atlas.workspace",
                "display_name": "Atlas User",
                "timezone": os.getenv("TZ") or "UTC",
                "locale": "en-US",
                "avatar_url": None,
                "auth_provider": "local",
            },
            "onboarding_completed": True,
            "sessions": {},
            "oauth_states": {},
        }

    def _load(self) -> Dict[str, Any]:
        raw = _read_json_file(self._path, None)
        if not isinstance(raw, dict):
            state = self._default_state()
            _atomic_write_json(self._path, state)
            return state
        default = self._default_state()
        raw.setdefault("user", default["user"])
        raw.setdefault("onboarding_completed", True)
        raw.setdefault("sessions", {})
        raw.setdefault("oauth_states", {})
        return raw

    def _save_locked(self) -> None:
        _atomic_write_json(self._path, self._state)

    @staticmethod
    def is_google_oauth_configured() -> bool:
        return bool((os.getenv("GOOGLE_CLIENT_ID") or "").strip() and (os.getenv("GOOGLE_CLIENT_SECRET") or "").strip())

    @staticmethod
    def _parse_cookies(cookie_header: Optional[str]) -> Dict[str, str]:
        if not cookie_header:
            return {}
        jar = SimpleCookie()
        try:
            jar.load(cookie_header)
        except Exception:
            return {}
        return {k: v.value for k, v in jar.items()}

    def get_session(self, cookie_header: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            cookies = self._parse_cookies(cookie_header)
            token = cookies.get(self.SESSION_COOKIE)
            logged_out = cookies.get(self.LOGOUT_COOKIE) == "1"
            sessions = self._state.get("sessions", {})
            authenticated = False

            if token and token in sessions:
                sess = sessions[token]
                if sess.get("expires_at", 0) > time.time():
                    authenticated = True
                else:
                    sessions.pop(token, None)
                    self._save_locked()
            elif not self._require_auth and not logged_out:
                authenticated = True

            user = dict(self._state["user"])
            return {
                "authenticated": authenticated,
                "user": user if authenticated else None,
                "onboarding_completed": bool(self._state.get("onboarding_completed", True)),
                "oauth_configured": self.is_google_oauth_configured(),
                "require_auth": self._require_auth,
            }

    def _create_session_locked(self) -> str:
        token = secrets.token_urlsafe(32)
        self._state.setdefault("sessions", {})[token] = {
            "created_at": time.time(),
            "expires_at": time.time() + 30 * 24 * 3600,
        }
        self._save_locked()
        return token

    def session_cookie_headers(self, token: str) -> List[Tuple[str, str]]:
        return [
            ("Set-Cookie", f"{self.SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"),
            ("Set-Cookie", f"{self.LOGOUT_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"),
        ]

    def logout_cookie_headers(self) -> List[Tuple[str, str]]:
        return [
            ("Set-Cookie", f"{self.SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"),
            ("Set-Cookie", f"{self.LOGOUT_COOKIE}=1; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"),
        ]

    def login_local(
        self,
        *,
        email: Optional[str] = None,
        display_name: Optional[str] = None,
        timezone_name: Optional[str] = None,
        first_run: bool = False,
    ) -> Tuple[Dict[str, Any], List[Tuple[str, str]]]:
        with self._lock:
            user = self._state["user"]
            if email and email.strip():
                user["email"] = email.strip()
            if display_name and display_name.strip():
                user["display_name"] = display_name.strip()
            if timezone_name and timezone_name.strip():
                user["timezone"] = timezone_name.strip()
            user["auth_provider"] = "local"
            if first_run:
                self._state["onboarding_completed"] = False
            token = self._create_session_locked()
            return (
                {
                    "authenticated": True,
                    "user": dict(user),
                    "onboarding_completed": bool(self._state.get("onboarding_completed", True)),
                    "oauth_configured": self.is_google_oauth_configured(),
                },
                self.session_cookie_headers(token),
            )

    def logout(self, cookie_header: Optional[str] = None) -> Tuple[Dict[str, Any], List[Tuple[str, str]]]:
        with self._lock:
            cookies = self._parse_cookies(cookie_header)
            token = cookies.get(self.SESSION_COOKIE)
            if token:
                self._state.get("sessions", {}).pop(token, None)
                self._save_locked()
            return {"authenticated": False, "logged_out": True}, self.logout_cookie_headers()

    def register_oauth_state(self, purpose: str, extra: Optional[Dict[str, Any]] = None) -> str:
        with self._lock:
            state = secrets.token_urlsafe(24)
            now = time.time()
            # Prune expired states (> 15 min)
            states = self._state.setdefault("oauth_states", {})
            expired = [k for k, v in states.items() if now - v.get("created_at", 0) > 900]
            for k in expired:
                states.pop(k, None)
            states[state] = {
                "purpose": purpose,
                "created_at": now,
                "extra": dict(extra or {}),
            }
            self._save_locked()
            return state

    def consume_oauth_state(self, state: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            states = self._state.setdefault("oauth_states", {})
            entry = states.pop(state, None)
            self._save_locked()
            if not entry or (time.time() - entry.get("created_at", 0)) > 900:
                return None
            return entry

    def build_google_login_url(self, redirect_uri: str) -> str:
        client_id = (os.getenv("GOOGLE_CLIENT_ID") or "").strip()
        if not client_id:
            raise ValueError("Google OAuth is not configured on this server (missing GOOGLE_CLIENT_ID).")
        state = self.register_oauth_state("login", {"redirect_uri": redirect_uri})
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "prompt": "select_account",
        }
        return f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"

    def complete_google_login(self, code: str, redirect_uri: str) -> Tuple[Dict[str, Any], List[Tuple[str, str]]]:
        client_id = (os.getenv("GOOGLE_CLIENT_ID") or "").strip()
        client_secret = (os.getenv("GOOGLE_CLIENT_SECRET") or "").strip()
        if not client_id or not client_secret:
            raise ValueError("Google OAuth is not configured on this server.")
        status, token_data = _http_form_post(
            "https://oauth2.googleapis.com/token",
            {
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        if status >= 400 or "access_token" not in token_data:
            raise RuntimeError(token_data.get("error_description") or token_data.get("error") or "OAuth token exchange failed.")

        access_token = token_data["access_token"]
        u_status, userinfo = _http_json_request(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if u_status >= 400:
            raise RuntimeError("Failed to fetch Google user profile.")

        with self._lock:
            is_first_google = self._state["user"].get("auth_provider") != "google"
            self._state["user"].update(
                {
                    "id": str(userinfo.get("sub") or self._state["user"]["id"]),
                    "email": str(userinfo.get("email") or self._state["user"]["email"]),
                    "display_name": str(userinfo.get("name") or userinfo.get("email") or "Atlas User"),
                    "avatar_url": userinfo.get("picture"),
                    "auth_provider": "google",
                }
            )
            if is_first_google:
                self._state["onboarding_completed"] = False
            token = self._create_session_locked()
            return (
                {
                    "authenticated": True,
                    "user": dict(self._state["user"]),
                    "onboarding_completed": bool(self._state.get("onboarding_completed", True)),
                },
                self.session_cookie_headers(token),
            )

    def update_profile(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            user = self._state["user"]
            if "display_name" in patch and str(patch["display_name"]).strip():
                user["display_name"] = str(patch["display_name"]).strip()[:80]
            if "timezone" in patch and str(patch["timezone"]).strip():
                user["timezone"] = str(patch["timezone"]).strip()[:64]
            if "locale" in patch and str(patch["locale"]).strip():
                user["locale"] = str(patch["locale"]).strip()[:24]
            if "onboarding_completed" in patch:
                self._state["onboarding_completed"] = bool(patch["onboarding_completed"])
            self._save_locked()
            return {
                "user": dict(user),
                "onboarding_completed": bool(self._state.get("onboarding_completed", True)),
            }

    def complete_onboarding(self, data: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            user = self._state["user"]
            if data.get("display_name"):
                user["display_name"] = str(data["display_name"]).strip()[:80]
            if data.get("timezone"):
                user["timezone"] = str(data["timezone"]).strip()[:64]
            self._state["onboarding_completed"] = True
            self._save_locked()
            return {
                "user": dict(user),
                "onboarding_completed": True,
            }

    def list_sessions(self, cookie_header: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            cookies = self._parse_cookies(cookie_header)
            current_token = cookies.get(self.SESSION_COOKIE)
            now = time.time()
            sessions_map = self._state.get("sessions", {})
            out: List[Dict[str, Any]] = []
            for tok, meta in sessions_map.items():
                if meta.get("expires_at", 0) <= now:
                    continue
                sid = tok[:12]
                out.append(
                    {
                        "session_id": sid,
                        "current": bool(current_token and tok == current_token),
                        "created_at": _utc_iso(datetime.fromtimestamp(meta.get("created_at", now), tz=timezone.utc)),
                        "expires_at": _utc_iso(datetime.fromtimestamp(meta.get("expires_at", now), tz=timezone.utc)),
                    }
                )
            return out

    def revoke_session(self, session_id: str, cookie_header: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            sessions_map = self._state.get("sessions", {})
            target_tok = next((t for t in sessions_map if t.startswith(session_id)), None)
            if not target_tok:
                raise KeyError(f"Session '{session_id}' not found.")
            cookies = self._parse_cookies(cookie_header)
            is_current = cookies.get(self.SESSION_COOKIE) == target_tok
            sessions_map.pop(target_tok, None)
            self._save_locked()
            return {"revoked": True, "session_id": session_id, "revoked_current": is_current}

    def reset_account(self) -> Tuple[Dict[str, Any], List[Tuple[str, str]]]:
        with self._lock:
            self._state = self._default_state()
            self._state["onboarding_completed"] = False
            self._save_locked()
            return {"deleted": True}, self.logout_cookie_headers()


class TaskStore:
    """Persistent store for Atlas tasks and reminders."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir.resolve()
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._path = self._data_dir / "tasks.json"
        self._lock = threading.RLock()
        self._tasks: Dict[str, Dict[str, Any]] = self._load()

    def _load(self) -> Dict[str, Dict[str, Any]]:
        raw = _read_json_file(self._path, {})
        if isinstance(raw, dict) and isinstance(raw.get("tasks"), dict):
            return raw["tasks"]
        if isinstance(raw, dict):
            return {k: v for k, v in raw.items() if isinstance(v, dict)}
        return {}

    def _save_locked(self) -> None:
        _atomic_write_json(self._path, {"tasks": self._tasks})

    @staticmethod
    def _normalize_task(t: Dict[str, Any]) -> Dict[str, Any]:
        now = _utc_iso()
        reminder_at = t.get("reminder_at") or None
        reminder_status = t.get("reminder_status") or ("scheduled" if reminder_at else "none")
        return {
            "id": str(t.get("id") or f"task_{uuid.uuid4().hex[:10]}"),
            "title": str(t.get("title") or "").strip(),
            "notes": str(t.get("notes") or ""),
            "status": str(t.get("status") or "open"),
            "priority": str(t.get("priority") or "medium"),
            "due_at": t.get("due_at") or None,
            "timezone": str(t.get("timezone") or "UTC"),
            "reminder_at": reminder_at,
            "recurrence_rule": t.get("recurrence_rule") or None,
            "reminder_status": reminder_status,
            "reminder_error": t.get("reminder_error") or None,
            "source": str(t.get("source") or "manual"),
            "source_chat_id": t.get("source_chat_id") or None,
            "calendar_event_id": t.get("calendar_event_id") or None,
            "history": list(t.get("history") or []),
            "created_at": t.get("created_at") or now,
            "updated_at": t.get("updated_at") or now,
        }

    def list_tasks(
        self,
        *,
        filter_mode: str = "all",
        sort_by: str = "due_at",
        query: str = "",
    ) -> List[Dict[str, Any]]:
        with self._lock:
            now = _utc_now()
            today_str = now.date().isoformat()
            q = (query or "").strip().lower()
            out: List[Dict[str, Any]] = []
            for raw in self._tasks.values():
                t = self._normalize_task(raw)
                if q and q not in t["title"].lower() and q not in t["notes"].lower():
                    continue
                status = t["status"]
                due_dt = _parse_iso(t.get("due_at"))
                if filter_mode == "completed":
                    if status != "completed":
                        continue
                elif filter_mode == "today":
                    if status == "completed":
                        continue
                    is_today_or_overdue = bool(
                        due_dt and (due_dt.date().isoformat() <= today_str)
                    )
                    if not is_today_or_overdue:
                        continue
                elif filter_mode == "upcoming":
                    if status == "completed":
                        continue
                    if not due_dt or due_dt.date().isoformat() <= today_str:
                        continue
                elif filter_mode == "open":
                    if status == "completed":
                        continue

                out.append(t)

            if sort_by == "created_at":
                out.sort(key=lambda x: x.get("created_at") or "", reverse=True)
            else:
                out.sort(
                    key=lambda x: (
                        1 if x["status"] == "completed" else 0,
                        x.get("due_at") or "9999-12-31T23:59:59Z",
                        x.get("created_at") or "",
                    )
                )
            return out

    def get_task(self, task_id: str) -> Dict[str, Any]:
        with self._lock:
            if task_id not in self._tasks:
                raise KeyError(f"Task '{task_id}' not found.")
            return self._normalize_task(self._tasks[task_id])

    def create_task(self, data: Dict[str, Any]) -> Dict[str, Any]:
        title = str(data.get("title") or "").strip()
        if not title:
            raise ValueError("Task title is required.")
        with self._lock:
            now = _utc_iso()
            task = self._normalize_task(
                {
                    **data,
                    "id": f"task_{uuid.uuid4().hex[:10]}",
                    "title": title,
                    "created_at": now,
                    "updated_at": now,
                    "history": [{"at": now, "action": "created", "detail": f"Created ({data.get('source') or 'manual'})"}],
                }
            )
            self._tasks[task["id"]] = task
            self._save_locked()
            return dict(task)

    def update_task(self, task_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if task_id not in self._tasks:
                raise KeyError(f"Task '{task_id}' not found.")
            cur = self._normalize_task(self._tasks[task_id])
            now = _utc_iso()
            for field in (
                "title",
                "notes",
                "status",
                "priority",
                "due_at",
                "timezone",
                "reminder_at",
                "recurrence_rule",
                "source_chat_id",
                "calendar_event_id",
            ):
                if field in patch:
                    val = patch[field]
                    if field == "title":
                        val = str(val or "").strip()
                        if not val:
                            raise ValueError("Task title cannot be empty.")
                    cur[field] = val

            if "reminder_at" in patch:
                if cur["reminder_at"]:
                    cur["reminder_status"] = "scheduled"
                    cur["reminder_error"] = None
                else:
                    cur["reminder_status"] = "none"
                    cur["reminder_error"] = None

            cur["updated_at"] = now
            cur["history"].append({"at": now, "action": "updated", "detail": "Updated task details"})
            cur["history"] = cur["history"][-30:]
            self._tasks[task_id] = cur
            self._save_locked()
            return dict(cur)

    def complete_task(self, task_id: str, completed: bool = True) -> Dict[str, Any]:
        with self._lock:
            if task_id not in self._tasks:
                raise KeyError(f"Task '{task_id}' not found.")
            cur = self._normalize_task(self._tasks[task_id])
            now = _utc_iso()
            cur["status"] = "completed" if completed else "open"
            cur["updated_at"] = now
            cur["history"].append(
                {"at": now, "action": "completed" if completed else "reopened", "detail": "Status changed"}
            )
            self._tasks[task_id] = cur
            self._save_locked()
            return dict(cur)

    def snooze_task(self, task_id: str, minutes: int = 30, until_iso: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if task_id not in self._tasks:
                raise KeyError(f"Task '{task_id}' not found.")
            cur = self._normalize_task(self._tasks[task_id])
            now = _utc_now()
            target = _parse_iso(until_iso) or (now + timedelta(minutes=max(1, int(minutes))))
            target_iso = _utc_iso(target)
            cur["reminder_at"] = target_iso
            cur["reminder_status"] = "scheduled"
            cur["reminder_error"] = None
            cur["updated_at"] = _utc_iso(now)
            cur["history"].append({"at": cur["updated_at"], "action": "snoozed", "detail": f"Snoozed to {target_iso}"})
            self._tasks[task_id] = cur
            self._save_locked()
            return dict(cur)

    def retry_reminder(self, task_id: str) -> Dict[str, Any]:
        with self._lock:
            if task_id not in self._tasks:
                raise KeyError(f"Task '{task_id}' not found.")
            cur = self._normalize_task(self._tasks[task_id])
            now = _utc_iso()
            if not cur.get("reminder_at"):
                cur["reminder_at"] = now
            cur["reminder_status"] = "scheduled"
            cur["reminder_error"] = None
            cur["updated_at"] = now
            cur["history"].append({"at": now, "action": "reminder_retry", "detail": "Retried reminder delivery"})
            self._tasks[task_id] = cur
            self._save_locked()
            return dict(cur)

    def delete_task(self, task_id: str) -> Dict[str, Any]:
        with self._lock:
            if task_id not in self._tasks:
                raise KeyError(f"Task '{task_id}' not found.")
            self._tasks.pop(task_id)
            self._save_locked()
            return {"deleted": True, "task_id": task_id}

    def check_due_reminders(self) -> List[Dict[str, Any]]:
        due_items: List[Dict[str, Any]] = []
        with self._lock:
            now = _utc_now()
            changed = False
            for tid, raw in list(self._tasks.items()):
                if raw.get("status") == "completed":
                    continue
                if raw.get("reminder_status") != "scheduled":
                    continue
                rem_dt = _parse_iso(raw.get("reminder_at"))
                if rem_dt and rem_dt <= now:
                    raw["reminder_status"] = "sent"
                    raw["reminder_error"] = None
                    raw["updated_at"] = _utc_iso(now)
                    raw.setdefault("history", []).append(
                        {"at": raw["updated_at"], "action": "reminder_sent", "detail": "In-app reminder triggered"}
                    )
                    self._tasks[tid] = raw
                    due_items.append(self._normalize_task(raw))
                    changed = True
            if changed:
                self._save_locked()
        return due_items

    def dashboard_summary(self) -> Dict[str, Any]:
        tasks = self.list_tasks(filter_mode="open", sort_by="due_at")
        now = _utc_now()
        today_str = now.date().isoformat()
        overdue: List[Dict[str, Any]] = []
        due_today: List[Dict[str, Any]] = []
        upcoming: List[Dict[str, Any]] = []
        for t in tasks:
            due_dt = _parse_iso(t.get("due_at"))
            if due_dt is None:
                upcoming.append(t)
            elif due_dt < now and due_dt.date().isoformat() < today_str:
                overdue.append(t)
            elif due_dt.date().isoformat() == today_str:
                if due_dt < now:
                    overdue.append(t)
                else:
                    due_today.append(t)
            else:
                upcoming.append(t)
        return {
            "open_count": len(tasks),
            "overdue": overdue[:5],
            "due_today": due_today[:5],
            "items": (overdue + due_today + upcoming)[:6],
        }


class CalendarService:
    """Google Calendar OAuth integration + local Atlas event store & cache."""

    READONLY_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
    EVENTS_SCOPE = "https://www.googleapis.com/auth/calendar.events"

    def __init__(self, data_dir: Path, auth_service: AuthService) -> None:
        self._data_dir = data_dir.resolve()
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._auth = auth_service
        self._oauth_path = self._data_dir / "google_calendar_oauth.json"
        self._cache_path = self._data_dir / "calendar_cache.json"
        self._lock = threading.RLock()
        self._oauth = self._load_oauth()
        self._cache = self._load_cache()

    def _default_oauth(self) -> Dict[str, Any]:
        return {
            "connected": False,
            "account_email": None,
            "scopes": [],
            "status": "disconnected",
            "error": None,
            "last_synced_at": None,
            "access_token": None,
            "refresh_token": None,
            "expires_at": 0.0,
        }

    def _default_cache(self) -> Dict[str, Any]:
        return {
            "calendars": [
                {
                    "id": "atlas-local",
                    "summary": "Atlas Workspace",
                    "description": "Local Atlas schedule and reminders",
                    "timezone": "UTC",
                    "color": "#2563eb",
                    "selected": True,
                    "source": "atlas",
                }
            ],
            "events": {},
        }

    def _load_oauth(self) -> Dict[str, Any]:
        raw = _read_json_file(self._oauth_path, None)
        if not isinstance(raw, dict):
            d = self._default_oauth()
            _atomic_write_json(self._oauth_path, d)
            return d
        d = self._default_oauth()
        d.update(raw)
        return d

    def _load_cache(self) -> Dict[str, Any]:
        raw = _read_json_file(self._cache_path, None)
        if not isinstance(raw, dict):
            d = self._default_cache()
            _atomic_write_json(self._cache_path, d)
            return d
        raw.setdefault("calendars", self._default_cache()["calendars"])
        raw.setdefault("events", {})
        if not any(c.get("id") == "atlas-local" for c in raw["calendars"]):
            raw["calendars"].insert(0, self._default_cache()["calendars"][0])
        return raw

    def _save_oauth_locked(self) -> None:
        _atomic_write_json(self._oauth_path, self._oauth)

    def _save_cache_locked(self) -> None:
        _atomic_write_json(self._cache_path, self._cache)

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "provider": "google",
                "connected": bool(self._oauth.get("connected")),
                "account_email": self._oauth.get("account_email"),
                "scopes": list(self._oauth.get("scopes") or []),
                "status": str(self._oauth.get("status") or "disconnected"),
                "error": self._oauth.get("error"),
                "last_synced_at": self._oauth.get("last_synced_at"),
                "oauth_configured": AuthService.is_google_oauth_configured(),
            }

    def build_connect_url(self, redirect_uri: str, *, write_access: bool = True) -> str:
        client_id = (os.getenv("GOOGLE_CLIENT_ID") or "").strip()
        if not client_id:
            raise ValueError(
                "Google Calendar OAuth is not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET."
            )
        scopes = ["openid", "email", self.READONLY_SCOPE]
        if write_access:
            scopes.append(self.EVENTS_SCOPE)
        state = self._auth.register_oauth_state(
            "calendar",
            {"redirect_uri": redirect_uri, "scopes": scopes},
        )
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(scopes),
            "access_type": "offline",
            "include_granted_scopes": "true",
            "prompt": "consent",
            "state": state,
        }
        return f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"

    def complete_connect(self, code: str, redirect_uri: str) -> Dict[str, Any]:
        client_id = (os.getenv("GOOGLE_CLIENT_ID") or "").strip()
        client_secret = (os.getenv("GOOGLE_CLIENT_SECRET") or "").strip()
        if not client_id or not client_secret:
            raise ValueError("Google Calendar OAuth is not configured.")

        status, token_data = _http_form_post(
            "https://oauth2.googleapis.com/token",
            {
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        if status >= 400 or "access_token" not in token_data:
            raise RuntimeError(token_data.get("error_description") or token_data.get("error") or "OAuth exchange failed.")

        access_token = token_data["access_token"]
        email = None
        u_status, userinfo = _http_json_request(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if u_status < 400:
            email = userinfo.get("email")

        scopes = str(token_data.get("scope") or "").split()
        expires_in = int(token_data.get("expires_in") or 3600)

        with self._lock:
            self._oauth["connected"] = True
            self._oauth["account_email"] = email or self._oauth.get("account_email")
            self._oauth["scopes"] = scopes
            self._oauth["status"] = "connected"
            self._oauth["error"] = None
            self._oauth["access_token"] = access_token
            if token_data.get("refresh_token"):
                self._oauth["refresh_token"] = token_data["refresh_token"]
            self._oauth["expires_at"] = time.time() + max(60, expires_in - 60)
            self._save_oauth_locked()

        try:
            self.sync_now()
        except Exception:
            pass
        return self.get_status()

    def disconnect(self) -> Dict[str, Any]:
        with self._lock:
            self._oauth = self._default_oauth()
            self._save_oauth_locked()
            # Keep local Atlas calendar and events intact; remove remote Google-only calendars
            self._cache["calendars"] = [
                c for c in self._cache.get("calendars", []) if c.get("source") == "atlas"
            ]
            self._save_cache_locked()
            return self.get_status()

    def _ensure_access_token_locked(self) -> str:
        if not self._oauth.get("connected"):
            raise RuntimeError("Google Calendar is not connected.")
        token = self._oauth.get("access_token")
        if token and float(self._oauth.get("expires_at") or 0) > time.time():
            return str(token)

        refresh_token = self._oauth.get("refresh_token")
        client_id = (os.getenv("GOOGLE_CLIENT_ID") or "").strip()
        client_secret = (os.getenv("GOOGLE_CLIENT_SECRET") or "").strip()
        if not refresh_token or not client_id or not client_secret:
            self._oauth["status"] = "needs_reconnect"
            self._oauth["error"] = "Google authorization expired. Please reconnect Google Calendar."
            self._save_oauth_locked()
            raise RuntimeError(self._oauth["error"])

        status, data = _http_form_post(
            "https://oauth2.googleapis.com/token",
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        if status >= 400 or "access_token" not in data:
            self._oauth["status"] = "needs_reconnect"
            self._oauth["error"] = data.get("error_description") or "Google access was revoked. Please reconnect."
            self._save_oauth_locked()
            raise RuntimeError(self._oauth["error"])

        self._oauth["access_token"] = data["access_token"]
        self._oauth["expires_at"] = time.time() + max(60, int(data.get("expires_in") or 3600) - 60)
        self._oauth["status"] = "connected"
        self._oauth["error"] = None
        self._save_oauth_locked()
        return str(self._oauth["access_token"])

    def list_calendars(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(c) for c in self._cache.get("calendars", [])]

    def set_calendar_selected(self, calendar_id: str, selected: bool) -> Dict[str, Any]:
        with self._lock:
            for c in self._cache.get("calendars", []):
                if c.get("id") == calendar_id:
                    c["selected"] = bool(selected)
                    self._save_cache_locked()
                    return dict(c)
            raise KeyError(f"Calendar '{calendar_id}' not found.")

    def _normalize_google_event(self, item: Dict[str, Any], calendar_id: str) -> Dict[str, Any]:
        start_obj = item.get("start") or {}
        end_obj = item.get("end") or {}
        all_day = bool("date" in start_obj and "dateTime" not in start_obj)
        start_val = start_obj.get("dateTime") or (f"{start_obj['date']}T00:00:00Z" if start_obj.get("date") else "")
        end_val = end_obj.get("dateTime") or (f"{end_obj['date']}T23:59:59Z" if end_obj.get("date") else start_val)
        return {
            "id": str(item.get("id") or f"gevt_{uuid.uuid4().hex[:10]}"),
            "calendar_id": calendar_id,
            "title": str(item.get("summary") or "(No title)"),
            "description": str(item.get("description") or ""),
            "location": str(item.get("location") or ""),
            "start": start_val,
            "end": end_val,
            "timezone": start_obj.get("timeZone") or "UTC",
            "all_day": all_day,
            "recurrence": item.get("recurrence") or [],
            "reminders": item.get("reminders") or {},
            "attendees": item.get("attendees") or [],
            "html_link": item.get("htmlLink") or None,
            "source": "google",
            "sync_status": "synced",
            "linked_task_id": None,
            "source_chat_id": None,
        }

    def sync_now(self, from_iso: Optional[str] = None, to_iso: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if not self._oauth.get("connected"):
                return {"synced": False, "status": self.get_status(), "events_count": len(self._cache["events"])}
            token = self._ensure_access_token_locked()

        headers = {"Authorization": f"Bearer {token}"}
        c_status, cal_resp = _http_json_request(
            "https://www.googleapis.com/calendar/v3/users/me/calendarList",
            headers=headers,
        )
        if c_status in (401, 403):
            with self._lock:
                self._oauth["status"] = "needs_reconnect"
                self._oauth["error"] = "Google Calendar permission denied or expired. Please reconnect."
                self._save_oauth_locked()
            raise RuntimeError(self._oauth["error"])
        if c_status >= 400:
            raise RuntimeError(cal_resp.get("error", {}).get("message") or "Failed to list Google calendars.")

        now = _utc_now()
        t_min = from_iso or _utc_iso(now - timedelta(days=7))
        t_max = to_iso or _utc_iso(now + timedelta(days=45))

        with self._lock:
            existing_selected = {c["id"]: c.get("selected", True) for c in self._cache.get("calendars", [])}
            atlas_cals = [c for c in self._cache.get("calendars", []) if c.get("source") == "atlas"]
            google_cals: List[Dict[str, Any]] = []
            for item in cal_resp.get("items") or []:
                cid = item.get("id")
                if not cid:
                    continue
                google_cals.append(
                    {
                        "id": cid,
                        "summary": item.get("summary") or cid,
                        "description": item.get("description") or "",
                        "timezone": item.get("timeZone") or "UTC",
                        "color": item.get("backgroundColor") or "#0ea5e9",
                        "selected": existing_selected.get(cid, bool(item.get("primary") or item.get("selected", True))),
                        "source": "google",
                    }
                )
            self._cache["calendars"] = atlas_cals + google_cals
            self._save_cache_locked()

        fetched_events: Dict[str, Dict[str, Any]] = {}
        for cal in google_cals:
            if not cal.get("selected", True):
                continue
            cid = cal["id"]
            qs = urlencode(
                {
                    "timeMin": t_min,
                    "timeMax": t_max,
                    "singleEvents": "true",
                    "orderBy": "startTime",
                    "maxResults": "250",
                }
            )
            e_status, ev_resp = _http_json_request(
                f"https://www.googleapis.com/calendar/v3/calendars/{quote(cid, safe='')}/events?{qs}",
                headers=headers,
            )
            if e_status < 400:
                for item in ev_resp.get("items") or []:
                    norm = self._normalize_google_event(item, cid)
                    fetched_events[norm["id"]] = norm

        with self._lock:
            # Preserve local atlas events and update synced Google events
            local_events = {
                k: v for k, v in self._cache.get("events", {}).items() if v.get("source") == "atlas"
            }
            local_events.update(fetched_events)
            self._cache["events"] = local_events
            self._oauth["last_synced_at"] = _utc_iso()
            self._oauth["status"] = "connected"
            self._oauth["error"] = None
            self._save_oauth_locked()
            self._save_cache_locked()
            return {
                "synced": True,
                "status": self.get_status(),
                "events_count": len(self._cache["events"]),
            }

    def list_events(
        self,
        *,
        from_iso: Optional[str] = None,
        to_iso: Optional[str] = None,
        calendar_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            selected_ids = {
                c["id"] for c in self._cache.get("calendars", []) if c.get("selected", True)
            }
            f_dt = _parse_iso(from_iso)
            t_dt = _parse_iso(to_iso)
            out: List[Dict[str, Any]] = []
            for ev in self._cache.get("events", {}).values():
                cid = ev.get("calendar_id") or "atlas-local"
                if calendar_id and cid != calendar_id:
                    continue
                if not calendar_id and cid not in selected_ids:
                    continue
                s_dt = _parse_iso(ev.get("start"))
                if f_dt and s_dt and s_dt < f_dt:
                    continue
                if t_dt and s_dt and s_dt > t_dt:
                    continue
                out.append(dict(ev))
            out.sort(key=lambda e: e.get("start") or "")
            return out

    def create_event(self, data: Dict[str, Any]) -> Dict[str, Any]:
        title = str(data.get("title") or "").strip()
        if not title:
            raise ValueError("Event title is required.")
        start = str(data.get("start") or "").strip()
        if not start:
            raise ValueError("Event start time is required.")
        end = str(data.get("end") or start).strip()
        target = str(data.get("target") or "atlas").lower()
        cal_id = str(data.get("calendar_id") or ("primary" if target == "google" else "atlas-local"))
        tz = str(data.get("timezone") or "UTC")
        all_day = bool(data.get("all_day", False))

        if target == "google":
            with self._lock:
                token = self._ensure_access_token_locked()
            body: Dict[str, Any] = {
                "summary": title,
                "description": str(data.get("description") or ""),
                "location": str(data.get("location") or ""),
            }
            if all_day:
                body["start"] = {"date": start[:10]}
                body["end"] = {"date": end[:10]}
            else:
                body["start"] = {"dateTime": start, "timeZone": tz}
                body["end"] = {"dateTime": end, "timeZone": tz}
            if data.get("recurrence"):
                body["recurrence"] = list(data["recurrence"]) if isinstance(data["recurrence"], list) else [str(data["recurrence"])]
            if data.get("reminders"):
                body["reminders"] = data["reminders"]

            status, resp = _http_json_request(
                f"https://www.googleapis.com/calendar/v3/calendars/{quote(cal_id, safe='')}/events",
                method="POST",
                headers={"Authorization": f"Bearer {token}"},
                payload=body,
            )
            if status in (401, 403):
                with self._lock:
                    self._oauth["status"] = "needs_reconnect"
                    self._oauth["error"] = "Google Calendar write permission required. Please reconnect."
                    self._save_oauth_locked()
                raise RuntimeError(self._oauth["error"])
            if status >= 400:
                raise RuntimeError(resp.get("error", {}).get("message") or "Failed to create Google Calendar event.")

            norm = self._normalize_google_event(resp, cal_id)
            norm["linked_task_id"] = data.get("linked_task_id") or None
            norm["source_chat_id"] = data.get("source_chat_id") or None
            with self._lock:
                self._cache.setdefault("events", {})[norm["id"]] = norm
                self._save_cache_locked()
            return norm

        # Local Atlas event
        ev_id = f"evt_{uuid.uuid4().hex[:10]}"
        ev = {
            "id": ev_id,
            "calendar_id": cal_id if cal_id != "primary" else "atlas-local",
            "title": title,
            "description": str(data.get("description") or ""),
            "location": str(data.get("location") or ""),
            "start": start,
            "end": end,
            "timezone": tz,
            "all_day": all_day,
            "recurrence": data.get("recurrence") or [],
            "reminders": data.get("reminders") or {},
            "attendees": [],
            "html_link": None,
            "source": "atlas",
            "sync_status": "local_only",
            "linked_task_id": data.get("linked_task_id") or None,
            "source_chat_id": data.get("source_chat_id") or None,
        }
        with self._lock:
            self._cache.setdefault("events", {})[ev_id] = ev
            self._save_cache_locked()
        return dict(ev)

    def update_event(self, event_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            ev = self._cache.get("events", {}).get(event_id)
            if not ev:
                raise KeyError(f"Event '{event_id}' not found.")
            ev = dict(ev)

        if ev.get("source") == "google":
            with self._lock:
                token = self._ensure_access_token_locked()
            cal_id = ev.get("calendar_id") or "primary"
            body: Dict[str, Any] = {}
            if "title" in patch:
                body["summary"] = str(patch["title"]).strip()
            if "description" in patch:
                body["description"] = str(patch["description"] or "")
            if "location" in patch:
                body["location"] = str(patch["location"] or "")
            tz = str(patch.get("timezone") or ev.get("timezone") or "UTC")
            all_day = bool(patch.get("all_day", ev.get("all_day", False)))
            if "start" in patch or "end" in patch:
                s_val = str(patch.get("start") or ev.get("start"))
                e_val = str(patch.get("end") or ev.get("end") or s_val)
                if all_day:
                    body["start"] = {"date": s_val[:10]}
                    body["end"] = {"date": e_val[:10]}
                else:
                    body["start"] = {"dateTime": s_val, "timeZone": tz}
                    body["end"] = {"dateTime": e_val, "timeZone": tz}

            status, resp = _http_json_request(
                f"https://www.googleapis.com/calendar/v3/calendars/{quote(cal_id, safe='')}/events/{quote(event_id, safe='')}",
                method="PATCH",
                headers={"Authorization": f"Bearer {token}"},
                payload=body,
            )
            if status >= 400:
                raise RuntimeError(resp.get("error", {}).get("message") or "Failed to update Google event.")
            updated = self._normalize_google_event(resp, cal_id)
            updated["linked_task_id"] = patch.get("linked_task_id", ev.get("linked_task_id"))
            updated["source_chat_id"] = patch.get("source_chat_id", ev.get("source_chat_id"))
            with self._lock:
                self._cache["events"][event_id] = updated
                self._save_cache_locked()
            return updated

        for k in (
            "title",
            "description",
            "location",
            "start",
            "end",
            "timezone",
            "all_day",
            "recurrence",
            "reminders",
            "linked_task_id",
            "source_chat_id",
        ):
            if k in patch:
                ev[k] = patch[k]
        with self._lock:
            self._cache["events"][event_id] = ev
            self._save_cache_locked()
        return dict(ev)

    def delete_event(self, event_id: str) -> Dict[str, Any]:
        with self._lock:
            ev = self._cache.get("events", {}).get(event_id)
            if not ev:
                raise KeyError(f"Event '{event_id}' not found.")

        if ev.get("source") == "google":
            with self._lock:
                token = self._ensure_access_token_locked()
            cal_id = ev.get("calendar_id") or "primary"
            status, resp = _http_json_request(
                f"https://www.googleapis.com/calendar/v3/calendars/{quote(cal_id, safe='')}/events/{quote(event_id, safe='')}",
                method="DELETE",
                headers={"Authorization": f"Bearer {token}"},
            )
            if status >= 400 and status != 404:
                raise RuntimeError(resp.get("error", {}).get("message") or "Failed to delete Google event.")

        with self._lock:
            self._cache["events"].pop(event_id, None)
            self._save_cache_locked()
        return {"deleted": True, "event_id": event_id}


class SettingsStore:
    """Persistent application appearance, notification, and privacy preferences."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir.resolve()
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._path = self._data_dir / "settings.json"
        self._lock = threading.RLock()
        self._settings = self._load()

    @staticmethod
    def _default() -> Dict[str, Any]:
        return {
            "appearance": {
                "theme": "system",
                "compact_mode": False,
                "reduced_motion": False,
            },
            "notifications": {
                "task_reminders": True,
                "calendar_sync_failures": True,
                "browser_notifications": False,
            },
            "privacy": {
                "temporary_chat_default": False,
                "default_chat_mode": "memory_on",
            },
        }

    def _load(self) -> Dict[str, Any]:
        raw = _read_json_file(self._path, None)
        if not isinstance(raw, dict):
            d = self._default()
            _atomic_write_json(self._path, d)
            return d
        d = self._default()
        for section in ("appearance", "notifications", "privacy"):
            if isinstance(raw.get(section), dict):
                d[section].update(raw[section])
        return d

    def get(self) -> Dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._settings))

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            for section in ("appearance", "notifications", "privacy"):
                if isinstance(patch.get(section), dict):
                    self._settings[section].update(patch[section])
            _atomic_write_json(self._path, self._settings)
            return json.loads(json.dumps(self._settings))
