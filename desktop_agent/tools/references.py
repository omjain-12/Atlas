from typing import Any, Dict, Optional, Tuple

import uiautomation as auto

from ..models import ElementRef, WindowRef


def coerce_window_ref(value: Any) -> WindowRef:
    if isinstance(value, WindowRef):
        return value
    if isinstance(value, dict):
        return WindowRef(**value)
    raise TypeError("window_ref must be a WindowRef object")


def describe_window(control: Any) -> WindowRef:
    hwnd = getattr(control, "NativeWindowHandle", 0) or None
    process_id = getattr(control, "ProcessId", None) or None
    process_name = None
    if process_id:
        try:
            import psutil

            process_name = psutil.Process(process_id).name()
        except Exception:
            process_name = None

    return WindowRef(
        hwnd=int(hwnd) if hwnd is not None else None,
        title=getattr(control, "Name", None) or None,
        process_id=int(process_id) if process_id is not None else None,
        process_name=process_name,
        automation_id=getattr(control, "AutomationId", None) or None,
    )


def _matches_window_ref(control: Any, reference: WindowRef) -> bool:
    actual = describe_window(control)
    if reference.hwnd is not None:
        return actual.hwnd == reference.hwnd
    if reference.process_id is not None and actual.process_id != reference.process_id:
        return False
    if reference.process_name and actual.process_name != reference.process_name:
        return False
    if reference.automation_id and actual.automation_id != reference.automation_id:
        return False
    if reference.title and actual.title != reference.title:
        return False
    return any(
        value is not None
        for value in (
            reference.title,
            reference.process_id,
            reference.process_name,
            reference.automation_id,
        )
    )


def resolve_window(window_ref: Any, strict: bool = False) -> Optional[Any]:
    reference = coerce_window_ref(window_ref)

    if reference.hwnd is not None:
        control = auto.ControlFromHandle(reference.hwnd)
        if control is not None and _matches_window_ref(control, reference):
            return control
        return None

    matches = []
    try:
        for control in auto.GetRootControl().GetChildren():
            if control.ControlType == auto.ControlType.WindowControl and _matches_window_ref(
                control, reference
            ):
                matches.append(control)
    except Exception:
        if strict:
            raise
        return None

    if strict and len(matches) > 1:
        raise ValueError("Window reference matches multiple windows")
    return matches[0] if len(matches) == 1 else None


def get_foreground_window() -> Optional[Any]:
    try:
        return auto.GetForegroundControl()
    except Exception:
        return None


def is_foreground_window(window: Any, reference: Any) -> bool:
    foreground = get_foreground_window()
    if foreground is None or window is None:
        return False

    target_ref = coerce_window_ref(reference)
    foreground_ref = describe_window(foreground)
    target_ref_from_control = describe_window(window)
    if target_ref.hwnd is not None:
        return foreground_ref.hwnd == target_ref.hwnd
    if target_ref_from_control.hwnd is not None:
        return foreground_ref.hwnd == target_ref_from_control.hwnd
    return _matches_window_ref(foreground, target_ref)


def normalize_element_locator(element_ref: Any) -> Tuple[Optional[Any], Dict[str, Any]]:
    if isinstance(element_ref, ElementRef):
        if hasattr(element_ref, "model_dump"):
            source = element_ref.model_dump(exclude_none=True)
        else:
            source = element_ref.dict(exclude_none=True)
    elif isinstance(element_ref, dict):
        source = dict(element_ref)
    else:
        raise TypeError("element_ref must be an ElementRef object")

    parent = None
    window_ref = source.pop("window_ref", None)
    if window_ref is not None:
        parent = resolve_window(window_ref)
        if parent is None:
            raise LookupError("The element's window_ref could not be resolved")

    mapping = {
        "name": "Name",
        "control_type": "ControlType",
        "automation_id": "AutomationId",
        "class_name": "ClassName",
        "sub_name": "SubName",
        "regex_name": "RegexName",
        "depth": "Depth",
    }
    locator = {}
    for key, value in source.items():
        if value is None or key in {"runtime_id", "bounding_box"}:
            continue
        locator[mapping.get(key, key)] = value

    control_type = locator.get("ControlType")
    if isinstance(control_type, str) and hasattr(auto.ControlType, control_type):
        locator["ControlType"] = getattr(auto.ControlType, control_type)
    return parent, locator
