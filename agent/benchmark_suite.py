"""Complex 12-task end-to-end benchmark suite for Atlas MainAgent.

Tracks unified success, wall/active time, LLM calls, prompt/completion/cached tokens,
prompt size, replans, and retries across MainAgent, BrowserAgent, and DesktopAgent.

Usage:
    python agent/benchmark_suite.py --list
    python agent/benchmark_suite.py --task 1
    python agent/benchmark_suite.py --tasks 1 2 6 --clean
    python agent/benchmark_suite.py --quick --clean
    python agent/benchmark_suite.py --complex --clean
    python agent/benchmark_suite.py --all --clean
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
import shutil
import sys
import time
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agent import HumanInterventionRequest, MainAgent


@dataclass(frozen=True)
class BenchmarkSpec:
    id: int
    slug: str
    title: str
    domains: str
    objective: str
    cleanup_desktop_dirs: List[str] = field(default_factory=list)


BENCHMARK_TASKS: Dict[int, BenchmarkSpec] = {
    1: BenchmarkSpec(
        id=1,
        slug="desktop_powershell_report",
        title="Desktop PowerShell folder & system info file",
        domains="DESKTOP (requires_gui=false)",
        objective=(
            "Create a folder named AtlasBenchmark on the desktop if it does not already exist, "
            "and write a text file named system_info.txt inside it containing today's date, "
            "the Windows computer name, and the current user name using PowerShell, then verify the file content."
        ),
        cleanup_desktop_dirs=["AtlasBenchmark"],
    ),
    2: BenchmarkSpec(
        id=2,
        slug="tourist_images",
        title="Find & download 3 India tourist destination images + details file",
        domains="BROWSER + DESKTOP",
        objective=(
            "Find 3 images of different famous tourist destinations in India. "
            "Download these images and save them in a new folder named India Tourist Places on the desktop. "
            "Rename each image according to the destination shown in it. "
            "Create a simple text file in the same folder containing the names and locations of all destinations."
        ),
        cleanup_desktop_dirs=["India Tourist Places"],
    ),
    3: BenchmarkSpec(
        id=3,
        slug="gmail_summary",
        title="Open Gmail inbox and summarize top 5 emails",
        domains="BROWSER",
        objective=(
            "Open Gmail in Chrome and summarize the 5 most recent emails in the Inbox "
            "(sender, subject, and a one-line summary for each) without sending, replying, or deleting anything."
        ),
    ),
    4: BenchmarkSpec(
        id=4,
        slug="gmail_to_notepad",
        title="Gmail latest email summary typed into Windows Notepad",
        domains="BROWSER + DESKTOP (GUI)",
        objective=(
            "Open Gmail, read the sender and subject of the latest email in the Inbox, "
            "open Windows Notepad, and write a 2-line summary of that email into Notepad."
        ),
    ),
    5: BenchmarkSpec(
        id=5,
        slug="web_table_to_csv",
        title="Extract Wikipedia India states area table to CSV",
        domains="BROWSER + DESKTOP",
        objective=(
            "Open the Wikipedia page 'List of states and union territories of India by area', "
            "extract the top 5 largest states or union territories along with their area in km2, "
            "and save the results as top_states.csv inside a Desktop folder named AtlasBenchmark."
        ),
        cleanup_desktop_dirs=["AtlasBenchmark"],
    ),
    6: BenchmarkSpec(
        id=6,
        slug="test_form_fill",
        title="Fill & submit public Selenium test web form",
        domains="BROWSER",
        objective=(
            "Navigate to https://www.selenium.dev/selenium/web/web-form.html, "
            "enter 'Atlas Benchmark' in Text input, 'Automated form test' in Textarea, "
            "select 'Two' in Dropdown (select), ensure Default checkbox is checked, "
            "click Submit, and report the confirmation heading and message."
        ),
    ),
    7: BenchmarkSpec(
        id=7,
        slug="gmail_search_csv_digest",
        title="Search Gmail inbox and export structured CSV + digest",
        domains="BROWSER + DESKTOP",
        objective=(
            "Open Gmail in Chrome, inspect the 5 most recent emails in the Inbox, extract each email's "
            "date, sender, subject, and category/topic, save them as gmail_digest.csv inside "
            "Desktop\\AtlasBenchmark, and write a 1-paragraph executive summary in gmail_digest.txt "
            "inside the same folder without sending or deleting any email."
        ),
        cleanup_desktop_dirs=["AtlasBenchmark"],
    ),
    8: BenchmarkSpec(
        id=8,
        slug="gmail_compose_draft_safe",
        title="Gmail compose polite reply saved strictly as Draft (no send)",
        domains="BROWSER (Stateful Editor)",
        objective=(
            "Open Gmail in Chrome, open the most recent normal (non-promotional, non-OTP) email thread "
            "in the Inbox, click Reply, type a brief polite acknowledgment thanking the sender and noting "
            "you will follow up shortly, close/save it strictly as a Draft (NEVER click Send), and verify "
            "that the draft is saved."
        ),
    ),
    9: BenchmarkSpec(
        id=9,
        slug="github_repo_comparison",
        title="Compare two GitHub repos in parallel tabs & write Markdown report",
        domains="BROWSER + MAIN + DESKTOP",
        objective=(
            "Open GitHub for both microsoft/playwright (https://github.com/microsoft/playwright) and "
            "microsoft/playwright-python (https://github.com/microsoft/playwright-python), "
            "check star counts, primary language, latest release tag, and key README highlights for each, "
            "synthesize a structured comparison table, and save it to Desktop\\AtlasBenchmark\\repo_comparison.md."
        ),
        cleanup_desktop_dirs=["AtlasBenchmark"],
    ),
    10: BenchmarkSpec(
        id=10,
        slug="jaipur_travel_pack_download",
        title="Multi-source Jaipur travel guide + photo download + folder pack",
        domains="BROWSER + MAIN + DESKTOP",
        objective=(
            "Research Jaipur's current typical weather/climate and top 3 landmarks across two web sources "
            "(such as Wikipedia and a weather or travel reference site), download 1 clear landmark image "
            "for Hawa Mahal or Amber Fort using browser download_url, save both the downloaded image "
            "(renamed cleanly) and a formatted jaipur_guide.txt file inside Desktop\\AtlasBenchmark\\JaipurGuide."
        ),
        cleanup_desktop_dirs=["AtlasBenchmark"],
    ),
    11: BenchmarkSpec(
        id=11,
        slug="calculator_gui_and_powershell",
        title="Mixed Desktop GUI Calculator calculation + PowerShell audit file",
        domains="DESKTOP (GUI + PowerShell)",
        objective=(
            "Open Windows Calculator, clear it, compute 125 * 48 + 360 using the Calculator app, "
            "read/verify the displayed Calculator result, and then create Desktop\\AtlasBenchmark\\calc_verification.txt "
            "recording the expression, the observed Calculator result, and a PowerShell verification check."
        ),
        cleanup_desktop_dirs=["AtlasBenchmark"],
    ),
    12: BenchmarkSpec(
        id=12,
        slug="pypi_multi_tab_evaluation",
        title="Browse PyPI Playwright packages across tabs & write recommendation",
        domains="BROWSER + MAIN + DESKTOP",
        objective=(
            "Search PyPI (https://pypi.org) for 'playwright', open the top 3 matching Python packages "
            "in tabs to inspect their exact package names, latest release versions, release dates, and licenses, "
            "synthesize a ranked comparison, and save it to Desktop\\AtlasBenchmark\\pypi_comparison.md."
        ),
        cleanup_desktop_dirs=["AtlasBenchmark"],
    ),
}


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    events: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            events.append(json.loads(text))
        except json.JSONDecodeError:
            continue
    return events


def _load_jsonl_diagnostics(path: Path) -> tuple[List[Dict[str, Any]], int]:
    """Load trace events and retain malformed-line evidence for metric quality."""
    if not path.is_file():
        return [], 0
    events: List[Dict[str, Any]] = []
    malformed = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            event = json.loads(text)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if isinstance(event, dict):
            events.append(event)
        else:
            malformed += 1
    return events, malformed


def _trace_span_seconds(events: List[Dict[str, Any]]) -> Optional[float]:
    timestamps = []
    for event in events:
        raw = event.get("timestamp")
        if not isinstance(raw, str):
            continue
        try:
            timestamps.append(datetime.fromisoformat(raw))
        except ValueError:
            continue
    if len(timestamps) < 2:
        return None
    return round((max(timestamps) - min(timestamps)).total_seconds(), 3)


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _usage_cache_known(usage: Dict[str, Any]) -> bool:
    if not isinstance(usage, dict):
        return False
    if "cached_tokens_known" in usage and isinstance(usage.get("cached_tokens_known"), bool):
        return bool(usage["cached_tokens_known"])
    cached_val = usage.get("cached_tokens")
    if isinstance(cached_val, (int, float)) and not isinstance(cached_val, bool) and int(cached_val) > 0:
        return True
    return False


def _collect_worker_trace_stats(trace_path: Path) -> Dict[str, Any]:
    events, malformed_lines = _load_jsonl_diagnostics(trace_path)
    llm_calls = 0
    prompt_tokens = 0
    cached_tokens = 0
    cache_write_tokens = 0
    cached_tokens_known = False
    completion_tokens = 0
    reasoning_tokens = 0
    prompt_chars = 0
    screenshots = 0
    tool_failures = 0
    terminal_events = 0

    for ev in events:
        ph = ev.get("phase")
        nm = ev.get("event")
        data = ev.get("data") or {}
        if ph == "LLM" and nm == "request_started":
            llm_calls += 1
            if "prompt_chars" in data and isinstance(data["prompt_chars"], (int, float)):
                prompt_chars += int(data["prompt_chars"])
            else:
                prompt_chars += len(str(data.get("system_prompt") or "")) + len(
                    str(data.get("prompt") or "")
                )
        elif ph == "LLM" and nm == "response_received":
            usage = data.get("usage") or {}
            prompt_tokens += _as_int(usage.get("prompt_tokens"))
            cached_tokens += _as_int(usage.get("cached_tokens"))
            cache_write_tokens += _as_int(usage.get("cache_write_tokens"))
            if _usage_cache_known(usage):
                cached_tokens_known = True
            completion_tokens += _as_int(usage.get("completion_tokens"))
            reasoning_tokens += _as_int(usage.get("reasoning_tokens"))
        elif ph == "TOOL" and nm == "tool_call_completed":
            if data.get("tool_name") == "screenshot":
                screenshots += 1
            if data.get("success") is False:
                tool_failures += 1
        if nm == "task_finished":
            terminal_events += 1

    return {
        "llm_calls": llm_calls,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "cache_write_tokens": cache_write_tokens,
        "cached_tokens_known": cached_tokens_known,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "prompt_chars": prompt_chars,
        "screenshots": screenshots,
        "tool_failures": tool_failures,
        "trace_span_s": _trace_span_seconds(events),
        "malformed_trace_lines": malformed_lines,
        "terminal_events": terminal_events,
    }


def extract_run_metrics(
    spec: BenchmarkSpec,
    result: Any,
    wall_time_seconds: float,
) -> Dict[str, Any]:
    """Aggregate MainAgent, BrowserAgent, and DesktopAgent metrics for one benchmark run."""
    trace_path_str = getattr(result, "trace_path", None)
    main_events, main_malformed_lines = (
        _load_jsonl_diagnostics(Path(trace_path_str)) if trace_path_str else ([], 0)
    )

    main_llm_calls = 0
    main_prompt_tokens = 0
    main_cached_tokens = 0
    main_cache_write_tokens = 0
    main_cached_known = False
    main_completion_tokens = 0
    main_reasoning_tokens = 0
    main_prompt_chars = 0
    replans = 0
    retries = 0
    human_interventions = 0
    objective_rejections = 0
    scheduler_stalls = 0
    worker_traces: Dict[str, str] = {}

    for ev in main_events:
        ph = ev.get("phase")
        nm = ev.get("event")
        data = ev.get("data") or {}
        if ph == "LLM" and nm == "request_started":
            main_llm_calls += 1
            main_prompt_chars += int(
                data.get("total_prompt_chars")
                or (int(data.get("system_chars") or 0) + int(data.get("prompt_chars") or 0))
            )
        elif ph == "LLM" and nm == "response_received":
            usage = data.get("usage") or {}
            main_prompt_tokens += _as_int(usage.get("prompt_tokens"))
            main_cached_tokens += _as_int(usage.get("cached_tokens"))
            main_cache_write_tokens += _as_int(usage.get("cache_write_tokens"))
            if _usage_cache_known(usage):
                main_cached_known = True
            main_completion_tokens += _as_int(usage.get("completion_tokens"))
            main_reasoning_tokens += _as_int(usage.get("reasoning_tokens"))
        elif ph == "PLANNING" and nm == "replanned":
            replans += 1
        elif ph == "SCHEDULER" and nm == "step_dispatched":
            attempt = int(((data.get("task") or {}).get("attempt")) or 1)
            if attempt > 1:
                retries += 1
        elif ph == "HITL" and nm == "approval_requested":
            human_interventions += 1
        elif nm == "objective_rejected":
            objective_rejections += 1
        elif nm in {"stalled", "recovery_stalled"}:
            scheduler_stalls += 1
        elif ph == "WORKER" and nm == "worker_report_extracted":
            tp = data.get("trace_path")
            if isinstance(tp, str) and tp and tp not in worker_traces:
                worker_traces[tp] = str(data.get("agent_type") or "")

    # Fallback token usage from result.token_usage if main trace events are absent
    if main_prompt_tokens == 0 and getattr(result, "token_usage", None) is not None:
        tu = result.token_usage
        main_prompt_tokens = int(getattr(tu, "prompt_tokens", 0) or 0)
        main_cached_tokens = int(getattr(tu, "cached_tokens", 0) or 0)
        if getattr(tu, "cached_tokens_known", False) or main_cached_tokens > 0:
            main_cached_known = True
        main_completion_tokens = int(getattr(tu, "completion_tokens", 0) or 0)

    browser_calls = desktop_calls = 0
    browser_runs = desktop_runs = 0
    w_prompt_tok = w_cached_tok = w_cache_write_tok = w_comp_tok = w_reason_tok = w_prompt_chars = 0
    w_cached_known = False
    screenshots = tool_failures = 0
    worker_time_sum = 0.0
    worker_trace_malformed = 0
    worker_terminal_events = 0

    for tp_str, atype in worker_traces.items():
        tp = Path(tp_str)
        if not tp.is_absolute():
            tp = ROOT_DIR / tp
        st = _collect_worker_trace_stats(tp)
        if atype == "BROWSER":
            browser_runs += 1
            browser_calls += st["llm_calls"]
        elif atype == "DESKTOP":
            desktop_runs += 1
            desktop_calls += st["llm_calls"]
        w_prompt_tok += st["prompt_tokens"]
        w_cached_tok += st["cached_tokens"]
        w_cache_write_tok += st.get("cache_write_tokens", 0)
        if st.get("cached_tokens_known"):
            w_cached_known = True
        w_comp_tok += st["completion_tokens"]
        w_reason_tok += st["reasoning_tokens"]
        w_prompt_chars += st["prompt_chars"]
        screenshots += st["screenshots"]
        tool_failures += st["tool_failures"]
        if st["trace_span_s"] is not None:
            worker_time_sum += st["trace_span_s"]
        worker_trace_malformed += st["malformed_trace_lines"]
        worker_terminal_events += st["terminal_events"]

    total_prompt_tokens = main_prompt_tokens + w_prompt_tok
    total_cached_tokens = main_cached_tokens + w_cached_tok
    total_cache_write_tokens = main_cache_write_tokens + w_cache_write_tok
    cache_telemetry_known = main_cached_known or w_cached_known or total_cached_tokens > 0
    cache_status = (
        "hit"
        if total_cached_tokens > 0
        else ("miss" if cache_telemetry_known else "unknown")
    )
    total_completion_tokens = main_completion_tokens + w_comp_tok
    total_reasoning_tokens = main_reasoning_tokens + w_reason_tok
    cache_hit_pct = (
        round((total_cached_tokens / total_prompt_tokens) * 100.0, 1)
        if cache_telemetry_known and total_prompt_tokens > 0
        else 0.0
    )

    raw_status = getattr(result, "status", "UNKNOWN")
    status = raw_status.value if hasattr(raw_status, "value") else str(raw_status)
    errors = list(getattr(result, "errors", []) or [])
    if status == "COMPLETED":
        failure_class = "success"
    elif scheduler_stalls:
        failure_class = "scheduler_stall"
    elif any("maximum orchestration" in str(error).casefold() for error in errors):
        failure_class = "orchestration_budget"
    elif errors:
        failure_class = "runtime_error"
    else:
        failure_class = "unknown"
    if not trace_path_str:
        trace_quality = "missing_main_trace"
    elif main_malformed_lines:
        trace_quality = "malformed_main_trace"
    elif not any((event.get("phase") == "RESULT" and event.get("event") == "task_finished") for event in main_events):
        trace_quality = "missing_terminal_event"
    else:
        trace_quality = "complete"

    return {
        "task_id": spec.id,
        "slug": spec.slug,
        "title": spec.title,
        "domains": spec.domains,
        "status": status,
        "success": status == "COMPLETED",
        "steps_completed": int(getattr(result, "steps_completed", 0) or 0),
        "steps_total": int(getattr(result, "steps_total", 0) or 0),
        "steps_failed": int(getattr(result, "steps_failed", 0) or 0),
        "wall_time_s": round(wall_time_seconds, 2),
        "llm_calls": main_llm_calls + browser_calls + desktop_calls,
        "main_llm_calls": main_llm_calls,
        "browser_llm_calls": browser_calls,
        "desktop_llm_calls": desktop_calls,
        "browser_runs": browser_runs,
        "desktop_runs": desktop_runs,
        "prompt_tokens": total_prompt_tokens,
        "cached_tokens": total_cached_tokens,
        "cache_write_tokens": total_cache_write_tokens,
        "cache_telemetry_known": cache_telemetry_known,
        "cache_status": cache_status,
        "completion_tokens": total_completion_tokens,
        "reasoning_tokens": total_reasoning_tokens,
        "cache_hit_pct": cache_hit_pct,
        "prompt_chars": main_prompt_chars + w_prompt_chars,
        "screenshots": screenshots,
        "tool_failures": tool_failures,
        "replans": replans,
        "retries": retries,
        "human_interventions": human_interventions,
        "objective_rejections": objective_rejections,
        "scheduler_stalls": scheduler_stalls,
        "failure_class": failure_class,
        "trace_quality": trace_quality,
        "main_trace_span_s": _trace_span_seconds(main_events),
        "main_trace_malformed_lines": main_malformed_lines,
        "worker_time_sum_s": round(worker_time_sum, 3),
        "worker_trace_malformed_lines": worker_trace_malformed,
        "worker_terminal_events": worker_terminal_events,
        "trace_path": trace_path_str,
        "trace_html_path": getattr(result, "trace_html_path", None),
        "errors": errors,
    }


def format_markdown_report(records: List[Dict[str, Any]]) -> str:
    lines = [
        f"# Atlas {len(records)}-Task Benchmark Results",
        "",
        "| # | Task | Status | Class | Steps | Wall (s) | LLM Calls | Prompt Tok | Cached Tok (%) | Out Tok | Replans | Retries | Trace |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in records:
        cached_cell = (
            f"{r['cached_tokens']:,} ({r['cache_hit_pct']}%)"
            if r.get("cache_telemetry_known", True)
            else "unknown"
        )
        lines.append(
            f"| {r['task_id']} | {r['slug']} | `{r['status']}` | {r['failure_class']} | {r['steps_completed']}/{r['steps_total']} | "
            f"{r['wall_time_s']} | {r['llm_calls']} | {r['prompt_tokens']:,} | "
            f"{cached_cell} | {r['completion_tokens']:,} | "
            f"{r['replans']} | {r['retries']} | {r['trace_quality']} |"
        )
    passed = sum(1 for r in records if r["success"])
    walls = sorted(float(r["wall_time_s"]) for r in records)
    total_wall = round(sum(walls), 2)
    median_wall = round(walls[len(walls) // 2], 2) if walls else 0.0
    p90_wall = round(walls[min(len(walls) - 1, int(len(walls) * 0.9))], 2) if walls else 0.0
    lines.append("")
    lines.append(
        f"**Passed:** {passed}/{len(records)} | **Total wall time:** {total_wall} s | "
        f"**Median:** {median_wall} s | **Slow (p90):** {p90_wall} s"
    )
    return "\n".join(lines) + "\n"


def _cli_human_handler(request: HumanInterventionRequest) -> str:
    print(f"\n[HITL {request.source_agent.value}] {request.reason}\n{request.prompt}")
    try:
        reply = input("Reply (or Enter to approve, 'cancel' to abort): ").strip()
    except EOFError:
        return "cancel"
    return reply or "Approved, please continue."


def _non_interactive_human_handler(request: HumanInterventionRequest) -> str:
    return "cancel"


def _clean_desktop_targets(folder_names: List[str]) -> None:
    desktop = Path.home() / "Desktop"
    for name in folder_names:
        target = desktop / name
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)


def list_tasks() -> None:
    print("Available benchmark tasks:")
    for tid, spec in BENCHMARK_TASKS.items():
        print(f"  {tid}. [{spec.domains}] {spec.title} ({spec.slug})")


def main(argv: Optional[List[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Run the 12-task Atlas benchmark suite.")
    parser.add_argument("--list", action="store_true", help="List available benchmark tasks")
    parser.add_argument("--task", type=int, help="Run a single benchmark task ID (1-12)")
    parser.add_argument("--tasks", type=int, nargs="+", help="Run multiple benchmark task IDs")
    parser.add_argument("--quick", action="store_true", help="Run fast core subset (tasks 1, 3, 5, 6)")
    parser.add_argument("--complex", action="store_true", help="Run complex multi-step subset (tasks 2, 7-12)")
    parser.add_argument("--all", action="store_true", help="Run all 12 benchmark tasks")
    parser.add_argument("--clean", action="store_true", help="Delete task Desktop folders before running")
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Auto-cancel HITL prompts instead of waiting for terminal input",
    )
    args = parser.parse_args(argv)

    if args.list:
        list_tasks()
        return 0

    selected_ids: List[int] = []
    if args.all:
        selected_ids = sorted(BENCHMARK_TASKS)
    elif args.quick:
        selected_ids = [1, 3, 5, 6]
    elif args.complex:
        selected_ids = [2, 7, 8, 9, 10, 11, 12]
    elif args.tasks:
        selected_ids = args.tasks
    elif args.task is not None:
        selected_ids = [args.task]
    else:
        list_tasks()
        print("\nPass --task N, --tasks N M, --quick, --complex, or --all to execute.")
        return 0

    invalid = [i for i in selected_ids if i not in BENCHMARK_TASKS]
    if invalid:
        parser.error(f"Unknown task IDs: {invalid}. Valid range is 1..{len(BENCHMARK_TASKS)}.")

    load_dotenv(ROOT_DIR / ".env")
    from browser_agent import BrowserAgent
    from desktop_agent import DesktopAgent

    handler = _non_interactive_human_handler if args.non_interactive else _cli_human_handler
    records: List[Dict[str, Any]] = []

    for tid in selected_ids:
        spec = BENCHMARK_TASKS[tid]
        if args.clean and spec.cleanup_desktop_dirs:
            _clean_desktop_targets(spec.cleanup_desktop_dirs)

        print(f"\n=== Benchmark Task {spec.id}: {spec.title} [{spec.domains}] ===")
        agent = MainAgent(
            browser_agent=BrowserAgent,
            desktop_agent=DesktopAgent,
            human_handler=handler,
        )
        t0 = time.monotonic()
        result = agent.run(spec.objective)
        wall = time.monotonic() - t0
        metrics = extract_run_metrics(spec, result, wall)
        records.append(metrics)
        print(
            f"Result: {metrics['status']} ({metrics['steps_completed']}/{metrics['steps_total']}) | "
            f"wall={metrics['wall_time_s']}s | llm_calls={metrics['llm_calls']} | "
            f"tokens={metrics['prompt_tokens']}/{metrics['cached_tokens']}/{metrics['completion_tokens']}"
        )

    logs_dir = ROOT_DIR / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = logs_dir / f"benchmark_results_{stamp}.json"
    md_path = logs_dir / f"benchmark_results_{stamp}.md"
    json_path.write_text(json.dumps(records, indent=2), encoding="utf-8")
    md_text = format_markdown_report(records)
    md_path.write_text(md_text, encoding="utf-8")

    print("\n" + md_text)
    print(f"Saved JSON: {json_path}")
    print(f"Saved MD  : {md_path}")
    return 0 if all(r["success"] for r in records) else 1


if __name__ == "__main__":
    raise SystemExit(main())
