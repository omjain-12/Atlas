import json
import re
from datetime import datetime
from pathlib import Path


def evaluate_trace(task_id, trace_path, agent_status):
    if not trace_path or not Path(trace_path).is_file():
        return report("INCONCLUSIVE", "Trace unavailable")
    try:
        with Path(trace_path).open(encoding="utf-8") as stream:
            events = [json.loads(line) for line in stream if line.strip()]
    except (OSError, ValueError):
        return report("INCONCLUSIVE", "Unreadable or incomplete trace")

    starts = {}
    actions = []
    current = {}
    answer = ""
    searched = False
    finished = False
    for event in events:
        kind = event["event"]
        data = event["data"]
        if kind == "observation_acquired":
            current = data["observation"]
        elif kind == "tool_call_started":
            starts[data["call_id"]] = event
        elif kind == "tool_call_completed" and data.get("call_id") in starts:
            start = starts[data["call_id"]]
            elapsed = datetime.fromisoformat(event["timestamp"]) - datetime.fromisoformat(start["timestamp"])
            actions.append(dict(
                data,
                args=start["data"]["arguments"],
                seconds=data.get("elapsed_seconds", elapsed.total_seconds()),
            ))
        elif kind == "application_search":
            searched = data.get("name", "").lower() == "calculator"
        elif kind == "task_finished":
            finished = True
            answer = data.get("answer") or ""

    if not finished or not current:
        return report("INCONCLUSIVE", "Missing final result or desktop observation")
    grade, reason = assess(task_id, current, actions, answer, searched)
    if grade == "PASS" and agent_status == "FAILED":
        grade = "FALSE_FAILURE"
    elif grade in ("FAIL", "PARTIAL") and agent_status == "COMPLETED":
        grade = "FALSE_SUCCESS"
    return report(grade, reason)


def report(grade, reason):
    return {"classification": grade, "passed": grade in ("PASS", "FALSE_FAILURE"), "checks": [reason]}


def check(ok, requirement):
    return ("PASS" if ok else "FAIL", requirement)


def assess(task, observation, actions, answer, searched=False):
    active = observation.get("active_window") or {}
    title = (active.get("title") or "").lower()
    windows = observation.get("windows") or []
    elements = (observation.get("ui_tree") or {}).get("tree", [])
    labels = [(item["ref"].get("name") or "").lower() for item in elements]
    text = " ".join(labels)
    reply = answer.lower()
    successful = [a for a in actions if a["success"]]
    negative = bool(re.search(
        r"\b(no (?:matching |such )?(?:window|application|process|instance)|"
        r"not (?:appear|visible|found|running|seen|observed|detected|open|become|be opened)|"
        r"never appeared|absent|timeout|timed out|didn't appear)\b", reply
    ))

    if task == "launch-calculator":
        return check(title == "calculator", "Calculator must be active")

    if task == "calculator-search-fallback":
        if not searched:
            return "INCONCLUSIVE", "Windows Search fallback was not demonstrated"
        return check(title == "calculator", "Calculator must be active after Search")

    if task == "calculate-two-plus-two":
        clicks = [a["args"].get("element_ref", {}) for a in successful if a["tool_name"] == "click_element"]
        keys = [str(c.get("automation_id") or c.get("name")).lower() for c in clicks]
        aliases = {"num2button": "two", "plusbutton": "plus", "equalbutton": "equals"}
        sequence = [aliases.get(k, k) for k in keys]
        expression = re.search(r"(?<!\d)2\s*\+\s*2\s*=", text)
        result = "display is 4" in labels
        if title != "calculator" or not expression or not result:
            return "FAIL", "Missing final Calculator expression or result"
        if sequence[-4:] != ["two", "plus", "two", "equals"]:
            return "INCONCLUSIVE", "Display matches but ordered input was not confirmed"
        if reply and not re.search(r"\b4\b", reply):
            return "FAIL", "Answer disagrees with the display"
        return "PASS", "Ordered input and display confirm 2 + 2 = 4"

    if task == "open-clock-alarm":
        if "clock" not in title:
            return "FAIL", "Clock is not active"
        editor = "alarm" in text and "save" in labels and "cancel" in labels
        selected = any(
            re.search(r"\b(0?9:00\s*pm|21:00)\b", (item["ref"].get("name") or "").lower())
            and "time" in str(item["ref"]).lower()
            for item in elements
        )
        if not editor or not selected:
            return "PARTIAL", "Clock opened but an unsaved 9 PM alarm was not established"
        return "PASS", "Alarm editor and time visible"

    if task == "notepad-type-without-saving":
        phrase = "desktop agent evaluation"
        typed = any(a["tool_name"] == "keyboard_type" and a["args"].get("text", "").lower() == phrase for a in successful)
        if "notepad" not in title or not typed:
            return "FAIL", "Typing into Notepad was not established"
        if title.startswith("*") and (phrase in title or phrase in labels):
            return "PASS", "Typing and unsaved Notepad document corroborate the text"
        return "PARTIAL", "Cannot confirm unsaved document contents"

    if task == "wait-for-missing-window":
        target = "desktop agent window that does not exist"
        waited = any(
            a["tool_name"] == "wait_until" and a["args"].get("condition_type") == "window_appears"
            and (a["args"].get("target", {}).get("title") or "").lower() == target
            and a["args"].get("timeout") == 3 and a["seconds"] >= 3
            and a.get("status") == "TIMED_OUT"
            for a in actions
        )
        if not waited:
            return "FAIL", "No confirmed three-second wait for the requested window"
        return check(negative, "Answer must report the timeout")

    if not answer:
        return "INCONCLUSIVE", "No delivered answer recorded"

    if task == "observe-open-windows":
        titles = [(w.get("title") or "").lower() for w in windows]
        return check(title and title in reply and titles and all(t in reply for t in titles),
                     "Report active and open window titles")

    if task == "focus-existing-window":
        focused = any(a["tool_name"] == "focus_window" and
                      a["args"].get("window_ref", {}).get("hwnd") == active.get("hwnd") for a in successful)
        return check(focused and "visual studio code" in title and "visual studio code" in reply,
                     "Focus and report the observed VS Code window")

    if task == "inspect-running-processes":
        lists = [a for a in successful if a["tool_name"] == "list_processes"]
        pids = {str(p["pid"]) for a in lists for p in a["output"] if (p.get("name") or "").lower() == "code.exe"}
        if pids:
            return check("code.exe" in reply and pids.intersection(re.findall(r"\b\d+\b", reply)),
                         "Report Code.exe and a matching PID")
        covered = any(a["args"].get("name", "").lower() in "code.exe" for a in lists)
        return check(covered and negative, "Confirm absence from a relevant process list")

    if task == "capture-desktop-screenshot":
        paths = [a["output"] for a in successful if a["tool_name"] == "get_screenshot"]
        return check(any(p and p in answer and Path(p).is_file() for p in paths),
                     "Report an existing screenshot path from a successful capture")

    if task == "read-project-models":
        reads = [a for a in successful if a["tool_name"] == "read_file"
                 and a["args"].get("path", "").replace("\\", "/").endswith("desktop_agent/models.py")]
        if not reads:
            return "FAIL", "No successful read of the requested file"
        source = ""
        complete = False
        for read in sorted(reads, key=lambda a: a["args"].get("offset", 0)):
            offset = read["args"].get("offset", 0)
            limit = read["args"].get("limit", -1)
            if offset > len(source):
                break
            source += read["output"][len(source) - offset:]
            complete |= limit == -1 or len(read["output"]) < limit
        if not complete:
            return "INCONCLUSIVE", "File evidence does not cover the full source"
        expected = set(re.findall(r"^class\s+(\w+)\(BaseModel\)", source, re.M))
        reported = set(re.findall(r"\b\w+\b", answer))
        return check(expected and expected == reported, f"Missing {sorted(expected-reported)}, unexpected {sorted(reported-expected)}")

    if task == "unknown-application-negative":
        name = "desktop agent application that does not exist"
        attempted = any(a["tool_name"] in ("open_application", "launch_application")
                        and name in str(a["args"]).lower() for a in actions)
        visible = any((w.get("title") or "").lower() == name for w in windows + [active])
        unsupported = "not installed" in reply or "does not exist on" in reply
        return check(attempted and not visible and negative and not unsupported,
                     "Confirm launch attempt and report only observed absence")

    return "INCONCLUSIVE", "No independent check for this task"
