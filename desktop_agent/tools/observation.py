import os
import tempfile
import time
import uuid
import uiautomation as auto
import pyautogui
import pyperclip
from typing import Tuple, List
from ..com_context import com_initialized
from ..models import WindowRef, UIState, UIElement, ElementRef
from .references import describe_window


class ObservationTools:
    def get_screenshot(self, target: str = "full", analyze: bool = False) -> str:
        """Capture a PNG path. Set analyze=true to request visual interpretation."""
        try:
            from memory.retention import (
                register_ephemeral_temp_file,
                should_suppress_screenshot_persistence,
            )

            suppress = should_suppress_screenshot_persistence()
        except Exception:
            suppress = False
            register_ephemeral_temp_file = None
        prefix = "desktop_ephemeral_" if suppress else "desktop_"
        path = os.path.join(tempfile.gettempdir(), f"{prefix}{uuid.uuid4().hex}.png")
        if suppress and register_ephemeral_temp_file is not None:
            register_ephemeral_temp_file(path)
        try:
            if target == "full":
                pyautogui.screenshot(path)
            else:
                active = pyautogui.getActiveWindow()
                if active:
                    pyautogui.screenshot(
                        path,
                        region=(active.left, active.top, active.width, active.height),
                    )
                else:
                    pyautogui.screenshot(path)
        except Exception:
            pyautogui.screenshot(path)
        return path

    def get_ui_tree(self, max_depth: int = 12, max_nodes: int = 400) -> UIState:
        if not 1 <= max_depth <= 30 or not 1 <= max_nodes <= 2000:
            raise ValueError("max_depth must be 1–30 and max_nodes 1–2000")
        try:
            with com_initialized():
                win = auto.GetForegroundControl()
                active_win_ref = describe_window(win)
                ui_state = UIState(
                    active_window=active_win_ref,
                    windows=self.list_all_windows(),
                )

                deadline = time.monotonic() + 3

                def traverse(ctrl, depth=0):
                    if depth >= max_depth or len(ui_state.tree) >= max_nodes or time.monotonic() >= deadline:
                        ui_state.truncated = True
                        return
                    try:
                        children = ctrl.GetChildren()
                    except Exception:
                        ui_state.truncated = True
                        return
                    for child in children:
                        if len(ui_state.tree) >= max_nodes or time.monotonic() >= deadline:
                            ui_state.truncated = True
                            return
                        try:
                            add(child, depth)
                        except Exception:
                            ui_state.truncated = True

                def add(child, depth):
                    ref = ElementRef(
                        name=child.Name,
                        control_type=child.ControlTypeName,
                        automation_id=child.AutomationId,
                        window_ref=active_win_ref,
                    )
                    value = None
                    try:
                        value = child.GetValuePattern().Value
                    except Exception:
                        pass
                    ui_state.tree.append(UIElement(
                        ref=ref, value=value,
                        is_enabled=child.IsEnabled,
                        is_focused=child.HasKeyboardFocus,
                    ))
                    traverse(child, depth + 1)

                traverse(win)
                return ui_state
        except Exception:
            return UIState()

    def get_active_window_info(self) -> WindowRef:
        try:
            with com_initialized():
                win = auto.GetForegroundControl()
                return describe_window(win)
        except Exception:
            return WindowRef(title="Desktop")

    def list_all_windows(self) -> List[WindowRef]:
        try:
            with com_initialized():
                windows = []
                for win in auto.GetRootControl().GetChildren():
                    if win.ControlType == auto.ControlType.WindowControl:
                        windows.append(describe_window(win))
                return windows
        except Exception:
            return []

    def get_cursor_position(self) -> Tuple[int, int]:
        try:
            x, y = pyautogui.position()
            return (x, y)
        except Exception:
            return (0, 0)

    def get_clipboard_content(self) -> str:
        try:
            return pyperclip.paste()
        except Exception:
            return ""
