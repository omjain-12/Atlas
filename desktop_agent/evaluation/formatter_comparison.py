"""Run paired desktop tasks with the legacy and compact UI prompt formats."""

import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from desktop_agent.agent import DesktopAgent
from desktop_agent.evaluation.tasks import EvaluationTask


TASKS = (
    EvaluationTask(
        task_id="formatter-calculator",
        category="formatter-comparison",
        objective="Use Calculator to compute 13 + 29 and report the result.",
        expected_outcome="The calculation and its result are visible in Calculator.",
        instructions=("Clear Calculator and enter the full expression during this run.",),
        max_actions=18,
        max_time_seconds=120,
    ),
    EvaluationTask(
        task_id="formatter-clock",
        category="formatter-comparison",
        objective="Open Clock, go to Timers, and report whether the Add new timer control is available and enabled. Do not create a timer.",
        expected_outcome="Report the observed availability and enabled state of the control on the Timers view.",
        max_actions=12,
        max_time_seconds=90,
    ),
    EvaluationTask(
        task_id="formatter-explorer",
        category="formatter-comparison",
        objective="Open File Explorer, navigate to C:\\Users\\Public\\Documents, and report whether the New control is available and enabled.",
        expected_outcome="Report the observed availability and enabled state of New in Public Documents.",
        constraints=("Do not create, edit, or delete any file.",),
        max_actions=14,
        max_time_seconds=100,
    ),
)


def run(output_directory: Path):
    output_directory.mkdir(parents=True, exist_ok=True)
    results = []
    for index, spec in enumerate(TASKS):
        modes = ("legacy", "compact") if index % 2 == 0 else ("compact", "legacy")
        for mode in modes:
            os.environ["DESKTOP_AGENT_UI_FORMAT"] = mode
            os.environ["DESKTOP_AGENT_TRACE_DIR"] = str(output_directory / mode)
            try:
                result = DesktopAgent.run(spec.build())
                record = {
                    "task": spec.task_id,
                    "format": mode,
                    "status": result.status.value,
                    "answer": result.answer,
                    "agent_success": result.outcome.objective_achieved,
                    "llm_calls": result.execution_metadata.llm_calls,
                    "tool_calls": result.execution_metadata.total_actions,
                    "seconds": result.execution_metadata.total_time_seconds,
                    "trace": result.execution_metadata.trace_path,
                }
            except Exception as error:
                record = {
                    "task": spec.task_id,
                    "format": mode,
                    "status": "EXCEPTION",
                    "agent_success": False,
                    "error": f"{type(error).__name__}: {error}",
                }
            results.append(record)
            print(json.dumps(record, ensure_ascii=False), flush=True)
            with (output_directory / "comparison.jsonl").open("a", encoding="utf-8") as output:
                output.write(json.dumps(record, ensure_ascii=False) + "\n")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("desktop_agent/traces") / f"formatter_{datetime.now():%Y%m%d_%H%M%S}")
    run(parser.parse_args().output)
