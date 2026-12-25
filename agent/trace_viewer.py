from __future__ import annotations

import argparse
import base64
from datetime import datetime
import html
import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
import webbrowser

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MAIN_RUNS_DIR = WORKSPACE_ROOT / "data" / "main-runs"

_IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

_SOURCE_ORDER = {"MAIN": 0, "BROWSER": 1, "DESKTOP": 2}


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    if not path.is_file():
        return events
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            raw = line.strip()
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    events.append(parsed)
            except json.JSONDecodeError:
                continue
    return events


def _parse_timestamp_epoch(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.timestamp()


def _resolve_path(path_value: Any, search_roots: Iterable[Path]) -> Optional[Path]:
    if not isinstance(path_value, str) or not path_value.strip():
        return None
    raw = path_value.strip()
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate if candidate.exists() else None
    normalized = raw.replace("\\", "/")
    for root in search_roots:
        resolved = root / normalized
        if resolved.exists():
            return resolved
        direct = root / candidate
        if direct.exists():
            return direct
    return None


def _encode_image_data_url(path: Path) -> Optional[str]:
    if not path.is_file():
        return None
    mime = _IMAGE_MIME_TYPES.get(path.suffix.lower())
    if mime is None:
        return None
    try:
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{encoded}"
    except Exception:
        return None


def _attach_media(data: Any, search_roots: List[Path], cache: Dict[str, Optional[str]]) -> Any:
    if not isinstance(data, dict):
        return data
    copied = dict(data)

    def _lookup_url(path_str: Any) -> Optional[str]:
        if not isinstance(path_str, str) or not path_str.strip():
            return None
        if path_str in cache:
            return cache[path_str]
        resolved = _resolve_path(path_str, search_roots)
        data_url = _encode_image_data_url(resolved) if resolved is not None else None
        cache[path_str] = data_url
        return data_url

    for key in ("screenshot_path", "image_path"):
        if key in copied and isinstance(copied.get(key), str):
            url = _lookup_url(copied[key])
            if url and "screenshot_data_url" not in copied:
                copied["screenshot_data_url"] = url

    for nested_key in ("observation", "output", "result"):
        nested = copied.get(nested_key)
        if isinstance(nested, dict):
            path_str = nested.get("screenshot_path") or nested.get("image_path")
            url = _lookup_url(path_str)
            if url and "screenshot_data_url" not in copied:
                copied["screenshot_data_url"] = url

    attached = copied.get("attached_images")
    if isinstance(attached, list) and attached:
        urls = [u for u in (_lookup_url(p) for p in attached) if u]
        if urls and "attached_image_data_urls" not in copied:
            copied["attached_image_data_urls"] = urls
        if urls and "screenshot_data_url" not in copied:
            copied["screenshot_data_url"] = urls[0]

    return copied


def _load_retained_dir(retained_dir: Path, prefix: str = "") -> Dict[str, Any]:
    items: Dict[str, Any] = {}
    if not retained_dir.is_dir():
        return items
    for file_path in sorted(retained_dir.glob("*.json")):
        key = f"{prefix}{file_path.stem}" if prefix else file_path.stem
        try:
            items[key] = json.loads(file_path.read_text(encoding="utf-8"))
        except Exception:
            items[key] = file_path.read_text(encoding="utf-8", errors="replace")
    return items


def _infer_source_agent(trace_path: Path, events: List[Dict[str, Any]], declared: Optional[str] = None) -> str:
    if declared and declared.upper() in {"MAIN", "BROWSER", "DESKTOP"}:
        return declared.upper()
    path_lower = str(trace_path).lower()
    if "desktop" in path_lower:
        return "DESKTOP"
    if "browser" in path_lower:
        return "BROWSER"
    for ev in events:
        phase = str(ev.get("phase") or "").upper()
        if phase == "PLANNING" and ev.get("event") in {"trajectory_created", "planning_completed"}:
            return "DESKTOP"
        if phase == "OBSERVATION":
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            if "ui_tree" in data or "scope" in data:
                return "DESKTOP"
            if "observation_id" in data or "dom_elements" in data:
                return "BROWSER"
    return "BROWSER"


def _extract_child_summary(
    events: List[Dict[str, Any]],
    sibling_result: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    allotted: Dict[str, Any] = {}
    reply: Dict[str, Any] = {}

    for ev in events:
        phase = str(ev.get("phase") or "").upper()
        name = str(ev.get("event") or "")
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        if phase == "TASK" and name == "task_started":
            task_obj = data.get("task") if isinstance(data.get("task"), dict) else data
            if isinstance(task_obj, dict):
                allotted = {
                    "objective": task_obj.get("objective") or "",
                    "instructions": task_obj.get("instructions") or [],
                    "constraints": task_obj.get("constraints") or [],
                    "expected_outcome": task_obj.get("expected_outcome") or "",
                    "budget": task_obj.get("budget"),
                }
        elif phase == "TOOL" and name == "tool_call_completed" and data.get("tool_name") == "done":
            args = data.get("arguments") if isinstance(data.get("arguments"), dict) else {}
            if args.get("answer"):
                reply["answer"] = args.get("answer")
            if args.get("evidence_ids"):
                reply.setdefault("evidence", args.get("evidence_ids"))
        elif phase == "RESULT" or (phase == "TASK" and name in {"task_completed", "task_failed"}):
            if data.get("summary") and not reply.get("summary"):
                reply["summary"] = data.get("summary")
            if data.get("answer") and not reply.get("answer"):
                reply["answer"] = data.get("answer")
            if data.get("status") and not reply.get("status"):
                reply["status"] = data.get("status")

    if isinstance(sibling_result, dict):
        for key in ("status", "summary", "answer", "evidence", "errors", "human_reason", "needs_human"):
            if sibling_result.get(key) is not None and not reply.get(key):
                reply[key] = sibling_result.get(key)
        if isinstance(sibling_result.get("outcome"), dict):
            outcome = sibling_result["outcome"]
            if outcome.get("evidence") and not reply.get("evidence"):
                reply["evidence"] = outcome.get("evidence")
            if outcome.get("unmet_conditions") and not reply.get("unmet_conditions"):
                reply["unmet_conditions"] = outcome.get("unmet_conditions")

    return {"allotted": allotted, "reply": reply}


def _record_step_entry(steps_by_id: Dict[str, Dict[str, Any]], step_id: str) -> Dict[str, Any]:
    if step_id not in steps_by_id:
        steps_by_id[step_id] = {
            "step_id": step_id,
            "agent_type": "MAIN",
            "description": "",
            "dependencies": [],
            "requires_gui": False,
            "requires_human_approval": False,
            "status": "PENDING",
            "allotted": {},
            "reply": {},
            "evaluation": {},
            "attempts": [],
            "dispatched_at": None,
            "completed_at": None,
            "duration_ms": None,
            "child_traces": [],
        }
    return steps_by_id[step_id]


def _normalize_main_events(
    raw_events: List[Dict[str, Any]],
    run_dir: Path,
    media_cache: Dict[str, Optional[str]],
) -> List[Dict[str, Any]]:
    roots = [run_dir, WORKSPACE_ROOT]
    normalized: List[Dict[str, Any]] = []
    for idx, ev in enumerate(raw_events):
        data = _attach_media(ev.get("data"), roots, media_cache)
        step_id = data.get("step_id") if isinstance(data, dict) else None
        if step_id is None and isinstance(data, dict) and isinstance(data.get("request"), dict):
            step_id = data["request"].get("step_id")
        normalized.append(
            {
                "source_agent": "MAIN",
                "step_id": step_id,
                "child_run_id": None,
                "phase": ev.get("phase") or "TRACE",
                "event": ev.get("event") or "event",
                "sequence": ev.get("sequence") or (idx + 1),
                "step": None,
                "timestamp": ev.get("timestamp"),
                "epoch": _parse_timestamp_epoch(ev.get("timestamp")),
                "data": data if isinstance(data, dict) else {"value": data},
            }
        )
    return normalized


def _load_child_trace(
    trace_path: Path,
    *,
    step_id: str,
    declared_agent: Optional[str],
    run_dir: Path,
    media_cache: Dict[str, Optional[str]],
) -> Dict[str, Any]:
    raw_events = _read_jsonl(trace_path)
    source_agent = _infer_source_agent(trace_path, raw_events, declared_agent)
    child_dir = trace_path.parent
    roots = [child_dir, run_dir, WORKSPACE_ROOT]

    sibling_result = _read_json(child_dir / "result.json") if trace_path.name == "trace.jsonl" else None
    retained = _load_retained_dir(child_dir / "retained", prefix=f"{step_id}/")
    child_run_id: Optional[str] = None
    llm_calls = 0
    tool_calls = 0
    events: List[Dict[str, Any]] = []

    for idx, ev in enumerate(raw_events):
        if child_run_id is None and ev.get("run_id"):
            child_run_id = str(ev["run_id"])
        phase = str(ev.get("phase") or "TRACE")
        name = str(ev.get("event") or "event")
        if phase == "LLM" and name == "request_started":
            llm_calls += 1
        elif phase == "TOOL" and name in {"tool_call_started", "tool_executed"}:
            tool_calls += 1

        data = _attach_media(ev.get("data"), roots, media_cache)
        events.append(
            {
                "source_agent": source_agent,
                "step_id": step_id,
                "child_run_id": child_run_id or trace_path.stem,
                "phase": phase,
                "event": name,
                "sequence": ev.get("sequence") or (idx + 1),
                "step": ev.get("step"),
                "timestamp": ev.get("timestamp"),
                "epoch": _parse_timestamp_epoch(ev.get("timestamp")),
                "data": data if isinstance(data, dict) else {"value": data},
            }
        )

    extracted = _extract_child_summary(raw_events, sibling_result)
    return {
        "step_id": step_id,
        "source_agent": source_agent,
        "trace_path": str(trace_path),
        "child_run_id": child_run_id or trace_path.stem,
        "event_count": len(events),
        "llm_calls": llm_calls,
        "tool_calls": tool_calls,
        "events": events,
        "retained": retained,
        "allotted": extracted["allotted"],
        "reply": extracted["reply"],
    }


def _correlate_steps_and_children(
    main_events: List[Dict[str, Any]],
    run_dir: Path,
    result_data: Optional[Dict[str, Any]],
    media_cache: Dict[str, Optional[str]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    steps_by_id: Dict[str, Dict[str, Any]] = {}
    step_order: List[str] = []
    linked_trace_paths: List[Tuple[str, str, Optional[str]]] = []
    seen_traces: set[Tuple[str, str]] = set()

    def _register_step_meta(raw_step: Dict[str, Any]) -> None:
        sid = str(raw_step.get("id") or raw_step.get("step_id") or "")
        if not sid:
            return
        if sid not in steps_by_id:
            step_order.append(sid)
        entry = _record_step_entry(steps_by_id, sid)
        entry["agent_type"] = str(raw_step.get("agent_type") or entry["agent_type"]).upper()
        entry["description"] = raw_step.get("description") or entry["description"]
        entry["dependencies"] = raw_step.get("dependencies") or entry["dependencies"]
        entry["requires_gui"] = bool(raw_step.get("requires_gui", entry["requires_gui"]))
        entry["requires_human_approval"] = bool(
            raw_step.get("requires_human_approval", entry["requires_human_approval"])
        )
        if not entry["allotted"]:
            entry["allotted"] = {
                "objective": entry["description"],
                "instructions": raw_step.get("instructions") or [],
                "constraints": raw_step.get("constraints") or [],
                "expected_outcome": raw_step.get("expected_outcome") or entry["description"],
                "dependencies": entry["dependencies"],
            }
        elif entry["description"] and not entry["allotted"].get("objective"):
            entry["allotted"]["objective"] = entry["description"]

    for ev in main_events:
        phase = ev["phase"]
        name = ev["event"]
        data = ev["data"]

        if phase == "PLANNING" and isinstance(data.get("plan"), list):
            for raw_step in data["plan"]:
                if isinstance(raw_step, dict):
                    _register_step_meta(raw_step)

        elif phase == "SCHEDULER" and name == "step_dispatched":
            sid = str(data.get("step_id") or "")
            if not sid:
                continue
            if sid not in steps_by_id:
                step_order.append(sid)
            entry = _record_step_entry(steps_by_id, sid)
            entry["agent_type"] = str(data.get("agent_type") or entry["agent_type"]).upper()
            entry["description"] = data.get("description") or entry["description"]
            entry["status"] = "RUNNING"
            if entry["dispatched_at"] is None:
                entry["dispatched_at"] = ev.get("timestamp")
            task_payload = data.get("task") if isinstance(data.get("task"), dict) else None
            if task_payload:
                entry["allotted"] = {
                    **task_payload,
                    "worker_kwargs": data.get("worker_kwargs"),
                }
            elif not entry["allotted"].get("objective"):
                entry["allotted"]["objective"] = entry["description"]

        elif phase == "WORKER" and name == "worker_report_extracted":
            sid = str(data.get("step_id") or "")
            if not sid:
                continue
            if sid not in steps_by_id:
                step_order.append(sid)
            entry = _record_step_entry(steps_by_id, sid)
            if data.get("agent_type"):
                entry["agent_type"] = str(data["agent_type"]).upper()
            entry["status"] = str(data.get("status") or entry["status"]).upper()
            entry["completed_at"] = ev.get("timestamp")
            reply = {
                k: data.get(k)
                for k in (
                    "status",
                    "objective_achieved",
                    "verification_level",
                    "summary",
                    "answer",
                    "evidence",
                    "unmet_conditions",
                    "artifacts",
                    "deliverable_contents",
                    "trace_path",
                    "errors",
                    "retriable",
                    "human_reason",
                    "human_prompt",
                    "metadata",
                )
                if data.get(k) is not None
            }
            entry["reply"].update(reply)
            entry["attempts"].append(
                {
                    "timestamp": ev.get("timestamp"),
                    "status": data.get("status"),
                    "summary": data.get("summary"),
                    "trace_path": data.get("trace_path"),
                    "errors": data.get("errors"),
                }
            )
            trace_path = data.get("trace_path")
            if isinstance(trace_path, str) and trace_path.strip():
                key = (sid, trace_path.strip())
                if key not in seen_traces:
                    seen_traces.add(key)
                    linked_trace_paths.append((sid, trace_path.strip(), entry["agent_type"]))

        elif phase == "EVALUATION" and name == "step_evaluated":
            sid = str(data.get("step_id") or "")
            if not sid:
                continue
            entry = _record_step_entry(steps_by_id, sid)
            if data.get("status"):
                entry["status"] = str(data["status"]).upper()
            entry["evaluation"] = {
                "step_succeeded": data.get("step_succeeded"),
                "summary": data.get("summary") or "",
                "rejection_reason": data.get("rejection_reason") or "",
                "needs_replanning": bool(data.get("needs_replanning", False)),
                "replan_reason": data.get("replan_reason") or "",
                "retry_count": data.get("retry_count", 0),
            }
            if data.get("summary") and not entry["reply"].get("summary"):
                entry["reply"]["summary"] = data.get("summary")

        elif phase == "HITL":
            req = data.get("request") if isinstance(data.get("request"), dict) else {}
            sid = str(data.get("step_id") or req.get("step_id") or "")
            if sid and sid in steps_by_id:
                entry = steps_by_id[sid]
                entry.setdefault("hitl_events", []).append(
                    {"event": name, "timestamp": ev.get("timestamp"), "data": data}
                )

    child_events: List[Dict[str, Any]] = []
    retained_all: Dict[str, Any] = _load_retained_dir(run_dir / "retained")

    for sid, trace_str, declared_agent in linked_trace_paths:
        resolved = _resolve_path(trace_str, [run_dir, WORKSPACE_ROOT])
        entry = _record_step_entry(steps_by_id, sid)
        if resolved is None or not resolved.is_file():
            entry["child_traces"].append({"trace_path": trace_str, "missing": True})
            continue
        loaded = _load_child_trace(
            resolved,
            step_id=sid,
            declared_agent=declared_agent,
            run_dir=run_dir,
            media_cache=media_cache,
        )
        child_events.extend(loaded["events"])
        retained_all.update(loaded["retained"])
        entry["child_traces"].append(
            {
                "child_run_id": loaded["child_run_id"],
                "source_agent": loaded["source_agent"],
                "trace_path": loaded["trace_path"],
                "event_count": loaded["event_count"],
                "llm_calls": loaded["llm_calls"],
                "tool_calls": loaded["tool_calls"],
            }
        )
        for key, val in loaded["allotted"].items():
            if val and not entry["allotted"].get(key):
                entry["allotted"][key] = val
        for key, val in loaded["reply"].items():
            if val and not entry["reply"].get(key):
                entry["reply"][key] = val

    # Populate Main synthesis deliverables from handoffs folder for legacy or terse traces
    for sid in step_order:
        entry = steps_by_id[sid]
        if entry["agent_type"] == "MAIN" and not entry["reply"].get("answer"):
            synthesis_path = run_dir / "handoffs" / f"{sid}_synthesis.md"
            if synthesis_path.is_file():
                entry["reply"]["answer"] = synthesis_path.read_text(encoding="utf-8", errors="replace")

        dispatched_epoch = _parse_timestamp_epoch(entry["dispatched_at"])
        completed_epoch = _parse_timestamp_epoch(entry["completed_at"])
        if dispatched_epoch is not None and completed_epoch is not None and completed_epoch >= dispatched_epoch:
            entry["duration_ms"] = round((completed_epoch - dispatched_epoch) * 1000.0, 1)

    # Also read small text deliverables from step artifacts when inline content is missing
    for sid in step_order:
        entry = steps_by_id[sid]
        artifacts = entry["reply"].get("artifacts")
        if isinstance(artifacts, dict) and not entry["reply"].get("deliverable_contents"):
            contents: Dict[str, str] = {}
            for alias, path_str in artifacts.items():
                resolved = _resolve_path(path_str, [run_dir, WORKSPACE_ROOT])
                if resolved and resolved.is_file() and resolved.suffix.lower() in {".md", ".txt", ".json", ".csv", ".log"}:
                    try:
                        text = resolved.read_text(encoding="utf-8", errors="replace")
                        contents[resolved.name or alias] = text[:16000]
                    except Exception:
                        pass
            if contents:
                entry["reply"]["deliverable_contents"] = contents

    all_events = main_events + child_events
    all_events.sort(
        key=lambda ev: (
            ev.get("epoch") if ev.get("epoch") is not None else float("inf"),
            _SOURCE_ORDER.get(str(ev.get("source_agent")), 9),
            int(ev.get("sequence") or 0),
        )
    )

    epochs = [ev["epoch"] for ev in all_events if isinstance(ev.get("epoch"), (int, float))]
    base_epoch = min(epochs) if epochs else None
    for idx, ev in enumerate(all_events, start=1):
        ev["unified_seq"] = idx
        epoch = ev.get("epoch")
        if base_epoch is not None and isinstance(epoch, (int, float)):
            ev["elapsed_ms"] = round((epoch - base_epoch) * 1000.0, 1)
        else:
            ev["elapsed_ms"] = None

    if isinstance(result_data, dict) and not result_data.get("answer"):
        for sid in reversed(step_order):
            ans = steps_by_id[sid]["reply"].get("answer")
            if ans:
                result_data = {**result_data, "derived_answer": ans}
                break

    steps_list = [steps_by_id[sid] for sid in step_order]
    return all_events, steps_list, retained_all


def _aggregate_tokens(events: List[Dict[str, Any]], result_data: Optional[Dict[str, Any]]) -> Dict[str, int]:
    if isinstance(result_data, dict) and isinstance(result_data.get("token_usage"), dict):
        usage = result_data["token_usage"]
        total = int(usage.get("total_tokens") or 0)
        if total > 0:
            return {
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
                "total_tokens": total,
                "calls": int(usage.get("calls") or 0),
            }

    prompt = 0
    completion = 0
    total = 0
    calls = 0
    for ev in events:
        if ev.get("phase") == "LLM" and ev.get("event") == "response_received":
            data = ev.get("data") or {}
            usage = data.get("usage")
            if isinstance(usage, dict):
                p = int(usage.get("prompt_tokens") or 0) if str(usage.get("prompt_tokens") or "").isdigit() else 0
                c = int(usage.get("completion_tokens") or 0) if str(usage.get("completion_tokens") or "").isdigit() else 0
                t = int(usage.get("total_tokens") or 0) if str(usage.get("total_tokens") or "").isdigit() else (p + c)
                prompt += p
                completion += c
                total += t
                if t > 0:
                    calls += 1
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total or (prompt + completion),
        "calls": calls,
    }


def _extract_objective(events: List[Dict[str, Any]], result_data: Optional[Dict[str, Any]]) -> str:
    if isinstance(result_data, dict) and result_data.get("objective"):
        return str(result_data["objective"])
    for ev in events:
        if ev.get("source_agent") == "MAIN" and ev.get("phase") == "SESSION":
            data = ev.get("data") or {}
            if data.get("objective"):
                return str(data["objective"])
            if ev.get("event") == "message_received" and data.get("content"):
                return str(data["content"])
    return ""


def _resolve_source_dir(source_path: str | Path) -> Tuple[Path, Path]:
    path = Path(source_path).resolve()
    if path.is_dir():
        return path, path / "trace.jsonl"
    return path.parent, path


def load_unified_run(source_path: str | Path) -> Dict[str, Any]:
    run_dir, trace_file = _resolve_source_dir(source_path)
    raw_main = _read_jsonl(trace_file)
    result_data = _read_json(run_dir / "result.json")
    media_cache: Dict[str, Optional[str]] = {}
    main_events = _normalize_main_events(raw_main, run_dir, media_cache)
    events, steps, retained = _correlate_steps_and_children(
        main_events, run_dir, result_data, media_cache
    )
    session_id = None
    for ev in raw_main:
        if ev.get("session_id"):
            session_id = str(ev["session_id"])
            break
    if session_id is None and isinstance(result_data, dict) and result_data.get("session_id"):
        session_id = str(result_data["session_id"])
    session_id = session_id or run_dir.name

    objective = _extract_objective(events, result_data)
    tokens = _aggregate_tokens(events, result_data)
    return {
        "session_id": session_id,
        "run_dir": str(run_dir),
        "objective": objective,
        "result": result_data or {},
        "tokens": tokens,
        "steps": steps,
        "events": events,
        "retained": retained,
    }


def build_html(
    events: List[Dict[str, Any]],
    *,
    run_id: str = "",
    objective: str = "",
    result: Optional[Dict[str, Any]] = None,
    steps: Optional[List[Dict[str, Any]]] = None,
    retained: Optional[Dict[str, Any]] = None,
    tokens: Optional[Dict[str, Any]] = None,
    title: Optional[str] = None,
) -> str:
    try:
        from memory.retention import scrub_diagnostic_payload

        payload = scrub_diagnostic_payload(
            {
                "run_id": run_id,
                "objective": objective,
                "result": result or {},
                "steps": steps or [],
                "events": events,
                "retained": retained or {},
                "tokens": tokens or {},
            }
        )
    except Exception:
        payload = {
            "run_id": run_id,
            "objective": objective,
            "result": result or {},
            "steps": steps or [],
            "events": events,
            "retained": retained or {},
            "tokens": tokens or {},
        }
    encoded_payload = json.dumps(payload, ensure_ascii=False, default=str).replace("</", "<\\/")
    page_title = html.escape(title or f"Atlas Unified Trace — {run_id or 'session'}")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{page_title}</title>
<style>
  :root {{
    --bg: #0b0e14;
    --panel: #121722;
    --panel-2: #171d2b;
    --border: #252e42;
    --text: #e6ebf5;
    --muted: #93a1be;
    --accent: #6aa9ff;
    --main: #a87ffb;
    --browser: #38bdf8;
    --desktop: #34d399;
    --ok: #34d399;
    --warn: #fbbf24;
    --err: #f87171;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 14px;
    line-height: 1.5;
  }}
  .page {{
    max-width: 1480px;
    margin: 0 auto;
    padding: 20px 24px 48px;
  }}
  .header {{
    background: linear-gradient(135deg, #131a29, #101521);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px 22px;
    margin-bottom: 16px;
  }}
  .title-row {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
  }}
  h1 {{
    margin: 0;
    font-size: 20px;
    font-weight: 700;
    letter-spacing: -0.01em;
  }}
  .badges {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
  }}
  .badge {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
    border: 1px solid var(--border);
    background: var(--panel-2);
    color: var(--text);
  }}
  .badge.ok {{ border-color: rgba(52, 211, 153, 0.45); color: var(--ok); background: rgba(52, 211, 153, 0.1); }}
  .badge.err {{ border-color: rgba(248, 113, 113, 0.45); color: var(--err); background: rgba(248, 113, 113, 0.1); }}
  .badge.warn {{ border-color: rgba(251, 191, 36, 0.45); color: var(--warn); background: rgba(251, 191, 36, 0.1); }}
  .badge.agent-MAIN {{ border-color: rgba(168, 127, 251, 0.5); color: #cbb2ff; background: rgba(168, 127, 251, 0.12); }}
  .badge.agent-BROWSER {{ border-color: rgba(56, 189, 248, 0.5); color: #7dd3fc; background: rgba(56, 189, 248, 0.12); }}
  .badge.agent-DESKTOP {{ border-color: rgba(52, 211, 153, 0.5); color: #6ee7b7; background: rgba(52, 211, 153, 0.12); }}
  .meta-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 10px 18px;
    margin-top: 14px;
    padding-top: 14px;
    border-top: 1px solid var(--border);
  }}
  .meta-item .k {{
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
  }}
  .meta-item .v {{
    font-size: 13px;
    font-weight: 500;
    word-break: break-word;
  }}
  .answer-box {{
    margin-top: 14px;
    background: #0d121c;
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
  }}
  .answer-box pre {{
    margin: 6px 0 0;
    white-space: pre-wrap;
    word-break: break-word;
    font-family: var(--mono);
    font-size: 12.5px;
    color: #dbe4f3;
  }}
  .section-title {{
    margin: 22px 0 10px;
    font-size: 14px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
    display: flex;
    align-items: center;
    justify-content: space-between;
  }}
  .steps-grid {{
    display: grid;
    grid-template-columns: 1fr;
    gap: 12px;
  }}
  .step-card {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-left: 4px solid var(--accent);
    border-radius: 12px;
    padding: 14px 16px;
  }}
  .step-card.src-MAIN {{ border-left-color: var(--main); }}
  .step-card.src-BROWSER {{ border-left-color: var(--browser); }}
  .step-card.src-DESKTOP {{ border-left-color: var(--desktop); }}
  .step-head {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 10px;
  }}
  .step-title {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    font-weight: 600;
    font-size: 15px;
  }}
  .step-cols {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 14px;
  }}
  @media (max-width: 960px) {{
    .step-cols {{ grid-template-columns: 1fr; }}
  }}
  .subbox {{
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 11px 13px;
  }}
  .subbox h4 {{
    margin: 0 0 8px;
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--muted);
  }}
  .kv-list {{
    display: flex;
    flex-direction: column;
    gap: 6px;
    font-size: 13px;
  }}
  .kv-label {{
    color: var(--muted);
    font-size: 11.5px;
    font-weight: 600;
    text-transform: uppercase;
  }}
  .bullets {{
    margin: 3px 0 0 18px;
    padding: 0;
    font-size: 12.5px;
  }}
  .btn {{
    background: #1b2436;
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 4px 10px;
    font-size: 12px;
    cursor: pointer;
    font-family: inherit;
  }}
  .btn:hover {{ border-color: var(--accent); color: #fff; }}
  .btn.active {{ background: rgba(106, 169, 255, 0.18); border-color: var(--accent); color: #fff; }}
  .controls {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 12px 14px;
    margin-bottom: 12px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }}
  .filter-row {{
    display: flex;
    flex-wrap: wrap;
    gap: 7px;
    align-items: center;
  }}
  .filter-label {{
    font-size: 11px;
    font-weight: 700;
    text-transform: uppercase;
    color: var(--muted);
    min-width: 72px;
  }}
  input[type="search"] {{
    background: #0d121c;
    border: 1px solid var(--border);
    color: var(--text);
    border-radius: 7px;
    padding: 6px 10px;
    font-size: 13px;
    min-width: 260px;
    flex: 1;
  }}
  .gallery {{
    display: flex;
    gap: 10px;
    overflow-x: auto;
    padding: 8px 2px;
  }}
  .thumb-card {{
    flex: 0 0 auto;
    width: 220px;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 7px;
    cursor: pointer;
  }}
  .thumb-card img {{
    width: 100%;
    height: 124px;
    object-fit: cover;
    border-radius: 6px;
    display: block;
  }}
  .thumb-cap {{
    margin-top: 5px;
    font-size: 11px;
    color: var(--muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .timeline {{
    display: flex;
    flex-direction: column;
    gap: 7px;
  }}
  .ev-card {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-left: 3px solid var(--border);
    border-radius: 9px;
    overflow: hidden;
  }}
  .ev-card.src-MAIN {{ border-left-color: var(--main); }}
  .ev-card.src-BROWSER {{ border-left-color: var(--browser); }}
  .ev-card.src-DESKTOP {{ border-left-color: var(--desktop); }}
  .ev-head {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    padding: 8px 12px;
    cursor: pointer;
    user-select: none;
  }}
  .ev-head:hover {{ background: rgba(255, 255, 255, 0.025); }}
  .seq {{
    font-family: var(--mono);
    font-size: 12px;
    color: var(--muted);
    min-width: 44px;
  }}
  .time {{
    font-family: var(--mono);
    font-size: 11.5px;
    color: var(--muted);
    min-width: 72px;
  }}
  .phase-pill {{
    font-size: 11px;
    font-weight: 700;
    padding: 2px 7px;
    border-radius: 5px;
    background: #1f2738;
    color: #c5d1eb;
    font-family: var(--mono);
  }}
  .ev-name {{
    font-family: var(--mono);
    font-size: 12.5px;
    font-weight: 600;
  }}
  .ev-summary {{
    color: var(--muted);
    font-size: 12.5px;
    flex: 1;
    min-width: 200px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .ev-body {{
    display: none;
    padding: 10px 14px 14px;
    border-top: 1px solid var(--border);
    background: #0d121c;
  }}
  .ev-card.open .ev-body {{ display: block; }}
  .ev-body pre {{
    margin: 6px 0 0;
    white-space: pre-wrap;
    word-break: break-word;
    font-family: var(--mono);
    font-size: 12px;
    background: #090c13;
    border: 1px solid #1e2638;
    border-radius: 7px;
    padding: 10px;
    max-height: 460px;
    overflow: auto;
  }}
  .ev-img {{
    margin-top: 8px;
    max-width: 100%;
    max-height: 420px;
    border-radius: 8px;
    border: 1px solid var(--border);
    cursor: zoom-in;
  }}
  details {{ margin-top: 8px; }}
  summary {{ cursor: pointer; color: var(--accent); font-size: 12.5px; font-weight: 600; }}
  .lightbox {{
    position: fixed;
    inset: 0;
    background: rgba(5, 8, 14, 0.9);
    display: none;
    align-items: center;
    justify-content: center;
    z-index: 9999;
    padding: 24px;
  }}
  .lightbox.open {{ display: flex; }}
  .lightbox img {{
    max-width: 96vw;
    max-height: 92vh;
    border-radius: 8px;
    border: 1px solid var(--border);
  }}
</style>
</head>
<body>
<div class="page">
  <div id="header-root"></div>
  <div id="steps-root"></div>
  <div id="gallery-root"></div>
  <div id="controls-root"></div>
  <div id="timeline-root"></div>
  <div id="retained-root"></div>
</div>
<div id="lightbox" class="lightbox" onclick="this.classList.remove('open')">
  <img id="lightbox-img" alt="Screenshot zoom" />
</div>
<script id="trace-payload" type="application/json">{encoded_payload}</script>
<script>
const TRACE = JSON.parse(document.getElementById("trace-payload").textContent);

function escapeHtml(value) {{
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}}

function formatMs(ms) {{
  if (ms === null || ms === undefined || Number.isNaN(ms)) return "";
  if (ms < 1000) return Math.round(ms) + "ms";
  return (ms / 1000).toFixed(2) + "s";
}}

function statusClass(status) {{
  const s = String(status || "").toUpperCase();
  if (s === "COMPLETED" || s === "TRUE" || s === "PASS") return "ok";
  if (s === "FAILED" || s === "BLOCKED" || s === "CANCELLED" || s === "FALSE") return "err";
  if (s.includes("WAIT") || s === "PENDING" || s === "RUNNING") return "warn";
  return "";
}}

function renderHeader() {{
  const res = TRACE.result || {{}};
  const tokens = TRACE.tokens || {{}};
  const events = TRACE.events || [];
  const counts = {{ MAIN: 0, BROWSER: 0, DESKTOP: 0 }};
  let maxElapsed = 0;
  for (const ev of events) {{
    counts[ev.source_agent] = (counts[ev.source_agent] || 0) + 1;
    if (typeof ev.elapsed_ms === "number" && ev.elapsed_ms > maxElapsed) maxElapsed = ev.elapsed_ms;
  }}
  const status = res.status || "UNKNOWN";
  const answer = res.answer || res.derived_answer || "";
  const root = document.getElementById("header-root");
  root.innerHTML = `
    <div class="header">
      <div class="title-row">
        <h1>Atlas Unified Multi-Agent Trace</h1>
        <div class="badges">
          <span class="badge ${{statusClass(status)}}">${{escapeHtml(status)}}</span>
          <span class="badge agent-MAIN">MAIN: ${{counts.MAIN || 0}}</span>
          <span class="badge agent-BROWSER">BROWSER: ${{counts.BROWSER || 0}}</span>
          <span class="badge agent-DESKTOP">DESKTOP: ${{counts.DESKTOP || 0}}</span>
          <span class="badge">Duration: ${{escapeHtml(formatMs(maxElapsed) || "0ms")}}</span>
          <span class="badge">Tokens: ${{escapeHtml((tokens.total_tokens || 0).toLocaleString())}} (in ${{escapeHtml((tokens.prompt_tokens || 0).toLocaleString())}} / out ${{escapeHtml((tokens.completion_tokens || 0).toLocaleString())}})</span>
        </div>
      </div>
      <div class="meta-grid">
        <div class="meta-item"><div class="k">Session ID</div><div class="v">${{escapeHtml(TRACE.run_id)}}</div></div>
        <div class="meta-item"><div class="k">Objective</div><div class="v">${{escapeHtml(TRACE.objective || res.objective || "N/A")}}</div></div>
        <div class="meta-item"><div class="k">Summary</div><div class="v">${{escapeHtml(res.summary || "—")}}</div></div>
        <div class="meta-item"><div class="k">Steps</div><div class="v">${{(TRACE.steps || []).length}} tracked (${{res.steps_completed ?? 0}} completed / ${{res.steps_failed ?? 0}} failed)</div></div>
      </div>
      ${{answer ? `<div class="answer-box"><div class="kv-label">Final Answer / Derived Deliverable</div><pre>${{escapeHtml(answer)}}</pre></div>` : ""}}
    </div>
  `;
}}

function renderSteps() {{
  const steps = TRACE.steps || [];
  const root = document.getElementById("steps-root");
  if (!steps.length) {{
    root.innerHTML = "";
    return;
  }}
  const cards = steps.map((st) => {{
    const src = st.agent_type || "MAIN";
    const allotted = st.allotted || {{}};
    const reply = st.reply || {{}};
    const evalInfo = st.evaluation || {{}};
    const instructions = (allotted.instructions || []).map((x) => `<li>${{escapeHtml(x)}}</li>`).join("");
    const constraints = (allotted.constraints || []).map((x) => `<li>${{escapeHtml(x)}}</li>`).join("");
    const deliverables = reply.deliverable_contents || {{}};
    const delivHtml = Object.entries(deliverables).map(([name, text]) => `
      <details>
        <summary>Deliverable: ${{escapeHtml(name)}} (${{text.length}} chars)</summary>
        <pre style="white-space:pre-wrap;font-family:var(--mono);font-size:12px;margin-top:6px;">${{escapeHtml(text)}}</pre>
      </details>
    `).join("");
    const artifacts = reply.artifacts && Object.keys(reply.artifacts).length
      ? `<div><div class="kv-label">Artifacts</div><pre style="margin:3px 0;white-space:pre-wrap;font-size:12px;">${{escapeHtml(JSON.stringify(reply.artifacts, null, 2))}}</pre></div>`
      : "";
    const errors = (reply.errors && reply.errors.length)
      ? `<div style="color:var(--err)"><div class="kv-label">Errors</div>${{escapeHtml(reply.errors.join("; "))}}</div>`
      : "";
    const hitl = (reply.human_reason || reply.human_prompt)
      ? `<div style="color:var(--warn)"><div class="kv-label">HITL Request</div>${{escapeHtml(reply.human_prompt || reply.human_reason)}}</div>`
      : "";
    const evalBadge = evalInfo.step_succeeded === true
      ? `<span class="badge ok">AUDIT PASS</span>`
      : evalInfo.step_succeeded === false
        ? `<span class="badge err">AUDIT REJECTED</span>`
        : "";
    const childMeta = (st.child_traces || []).map((ct) => ct.missing
      ? `<span class="badge warn">Missing trace: ${{escapeHtml(ct.trace_path)}}</span>`
      : `<span class="badge">${{escapeHtml(ct.child_run_id)}}: ${{ct.event_count}} events (${{ct.tool_calls}} tools, ${{ct.llm_calls}} LLM)</span>`
    ).join(" ");

    return `
      <div class="step-card src-${{escapeHtml(src)}}">
        <div class="step-head">
          <div class="step-title">
            <span class="phase-pill">${{escapeHtml(st.step_id)}}</span>
            <span class="badge agent-${{escapeHtml(src)}}">${{escapeHtml(src)}}</span>
            <span class="badge ${{statusClass(st.status)}}">${{escapeHtml(st.status)}}</span>
            ${{evalBadge}}
            <span>${{escapeHtml(st.description || allotted.objective || "")}}</span>
          </div>
          <div class="badges">
            ${{st.duration_ms != null ? `<span class="badge">${{escapeHtml(formatMs(st.duration_ms))}}</span>` : ""}}
            ${{childMeta}}
            <button class="btn" onclick="focusStep('${{escapeHtml(st.step_id)}}')">Filter Timeline</button>
          </div>
        </div>
        <div class="step-cols">
          <div class="subbox">
            <h4>Task Allotted to ${{escapeHtml(src)}}</h4>
            <div class="kv-list">
              <div><div class="kv-label">Objective</div><div>${{escapeHtml(allotted.objective || st.description || "—")}}</div></div>
              ${{allotted.expected_outcome ? `<div><div class="kv-label">Expected Outcome</div><div>${{escapeHtml(allotted.expected_outcome)}}</div></div>` : ""}}
              ${{instructions ? `<div><div class="kv-label">Instructions</div><ul class="bullets">${{instructions}}</ul></div>` : ""}}
              ${{constraints ? `<div><div class="kv-label">Constraints</div><ul class="bullets">${{constraints}}</ul></div>` : ""}}
              ${{(st.dependencies && st.dependencies.length) ? `<div><div class="kv-label">Dependencies</div><div>${{escapeHtml(st.dependencies.join(", "))}}</div></div>` : ""}}
            </div>
          </div>
          <div class="subbox">
            <h4>Reply Received &amp; Audit</h4>
            <div class="kv-list">
              <div><div class="kv-label">Reply Summary</div><div>${{escapeHtml(reply.summary || "—")}}</div></div>
              ${{reply.answer ? `<details open><summary>Answer (${{String(reply.answer).length}} chars)</summary><pre style="white-space:pre-wrap;font-family:var(--mono);font-size:12px;margin:4px 0;">${{escapeHtml(reply.answer)}}</pre></details>` : ""}}
              ${{(reply.evidence && reply.evidence.length) ? `<div><div class="kv-label">Evidence</div><div>${{escapeHtml(reply.evidence.join(", "))}}</div></div>` : ""}}
              ${{evalInfo.summary ? `<div><div class="kv-label">MainAgent Evaluation</div><div>${{escapeHtml(evalInfo.summary)}}${{evalInfo.rejection_reason ? ` — Rejected: ${{escapeHtml(evalInfo.rejection_reason)}}` : ""}}</div></div>` : ""}}
              ${{hitl}}
              ${{errors}}
              ${{artifacts}}
              ${{delivHtml}}
            </div>
          </div>
        </div>
      </div>
    `;
  }}).join("");

  root.innerHTML = `
    <div class="section-title"><span>Delegated Sub-Agent Tasks &amp; Replies (${{steps.length}})</span></div>
    <div class="steps-grid">${{cards}}</div>
  `;
}}

function renderGallery() {{
  const root = document.getElementById("gallery-root");
  const shots = [];
  for (const ev of TRACE.events || []) {{
    const url = ev.data && ev.data.screenshot_data_url;
    if (url) {{
      shots.push({{
        seqIdx: ev.unified_seq - 1,
        url,
        label: `#${{ev.unified_seq}} ${{ev.source_agent}}${{ev.step_id ? "/" + ev.step_id : ""}} (${{ev.event}})`
      }});
    }}
  }}
  if (!shots.length) {{
    root.innerHTML = "";
    return;
  }}
  root.innerHTML = `
    <div class="section-title"><span>Captured Screenshots (${{shots.length}})</span></div>
    <div class="gallery">
      ${{shots.map((s) => `
        <div class="thumb-card" onclick="openZoomByIdx(${{s.seqIdx}})">
          <img src="${{s.url}}" alt="${{escapeHtml(s.label)}}" />
          <div class="thumb-cap">${{escapeHtml(s.label)}}</div>
        </div>
      `).join("")}}
    </div>
  `;
}}

function openZoomByIdx(seqIdx) {{
  const ev = TRACE.events[seqIdx];
  const url = ev && ev.data && ev.data.screenshot_data_url;
  if (!url) return;
  document.getElementById("lightbox-img").src = url;
  document.getElementById("lightbox").classList.add("open");
}}

const FILTER = {{
  source: "ALL",
  step: "ALL",
  phase: "ALL",
  query: "",
  orchestrationOnly: false,
}};

function focusStep(stepId) {{
  FILTER.step = FILTER.step === stepId ? "ALL" : stepId;
  renderControls();
  renderTimeline();
  document.getElementById("timeline-root").scrollIntoView({{ behavior: "smooth", block: "start" }});
}}

function summarizeEvent(ev) {{
  const d = ev.data || {{}};
  if (ev.phase === "SESSION" && d.content) return String(d.content).slice(0, 140);
  if (ev.phase === "SESSION" && d.intent) return "intent=" + d.intent;
  if (ev.phase === "SESSION" && d.objective) return d.objective;
  if (ev.phase === "PLANNING" && Array.isArray(d.plan)) return `${{d.plan.length}} steps planned`;
  if (ev.phase === "SCHEDULER" && d.step_id) return `${{d.step_id}} -> ${{d.agent_type}}: ${{d.description || ""}}`;
  if (ev.phase === "WORKER" && d.step_id) return `${{d.step_id}} status=${{d.status}} ${{d.summary ? "| " + String(d.summary).slice(0, 100) : ""}}`;
  if (ev.phase === "EVALUATION") return `${{d.step_id}} pass=${{d.step_succeeded}} ${{d.summary || ""}}`;
  if (ev.phase === "LLM" && d.role) return `role=${{d.role}} type=${{d.response_type || ""}} ${{d.latency_ms ? "(" + Math.round(d.latency_ms) + "ms)" : ""}}`;
  if (ev.phase === "LLM" && d.response_type) return `response_type=${{d.response_type}} ${{d.next_goal ? "| " + d.next_goal : ""}}`;
  if (ev.phase === "LLM" && d.duration_ms) return `model=${{d.model || ""}} (${{Math.round(d.duration_ms)}}ms)`;
  if (ev.phase === "TOOL" && d.tool_name) return `${{d.tool_name}}${{d.duration_ms ? " (" + Math.round(d.duration_ms) + "ms)" : ""}}${{d.error ? " ERROR: " + d.error : ""}}`;
  if (ev.phase === "OBSERVATION") return d.url || (d.observation && d.observation.active_window && d.observation.active_window.title) || "captured";
  if (ev.phase === "HITL") return d.reason || (d.request && d.request.prompt) || (d.decision && d.decision.action) || "";
  if (ev.phase === "RESULT") return `${{d.status || ""}} ${{d.summary || ""}}`;
  return "";
}}

function renderControls() {{
  const events = TRACE.events || [];
  const sources = ["ALL", "MAIN", "BROWSER", "DESKTOP"];
  const stepIds = ["ALL", "ORCH", ...Array.from(new Set(events.map((e) => e.step_id).filter(Boolean)))];
  const phases = ["ALL", ...Array.from(new Set(events.map((e) => e.phase).filter(Boolean)))];

  document.getElementById("controls-root").innerHTML = `
    <div class="section-title"><span>Unified Chronological Timeline</span></div>
    <div class="controls">
      <div class="filter-row">
        <span class="filter-label">Agent</span>
        ${{sources.map((s) => `<button class="btn ${{FILTER.source === s ? "active" : ""}}" onclick="FILTER.source='${{s}}';renderControls();renderTimeline();">${{escapeHtml(s)}}</button>`).join("")}}
        <span class="filter-label" style="margin-left:10px;">View</span>
        <button class="btn ${{FILTER.orchestrationOnly ? "active" : ""}}" onclick="FILTER.orchestrationOnly=!FILTER.orchestrationOnly;renderControls();renderTimeline();">Orchestration Only</button>
        <input type="search" placeholder="Search events, steps, tools, text..." value="${{escapeHtml(FILTER.query)}}" oninput="FILTER.query=this.value;renderTimeline();" />
      </div>
      <div class="filter-row">
        <span class="filter-label">Step</span>
        ${{stepIds.map((s) => `<button class="btn ${{FILTER.step === s ? "active" : ""}}" onclick="FILTER.step='${{s}}';renderControls();renderTimeline();">${{escapeHtml(s)}}</button>`).join("")}}
      </div>
      <div class="filter-row">
        <span class="filter-label">Phase</span>
        ${{phases.map((p) => `<button class="btn ${{FILTER.phase === p ? "active" : ""}}" onclick="FILTER.phase='${{p}}';renderControls();renderTimeline();">${{escapeHtml(p)}}</button>`).join("")}}
      </div>
    </div>
  `;
}}

function renderEventBody(ev) {{
  const d = ev.data || {{}};
  let htmlParts = [];
  if (d.screenshot_data_url) {{
    htmlParts.push(`<img class="ev-img" src="${{d.screenshot_data_url}}" onclick="openZoomByIdx(${{ev.unified_seq - 1}})" />`);
  }}
  if (Array.isArray(d.messages)) {{
    for (const msg of d.messages) {{
      htmlParts.push(`<details><summary>LLM ${{escapeHtml(msg.role || "msg")}} (${{String(msg.content || "").length}} chars)</summary><pre>${{escapeHtml(typeof msg.content === "string" ? msg.content : JSON.stringify(msg.content, null, 2))}}</pre></details>`);
    }}
  }}
  if (d.system_prompt) {{
    htmlParts.push(`<details><summary>System Prompt (${{String(d.system_prompt).length}} chars)</summary><pre>${{escapeHtml(d.system_prompt)}}</pre></details>`);
  }}
  if (d.prompt) {{
    htmlParts.push(`<details><summary>Prompt (${{String(d.prompt).length}} chars)</summary><pre>${{escapeHtml(d.prompt)}}</pre></details>`);
  }}
  if (d.raw) {{
    htmlParts.push(`<details open><summary>Raw Model Output</summary><pre>${{escapeHtml(d.raw)}}</pre></details>`);
  }}
  const clone = {{ ...d }};
  delete clone.screenshot_data_url;
  delete clone.attached_image_data_urls;
  delete clone.messages;
  delete clone.system_prompt;
  delete clone.prompt;
  delete clone.raw;
  htmlParts.push(`<pre>${{escapeHtml(JSON.stringify(clone, null, 2))}}</pre>`);
  return htmlParts.join("");
}}

function renderTimeline() {{
  const q = FILTER.query.trim().toLowerCase();
  const filtered = (TRACE.events || []).filter((ev) => {{
    if (FILTER.source !== "ALL" && ev.source_agent !== FILTER.source) return false;
    if (FILTER.step === "ORCH" && ev.step_id) return false;
    if (FILTER.step !== "ALL" && FILTER.step !== "ORCH" && ev.step_id !== FILTER.step) return false;
    if (FILTER.phase !== "ALL" && ev.phase !== FILTER.phase) return false;
    if (FILTER.orchestrationOnly && ev.phase === "LLM") return false;
    if (FILTER.orchestrationOnly && ev.source_agent !== "MAIN") return false;
    if (q) {{
      const hay = `${{ev.source_agent}} ${{ev.step_id || ""}} ${{ev.phase}} ${{ev.event}} ${{JSON.stringify(ev.data)}}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }}
    return true;
  }});

  const root = document.getElementById("timeline-root");
  if (!filtered.length) {{
    root.innerHTML = `<div class="subbox">No events match current filters.</div>`;
    return;
  }}
  root.innerHTML = `<div class="timeline">${{filtered.map((ev) => `
    <div class="ev-card src-${{escapeHtml(ev.source_agent)}}" id="ev-${{ev.unified_seq}}">
      <div class="ev-head" onclick="const card=this.parentElement; card.classList.toggle('open'); const body=card.querySelector('.ev-body'); if(!body.dataset.rendered){{ body.innerHTML=renderEventBody(TRACE.events[${{ev.unified_seq - 1}}]); body.dataset.rendered='1'; }}">
        <span class="seq">#${{ev.unified_seq}}</span>
        <span class="time">${{escapeHtml(formatMs(ev.elapsed_ms) || "")}}</span>
        <span class="badge agent-${{escapeHtml(ev.source_agent)}}">${{escapeHtml(ev.source_agent)}}</span>
        ${{ev.step_id ? `<span class="phase-pill">${{escapeHtml(ev.step_id)}}</span>` : ""}}
        <span class="phase-pill">${{escapeHtml(ev.phase)}}</span>
        <span class="ev-name">${{escapeHtml(ev.event)}}</span>
        <span class="ev-summary">${{escapeHtml(summarizeEvent(ev))}}</span>
      </div>
      <div class="ev-body"></div>
    </div>
  `).join("")}}</div>`;
}}

function renderRetained() {{
  const entries = Object.entries(TRACE.retained || {{}});
  const root = document.getElementById("retained-root");
  if (!entries.length) {{
    root.innerHTML = "";
    return;
  }}
  root.innerHTML = `
    <div class="section-title"><span>Retained Content Blobs (${{entries.length}})</span></div>
    ${{entries.map(([k, v]) => `
      <details class="subbox" style="margin-bottom:8px;">
        <summary>${{escapeHtml(k)}}</summary>
        <pre style="white-space:pre-wrap;font-family:var(--mono);font-size:12px;">${{escapeHtml(typeof v === "string" ? v : JSON.stringify(v, null, 2))}}</pre>
      </details>
    `).join("")}}
  `;
}}

renderHeader();
renderSteps();
renderGallery();
renderControls();
renderTimeline();
renderRetained();
</script>
</body>
</html>
"""


def write_html(source_path: str | Path, output_path: Optional[str | Path] = None) -> Optional[Path]:
    try:
        from memory.retention import should_suppress_trace_persistence

        if should_suppress_trace_persistence():
            return None
    except Exception:
        pass
    run_dir, _ = _resolve_source_dir(source_path)
    unified = load_unified_run(source_path)
    html_text = build_html(
        unified["events"],
        run_id=unified["session_id"],
        objective=unified["objective"],
        result=unified["result"],
        steps=unified["steps"],
        retained=unified["retained"],
        tokens=unified["tokens"],
    )
    target = Path(output_path) if output_path is not None else (run_dir / "trace.html")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html_text, encoding="utf-8")
    return target


def _discover_run_dirs(base_dir: Path = DEFAULT_MAIN_RUNS_DIR) -> List[Path]:
    if not base_dir.is_dir():
        return []
    candidates = [p.parent for p in base_dir.glob("*/trace.jsonl") if p.is_file()]
    candidates.sort(key=lambda d: (d / "trace.jsonl").stat().st_mtime, reverse=True)
    return candidates


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Generate unified Main+Browser+Desktop HTML trace viewer")
    parser.add_argument("target", nargs="?", help="Path to data/main-runs/<session_id> or trace.jsonl")
    parser.add_argument("--latest", action="store_true", help="Render the latest main-runs session")
    parser.add_argument("--all", action="store_true", help="Render HTML traces for all main-runs sessions")
    parser.add_argument("--output", "-o", help="Custom output HTML file path")
    parser.add_argument("--open", action="store_true", help="Open generated HTML trace in default browser")
    args = parser.parse_args(argv)

    targets: List[Path] = []
    if args.all:
        targets = _discover_run_dirs()
    elif args.latest or not args.target:
        discovered = _discover_run_dirs()
        if discovered:
            targets = [discovered[0]]
    else:
        targets = [Path(args.target)]

    if not targets:
        print("No main-runs traces found.")
        return 1

    last_written: Optional[Path] = None
    for run_path in targets:
        out = write_html(run_path, output_path=args.output if len(targets) == 1 else None)
        last_written = out
        print(f"Wrote {out}")

    if args.open and last_written is not None:
        webbrowser.open(last_written.resolve().as_uri())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
