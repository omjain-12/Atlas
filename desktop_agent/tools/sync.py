import time
from typing import Dict, Literal
import uiautomation as auto
from .references import coerce_window_ref, normalize_element_locator, resolve_window


class SyncTools:
    def wait_for_time(self, milliseconds: int) -> bool:
        if milliseconds < 0:
            raise ValueError("milliseconds must be nonnegative")
        time.sleep(milliseconds / 1000)
        return True

    def wait_until(
        self,
        condition_type: Literal["window_appears", "window_disappears", "element_appears", "element_disappears"],
        target: Dict,
        timeout: float = 10,
    ) -> bool:
        conditions = {
            "window_appears": (True, True), "window_disappears": (True, False),
            "element_appears": (False, True), "element_disappears": (False, False),
        }
        if condition_type not in conditions or timeout < 0:
            raise ValueError("Use a supported condition and a nonnegative timeout")
        window, wanted = conditions[condition_type]
        if window:
            reference = coerce_window_ref(target)
            exists = lambda: resolve_window(reference, strict=True) is not None
        else:
            parent, locator = normalize_element_locator(target)
            control = auto.Control(searchFromControl=parent, **locator)
            exists = lambda: control.Exists(0, 0)
        deadline = time.monotonic() + timeout
        while True:
            if exists() == wanted:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.1, remaining))
