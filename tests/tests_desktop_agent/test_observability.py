import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# Support both `python -m tests.tests_desktop_agent.test_observability` and direct execution.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from desktop_agent.trace_viewer import build_html, write_html
from desktop_agent.tracer import TraceRecorder


class TestDesktopAgentObservability(unittest.TestCase):
    def test_trace_recorder_writes_structured_jsonl(self):
        with tempfile.TemporaryDirectory() as directory:
            recorder = TraceRecorder("task-1", "Calculate 2 + 2", directory)
            with recorder:
                recorder.emit(
                    "TOOL",
                    "tool_call_completed",
                    tool_name="keyboard_type",
                    success=True,
                    output="4",
                    api_token="should-not-be-written",
                )

            records = [
                json.loads(line)
                for line in Path(recorder.path).read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["phase"], "TOOL")
            self.assertEqual(records[0]["data"]["output"], "4")
            self.assertEqual(records[0]["data"]["api_token"], "<redacted>")
            self.assertEqual(records[0]["sequence"], 1)

    def test_trace_viewer_renders_events_and_can_write_html(self):
        events = [
            {
                "run_id": "run-1",
                "timestamp": "2026-12-08T10:00:00+05:30",
                "phase": "TASK",
                "event": "task_started",
                "data": {"objective": "Calculate 2 + 2"},
            }
        ]
        rendered = build_html(events)
        self.assertIn("Calculate 2 + 2", rendered)
        self.assertIn("task_started", rendered)

        with tempfile.TemporaryDirectory() as directory:
            trace_path = Path(directory) / "run.jsonl"
            trace_path.write_text(json.dumps(events[0]) + "\n", encoding="utf-8")
            output_path = write_html(str(trace_path))
            self.assertTrue(output_path.exists())
            self.assertIn("Desktop Agent Trace", output_path.read_text(encoding="utf-8"))

    def test_trace_viewer_script_is_valid_js_and_formats_nested_multiline(self):
        events = [
            {
                "run_id": "run-2",
                "timestamp": "2026-12-08T10:00:00+05:30",
                "phase": "LLM",
                "event": "request_started",
                "data": {
                    "prompt": "Line 1\nLine 2\n</script>",
                    "escaped": "Alpha\\nBeta",
                    "windows_path": r"C:\new_folder\notes.txt",
                    "nested": {"items": [{"text": "A\nB"}]},
                },
            }
        ]
        rendered = build_html(events)
        self.assertNotIn("</script>", rendered.split("<script>", 1)[1].rsplit("</script>", 1)[0])

        match = re.search(r"<script>(.*)</script>", rendered, re.S)
        self.assertIsNotNone(match)
        script = match.group(1)

        node_path = shutil.which("node")
        if node_path:
            probe = (
                "const document = { getElementById: () => ({}), createElement: () => ({}) };\n"
                + script
                .split("document.getElementById('summary')", 1)[0]
                + "\nconsole.log(formatDisplayValue(events[0].data));\n"
            )
            with tempfile.NamedTemporaryFile(
                "w", suffix=".js", encoding="utf-8", delete=False
            ) as tmp:
                tmp.write(probe)
                tmp_path = Path(tmp.name)
            try:
                proc = subprocess.run(
                    [node_path, str(tmp_path)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
            finally:
                tmp_path.unlink(missing_ok=True)

            expected = (
                "{\n"
                '  "prompt": [multiline]\n'
                "    Line 1\n"
                "    Line 2\n"
                "    </script>\n"
                "  [/multiline],\n"
                '  "escaped": [multiline]\n'
                "    Alpha\n"
                "    Beta\n"
                "  [/multiline],\n"
                '  "windows_path": "C:\\\\new_folder\\\\notes.txt",\n'
                '  "nested": {\n'
                '    "items": [\n'
                "      {\n"
                '        "text": [multiline]\n'
                "          A\n"
                "          B\n"
                "        [/multiline]\n"
                "      }\n"
                "    ]\n"
                "  }\n"
                "}"
            )
            self.assertEqual(proc.stdout.rstrip("\n"), expected)


if __name__ == "__main__":
    unittest.main()
