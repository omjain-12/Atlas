import subprocess
import time
import pyautogui
from ..models import WindowRef
from ..tracer import record_event
from .references import coerce_window_ref, is_foreground_window, resolve_window


class ApplicationTools:
    def launch_application(self, path_or_uri: str) -> bool:
        try:
            subprocess.Popen(path_or_uri, shell=True)
            return True
        except Exception:
            return False

    def open_application(
        self, name: str, timeout: int = 8, search_fallback: bool = True
    ) -> bool:
        target = {
            "calculator": "calc.exe",
            "notepad": "notepad.exe",
            "clock": "ms-clock:",
        }.get(name.strip().lower(), name)

        existing = self._find_window(name)
        if existing:
            return self.focus_window(existing)

        if not self.launch_application(target):
            return False
        if self._wait_for_window(name, timeout):
            return True

        if not search_fallback:
            return False

        try:
            pyautogui.hotkey("win", "s")
            pyautogui.write(name, interval=0.03)
            pyautogui.press("enter")
            record_event("TOOL", "application_search", name=name)
        except Exception:
            return False
        return self._wait_for_window(name, timeout)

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
            if any(term in title for term in terms):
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
