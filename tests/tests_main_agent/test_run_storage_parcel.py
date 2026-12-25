import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent import AgentState, AgentStatus, AgentType, MainAgent, TaskStep, TaskStepStatus
from agent.artifact_evidence import register_artifacts
from agent.data_contract import validate_downstream_records, verify_external_object_contract
from agent.llm import MainLLMEngine
from agent.run_storage import (
    AvailabilityStatus,
    EvidenceCompleteness,
    ExecutionStatus,
    RunStorage,
    canonical_path_within,
    sha256_bytes,
)
from agent.worker_adapter import WorkerAdapter


def test_immutable_versions_and_distinct_basenames(tmp_path):
    storage = RunStorage(tmp_path / "run_1", run_id="run_1")
    f1 = tmp_path / "a" / "report.csv"
    f2 = tmp_path / "b" / "report.csv"
    f1.parent.mkdir()
    f2.parent.mkdir()
    f1.write_text("id,val\n1,alpha\n", encoding="utf-8")
    f2.write_text("id,val\n1,beta\n2,gamma\n", encoding="utf-8")

    r1 = storage.publish_file(f1, producer_step="s1", attempt=1, alias="s1:report.csv")
    r2 = storage.publish_file(f2, producer_step="s2", attempt=1, alias="s2:report.csv")

    assert r1.artifact_id != r2.artifact_id
    assert r1.version == 1 and r2.version == 2
    assert r1.storage_path != r2.storage_path
    assert Path(r1.storage_path).read_bytes() != Path(r2.storage_path).read_bytes()
    assert r1.sha256 == sha256_bytes(f1.read_bytes())
    assert r2.table_meta is not None and r2.table_meta.observed_rows == 2


def test_separated_execution_availability_and_evidence_completeness(tmp_path):
    storage = RunStorage(tmp_path / "run_2", run_id="run_2")

    partial_csv = tmp_path / "routes.csv"
    partial_csv.write_text("place,distance,url\nPlace A,12 km,\nPlace B,15 km,\n", encoding="utf-8")
    failed_rec = storage.publish_file(
        partial_csv,
        producer_step="s1",
        attempt=1,
        execution_status=ExecutionStatus.FAILED,
        required_fields=["place", "distance", "url"],
    )
    assert failed_rec.execution_status == ExecutionStatus.FAILED
    assert failed_rec.availability == AvailabilityStatus.AVAILABLE
    assert failed_rec.evidence_completeness == EvidenceCompleteness.PARTIAL
    assert failed_rec.active_deliverable is False
    assert failed_rec.table_meta is not None
    assert "url" in failed_rec.table_meta.missing_fields

    # Readable file with missing fields during completed run is still partial, not complete
    ok_exec = storage.publish_file(
        partial_csv,
        producer_step="s1",
        attempt=2,
        execution_status=ExecutionStatus.COMPLETED,
        required_fields=["place", "distance", "url"],
    )
    assert ok_exec.execution_status == ExecutionStatus.COMPLETED
    assert ok_exec.evidence_completeness == EvidenceCompleteness.PARTIAL


def test_retries_pinned_grants_late_worker_and_replan_merge(tmp_path):
    storage = RunStorage(tmp_path / "run_3", run_id="run_3")
    p1 = storage.publish_records(
        ["id", "distance", "url"],
        [{"id": "J1", "distance": "5 km", "url": ""}, {"id": "J2", "distance": "9 km", "url": ""}],
        producer_step="s1",
        attempt=1,
        alias="s1:jobs",
    )
    grant = storage.issue_grant(
        consumer_step="s2",
        consumer_agent="DESKTOP",
        artifact_id=p1.artifact_id,
        delivery_mode="staged_readonly_file",
    )
    attempt2_dir = storage.prepare_attempt_dir("DESKTOP", "s2", 1)
    storage.materialize_grants("s2", attempt2_dir)

    # Retry v2 and late attempt v3
    p2 = storage.publish_records(
        ["id", "distance", "url"],
        [
            {"id": "J1", "distance": "", "url": "https://example.com/j1"},
            {"id": "J2", "distance": "", "url": "https://example.com/j2"},
        ],
        producer_step="s1",
        attempt=2,
        alias="s1:jobs",
    )
    late = storage.publish_records(
        ["id", "distance", "url"],
        [{"id": "J9", "distance": "0", "url": "https://late.example"}],
        producer_step="s1",
        attempt=1,
        alias="s1:jobs",
        is_active_attempt=False,
    )
    assert late.active_deliverable is False
    assert storage.resolve_active_artifact("s1:jobs").artifact_id == p2.artifact_id

    # Consumer remains pinned to v1 hash
    assert grant.pinned_sha256 == p1.sha256
    assert Path(grant.staged_path).is_file()

    # Replan merges two compatible partial sets by record identity
    merged = storage.merge_partial_records(
        [p1.artifact_id, p2.artifact_id],
        key_column="id",
        producer_step="replan_merge",
        attempt=1,
    )
    assert merged.evidence_completeness == EvidenceCompleteness.COMPLETE
    cols, rows = storage.read_records(merged.artifact_id)
    assert cols == ["id", "distance", "url"]
    assert rows == [
        {"id": "J1", "distance": "5 km", "url": "https://example.com/j1"},
        {"id": "J2", "distance": "9 km", "url": "https://example.com/j2"},
    ]

    # Validation currency invalidates if bytes are altered
    assert storage.is_validation_current(merged.artifact_id) is True
    Path(merged.storage_path).write_text("tampered", encoding="utf-8")
    assert storage.is_validation_current(merged.artifact_id) is False


def test_authority_upload_bounds_and_deterministic_export(tmp_path):
    storage = RunStorage(tmp_path / "run_4", run_id="run_4")
    src = tmp_path / "jobs.csv"
    src.write_text(
        "job,price,url\n" + "\n".join(f"Job {i},{100+i},https://jobs.test/{i}" for i in range(1, 6)) + "\n",
        encoding="utf-8",
    )
    rec = storage.authorize_user_source(str(src))
    assert rec is not None and rec.authority_source == "user_named"

    # Bounded view cannot act as complete export source when truncated
    view = storage.bounded_records_view(rec.artifact_id, max_rows=2)
    assert view["truncated"] is True
    assert view["export_allowed"] is False
    assert view["returned_rows"] == 2
    assert view["total_rows"] == 5

    # Read grant cannot authorize upload
    read_grant = storage.issue_grant(
        consumer_step="s2",
        consumer_agent="BROWSER",
        artifact_id=rec.artifact_id,
        delivery_mode="staged_readonly_file",
        allowed_operations=["read_local"],
    )
    with pytest.raises(ValueError, match="local read only"):
        storage.authorize_upload(read_grant.grant_id, "https://trusted.example/upload")

    # Upload grant checks origin & account
    up_grant = storage.issue_grant(
        consumer_step="s3",
        consumer_agent="BROWSER",
        artifact_id=rec.artifact_id,
        delivery_mode="upload_handle",
        allowed_operations=["read_local", "upload_to_origin"],
        target_origin="https://trusted.example/portal",
        target_account="alice@example.com",
    )
    attempt_dir = storage.prepare_attempt_dir("BROWSER", "s3", 1)
    storage.materialize_grants("s3", attempt_dir)
    assert storage.authorize_upload(up_grant.grant_id, "https://trusted.example/other", current_account="alice@example.com")
    with pytest.raises(ValueError, match="origin mismatch"):
        storage.authorize_upload(up_grant.grant_id, "https://evil.example/upload")
    with pytest.raises(ValueError, match="account mismatch"):
        storage.authorize_upload(up_grant.grant_id, "https://trusted.example/other", current_account="bob@example.com")

    # Zero-LLM deterministic export
    dest = tmp_path / "final" / "jobs_exported.csv"
    exported = storage.export_verified_artifact(rec.artifact_id, dest)
    assert exported["sha256"] == rec.sha256
    assert dest.read_text(encoding="utf-8") == src.read_text(encoding="utf-8")

    # Release staged grants cleans inputs/ while preserving immutable store/
    storage.release_grants("s3")
    assert not Path(storage.manifest.grants[up_grant.grant_id].staged_path).exists()
    assert Path(rec.storage_path).is_file()


def test_canonical_path_blocks_traversal_and_symlinks(tmp_path):
    base = tmp_path / "ws"
    base.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")

    with pytest.raises(ValueError):
        canonical_path_within(base, "../secret.txt")
    with pytest.raises(ValueError):
        canonical_path_within(base, str(outside))

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "leak.txt").write_text("leak", encoding="utf-8")

    link = base / "link_dir"
    created = False
    if os.name == "nt":
        import subprocess

        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside_dir)],
            capture_output=True,
            text=True,
        )
        created = res.returncode == 0
    if not created:
        try:
            os.symlink(outside_dir, link, target_is_directory=True)
            created = True
        except OSError:
            created = False
    if not created:
        pytest.skip("Junction/symlink creation unavailable on this host.")
    with pytest.raises(ValueError, match="Symlinks and junctions"):
        canonical_path_within(base, "link_dir/leak.txt")


def test_five_jobs_handoff_detects_missing_or_altered_records_and_t08_external_object(tmp_path):
    run_dir = tmp_path / "run_5"
    state = AgentState(run_dir=str(run_dir))

    b_csv = tmp_path / "jobs.csv"
    b_csv.write_text(
        "job,company,price,url\n"
        "Job A,Acme,100,https://example.com/a\n"
        "Job B,Beta,200,https://example.com/b\n"
        "Job C,Gamma,300,https://example.com/c\n"
        "Job D,Delta,400,https://example.com/d\n"
        "Job E,Epsilon,500,https://example.com/e\n",
        encoding="utf-8",
    )
    from agent.agent_state import WorkerReport

    s1 = TaskStep(id="s1", description="Collect 5 jobs", agent_type=AgentType.BROWSER, status=TaskStepStatus.COMPLETED)
    s1.worker_report = WorkerReport(
        status="COMPLETED",
        deliverable_contents={"jobs.csv": b_csv.read_text(encoding="utf-8")},
        artifacts={"s1:jobs.csv": str(b_csv)},
    )
    s1.worker_report = WorkerAdapter.persist_browser_result(state, s1, s1.worker_report)
    register_artifacts(state, s1, s1.worker_report.artifacts)

    s2 = TaskStep(id="s2", description="Export jobs", agent_type=AgentType.DESKTOP, dependencies=["s1"])
    state.plan = [s1, s2]
    grants = WorkerAdapter.prepare_step_grants(s2, state, attempt=1)
    assert any(g["display_name"] == "jobs.csv" for g in grants)
    assert any("inputs" in g["staged_rel_path"] for g in grants)

    # Desktop drops Job C -> detected immediately
    dropped_out = tmp_path / "out_dropped.csv"
    dropped_out.write_text(
        "job,company,price,url\n"
        "Job A,Acme,100,https://example.com/a\n"
        "Job B,Beta,200,https://example.com/b\n"
        "Job D,Delta,400,https://example.com/d\n"
        "Job E,Epsilon,500,https://example.com/e\n",
        encoding="utf-8",
    )
    s2.produced_artifacts = {"s2:out.csv": str(dropped_out)}
    errs = validate_downstream_records(state, s2)
    assert errs and "expected 5 rows" in errs[0]

    # Desktop invents/changes a value -> detected immediately
    altered_out = tmp_path / "out_altered.csv"
    altered_out.write_text(
        b_csv.read_text(encoding="utf-8").replace("https://example.com/c", "https://fake.com/c"),
        encoding="utf-8",
    )
    s2.produced_artifacts = {"s2:out.csv": str(altered_out)}
    errs2 = validate_downstream_records(state, s2)
    assert errs2 and "row 4" in errs2[0]

    # External object verification (T08 calendar event read-back vs requested)
    ext_errs = verify_external_object_contract(
        {"title": "Launch Review", "date": "2027-01-11"},
        {"title": "Launch Review", "date": "2027-01-12"},
    )
    assert ext_errs and "date" in ext_errs[0]


def test_main_agent_stages_grants_and_releases_after_step_end_to_end(tmp_path):
    observed_contexts = []

    class FakeBrowser:
        def execute_task(self, objective, **kwargs):
            observed_contexts.append(("browser", kwargs["context"]))
            attempt_dir = Path(kwargs["context"]["attempt_dir"])
            out = attempt_dir / "artifacts" / "agenda.txt"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text("Line 1 — Unicode ✓\n\nParagraph 2", encoding="utf-8")
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary="Extracted agenda",
                answer="Extracted agenda",
                outcome=None,
                errors=[],
                execution_metadata=None,
                artifacts=[SimpleNamespace(path=str(out), alias="s1:agenda.txt", description="Agenda")],
            )

    class FakeDesktop:
        def execute_task(self, objective, **kwargs):
            observed_contexts.append(("desktop", kwargs["context"]))
            grants = kwargs["context"].get("input_grants", [])
            assert grants and Path(grants[0]["staged_path"]).is_file()
            out = Path(kwargs["context"]["attempt_dir"]) / "outputs" / "final.txt"
            out.write_text(Path(grants[0]["staged_path"]).read_text(encoding="utf-8"), encoding="utf-8")
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary="Exported final.txt",
                answer="Exported final.txt",
                outcome=None,
                errors=[],
                execution_metadata=None,
                artifacts=[SimpleNamespace(path=str(out), alias="s2:final.txt", description="Final")],
            )

    llm_responses = iter([
        json.dumps({
            "steps": [
                {"id": "s1", "description": "Collect agenda", "agent_type": "BROWSER", "dependencies": [], "requires_gui": True},
                {"id": "s2", "description": "Export agenda", "agent_type": "DESKTOP", "dependencies": ["s1"], "requires_gui": False},
            ]
        }),
        json.dumps({"step_succeeded": True, "summary": "Collected", "rejection_reason": "", "needs_replanning": False}),
        json.dumps({"step_succeeded": True, "summary": "Exported", "rejection_reason": "", "needs_replanning": False}),
        json.dumps({"objective_achieved": True, "answer": "Done", "evidence": ["verified"], "unmet_conditions": []}),
    ])

    with patch.object(MainLLMEngine, "call", side_effect=lambda *a, **kw: next(llm_responses)), patch(
        "agent.tracer.DEFAULT_RUNS_ROOT", tmp_path
    ):
        res = MainAgent(browser_agent=FakeBrowser(), desktop_agent=FakeDesktop()).run("Collect and export agenda")

    assert res.status == AgentStatus.COMPLETED
    assert len(observed_contexts) == 2
    desktop_ctx = observed_contexts[1][1]
    staged_path = Path(desktop_ctx["input_grants"][0]["staged_path"])
    # Released staged input after step completed while run manifest & store persist
    assert not staged_path.exists()
    manifest = json.loads((tmp_path / res.session_id / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["artifacts"]
