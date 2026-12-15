import subprocess
import json
import os
import shutil
import time
from ..models import WindowRef, ToolResult, ToolStatus
from ..tracer import record_event
from .references import coerce_window_ref, is_foreground_window, resolve_window


class ApplicationTools:
    def launch_application(self, path_or_uri: str) -> bool:
        try:
            if path_or_uri == "ms-clock:":
                os.startfile(path_or_uri)
            else:
                executable = shutil.which(path_or_uri)
                if not executable and os.path.isfile(path_or_uri):
                    executable = os.path.abspath(path_or_uri)
                if not executable:
                    return False
                subprocess.Popen([executable], shell=False)
            return True
        except Exception:
            return False

    def open_application(
        self, name: str, timeout: int = 8, search_fallback: bool = True
    ) -> ToolResult:
        if not name.strip() or timeout <= 0:
            raise ValueError("Provide an application name and positive timeout")
        target = {
            "calculator": "calc.exe",
            "notepad": "notepad.exe",
            "clock": "ms-clock:",
        }.get(name.strip().lower(), name)

        existing = self._find_window(name)
        if existing:
            return self._result(self.focus_window(existing), "existing_window")

        if self.launch_application(target) and self._wait_for_window(name, timeout):
            return self._result(True, "direct_launch")

        if not search_fallback:
            return self._result(False, "direct_launch_unverified")

        apps = self.find_applications(name)
        exact = [a for a in apps if a["Name"].casefold() == name.casefold()]
        if len(exact) != 1:
            return self._result(False, "No unique installed application match")
        try:
            subprocess.Popen(["explorer.exe", "shell:AppsFolder\\" + exact[0]["AppID"]], shell=False)
            record_event("TOOL", "application_fallback", name=name, app_id=exact[0]["AppID"])
        except OSError as error:
            return self._result(False, str(error))
        return self._result(self._wait_for_window(name, timeout), "installed_application")

    def find_applications(self, name: str) -> list:
        """List installed application names and AppIDs matching the name."""
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"],
            capture_output=True, text=True, check=True, timeout=10,
        )
        apps = json.loads(result.stdout or "[]")
        if isinstance(apps, dict):
            apps = [apps]
        return [a for a in apps if name.casefold() in a["Name"].casefold()]

    @staticmethod
    def _result(visible: bool, method: str) -> ToolResult:
        return ToolResult(
            success=visible,
            status=ToolStatus.SUCCEEDED if visible else ToolStatus.UNVERIFIED,
            output={"visible": visible, "method": method},
        )

    def focus_window(self, window_ref: WindowRef) -> bool:
        try:
            reference = coerce_window_ref(window_ref)
            win = resolve_window(reference)
            if win is None:
                return False
            if win.SetFocus() is False:
                return False
            for _ in range(10):
                if is_foreground_window(win, reference):
                    return True
                time.sleep(0.05)
            return False
        except Exception:
            return False

    def close_window(self, window_ref: WindowRef) -> bool:
        try:
            win = resolve_window(coerce_window_ref(window_ref))
            if win is None:
                return False
            win.GetWindowPattern().Close()
            return True
        except Exception:
            return False

    def resize_window(self, window_ref: WindowRef, width: int, height: int) -> bool:
        try:
            win = resolve_window(coerce_window_ref(window_ref))
            if win is None:
                return False
            win.GetTransformPattern().Resize(width, height)
            return True
        except Exception:
            return False

    def move_window(self, window_ref: WindowRef, x: int, y: int) -> bool:
        try:
            win = resolve_window(coerce_window_ref(window_ref))
            if win is None:
                return False
            win.GetTransformPattern().Move(x, y)
            return True
        except Exception:
            return False

    @staticmethod
    def _find_window(name: str):
        from .observation import ObservationTools

        query = name.strip().lower()
        aliases = {
            "calculator": ("calculator",),
            "notepad": ("notepad",),
            "clock": ("clock", "alarms & clock"),
        }
        terms = aliases.get(query, (query,))
        for window in ObservationTools().list_all_windows():
            title = (window.title or "").lower()
            process = (window.process_name or "").lower()
            expected = {
                "calculator": {"calculatorapp.exe", "calculator.exe", "applicationframehost.exe"},
                "notepad": {"notepad.exe"},
                "clock": {"time.exe", "clock.exe", "applicationframehost.exe"},
            }.get(query, {query + ".exe"})
            title_matches = title in terms or (query == "notepad" and title.endswith(" - notepad"))
            if title_matches and process in expected:
                return window
        return None

    def _wait_for_window(self, name: str, timeout: int) -> bool:
        deadline = time.monotonic() + max(0, timeout)
        while time.monotonic() < deadline:
            window = self._find_window(name)
            if window:
                return self.focus_window(window)
            time.sleep(0.25)
        return False
