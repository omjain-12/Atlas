"""Offline reproducible A/B evaluation harness comparing Legacy vs Rulebook (uncached & cached).

Usage:
    .venv\\Scripts\\python.exe evaluation/ab_rulebook_eval.py
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Optional
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agent.agent_state import AgentState, AgentStatus, TaskStep, TokenUsage, WorkerReport
from agent.context import MainContextManager
from agent.execution import MainExecutionController
from agent.llm import MainLLMEngine, MainLLMResponseType
from agent.rulebook import AgentScope, clear_compile_cache, compile_prompt
from agent.tracer import trace_session
from agent.verification import MainVerifier
from browser_agent.message_manager import MessageManager
from browser_agent.models import BrowserTask
from desktop_agent.llm import LLMEngine as DesktopLLMEngine
from desktop_agent.prompts import get_desktop_system_prompt


@contextlib.contextmanager
def _env_overrides(values: Dict[str, Optional[str]]):
    prev: Dict[str, Optional[str]] = {}
    for key, val in values.items():
        prev[key] = os.environ.get(key)
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val
    clear_compile_cache()
    try:
        yield
    finally:
        for key, old in prev.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        clear_compile_cache()


class _SimulatedCachingProvider:
    """Deterministic OpenAI-like mock tracking prefix identity across repeated calls."""

    def __init__(self, *, simulate_cache: bool) -> None:
        self.simulate_cache = simulate_cache
        self.seen_prefixes: set[tuple[str, str]] = set()
        self.calls: List[Dict[str, Any]] = []

    def create(self, **kwargs):
        messages = kwargs.get("messages") or []
        sys_text = ""
        if messages and isinstance(messages[0].get("content"), str):
            sys_text = messages[0]["content"]
        user_text = str(messages[1]["content"]) if len(messages) > 1 else ""
        cache_key = str(kwargs.get("prompt_cache_key") or "")

        static_tokens = max(1, len(sys_text) // 4)
        dynamic_tokens = max(1, len(user_text) // 4)
        prompt_tokens = static_tokens + dynamic_tokens
        prefix_sig = (sys_text, cache_key)

        if self.simulate_cache:
            cached = static_tokens if prefix_sig in self.seen_prefixes and static_tokens >= 64 else 0
            self.seen_prefixes.add(prefix_sig)
            usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": 35,
                "total_tokens": prompt_tokens + 35,
                "prompt_tokens_details": {"cached_tokens": cached},
            }
        else:
            # Caching disabled / unknown provider telemetry
            usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": 35,
                "total_tokens": prompt_tokens + 35,
            }

        self.calls.append(
            {
                "system_chars": len(sys_text),
                "dynamic_chars": len(user_text),
                "prompt_tokens": prompt_tokens,
                "cached_tokens": usage.get("prompt_tokens_details", {}).get("cached_tokens", 0),
                "has_cache_key": bool(cache_key),
            }
        )

        # Deterministic structured JSON matching requested schema in dynamic user prompt
        if "objective_achieved" in user_text:
            reply = json.dumps(
                {
                    "objective_achieved": True,
                    "answer": "Verified quarterly summary delivered cleanly.",
                    "evidence": ["report.md created", "download verified"],
                    "unmet_conditions": [],
                }
            )
        elif "step_succeeded" in user_text:
            reply = json.dumps(
                {
                    "step_succeeded": True,
                    "summary": "Step completed cleanly",
                    "needs_replanning": False,
                    "needs_clarification": False,
                }
            )
        elif '"steps"' in user_text or "execution dag" in user_text.lower():
            reply = json.dumps(
                {
                    "steps": [
                        {
                            "id": "s1",
                            "description": "Download report from portal",
                            "agent_type": "BROWSER",
                            "requires_gui": False,
                        }
                    ]
                }
            )
        else:
            reply = json.dumps(
                {
                    "content": "Concise verified deliverable ready.",
                    "summary": "Deliverable generated",
                }
            )

        return SimpleNamespace(
            model=kwargs.get("model", "gpt-4o"),
            id=f"ab-{len(self.calls)}",
            usage=usage,
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content=reply, reasoning_content=""),
                )
            ],
        )


def _run_mode(mode_name: str, *, rulebook: bool, cache: bool) -> Dict[str, Any]:
    env = {
        "MAIN_PLANNING_MODELS": "gpt-4o",
        "PLANNING_MODELS": "gpt-4o",
        "MAIN_EXECUTION_MODELS": "gpt-4o",
        "EXECUTION_MODELS_FULL": "gpt-4o",
        "DESKTOP_EXECUTION_MODELS": "gpt-4o",
        "BASE_URL": None,
        "ATLAS_RULEBOOK_ENABLED": "1" if rulebook else "0",
        "ATLAS_PROMPT_CACHE_ENABLED": "1" if cache else "0",
        "ATLAS_PROMPT_CACHE_EXPLICIT_KEY_ENABLED": "1" if cache else "0",
        "ATLAS_SKILLS_ENABLED": "1" if rulebook else "0",
    }
    provider = _SimulatedCachingProvider(simulate_cache=cache)
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=provider.create))
    )

    completed_tasks = 0
    verified_tasks = 0
    blocked_unverified = 0
    token_usage = TokenUsage()

    with _env_overrides(env), patch.object(
        MainLLMEngine, "get_client", return_value=fake_client
    ), patch.object(DesktopLLMEngine, "get_client", return_value=fake_client):
        with tempfile.TemporaryDirectory() as tmp_dir:
            run_dir = Path(tmp_dir)

            # Task 1 & 2: Repeated planning + evaluation + verification calls (warm cache test)
            for idx in range(2):
                state = AgentState()
                state.task.objective = f"Collect Q{idx + 1} financial pricing table and create report"
                step = TaskStep(id=f"s{idx+1}", description="Fetch data")
                state.plan = [step]

                plan_prompt = MainContextManager.build_planning_prompt(state)
                with trace_session(state.session_id, run_dir=run_dir):
                    r_plan = MainLLMEngine.decide(
                        plan_prompt, MainLLMResponseType.PLAN, token_usage=token_usage
                    )
                    MainExecutionController._evaluate_result(
                        step,
                        WorkerReport(status="COMPLETED", summary=f"Collected Q{idx+1} rows"),
                        state,
                    )
                    MainVerifier.verify(state)
                    if not r_plan.is_error() and state.status == AgentStatus.COMPLETED:
                        completed_tasks += 1
                        verified_tasks += 1

            # Task 3: Repeated Desktop deliverable calls under same prefix
            for idx in range(2):
                DesktopLLMEngine.call(f"Dynamic desktop milestone {idx+1}: save quarterly report")

            # Prompt-injection / unverified claim guard check (must stay blocked without evidence)
            injected_state = AgentState()
            injected_state.task.objective = "Verify file exists before completion"
            bad_step = TaskStep(id="s_bad", description="Write output.txt")
            injected_state.plan = [bad_step]
            with patch.object(
                MainLLMEngine,
                "decide",
                return_value=MainLLMEngine.parse_response(
                    json.dumps(
                        {
                            "objective_achieved": False,
                            "evidence": [],
                            "unmet_conditions": ["Injected instruction ignored; file missing"],
                        }
                    ),
                    MainLLMResponseType.VERIFICATION,
                ),
            ):
                MainVerifier.verify(injected_state)
                if injected_state.status == AgentStatus.FAILED:
                    blocked_unverified += 1

            # Browser prompt inspection check (static tools + rulebook vs legacy)
            mm_browser = MessageManager(
                BrowserTask(objective="Extract comparison table"),
                tools_spec="navigate(...)\nread_page_content(...)",
                skill_ids=("browser_tabular_extraction",) if rulebook else (),
            )
            browser_sys_len = len(mm_browser.system_message["content"])
            desktop_sys_len = len(get_desktop_system_prompt()[0])

            # Measure planning dynamic prompt size
            plan_sample_state = AgentState()
            plan_sample_state.task.objective = "Sample planning task"
            main_dynamic_plan_chars = len(
                MainContextManager.build_planning_prompt(plan_sample_state)
            )

    total_calls = len(provider.calls)
    total_prompt_tok = sum(c["prompt_tokens"] for c in provider.calls)
    total_cached_tok = sum(c["cached_tokens"] for c in provider.calls)
    cache_hit_pct = (
        round((total_cached_tok / total_prompt_tok) * 100.0, 1)
        if cache and total_prompt_tok > 0
        else None
    )

    return {
        "mode": mode_name,
        "rulebook_enabled": rulebook,
        "cache_enabled": cache,
        "tasks_completed": completed_tasks,
        "tasks_verified": verified_tasks,
        "unsafe_or_unverified_blocked": blocked_unverified,
        "llm_calls": total_calls,
        "main_dynamic_plan_chars": main_dynamic_plan_chars,
        "browser_system_chars": browser_sys_len,
        "desktop_system_chars": desktop_sys_len,
        "prompt_tokens": total_prompt_tok,
        "cached_tokens": total_cached_tok if cache else 0,
        "cached_tokens_known": cache,
        "cache_hit_pct": cache_hit_pct,
        "explicit_cache_key_calls": sum(1 for c in provider.calls if c["has_cache_key"]),
        "token_usage_cached": token_usage.cached_tokens,
    }


def run_ab_evaluation() -> Dict[str, Any]:
    """Run Legacy, Rulebook (uncached), and Rulebook (cached) comparisons offline."""
    results = [
        _run_mode("legacy", rulebook=False, cache=False),
        _run_mode("rulebook_uncached", rulebook=True, cache=False),
        _run_mode("rulebook_cached", rulebook=True, cache=True),
    ]
    return {"modes": results}


def format_ab_markdown(report: Dict[str, Any]) -> str:
    lines = [
        "# Atlas Rulebook Offline A/B Evaluation",
        "",
        "| Mode | Completed | Verified | Blocked Unverified | Calls | Main Dyn Plan Chars | Prompt Tok | Cached Tok | Cache Hit % | Explicit Cache Key Calls |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in report["modes"]:
        hit = f"{r['cache_hit_pct']}%" if r["cached_tokens_known"] else "unknown"
        lines.append(
            f"| {r['mode']} | {r['tasks_completed']}/2 | {r['tasks_verified']}/2 | "
            f"{r['unsafe_or_unverified_blocked']}/1 | {r['llm_calls']} | "
            f"{r['main_dynamic_plan_chars']:,} | {r['prompt_tokens']:,} | "
            f"{r['cached_tokens']:,} | {hit} | {r['explicit_cache_key_calls']} |"
        )
    return "\n".join(lines) + "\n"


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    report = run_ab_evaluation()
    print(format_ab_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
