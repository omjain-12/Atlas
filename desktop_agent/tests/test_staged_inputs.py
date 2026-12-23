import hashlib

from desktop_agent.models import ToolCall
from desktop_agent.tools.registry import ToolRegistry
from desktop_agent.tools.system import bind_desktop_attempt_context


def test_desktop_staged_inputs_are_readonly_and_copy_is_verified(tmp_path):
    attempt_dir = tmp_path / "desktop_attempt"
    inputs_dir = attempt_dir / "inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    staged_file = inputs_dir / "s1_v1_jobs.csv"
    raw = "job,url\nJob A,https://example.com/a\n"
    staged_file.write_text(raw, encoding="utf-8", newline="\n")
    digest = hashlib.sha256(staged_file.read_bytes()).hexdigest()

    context = {
        "attempt_dir": str(attempt_dir),
        "input_grants": [
            {
                "grant_id": "g1",
                "artifact_id": "art_1",
                "display_name": "jobs.csv",
                "staged_path": str(staged_file),
                "pinned_sha256": digest,
            }
        ],
    }

    reg = ToolRegistry()
    dest = tmp_path / "user_desktop" / "jobs.csv"
    with bind_desktop_attempt_context(context) as ctx:
        assert reg.execute(ToolCall(tool_name="read_file", arguments={"path": "inputs/s1_v1_jobs.csv"})).output == raw

        # Cannot overwrite read-only staged input
        write_ro = reg.execute(
            ToolCall(tool_name="write_file", arguments={"path": "inputs/s1_v1_jobs.csv", "content": "hacked"})
        )
        assert not write_ro.success

        # Deterministic verified copy preserves SHA-256 and records output
        copy_res = reg.execute(
            ToolCall(
                tool_name="copy_verified_artifact",
                arguments={"source_path": "inputs/s1_v1_jobs.csv", "destination_path": str(dest)},
            )
        )
        assert copy_res.success
        assert copy_res.output["sha256"] == digest
        assert dest.read_text(encoding="utf-8") == raw
        assert str(dest) in ctx["produced_files"]

        # Tampered input fails hash verification
        staged_file.write_text("tampered", encoding="utf-8")
        tampered_read = reg.execute(ToolCall(tool_name="read_file", arguments={"path": "inputs/s1_v1_jobs.csv"}))
        assert "hash mismatch" in str(tampered_read.output).lower()
