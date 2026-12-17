"""Run paired desktop tasks with the legacy and compact UI prompt formats."""

import argparse
import json
import os
import random
import re
from dataclasses import replace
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
    randomizer = random.SystemRandom()
    for index, spec in enumerate(TASKS):
        modes = ("legacy", "compact") if index % 2 == 0 else ("compact", "legacy")
        for mode in modes:
            os.environ["DESKTOP_AGENT_UI_FORMAT"] = mode
            os.environ["DESKTOP_AGENT_TRACE_DIR"] = str(output_directory / mode)
            trial = spec
            operands = None
            if spec.task_id == "formatter-calculator":
                operands = (randomizer.randrange(11, 49), randomizer.randrange(51, 89))
                trial = replace(spec, objective=(
                    f"Use Calculator to compute {operands[0]} + {operands[1]} "
                    "and report the result."
                ))
            try:
                result = DesktopAgent.run(trial.build())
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
                    "operands": operands,
                }
                if operands:
                    events = [json.loads(line) for line in Path(record["trace"]).open(encoding="utf-8")]
                    actions = [event["data"] for event in events if event["event"] == "tool_call_started"]
                    observations = [event["data"]["observation"] for event in events if event["event"] == "observation_acquired"]
                    controls = (observations[-1].get("ui_tree") or {}).get("tree", [])
                    names = [element["ref"].get("name", "") for element in controls]
                    expected = sum(operands)
                    cleared = any(
                        action["tool_name"] == "click_element" and "clear" in str(action["arguments"]).lower()
                        for action in actions
                    )
                    entered = sum(action["tool_name"] in ("click_element", "keyboard_type", "type_in_element") for action in actions) >= 3
                    expression = any(re.search(rf"{operands[0]}\s*\+\s*{operands[1]}\s*=", name) for name in names)
                    displayed = f"Display is {expected}" in names
                    record["observed_success"] = bool(
                        result.outcome.objective_achieved and cleared and entered
                        and expression and displayed and str(expected) in (result.answer or "")
                    )
                elif spec.task_id == "formatter-clock":
                    events = [json.loads(line) for line in Path(record["trace"]).open(encoding="utf-8")]
                    observations = [event["data"]["observation"] for event in events if event["event"] == "observation_acquired"]
                    final = observations[-1]
                    controls = (final.get("ui_tree") or {}).get("tree", [])
                    enabled = any(
                        element["ref"].get("name") == "Add new timer" and element["is_enabled"]
                        for element in controls
                    )
                    record["observed_success"] = bool(
                        result.outcome.objective_achieved and enabled
                        and "available" in (result.answer or "").lower()
                        and "not available" not in (result.answer or "").lower()
                        and "not found" not in (result.answer or "").lower()
                    )
                else:
                    record["observed_success"] = None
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
