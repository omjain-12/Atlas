import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from desktop_agent.agent import DesktopAgent
from desktop_agent.evaluation.tasks import (
    EVALUATION_TASKS,
    TASKS_BY_ID,
    EvaluationTask,
)
from desktop_agent.evaluation.evaluator import evaluate_trace


def _model_dump(value):
    if hasattr(value, "model_dump"):
        return value.model_dump()
    return value.dict()


def _select_tasks(task_ids: Optional[list[str]], category: Optional[str], limit: Optional[int]):
    tasks: Iterable[EvaluationTask] = EVALUATION_TASKS
    if task_ids:
        unknown = [task_id for task_id in task_ids if task_id not in TASKS_BY_ID]
        if unknown:
            raise ValueError(f"Unknown task id(s): {', '.join(unknown)}")
        tasks = [TASKS_BY_ID[task_id] for task_id in task_ids]
    if category:
        tasks = [task for task in tasks if task.category == category]
    if limit is not None:
        tasks = list(tasks)[:limit]
    return list(tasks)


def run_suite(
    tasks: list[EvaluationTask],
    trace_directory: Path,
    pause_seconds: float = 0.0,
    fail_fast: bool = False,
) -> Path:
    trace_directory.mkdir(parents=True, exist_ok=True)
    os.environ["DESKTOP_AGENT_TRACE_DIR"] = str(trace_directory)
    summary_path = trace_directory / "suite_summary.jsonl"

    records = []
    with summary_path.open("w", encoding="utf-8") as summary_file:
        for index, spec in enumerate(tasks, start=1):
            started_at = datetime.now().astimezone().isoformat()
            print(f"[{index}/{len(tasks)}] {spec.task_id}: {spec.objective}")
            try:
                task = spec.build()
                result = DesktopAgent.run(task)
                record = {
                    "task_id": spec.task_id,
                    "category": spec.category,
                    "objective": task.objective,
                    "parameters": task.context,
                    "started_at": started_at,
                    "finished_at": datetime.now().astimezone().isoformat(),
                    "status": result.status.value,
                    "answer": result.answer,
                    "objective_achieved": result.outcome.objective_achieved,
                    "evidence": result.outcome.evidence,
                    "unmet_conditions": result.outcome.unmet_conditions,
                    "trace_path": result.execution_metadata.trace_path,
                    "trace_html_path": (
                        str(Path(result.execution_metadata.trace_path).with_suffix(".html"))
                        if result.execution_metadata.trace_path else None
                    ),
                    "total_actions": result.execution_metadata.total_actions,
                    "total_time_seconds": result.execution_metadata.total_time_seconds,
                }
                record["independent_evaluation"] = evaluate_trace(
                    spec.task_id,
                    result.execution_metadata.trace_path,
                    result.status.value,
                    task.context,
                )
                print(
                    f"  status={record['status']} "
                    f"objective_achieved={record['objective_achieved']} "
                    f"independent={record['independent_evaluation']['classification']} "
                    f"actions={record['total_actions']} "
                    f"trace={record['trace_path']}"
                )
            except Exception as error:
                record = {
                    "task_id": spec.task_id,
                    "category": spec.category,
                    "started_at": started_at,
                    "finished_at": datetime.now().astimezone().isoformat(),
                    "status": "EXCEPTION",
                    "objective_achieved": False,
                    "error_type": type(error).__name__,
                    "error": str(error),
                }
                print(f"  status=EXCEPTION error={error}")
                if fail_fast:
                    summary_file.write(json.dumps(record, ensure_ascii=False) + "\n")
                    raise

            records.append(record)
            summary_file.write(json.dumps(record, ensure_ascii=False) + "\n")
            summary_file.flush()
            if pause_seconds:
                time.sleep(pause_seconds)

    classifications = {}
    for record in records:
        classification = record.get("independent_evaluation", {}).get("classification", "EXCEPTION")
        classifications[classification] = classifications.get(classification, 0) + 1
    print(f"Independent results: {classifications}")
    print(f"Suite summary: {summary_path}")
    return summary_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Run desktop-agent evaluation tasks sequentially.")
    parser.add_argument("--list", action="store_true", help="List task ids and exit.")
    parser.add_argument("--task", action="append", dest="task_ids", help="Run one task id; repeat for multiple tasks.")
    parser.add_argument("--category", help="Run only tasks in this category.")
    parser.add_argument("--limit", type=int, help="Run at most this many selected tasks.")
    parser.add_argument("--trace-dir", help="Directory for JSONL traces and suite_summary.jsonl.")
    parser.add_argument("--pause-seconds", type=float, default=0.0, help="Pause between tasks.")
    parser.add_argument("--fail-fast", action="store_true", help="Stop after the first uncaught exception.")
    args = parser.parse_args()

    if args.list:
        for task in EVALUATION_TASKS:
            print(f"{task.task_id}\t{task.category}\t{task.objective}")
        return

    tasks = _select_tasks(args.task_ids, args.category, args.limit)
    if not tasks:
        parser.error("No evaluation tasks selected")

    trace_directory = Path(args.trace_dir) if args.trace_dir else (
        Path("desktop_agent/traces")
        / f"suite_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    )
    run_suite(tasks, trace_directory, args.pause_seconds, args.fail_fast)


if __name__ == "__main__":
    main()
