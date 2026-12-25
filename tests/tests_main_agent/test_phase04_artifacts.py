import json
import tempfile
import unittest
from pathlib import Path

from agent.artifact_evidence import file_evidence
from agent.tracer import MainTraceRecorder


class Phase04ArtifactTests(unittest.TestCase):
    def test_csv_evidence_rejects_inconsistent_rows(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "bad.csv"
            path.write_text("ID,Amount\nA1,20\nA2\n", encoding="utf-8")
            evidence = file_evidence(str(path))
            self.assertFalse(evidence["valid_format"])
            self.assertEqual(evidence["row_count"], 2)

    def test_json_evidence_requires_valid_json(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "bad.json"
            path.write_text("{not json", encoding="utf-8")
            evidence = file_evidence(str(path))
            self.assertFalse(evidence["valid_format"])

    def test_result_writes_latest_and_immutable_turn_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            recorder = MainTraceRecorder("session", Path(td))
            try:
                result = {"status": "COMPLETED", "answer": "first"}
                self.assertIsNotNone(recorder.write_result(result))
                result["answer"] = "second"
                recorder.write_result(result)
                self.assertEqual(json.loads((Path(td) / "turn-0001-result.json").read_text())["answer"], "first")
                self.assertEqual(json.loads((Path(td) / "turn-0002-result.json").read_text())["answer"], "second")
                self.assertEqual(json.loads((Path(td) / "result.json").read_text())["answer"], "second")
            finally:
                recorder.close()


if __name__ == "__main__":
    unittest.main()
