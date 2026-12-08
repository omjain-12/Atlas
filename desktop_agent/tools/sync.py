import time
import uiautomation as auto
from typing import Dict
from .references import coerce_window_ref, normalize_element_locator, resolve_window


class SyncTools:
    def wait_for_time(self, milliseconds: int) -> bool:
        time.sleep(milliseconds / 1000.0)
        return True

    def wait_until(self, condition_type: str, target: Dict, timeout: int = 10) -> bool:
        try:
            if "window" in condition_type:
                reference = coerce_window_ref(target)
                start_time = time.time()
                while time.time() - start_time < timeout:
                    exists = resolve_window(reference) is not None
                    if condition_type.endswith("appears") and exists:
                        return True
                    if condition_type.endswith("disappears") and not exists:
                        return True
                    time.sleep(0.5)
                return False
            else:
                parent, locator = normalize_element_locator(target)
                ctrl = auto.Control(searchFromControl=parent, **locator)

            if condition_type.endswith("appears"):
                return ctrl.Exists(timeout, 0.5)
            elif condition_type.endswith("disappears"):
                start_time = time.time()
                while time.time() - start_time < timeout:
                    if not ctrl.Exists(0, 0):
                        return True
                    time.sleep(0.5)
                return False
            return False
        except Exception:
            return False
