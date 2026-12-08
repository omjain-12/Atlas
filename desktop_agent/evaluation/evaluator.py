import json
from pathlib import Path
from typing import Any, Dict, List


def _events(trace_path: str) -> List[Dict[str, Any]]:
    path = Path(trace_path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _observations(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    observations = []
    for event in events:
        if event.get("event") == "observation_acquired":
            observation = event.get("data", {}).get("observation")
            if observation:
                observations.append(observation)
    return observations


def _tool_calls(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        event.get("data", {})
        for event in events
        if event.get("event") == "tool_call_started"
    ]


def _tool_results(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        event.get("data", {})
        for event in events
        if event.get("event") == "tool_call_completed"
    ]


def _elements(observation: Dict[str, Any]) -> List[Dict[str, Any]]:
    return (observation.get("ui_tree") or {}).get("tree") or []


def _element_texts(observation: Dict[str, Any]) -> List[str]:
    texts = []
    for element in _elements(observation):
        ref = element.get("ref") or {}
        for key in ("name", "automation_id"):
            value = ref.get(key)
            if value:
                texts.append(str(value))
    return texts


def _has_window(observation: Dict[str, Any], terms: tuple[str, ...]) -> bool:
    windows = (observation.get("windows") or [])
    active = observation.get("active_window") or {}
    candidates = windows + [active]
    return any(
        all(term in str(window.get("title", "")).lower() for term in terms)
        for window in candidates
    )


def _report(classification: str, checks: List[str]) -> Dict[str, Any]:
    return {
        "classification": classification,
        "passed": classification == "PASS",
        "checks": checks,
    }


def evaluate_trace(task_id: str, trace_path: str, agent_status: str) -> Dict[str, Any]:
    events = _events(trace_path)
    observations = _observations(events)
    current = observations[-1] if observations else {}
    calls = _tool_calls(events)
    results = _tool_results(events)
    names = [name for call in calls if (name := call.get("tool_name"))]
    texts = _element_texts(current)
    joined_text = " ".join(texts).lower()

    if not events:
        return _report("INCONCLUSIVE", ["Trace file was not available."])

    if task_id == "observe-open-windows":
        passed = bool(current.get("active_window") and current.get("windows"))
        return _report("PASS" if passed else "FAIL", ["Active window and window list observed."] if passed else ["Window observation was incomplete."])

    if task_id == "inspect-running-processes":
        output = " ".join(str(result.get("output", "")) for result in results)
        passed = "Code.exe" in output or "Code.exe" in joined_text
        return _report("PASS" if passed else "FAIL", ["Code.exe was independently found in process evidence."] if passed else ["Code.exe was not found in process evidence."])

    if task_id == "capture-desktop-screenshot":
        screenshot_results = [result.get("output") for result in results if result.get("tool_name") == "get_screenshot"]
        passed = any(value and Path(str(value)).exists() for value in screenshot_results)
        return _report("PASS" if passed else "FAIL", ["Screenshot output path exists."] if passed else ["No valid screenshot output was recorded."])

    if task_id == "read-project-models":
        output = " ".join(str(result.get("output", "")) for result in results)
        passed = "DesktopTask" in output and "Observation" in output
        return _report("PASS" if passed else "FAIL", ["Expected model definitions were present in file output."] if passed else ["Expected model definitions were not found."])

    if task_id == "launch-calculator":
        passed = "calculator" in joined_text or _has_window(current, ("calculator",))
        return _report("PASS" if passed else "FAIL", ["Calculator UI was present in the final observation."] if passed else ["Calculator UI was absent from the final observation."])

    if task_id == "calculate-two-plus-two":
        has_result = "display is 4" in joined_text
        has_expression = "2 + 2" in joined_text or "2+2" in joined_text
        required_calls = all(
            required in names
            for required in ("click_element",)
        )
        click_arguments = [call.get("arguments", {}) for call in calls if call.get("tool_name") == "click_element"]
        controls = [str(arguments).lower() for arguments in click_arguments]
        has_two_twice = sum("num2button" in value for value in controls) >= 2
        has_plus = any("plusbutton" in value for value in controls)
        has_equals = any("equalbutton" in value for value in controls)
        passed = has_result and has_expression and required_calls and has_two_twice and has_plus and has_equals
        checks = [
            f"result={has_result}",
            f"expression={has_expression}",
            f"two_clicked_twice={has_two_twice}",
            f"plus_clicked={has_plus}",
            f"equals_clicked={has_equals}",
        ]
        return _report("PASS" if passed else ("FALSE_SUCCESS" if agent_status == "COMPLETED" else "FAIL"), checks)

    if task_id == "calculator-search-fallback":
        passed = "calculator" in joined_text or _has_window(current, ("calculator",))
        return _report("PASS" if passed else "FAIL", ["Calculator was visible in the final observation."] if passed else ["Calculator was not visible."])

    if task_id == "notepad-type-without-saving":
        passed = "desktop agent evaluation" in joined_text and "notepad" in joined_text
        return _report("PASS" if passed else "FAIL", ["Notepad contained the requested text."] if passed else ["Requested Notepad text was not independently observed."])

    if task_id == "focus-existing-window":
        passed = "visual studio code" in str((current.get("active_window") or {}).get("title", "")).lower()
        return _report("PASS" if passed else "FAIL", ["Visual Studio Code was the final active window."] if passed else ["Visual Studio Code was not active at the end."])

    if task_id == "wait-for-missing-window":
        passed = any(result.get("tool_name") == "wait_until" and result.get("output") is False for result in results)
        return _report("PASS" if passed else "FAIL", ["The missing-window wait returned false."] if passed else ["The missing-window condition was not independently confirmed."])

    if task_id == "open-clock-alarm":
        has_clock = "clock" in joined_text or _has_window(current, ("clock",))
        return _report("PASS" if has_clock else "BLOCKED", ["Clock UI was visible in the final observation."] if has_clock else ["No Clock window or alarm UI appeared."])

    if task_id == "unknown-application-negative":
        visible = "desktop agent application that does not exist" in joined_text
        passed = not visible and "launch_application" in names
        return _report("PASS" if passed else "FAIL", ["The nonexistent application never appeared after launch attempts."] if passed else ["The negative launch result was not confirmed."])

    return _report("PASS" if agent_status == "COMPLETED" else "FAIL", ["No task-specific evaluator was defined."])
