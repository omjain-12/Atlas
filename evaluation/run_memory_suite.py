"""Run offline memory regression modules and emit JSON, Markdown and JUnit reports.

Uses this interpreter; run with the project's virtualenv Python. Failures remain failures.
Existing tests are optional because they use a separate fixture/network policy.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "data" / "memory-test-results" / "full")
    parser.add_argument("--include-existing", action="store_true", help="Also run tests/tests_memory/unit unchanged")
    parser.add_argument("--timeout", type=int, default=180, help="Maximum seconds per module")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    targets = sorted((ROOT / "tests" / "tests_memory" / "regression").glob("test_*.py"))
    if args.include_existing:
        targets += sorted((ROOT / "tests" / "tests_memory" / "unit").glob("test_*.py"))
    results = []
    for index, target in enumerate(targets, 1):
        label = f"{target.parent.name}_{target.stem}"
        junit = output / f"{label}.xml"
        # A timeout must not accidentally reuse a previous run's JUnit results.
        junit.unlink(missing_ok=True)
        command = [sys.executable, "-m", "pytest", str(target), "-q", "--tb=short", "--disable-warnings",
                   f"--junitxml={junit}"]
        print(f"[{index}/{len(targets)}] {target.relative_to(ROOT)}", flush=True)
        start = time.monotonic()
        row = {"target": str(target.relative_to(ROOT)), "passed": 0, "failed": 0,
               "errors": 0, "skipped": 0, "failures": []}
        try:
            completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True,
                                       encoding="utf-8", errors="replace", timeout=args.timeout)
            log = completed.stdout + completed.stderr
            row["exit_code"] = completed.returncode
        except subprocess.TimeoutExpired as exc:
            def decode(value):
                return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""
            log = decode(exc.stdout) + decode(exc.stderr) + "\nMODULE TIMED OUT\n"
            row["exit_code"] = 124
            row["errors"] = 1
            row["failures"].append({"name": "module timeout", "message": f"Exceeded {args.timeout}s"})
        row["seconds"] = round(time.monotonic() - start, 2)
        (output / f"{label}.log").write_text(log, encoding="utf-8")
        if junit.exists():
            root = ET.parse(junit).getroot()
            for case in root.iter("testcase"):
                failure = case.find("failure")
                error = case.find("error")
                if failure is not None or error is not None:
                    element = failure if failure is not None else error
                    row["failed" if failure is not None else "errors"] += 1
                    row["failures"].append({"name": case.attrib.get("name", ""),
                                            "message": element.attrib.get("message", "")})
                elif case.find("skipped") is not None:
                    row["skipped"] += 1
                else:
                    row["passed"] += 1
        elif row["exit_code"] != 124:
            row["errors"] += 1
            row["failures"].append({"name": "missing report", "message": "See module log"})
        results.append(row)
        print(f"  {row['passed']} passed, {row['failed']} failed, {row['errors']} errors ({row['seconds']}s)", flush=True)
    totals = {key: sum(r[key] for r in results) for key in ("passed", "failed", "errors", "skipped")}
    payload = {"run_at_utc": datetime.now(timezone.utc).isoformat(), "python": sys.version,
               "include_existing": args.include_existing, "totals": totals, "modules": results}
    (output / "summary.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    lines = ["# Memory test run", "", f"Run: {payload['run_at_utc']}", "",
             "Synthetic offline regression tests; no production database or real browser tasks.", "",
             f"Totals: **{totals['passed']} passed, {totals['failed']} failed, {totals['errors']} errors, {totals['skipped']} skipped**.", "",
             "| Module | Passed | Failed | Errors | Seconds |", "|---|---:|---:|---:|---:|"]
    for row in results:
        lines.append(f"| {row['target']} | {row['passed']} | {row['failed']} | {row['errors']} | {row['seconds']} |")
    lines += ["", "## Failures", ""]
    for row in results:
        for failure in row["failures"]:
            lines += [f"- `{row['target']}::{failure['name']}`", "", "```text",
                      failure["message"], "```", ""]
    (output / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps(totals), flush=True)
    print(f"Report: {output / 'REPORT.md'}", flush=True)
    return 1 if any(r["exit_code"] != 0 for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
