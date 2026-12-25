import base64
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import openpyxl
import pytest

from agent import AgentState, AgentStatus, AgentType, MainAgent, TaskStep, TaskStepStatus
from agent.context import MainContextManager, _CAPABILITY_GUIDE
from agent.llm import MainLLMEngine
from agent.verification import MainVerifier
from browser_agent.message_manager import MessageManager
from browser_agent.models import BrowserTask
from browser_agent.tools.artifact_tools import ArtifactTools
from browser_agent.tools.base import ToolRuntime
from browser_agent.tools.inspection_tools import InspectionTools
from desktop_agent.models import (
    ActionRecord as DesktopActionRecord,
    DesktopAgentState,
    DesktopTask,
    LocalTrajectory,
    Milestone,
    Observation as DesktopObservation,
    ObservationScope,
    ToolCall as DesktopToolCall,
    ToolResult as DesktopToolResult,
    ToolStatus,
)
from desktop_agent.tools.registry import ToolRegistry
from desktop_agent.verifier import VerificationManager


def test_create_excel_workbook_formulas_formatting_and_registry(tmp_path):
    reg = ToolRegistry()
    assert "create_excel_workbook" in reg.tools
    assert "create_pdf_from_html" in reg.tools

    out_xlsx = tmp_path / "puri_trip.xlsx"
    res = reg.execute(
        DesktopToolCall(
            tool_name="create_excel_workbook",
            arguments={
                "path": str(out_xlsx),
                "sheets": [
                    {
                        "name": "Budget & Expenses",
                        "title": "Kolkata to Puri 3-Day Budget (2 Persons)",
                        "columns": ["Category", "Day 1", "Day 2", "Day 3", "Total"],
                        "rows": [
                            ["Train (2 pax)", 2200, 0, 2400, "=SUM(B3:D3)"],
                            ["Hotel + Local", 1800, 2500, 1100, "=SUM(B4:D4)"],
                            ["Grand Total", "=SUM(B3:B4)", "=SUM(C3:C4)", "=SUM(D3:D4)", "=SUM(E3:E4)"],
                        ],
                        "formulas": {"B7": "=12000-E5"},
                        "number_formats": {"B:E": "₹#,##0"},
                    },
                    {
                        "name": "Daily Itinerary",
                        "columns": ["Day", "Activity"],
                        "rows": [
                            {"Day": "Day 1", "Activity": "Dhauli Express & Beach Walk"},
                            {"Day": "Day 2", "Activity": "Jagannath Temple & Konark"},
                        ],
                    },
                ],
            },
        )
    )
    assert res.success is True
    assert res.output["sheets"] == ["Budget & Expenses", "Daily Itinerary"]
    assert res.output["rows_written"] == 5
    assert res.output["formula_cells"] >= 6
    assert out_xlsx.is_file() and out_xlsx.stat().st_size > 1000

    wb = openpyxl.load_workbook(str(out_xlsx), data_only=False)
    try:
        ws = wb["Budget & Expenses"]
        assert ws["A1"].value == "Kolkata to Puri 3-Day Budget (2 Persons)"
        assert ws["E3"].value == "=SUM(B3:D3)"
        assert ws["E5"].value == "=SUM(E3:E4)"
        assert ws["B7"].value == "=12000-E5"
        assert ws["E3"].number_format == "₹#,##0"
    finally:
        wb.close()


def test_create_pdf_from_html_renders_valid_pdf(tmp_path):
    reg = ToolRegistry()
    out_pdf = tmp_path / "puri_itinerary.pdf"
    res = reg.execute(
        DesktopToolCall(
            tool_name="create_pdf_from_html",
            arguments={
                "path": str(out_pdf),
                "html": "<h1>Kolkata to Puri 3-Day Trip</h1><p>Total Budget: ₹12,000</p>",
            },
        )
    )
    assert res.success is True
    assert res.output["valid_pdf"] is True
    assert out_pdf.is_file() and out_pdf.stat().st_size > 500
    assert out_pdf.read_bytes()[:5] == b"%PDF-"


def test_desktop_verifier_and_main_verifier_validate_office_outputs(tmp_path):
    obs = DesktopObservation(scope=ObservationScope.WINDOW_LIST, focused_window="PowerShell")
    m = Milestone(
        description="Build Excel workbook",
        completion_condition="Workbook created and verified",
    )
    excel_call = DesktopToolCall(
        tool_name="create_excel_workbook",
        arguments={"path": str(tmp_path / "plan.xlsx"), "sheets": [{"name": "Trip"}]},
    )
    d_state = DesktopAgentState(
        task=DesktopTask(
            objective="Create Excel workbook with complete trip itinerary and budget at plan.xlsx",
            instructions=[],
            context={"requires_gui": True},  # Even if caller forgot requires_gui=False
        ),
        trajectory=LocalTrajectory(objective="Create Excel workbook", milestones=[m]),
        current_observation=obs,
        action_history=[
            DesktopActionRecord(
                step_number=1,
                milestone_id=m.milestone_id,
                llm_intent="Generate workbook directly",
                observation=obs,
                tool_call=excel_call,
                tool_result=DesktopToolResult(success=True, status=ToolStatus.SUCCEEDED, output={"bytes": 4200}),
            )
        ],
    )
    req_ids = VerificationManager.required_action_ids(d_state)
    assert req_ids == {excel_call.call_id}

    # 4.5: MainVerifier checks binary validity for .xlsx / .pdf / 0-byte files
    empty_xlsx = tmp_path / "empty.xlsx"
    empty_xlsx.write_bytes(b"")
    corrupt_xlsx = tmp_path / "corrupt.xlsx"
    corrupt_xlsx.write_text("not a zip", encoding="utf-8")
    valid_xlsx = tmp_path / "valid.xlsx"
    ToolRegistry().execute(
        DesktopToolCall(
            tool_name="create_excel_workbook",
            arguments={"path": str(valid_xlsx), "sheets": [{"name": "Plan", "columns": ["Item"], "rows": [["Train"]]}]},
        )
    )
    bad_pdf = tmp_path / "bad.pdf"
    bad_pdf.write_bytes(b"not-a-pdf")
    good_pdf = tmp_path / "good.pdf"
    good_pdf.write_bytes(b"%PDF-1.4\n" + (b"0" * 300) + b"\n%%EOF")

    state = AgentState()
    state.plan = [TaskStep(id="s1", description="Done", agent_type=AgentType.DESKTOP, status=TaskStepStatus.COMPLETED)]
    state.artifact_registry = {
        "empty": str(empty_xlsx),
        "corrupt_xlsx": str(corrupt_xlsx),
        "valid_xlsx": str(valid_xlsx),
        "bad_pdf": str(bad_pdf),
        "good_pdf": str(good_pdf),
    }

    facts = MainVerifier._verify_files_on_disk(state)
    assert facts["empty"]["valid_format"] is False
    assert facts["corrupt_xlsx"]["valid_format"] is False
    assert facts["valid_xlsx"]["valid_format"] is True
    assert facts["valid_xlsx"]["sheets"] == ["Plan"]
    assert facts["bad_pdf"]["valid_format"] is False
    assert facts["good_pdf"]["valid_format"] is True

    prompt = MainContextManager.build_verification_prompt(state, [], facts)
    assert "valid_format=false" in prompt
    assert "create_excel_workbook" in _CAPABILITY_GUIDE
    assert "create_pdf_from_html" in _CAPABILITY_GUIDE


def test_download_url_headers_inpage_fallback_and_retry_hint(tmp_path):
    session = Mock()
    page = Mock()
    page.url = "https://en.wikipedia.org/wiki/Hawa_Mahal"
    session.get_active_page.return_value = page
    session.get_pages.return_value = [page]

    runtime = ToolRuntime(session)
    runtime.directory = tmp_path / "run"
    runtime.directory.mkdir(parents=True, exist_ok=True)
    tools = ArtifactTools(runtime)

    # First test: sends User-Agent and Referer headers when downloading normally
    page.context.request.get.return_value = SimpleNamespace(
        status=200,
        ok=True,
        headers={"content-type": "image/jpeg"},
        body=lambda: b"\xff\xd8\xff\xe0img1",
    )
    res = tools.download_url("https://upload.wikimedia.org/test.jpg", "hawa.jpg")
    assert res["bytes"] > 0
    call_kwargs = page.context.request.get.call_args.kwargs
    assert "User-Agent" in call_kwargs["headers"]
    assert call_kwargs["headers"]["Referer"] == "https://en.wikipedia.org/wiki/Hawa_Mahal"

    # Second test: HTTP 429 triggers in-page fetch() fallback and succeeds when page returns bytes
    page.context.request.get.return_value = SimpleNamespace(status=429, ok=False, headers={})
    page.evaluate.return_value = {
        "ok": True,
        "status": 200,
        "contentType": "image/jpeg",
        "b64": base64.b64encode(b"\xff\xd8\xff\xe0fallbackimg").decode("ascii"),
    }
    res2 = tools.download_url("https://upload.wikimedia.org/rate_limited.jpg", "hawa2.jpg")
    assert res2["bytes"] == len(b"\xff\xd8\xff\xe0fallbackimg")

    # Third test: when 429 + fallback fails, raises clear non-retry guidance
    page.evaluate.return_value = {"ok": False, "status": 429}
    with pytest.raises(ValueError, match="Do not retry the exact same URL"):
        tools.download_url("https://upload.wikimedia.org/still_blocked.jpg", "hawa3.jpg")

    sys_msg = MessageManager(BrowserTask(objective="Download photo")).system_message["content"]
    assert "Do not retry the exact same URL" in sys_msg or "Do not retry" in sys_msg or "recent_downloads" in sys_msg


def test_read_page_content_prioritizes_heading_over_early_prose_mention(tmp_path):
    session = Mock()
    page = Mock()
    page.url = "https://en.wikipedia.org/wiki/Jaipur"
    page.title.return_value = "Jaipur - Wikipedia"
    session.get_active_page.return_value = page
    session.get_pages.return_value = [page]

    runtime = ToolRuntime(session)
    runtime.directory = tmp_path
    tools = InspectionTools(runtime)

    doc_text = (
        "Jaipur is the capital of Rajasthan and has a hot semi-arid climate with warm winters.\n\n"
        + ("History paragraph filler sentence. " * 120)
        + "\n\nClimate\nClimate data for Jaipur\nMean daily maximum: 41.1C in May, 22.5C in January.\n"
    )
    with patch(
        "browser_agent.tools.inspection_tools.read_content",
        return_value={"text": doc_text, "headings": ["History", "Climate", "Tourism"], "source": "main"},
    ):
        res = tools.read_page_content(scope="main", max_chars=500, section="Climate")

    assert res["matched_section"] == "Climate"
    assert res["start"] > 1500
    assert "Climate data for Jaipur" in res["text"]
    assert "Mean daily maximum: 41.1C" in res["text"]


def test_continuation_and_modification_reset_expired_turn_budget(tmp_path):
    run_dir = tmp_path / "main-run"
    run_dir.mkdir(parents=True, exist_ok=True)

    desktop_result = MagicMock()
    desktop_result.status = MagicMock()
    desktop_result.status.value = "COMPLETED"
    desktop_result.summary = "Created workbook"
    desktop_result.answer = "Created workbook"
    desktop_result.outcome = None
    desktop_result.errors = []
    desktop_result.execution_metadata = None
    desktop_result.artifacts = []

    desktop = Mock()
    desktop.execute_task.return_value = desktop_result

    agent = MainAgent(desktop_agent=desktop)
    state = agent.get_state()
    state.status = AgentStatus.FAILED
    state.task.objective = "Plan Puri trip"
    state.start_time = datetime.now(timezone.utc) - timedelta(seconds=1200)
    state.human_wait_seconds = 30.0
    state.replan_count = 3
    state.errors = ["MainAgent exceeded time budget."]
    state.plan = [
        TaskStep(
            id="s1",
            description="Compile trip synthesis",
            agent_type=AgentType.BROWSER,
            status=TaskStepStatus.COMPLETED,
        ),
        TaskStep(
            id="s2",
            description="Old pending Excel step",
            agent_type=AgentType.DESKTOP,
            status=TaskStepStatus.PENDING,
        ),
    ]

    llm_responses = [
        json.dumps({"intent": "CONTINUATION", "updated_objective": "", "additional_requirements": [], "additional_constraints": []}),
        json.dumps({
            "steps": [
                {
                    "id": "s3",
                    "description": "Create Excel workbook from synthesis",
                    "agent_type": "DESKTOP",
                    "dependencies": ["s1"],
                    "requires_gui": False,
                }
            ]
        }),
        json.dumps({
            "step_succeeded": True,
            "summary": "Created Excel workbook",
            "rejection_reason": "",
            "needs_replanning": False,
            "replan_reason": "",
        }),
        json.dumps({
            "objective_achieved": True,
            "answer": "Done",
            "evidence": ["Created Excel workbook"],
            "unmet_conditions": [],
        }),
        # Second turn: MODIFICATION after an expired budget also resets clock & replan budget
        json.dumps({"intent": "MODIFICATION", "updated_objective": "", "additional_requirements": [], "additional_constraints": []}),
        json.dumps({
            "steps": [
                {
                    "id": "s4",
                    "description": "Regenerate PDF summary",
                    "agent_type": "DESKTOP",
                    "dependencies": ["s1"],
                    "requires_gui": False,
                }
            ]
        }),
        json.dumps({
            "step_succeeded": True,
            "summary": "Regenerated PDF summary",
            "rejection_reason": "",
            "needs_replanning": False,
            "replan_reason": "",
        }),
        json.dumps({
            "objective_achieved": True,
            "answer": "Updated",
            "evidence": ["Regenerated PDF summary"],
            "unmet_conditions": [],
        }),
    ]

    with patch("agent.agent.ensure_session_run_dir", return_value=run_dir), patch.object(
        MainLLMEngine, "call", side_effect=llm_responses
    ):
        res1 = agent.run("Continue from s1 and create the Excel workbook now")
        assert res1.status == AgentStatus.COMPLETED
        assert res1.errors == []
        assert res1.steps_completed == 2
        assert res1.steps_total == 2
        assert agent.get_state().replan_count == 0
        assert agent.get_state().active_elapsed_seconds() < 60.0

        # Simulate elapsed > max_time_seconds again before a MODIFICATION turn
        agent.get_state().start_time = datetime.now(timezone.utc) - timedelta(seconds=1200)
        agent.get_state().replan_count = 3
        res2 = agent.run("Also update the summary output")
        assert res2.status == AgentStatus.COMPLETED
        assert res2.errors == []
        assert agent.get_state().replan_count == 1
        assert agent.get_state().active_elapsed_seconds() < 60.0
