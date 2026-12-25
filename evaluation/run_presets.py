"""Headless sequential CLI runner for the T01-T20 Atlas benchmark presets.

Examples:
    .venv\\Scripts\\python.exe evaluation/run_presets.py --list
    .venv\\Scripts\\python.exe evaluation/run_presets.py --all --non-interactive --label after
    .venv\\Scripts\\python.exe evaluation/run_presets.py --regression --label baseline
    .venv\\Scripts\\python.exe evaluation/run_presets.py --tasks T01 T14 T16 --non-interactive
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agent import AgentStatus, HumanInterventionRequest, MainAgent
from agent.benchmark_presets import catalog, prepare, record_submission
from agent.benchmark_suite import BenchmarkSpec, extract_run_metrics, format_markdown_report
from capabilities.runtime_flags import flag_enabled

REGRESSION_IDS = ["T04", "T05", "T06", "T08", "T11", "T13"]
PUBLIC_IDS = ["T01", "T02", "T03", "T11", "T12", "T13", "T14", "T15", "T16"]

_TOGGLE_NAMES = (
    "ATLAS_EXEC_CONTRACT_ENABLED",
    "ATLAS_RECONCILE_WRITES_ENABLED",
    "ATLAS_PERSISTENT_RECOVERY_ENABLED",
    "ATLAS_ENABLE_SITE_ADAPTERS",
    "ATLAS_SCOPED_LOCATORS_ENABLED",
    "ATLAS_ACTION_BATCHING_ENABLED",
    "ATLAS_URL_GROUNDING_ENABLED",
    "ATLAS_CONCURRENT_READS_ENABLED",
    "ATLAS_PROPORTIONAL_VERIFY_ENABLED",
    "ATLAS_CROPPED_VISION_ENABLED",
    "ATLAS_COMPACT_VISION_LOCATOR",
    "ATLAS_ENABLE_SOM",
    "ATLAS_WIDGET_HANDLERS_ENABLED",
    "ATLAS_COMPACT_OBS_ENABLED",
    "ATLAS_RULEBOOK_ENABLED",
    "ATLAS_PROMPT_CACHE_ENABLED",
    "ATLAS_PROMPT_CACHE_EXPLICIT_KEY_ENABLED",
    "ATLAS_PROMPT_CACHE_BREAKPOINTS_ENABLED",
    "ATLAS_SKILLS_ENABLED",
)


def normalize_task_id(raw: str) -> str:
    token = raw.strip().upper()
    if token.startswith("T") and token[1:].isdigit():
        return f"T{int(token[1:]):02d}"
    if token.isdigit():
        return f"T{int(token):02d}"
    return token


def extract_scripted_reply(raw_follow_up: str) -> str:
    text = str(raw_follow_up or "").strip()
    if not text:
        return ""
    m = re.search(r'[“"]([^”"]+)[”"]', text)
    if m:
        return m.group(1).strip()
    m_colon = re.search(r"reply:\s*(.+)$", text, re.IGNORECASE)
    if m_colon:
        return m_colon.group(1).strip().strip('“”"')
    return text


def _collect_plan_telemetry(agent: MainAgent) -> Dict[str, Any]:
    state = getattr(agent, "_state", None)
    if state is None:
        return {}
    outcomes = list(getattr(state, "action_outcomes", []) or [])
    uncertain = sum(1 for o in outcomes if isinstance(o, dict) and o.get("status") == "uncertain")
    halted = sum(1 for o in outcomes if isinstance(o, dict) and o.get("status") == "halted")
    confirmed = sum(1 for o in outcomes if isinstance(o, dict) and o.get("status") == "confirmed")

    no_progress_s = 0.0
    duplicate_url_warnings: List[str] = []
    ungrounded_stripped = 0
    for step in getattr(state, "plan", []) or []:
        report = getattr(step, "worker_report", None)
        meta = getattr(report, "metadata", None) or {}
        if not isinstance(meta, dict):
            continue
        rec = meta.get("recovery_state")
        if isinstance(rec, dict):
            no_progress_s += float(rec.get("no_progress_seconds") or 0.0)
        cov = meta.get("coverage_summary")
        if isinstance(cov, dict):
            ungrounded_stripped += int(cov.get("ungrounded_urls_stripped") or 0)
            for warn in cov.get("duplicate_url_warnings") or []:
                duplicate_url_warnings.append(str(warn))

    return {
        "no_progress_seconds": round(no_progress_s, 2),
        "action_outcomes_total": len(outcomes),
        "action_outcomes_confirmed": confirmed,
        "action_outcomes_uncertain": uncertain,
        "action_outcomes_halted": halted,
        "ungrounded_urls_stripped": ungrounded_stripped,
        "duplicate_url_warnings": duplicate_url_warnings,
    }


def _active_toggles() -> Dict[str, bool]:
    off_by_default = {
        "ATLAS_ENABLE_SITE_ADAPTERS",
        "ATLAS_ENABLE_SOM",
        "ATLAS_PROMPT_CACHE_BREAKPOINTS_ENABLED",
    }
    return {
        name: flag_enabled(name, default=(name not in off_by_default))
        for name in _TOGGLE_NAMES
    }


def run_single_preset(
    entry: Dict[str, Any],
    *,
    non_interactive: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    tid = entry["id"]
    prep = prepare(tid, origin="")
    scripted = extract_scripted_reply(prep.get("follow_up", ""))
    spec = BenchmarkSpec(
        id=int(tid[1:]),
        slug=tid,
        title=prep["title"],
        domains=prep["domains"],
        objective=prep["objective"],
    )

    if dry_run:
        return {
            "task_id": spec.id,
            "slug": tid,
            "title": prep["title"],
            "domains": prep["domains"],
            "root": prep["root"],
            "run_id": prep["run_id"],
            "scripted_follow_up": scripted,
            "status": "DRY_RUN",
            "success": True,
            "steps_completed": 0,
            "steps_total": 0,
            "wall_time_s": 0.0,
            "llm_calls": 0,
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "completion_tokens": 0,
            "cache_hit_pct": 0.0,
            "replans": 0,
            "retries": 0,
            "failure_class": "dry_run",
            "trace_quality": "dry_run",
        }

    from browser_agent import BrowserAgent
    from desktop_agent import DesktopAgent

    follow_up_used = False

    def _human_handler(req: HumanInterventionRequest) -> str:
        nonlocal follow_up_used
        if scripted and not follow_up_used:
            follow_up_used = True
            print(f"  [Scripted HITL reply for {tid}]: {scripted}")
            return scripted
        if non_interactive:
            return "cancel"
        print(f"\n  [HITL {req.source_agent.value}] {req.reason}\n  {req.prompt}")
        try:
            reply = input("  Reply (Enter='Approved, continue', or 'cancel'): ").strip()
        except EOFError:
            return "cancel"
        return reply or "Approved, please continue."

    agent = MainAgent(
        browser_agent=BrowserAgent,
        desktop_agent=DesktopAgent,
        human_handler=_human_handler,
    )
    record_submission(prep["objective"], agent._state.session_id)

    t0 = time.monotonic()
    result = agent.run(prep["objective"])
    for _ in range(2):
        if result.status != AgentStatus.WAITING_FOR_HUMAN:
            break
        if scripted and not follow_up_used:
            follow_up_used = True
            print(f"  [Scripted follow-up for {tid}]: {scripted}")
            result = agent.run(scripted)
        elif non_interactive:
            result = agent.run("cancel")
        else:
            req = getattr(agent._state, "pending_human_request", None)
            msg = req.prompt if req else "Human input requested."
            print(f"\n  [HITL {tid}] {msg}")
            try:
                reply = input("  Reply (or 'cancel'): ").strip()
            except EOFError:
                reply = "cancel"
            result = agent.run(reply or "Done, continue")
    wall = time.monotonic() - t0

    metrics = extract_run_metrics(spec, result, wall)
    metrics["preset_id"] = tid
    metrics["root"] = prep["root"]
    metrics["run_id"] = prep["run_id"]
    metrics.update(_collect_plan_telemetry(agent))
    return metrics


def resolve_selection(
    all_entries: List[Dict[str, Any]],
    *,
    tasks: Optional[List[str]] = None,
    regression: bool = False,
    public: bool = False,
    run_all: bool = False,
) -> List[Dict[str, Any]]:
    by_id = {entry["id"]: entry for entry in all_entries}
    if run_all:
        wanted = [entry["id"] for entry in all_entries]
    elif regression:
        wanted = list(REGRESSION_IDS)
    elif public:
        wanted = list(PUBLIC_IDS)
    elif tasks:
        wanted = [normalize_task_id(t) for t in tasks]
    else:
        return []

    invalid = [tid for tid in wanted if tid not in by_id]
    if invalid:
        raise ValueError(f"Unknown preset ID(s): {', '.join(invalid)}. Valid range: T01..T{len(all_entries):02d}.")
    return [by_id[tid] for tid in dict.fromkeys(wanted)]


def main(argv: Optional[List[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Run Atlas T01-T20 presets sequentially without the frontend.")
    parser.add_argument("--list", action="store_true", help="List available T01-T20 presets and exit")
    parser.add_argument("--tasks", nargs="+", help="Preset IDs to run (e.g. T04 T05 T06 or 4 5 6)")
    parser.add_argument("--regression", action="store_true", help="Run core regression subset (T04, T05, T06, T08, T11, T13)")
    parser.add_argument("--public", action="store_true", help="Run unauthenticated public-site presets (T01-T03, T11-T16)")
    parser.add_argument("--all", action="store_true", help="Run all 20 presets sequentially (T01-T20)")
    parser.add_argument("--non-interactive", action="store_true", help="Auto-cancel non-scripted HITL prompts instead of waiting")
    parser.add_argument("--dry-run", action="store_true", help="Prepare workspaces and validate wiring without running agents")
    parser.add_argument("--label", default="", help="Optional label appended to output report filenames (e.g. baseline or after)")
    args = parser.parse_args(argv)

    all_entries = catalog()
    if args.list:
        for entry in all_entries:
            tag = " [follow-up]" if entry.get("follow_up") else ""
            print(f"  {entry['id']} [{entry['domains']}] {entry['title']}{tag}")
        return 0

    try:
        selected = resolve_selection(
            all_entries,
            tasks=args.tasks,
            regression=args.regression,
            public=args.public,
            run_all=args.all,
        )
    except ValueError as exc:
        parser.error(str(exc))

    if not selected:
        parser.print_help()
        return 0

    load_dotenv(ROOT_DIR / ".env")
    toggles = _active_toggles()
    records: List[Dict[str, Any]] = []

    for idx, entry in enumerate(selected, start=1):
        print(f"\n=== [{idx}/{len(selected)}] {entry['id']}: {entry['title']} [{entry['domains']}] ===")
        metrics = run_single_preset(
            entry,
            non_interactive=args.non_interactive,
            dry_run=args.dry_run,
        )
        records.append(metrics)
        print(
            f"  -> {metrics['status']} ({metrics['steps_completed']}/{metrics['steps_total']}) | "
            f"wall={metrics['wall_time_s']}s | llm_calls={metrics['llm_calls']} | "
            f"no_progress={metrics.get('no_progress_seconds', 0.0)}s"
        )

    logs_dir = ROOT_DIR / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    clean_label = re.sub(r"[^A-Za-z0-9_-]+", "-", args.label.strip()).strip("-")
    prefix = f"presets_{clean_label}_{stamp}" if clean_label else f"presets_{stamp}"
    json_path = logs_dir / f"{prefix}.json"
    md_path = logs_dir / f"{prefix}.md"

    payload = {
        "suite_version": "atlas-20-v2-practical",
        "label": clean_label or None,
        "timestamp": stamp,
        "toggles": toggles,
        "records": records,
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    md_lines = [format_markdown_report(records)]
    if any(r.get("action_outcomes_total") or r.get("no_progress_seconds") or r.get("ungrounded_urls_stripped") for r in records):
        md_lines.extend(
            [
                "## Execution Discipline & Reliability Metrics",
                "",
                "| Preset | No-Progress (s) | Outcomes (Ok/Uncertain/Halted) | Ungrounded URLs Stripped | Duplicate URL Warnings |",
                "|---|---:|---|---:|---:|",
            ]
        )
        for r in records:
            outcomes_str = (
                f"{r.get('action_outcomes_confirmed', 0)}/"
                f"{r.get('action_outcomes_uncertain', 0)}/"
                f"{r.get('action_outcomes_halted', 0)}"
            )
            md_lines.append(
                f"| {r['slug']} | {r.get('no_progress_seconds', 0.0)} | {outcomes_str} | "
                f"{r.get('ungrounded_urls_stripped', 0)} | {len(r.get('duplicate_url_warnings', []))} |"
            )
    md_text = "\n".join(md_lines) + "\n"
    md_path.write_text(md_text, encoding="utf-8")

    print("\n" + md_text)
    print(f"Saved JSON: {json_path}")
    print(f"Saved MD  : {md_path}")
    return 0 if all(r["success"] for r in records) else 1


if __name__ == "__main__":
    raise SystemExit(main())
