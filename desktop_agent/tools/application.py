import subprocess
import time
from ..models import WindowRef
from .references import coerce_window_ref, is_foreground_window, resolve_window


class ApplicationTools:
    def launch_application(self, path_or_uri: str) -> bool:
        try:
            subprocess.Popen(path_or_uri, shell=True)
            return True
        except Exception:
            return False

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
