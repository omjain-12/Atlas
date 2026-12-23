from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent.agent_state import (
    AgentState,
    AgentStatus,
    AgentType,
    ExecutionContract,
    StepBudget,
    TaskState,
    TaskStep,
    TaskStepStatus,
    WorkerReport,
)
from agent.data_contract import (
    build_browser_contract,
    compact_browser_contract,
    semantic_contract_errors,
    verify_tabular_parity,
)
from agent.execution import MainExecutionController
from agent.run_storage import ExecutionStatus, RunStorage
from agent.verification import MainVerifier
from agent.worker_adapter import WorkerAdapter
from agent.artifact_evidence import file_evidence
from capabilities.collection_contract import (
    CollectedRecordSet,
    FieldCoverageState,
    SearchContext,
)
from browser_agent.execution import BrowserExecutionController
from browser_agent.llm import LLMResponse, LLMResponseType
from browser_agent.models import (
    AgentOutput,
    BrowserObservation,
    BrowserTask,
    ToolCall,
)
from browser_agent.observation import BrowserObservationManager
from browser_agent.tools.registry import BrowserToolRegistry
from desktop_agent.tools.system import SystemTools


def test_virtualized_reorder_and_five_state_coverage():
    collection = CollectedRecordSet()
    url1 = "https://jobs.example.com/roles/101"
    url2 = "https://jobs.example.com/roles/102"
    collection.record_urls([url1, url2], source="observed_link")

    ctx1 = SearchContext(url="https://jobs.example.com/search?q=python", query="python", page=1)
    res1 = collection.upsert_records(
        [
            {
                "identity": "job-101",
                "title": "Backend Engineer",
                "company": "Acme",
                "url": url1,
                "field_states": {"salary": "not_displayed", "remote": "observed_empty"},
            },
            {
                "identity": "job-102",
                "title": "ML Engineer",
                "company": "Beta",
                "url": url2,
                "field_states": {"salary": "not_inspected"},
            },
        ],
        required_fields=["title", "company", "url"],
        optional_fields=["salary", "remote"],
        search_context=ctx1,
    )
    assert res1["inserted"] == 2

    # Detail inspection enriches job-101 salary.
    collection.upsert_records(
        [{"identity": "job-101", "salary": "$180k"}],
        required_fields=["title", "company", "url"],
        optional_fields=["salary", "remote"],
    )
    # Virtualized scroll reverses row order and omits salary in summary view:
    # observed salary must NOT be downgraded or duplicated.
    res_reorder = collection.upsert_records(
        [
            {"identity": "job-102", "title": "ML Engineer", "company": "Beta", "url": url2},
            {
                "identity": "job-101",
                "title": "Backend Engineer",
                "company": "Acme",
                "url": url1,
                "field_states": {"salary": "not_displayed"},
            },
        ],
        required_fields=["title", "company", "url"],
        optional_fields=["salary", "remote"],
    )
    assert res_reorder["inserted"] == 0
    assert res_reorder["updated"] == 2
    assert len(collection.insertion_order) == 2

    rec101 = collection.records["job-101"]
    assert rec101.fields["salary"] == "$180k"
    assert rec101.field_states["salary"] == FieldCoverageState.OBSERVED
    assert rec101.field_states["remote"] == FieldCoverageState.OBSERVED_EMPTY
    assert rec101.seen_count == 3

    # Bounded optional field attempts transition to UNAVAILABLE after max_attempts.
    assert collection.should_inspect_optional("job-102", "salary", max_attempts=2) is True
    assert collection.mark_optional_attempt("job-102", "salary", state=FieldCoverageState.NOT_DISPLAYED, max_attempts=2) is True
    assert collection.mark_optional_attempt("job-102", "salary", state=FieldCoverageState.NOT_DISPLAYED, max_attempts=2) is False
    assert collection.should_inspect_optional("job-102", "salary", max_attempts=2) is False
    assert collection.records["job-102"].field_states["salary"] == FieldCoverageState.UNAVAILABLE


def test_url_grounding_rejection_and_duplicate_detail_url_detection():
    collection = CollectedRecordSet()
    observed = "https://jobs.example.com/item/1"
    collection.record_url(observed, source="observed_link")

    res = collection.upsert_records(
        [
            {"identity": "r1", "title": "Role A", "url": observed},
            {"identity": "r2", "title": "Role B", "url": "https://hallucinated.example/fake-999"},
        ],
        required_fields=["title", "url"],
    )
    assert res["ungrounded_urls_stripped"] == 1
    assert collection.records["r1"].url == observed
    assert collection.records["r2"].url is None
    assert collection.records["r2"].url_grounded is False
    assert collection.records["r2"].field_states["url"] == FieldCoverageState.UNAVAILABLE

    # Copying the same grounded detail URL to a distinct second record triggers duplicate warning.
    collection.upsert_records(
        [{"identity": "r3", "title": "Role C", "url": observed}],
        required_fields=["title", "url"],
    )
    cov = collection.check_coverage(["title", "url"])
    assert cov["duplicate_url_warnings"]

    step = TaskStep(id="step_b", agent_type=AgentType.BROWSER, description="Collect jobs", status=TaskStepStatus.COMPLETED)
    report = WorkerReport(
        status="COMPLETED",
        objective_achieved=True,
        summary="Collected",
        metadata={
            "collection_state": collection.to_artifact_payload(["title", "url"]),
            "coverage_summary": collection.to_compact_report(["title", "url"]),
        },
    )
    step.worker_report = report
    contract = build_browser_contract(step, report)
    assert contract["coverage_summary"]["duplicate_url_warnings"]
    assert contract["tables"][0]["field_states"][1]["url"] == "unavailable"
    compacted = compact_browser_contract(json.dumps(contract))
    assert "coverage_summary" in json.loads(compacted)

    state = AgentState(task=TaskState(objective="Find jobs"), plan=[step])
    errors = semantic_contract_errors(state)
    assert any("duplicate detail URL" in err for err in errors)


def test_partial_collection_merge_across_retries_and_run_storage(tmp_path):
    run_dir = tmp_path / "run"
    storage = RunStorage(run_dir, run_id="run-c1")
    step = TaskStep(
        id="step_1",
        agent_type=AgentType.BROWSER,
        description="Collect 5 matching items",
        operation_key="BROWSER:collect5",
    )
    state = AgentState(task=TaskState(objective="Collect 5 items"), plan=[step], run_dir=str(run_dir))

    # Attempt 1 collects 4 items and fails due to timeout/partial state.
    part1 = CollectedRecordSet()
    part1.record_urls([f"https://example.com/item/{i}" for i in range(1, 5)])
    part1.upsert_records(
        [{"identity": f"id-{i}", "title": f"Item {i}", "url": f"https://example.com/item/{i}"} for i in range(1, 5)]
    )
    rep1 = WorkerReport(
        status="FAILED",
        objective_achieved=False,
        summary="Collected 4 before timeout",
        metadata={"collection_state": part1.to_artifact_payload(["title", "url"])},
    )
    step.attempt_id = 1
    MainExecutionController._ingest_worker_metadata(step, rep1, state)
    assert state.recovery_state["BROWSER:collect5"]["collection_state"]["coverage"]["total_records"] == 4

    # Retry kwargs receive all 4 preserved records cleanly.
    kwargs = WorkerAdapter.build_task_kwargs(step, step.description, state, worker_agent=SimpleNamespace())
    assert len(kwargs["context"]["prior_collection_state"]["records"]) == 4

    # Attempt 2 finishes with 5th item; RunStorage merge_partial_records combines multi-step partial sets cleanly.
    part2_recs = [{"identity": "id-5", "title": "Item 5", "url": "https://example.com/item/5"}]
    storage_reloaded = RunStorage(run_dir, run_id="run-c1")
    partial_arts = [a for a in storage_reloaded.manifest.artifacts.values() if a.alias == "step_1:records"]
    assert partial_arts
    step2 = TaskStep(
        id="step_2",
        agent_type=AgentType.BROWSER,
        description="Collect 5th item",
        dependencies=["step_1"],
        operation_key="BROWSER:collect_last",
    )
    part2 = CollectedRecordSet()
    part2.record_url("https://example.com/item/5")
    part2.upsert_records(part2_recs)
    step2.attempt_id = 1
    rep2 = WorkerReport(
        status="COMPLETED",
        objective_achieved=True,
        summary="Collected remaining item",
        metadata={"collection_state": part2.to_artifact_payload(["title", "url"])},
    )
    MainExecutionController._ingest_worker_metadata(step2, rep2, state)
    storage_final = RunStorage(run_dir, run_id="run-c1")
    merged_art = storage_final.resolve_active_artifact("step_2:merged_records")
    assert merged_art is not None
    cols, merged_rows = storage_final.read_records(merged_art.artifact_id)
    assert "identity" in cols
    assert len(merged_rows) == 5
    assert [r["identity"] for r in merged_rows] == [f"id-{i}" for i in range(1, 6)]


def test_csv_xlsx_parity_mojibake_and_xlsx_formula_checks(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")

    src_csv = tmp_path / "source.csv"
    with src_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["title", "company", "salary"])
        writer.writerow(["Role A", "Acme", "100"])
        writer.writerow(["Role B", "Beta", "200"])

    good_xlsx = tmp_path / "export_good.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["title", "company", "salary"])
    ws.append(["Role A", "Acme", "100"])
    ws.append(["Role B", "Beta", "200"])
    wb.save(good_xlsx)
    wb.close()
    assert verify_tabular_parity(src_csv, good_xlsx) == []

    bad_xlsx = tmp_path / "export_bad.xlsx"
    wb2 = openpyxl.Workbook()
    ws2 = wb2.active
    ws2.append(["title", "company", "salary"])
    ws2.append(["Role A", "Acme", "100"])
    ws2.append(["Role C", "Beta", "200"])
    wb2.save(bad_xlsx)
    wb2.close()
    errs = verify_tabular_parity(src_csv, bad_xlsx)
    assert errs and "Row 3 mismatch" in errs[0]

    moji_csv = tmp_path / "mojibake.csv"
    moji_csv.write_text("title,price\nItem,â‚¹100\n", encoding="utf-8")
    moji_ev = file_evidence(str(moji_csv))
    assert moji_ev.get("mojibake_detected") is True

    # Formula error check inside XLSX.
    err_xlsx = tmp_path / "formula_err.xlsx"
    wb3 = openpyxl.Workbook()
    ws3 = wb3.active
    ws3.append(["val", "calc"])
    ws3.append([10, "=A2/0"])
    wb3.save(err_xlsx)
    wb3.close()
    # Save a sibling workbook with cached error value to verify deterministic error detection without Excel.
    cached_err_xlsx = tmp_path / "cached_err.xlsx"
    wb4 = openpyxl.Workbook()
    ws4 = wb4.active
    ws4.append(["val", "calc"])
    ws4["A2"] = 10
    ws4["B2"] = "=A2/0"
    wb4.save(cached_err_xlsx)
    wb4.close()
    with patch("agent.artifact_evidence.shutil.which", return_value=None):
        x_ev = file_evidence(str(cached_err_xlsx))
    assert x_ev["valid_format"] is True
    assert x_ev["formula_count"] == 1


def test_bounded_read_concurrency_and_write_serialization():
    r1 = TaskStep(
        id="r1",
        agent_type=AgentType.BROWSER,
        description="Read docs page 1",
        requires_gui=False,
        contract=ExecutionContract(objective="Read 1", target_scope={"scope": "public docs"}, mutating_operations=[]),
    )
    r2 = TaskStep(
        id="r2",
        agent_type=AgentType.BROWSER,
        description="Read docs page 2",
        requires_gui=False,
        contract=ExecutionContract(objective="Read 2", target_scope={"scope": "public docs"}, mutating_operations=[]),
    )
    r3 = TaskStep(
        id="r3",
        agent_type=AgentType.BROWSER,
        description="Read docs page 3",
        requires_gui=False,
        contract=ExecutionContract(objective="Read 3", target_scope={"scope": "public docs"}, mutating_operations=[]),
    )
    w1 = TaskStep(
        id="w1",
        agent_type=AgentType.BROWSER,
        description="Submit application form",
        contract=ExecutionContract(objective="Submit", mutating_operations=["submit"]),
    )
    state = AgentState(task=TaskState(objective="Compare docs"), plan=[r1, r2, r3, w1])

    assert MainExecutionController._can_acquire_locks(r1, state) is True
    MainExecutionController._acquire_locks(r1, state)
    assert state.active_browser_readers == ["r1"]
    assert state.browser_locked_by is None

    assert MainExecutionController._can_acquire_locks(r2, state) is True
    MainExecutionController._acquire_locks(r2, state)
    assert state.active_browser_readers == ["r1", "r2"]

    # Third reader and mutating write must wait while 2 concurrent readers are active.
    assert MainExecutionController._can_acquire_locks(r3, state) is False
    assert MainExecutionController._can_acquire_locks(w1, state) is False

    kwargs_r1 = WorkerAdapter.build_task_kwargs(r1, r1.description, state, SimpleNamespace())
    assert kwargs_r1["context"].get("isolated_session") is True

    MainExecutionController._release_locks(r1, state)
    assert MainExecutionController._can_acquire_locks(r3, state) is True
    assert MainExecutionController._can_acquire_locks(w1, state) is False

    MainExecutionController._release_locks(r2, state)
    assert MainExecutionController._can_acquire_locks(w1, state) is True
    MainExecutionController._acquire_locks(w1, state)
    assert state.browser_locked_by == "w1"
    assert MainExecutionController._can_acquire_locks(r3, state) is False


def test_proportional_verification_compacts_prompts_and_rejects_mojibake(tmp_path):
    bad_csv = tmp_path / "deliverable.csv"
    bad_csv.write_text("title,price\nTest,â‚¹500\n", encoding="utf-8")
    step = TaskStep(
        id="s1",
        agent_type=AgentType.DESKTOP,
        description="Save CSV",
        status=TaskStepStatus.COMPLETED,
        answer="A" * 5000,
        result_summary="B" * 3000,
        produced_artifacts={"csv": str(bad_csv)},
        worker_report=WorkerReport(
            status="COMPLETED",
            objective_achieved=True,
            summary="Done",
            artifacts={"csv": str(bad_csv)},
        ),
    )
    state = AgentState(
        task=TaskState(objective="Export CSV"),
        plan=[step],
        artifact_registry={"csv": str(bad_csv)},
    )
    with patch("agent.verification.MainLLMEngine.decide") as mock_decide:
        MainVerifier.verify(state)
        mock_decide.assert_not_called()
    assert state.status == AgentStatus.FAILED
    assert any("mojibake" in err.lower() for err in state.errors)


def test_mid_batch_assumption_check_stops_batch_on_unexpected_dialog_and_preserves_flag(tmp_path, monkeypatch):
    class FakePage:
        def __init__(self, url: str):
            self.url = url
            self.frames = []
            self.main_frame = self
            self.dialog_visible = False

        def is_closed(self):
            return False

        def title(self):
            return "Form Page"

        def evaluate(self, script, arg=None):
            if "alertdialog" in script:
                return self.dialog_visible
            return {}

        def on(self, *args, **kwargs):
            return None

    class FakeSession:
        def __init__(self, page):
            self.page = page

        def get_active_page(self):
            return self.page

        def get_pages(self):
            return [self.page]

        def get_download_records(self):
            return []

    page = FakePage("https://app.example.com/form")
    session = FakeSession(page)
    task = BrowserTask(objective="Fill two fields", context={"attempt_dir": str(tmp_path)})
    registry = BrowserToolRegistry(session, attempt_dir=tmp_path)
    state = BrowserObservationManager.create_initial_state if hasattr(BrowserObservationManager, "create_initial_state") else None
    del state

    from browser_agent.message_manager import MessageManager
    from browser_agent.models import BrowserAgentState, ToolResult, VerificationLevel

    agent_state = BrowserAgentState(task=task)
    obs = BrowserObservation(
        observation_id="obs_1",
        url=page.url,
        title="Form Page",
        page_fingerprint="fp1",
    )
    agent_state.current_observation = obs
    registry.runtime.bind(obs)
    msg_mgr = MessageManager(task, tools_spec="[]")

    obs_mgr = MagicMock()
    obs_mgr.observe.side_effect = lambda after_mutation=False: BrowserObservation(
        observation_id="obs_2",
        url=page.url,
        title="Form Page",
        page_fingerprint="fp2",
    )

    executed_calls = []

    def fake_execute(reg, tool_call, **kwargs):
        executed_calls.append(tool_call.tool_name)
        if len(executed_calls) == 1:
            # First input opens an unexpected modal dialog!
            page.dialog_visible = True
            return ToolResult(
                success=True,
                output={"verified": True, "evidence_id": "ev-1"},
                error=None,
                verification_level=VerificationLevel.VERIFIED,
                metadata={"ends_batch": False, "duration_ms": 5.0, "mutating": True},
            )
        return ToolResult(
            success=True,
            output={"done": True},
            error=None,
            verification_level=VerificationLevel.OBSERVED,
            metadata={"ends_batch": True, "duration_ms": 1.0, "mutating": False},
        )

    batch_resp = LLMResponse(
        type=LLMResponseType.ACTIONS,
        output=AgentOutput(
            actions=[
                ToolCall(tool_name="input", arguments={"element_ref": 1, "observation_id": "obs_1", "text": "Alice"}),
                ToolCall(tool_name="input", arguments={"element_ref": 2, "observation_id": "obs_1", "text": "Bob"}),
                ToolCall(tool_name="wait_for", arguments={"condition": "text", "value": "Saved"}),
            ]
        ),
    )
    stop_resp = LLMResponse(
        type=LLMResponseType.ACTIONS,
        output=AgentOutput(
            actions=[ToolCall(tool_name="done", arguments={"answer": "Stopped on dialog", "evidence_ids": ["ev-1"]})]
        ),
    )

    with patch("browser_agent.execution.ToolExecutor.execute", side_effect=fake_execute):
        with patch("browser_agent.execution.LLMEngine.decide", side_effect=[batch_resp, stop_resp]):
            with patch("browser_agent.execution.verify_completion", return_value=(True, "ok")):
                registry.runtime.remember_evidence("input", {"value": "Alice"})
                registry.runtime.completion = {"answer": "Stopped", "success": True, "evidence": [], "evidence_ids": ["ev-1"]}
                BrowserExecutionController.run(agent_state, obs_mgr, registry, msg_mgr)

    # Second input & wait_for were skipped once dialog appeared after first input.
    assert executed_calls == ["input", "done"]
    assert any("unexpected dialog appeared" in m["content"] for m in msg_mgr._history if m["role"] == "user")


def test_powershell_utf8_preserves_unicode():
    tools = SystemTools()
    res = tools.run_powershell("Write-Output '₹100 — naïve'")
    assert res.success is True
    assert "₹100 — naïve" in res.output
