import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent import AgentState, AgentType, TaskStep
from agent.benchmark_suite import (
    BENCHMARK_TASKS,
    extract_run_metrics,
    format_markdown_report,
)
from agent.context import _CAPABILITY_GUIDE
from agent.worker_adapter import WorkerAdapter
from browser_agent.context import ContextManager as BrowserContextManager
from browser_agent.models import (
    ActionRecord as BrowserActionRecord,
    BrowserAgentState,
    BrowserObservation,
    BrowserTask,
    PageCapability,
    ToolCall as BrowserToolCall,
    ToolResult as BrowserToolResult,
)
from browser_agent.task_manager import BrowserTaskManager
from browser_agent.tools.base import ToolRuntime
from desktop_agent.llm import LLMEngine as DesktopLLMEngine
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
)
from desktop_agent.observer import ObservationManager
from desktop_agent.verifier import VerificationManager


def test_desktop_verifier_allows_file_writes_while_protecting_gui_typing():
    # 1. Non-GUI file creation with "Write ..." + write_file must pass
    write_call = DesktopToolCall(
        tool_name="write_file",
        arguments={"path": "destinations_info.txt", "content": "Taj Mahal"},
    )
    state_file = DesktopAgentState(
        task=DesktopTask(
            objective="Create a text file with names and locations of all destinations",
            instructions=["Write the name and location of each destination into destinations_info.txt"],
            context={"requires_gui": False},
        ),
        trajectory=LocalTrajectory(
            objective="Create text file",
            milestones=[Milestone(description="Write file", completion_condition="File exists", requires_action=True)],
        ),
        action_history=[
            DesktopActionRecord(
                milestone_id="m1",
                observation=DesktopObservation(scope=ObservationScope.WINDOW_LIST),
                llm_intent="Write file",
                tool_call=write_call,
                tool_result=DesktopToolResult(success=True, output=True),
            )
        ],
    )
    req_file = VerificationManager.required_action_ids(state_file)
    assert req_file == {write_call.call_id}

    # 2. PowerShell Set-Content with "Do NOT use GUI applications like Notepad" constraint must pass
    ps_call = DesktopToolCall(
        tool_name="run_powershell",
        arguments={"command": "Set-Content -Path destinations.txt -Value 'Taj Mahal'"},
    )
    state_ps = DesktopAgentState(
        task=DesktopTask(
            objective="Create destinations.txt",
            instructions=["Write the following content using PowerShell Set-Content"],
            constraints=["Do NOT use GUI applications like Notepad"],
        ),
        trajectory=LocalTrajectory(objective="PS", milestones=[]),
        action_history=[
            DesktopActionRecord(
                milestone_id="m1",
                observation=DesktopObservation(scope=ObservationScope.UI_TREE),
                llm_intent="Set content",
                tool_call=ps_call,
                tool_result=DesktopToolResult(success=True, output="True"),
            )
        ],
    )
    assert VerificationManager.required_action_ids(state_ps) == {ps_call.call_id}

    # 3. Explicit GUI app typing ("Open Notepad and write hello") MUST still reject write_file alone
    state_gui = DesktopAgentState(
        task=DesktopTask(objective="Open Notepad and write hello"),
        trajectory=LocalTrajectory(objective="Notepad", milestones=[]),
        action_history=[
            DesktopActionRecord(
                milestone_id="m1",
                observation=DesktopObservation(scope=ObservationScope.UI_TREE),
                llm_intent="Wrong tool",
                tool_call=write_call,
                tool_result=DesktopToolResult(success=True, output=True),
            )
        ],
    )
    assert VerificationManager.required_action_ids(state_gui) == set()


def test_worker_adapter_passes_requires_gui_copy_and_observer_uses_window_list():
    state = AgentState(shared_workspace={"project": "atlas"})
    step_no_gui = TaskStep(
        id="s2",
        description="Run PowerShell folder creation",
        agent_type=AgentType.DESKTOP,
        requires_gui=False,
    )
    fake_desktop = SimpleNamespace(__module__="desktop_agent.agent")
    kwargs = WorkerAdapter.build_task_kwargs(step_no_gui, step_no_gui.description, state, fake_desktop)
    assert kwargs["context"]["requires_gui"] is False
    assert "requires_gui" not in state.shared_workspace  # original not mutated

    obs_mgr = ObservationManager()
    d_state_ps = DesktopAgentState(
        task=DesktopTask(objective="Create folder", context={"requires_gui": False}),
        trajectory=LocalTrajectory(objective="Create folder", milestones=[]),
    )
    assert obs_mgr.determine_required_scope(d_state_ps) == ObservationScope.WINDOW_LIST

    d_state_default = DesktopAgentState(
        task=DesktopTask(objective="Open Calculator"),
        trajectory=LocalTrajectory(objective="Open Calculator", milestones=[]),
    )
    assert obs_mgr.determine_required_scope(d_state_default) == ObservationScope.UI_TREE

    assert "Move-Item -Force" in _CAPABILITY_GUIDE


def test_desktop_llm_logs_usage_and_handles_minimal_mock_response():
    fake_client = Mock()
    fake_resp = SimpleNamespace(
        model="zai.glm-5",
        id="resp-desk-1",
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content='{"milestone_satisfied": true, "evidence": "ok"}', reasoning_content=""))],
        usage=SimpleNamespace(
            prompt_tokens=1500,
            completion_tokens=45,
            total_tokens=1545,
            prompt_tokens_details=SimpleNamespace(cached_tokens=600),
            completion_tokens_details=SimpleNamespace(reasoning_tokens=0),
            model_dump=lambda: {"prompt_tokens": 1500, "completion_tokens": 45},
        ),
    )
    fake_client.chat.completions.create.return_value = fake_resp
    events = []

    with patch.object(DesktopLLMEngine, "get_client", return_value=fake_client), patch(
        "desktop_agent.llm.record_event",
        side_effect=lambda phase, event, **kw: events.append((phase, event, kw)),
    ):
        DesktopLLMEngine.call("Hello desktop")

    req = next(kw for _, ev, kw in events if ev == "request_started")
    rsp = next(kw for _, ev, kw in events if ev == "response_received")
    assert req["prompt_chars"] == len("Hello desktop")
    assert req["system_chars"] > 100
    assert rsp["response_model"] == "zai.glm-5"
    assert rsp["finish_reason"] == "stop"
    assert rsp["usage"]["prompt_tokens"] == 1500
    assert rsp["usage"]["cached_tokens"] == 600
    assert isinstance(rsp["duration_ms"], float)


def test_browser_recent_actions_trim_and_jpeg_capture_and_fresh_tab(tmp_path):
    # 1. recent_actions trims to last 4 and <=300 chars
    obs = BrowserObservation(url="https://example.com", page_capability=PageCapability.NORMAL_DOM)
    b_state = BrowserAgentState(
        task=BrowserTask(objective="Test trim"),
        current_observation=obs,
        action_history=[
            BrowserActionRecord(
                step_number=i,
                observation=obs,
                llm_intent=f"Eval {i}",
                tool_call=BrowserToolCall(tool_name="evaluate", arguments={"code": "1+1"}),
                tool_result=BrowserToolResult(success=True, output="X" * 1000),
            )
            for i in range(7)
        ],
    )
    payload = json.loads(BrowserContextManager.build_state_prompt(b_state, registry=None))
    assert len(payload["recent_actions"]) == 4
    assert len(payload["recent_actions"][0]["result"]) == 300
    assert payload["recent_actions"][0]["result"].endswith("...")

    # 2. ToolRuntime.capture uses JPEG when JPEG bytes returned and falls back cleanly on PNG bytes
    session = Mock()
    page = Mock()
    page.url = "https://example.com"
    page.evaluate.return_value = {"width": 1280, "height": 720, "x": 0, "y": 0}
    page.screenshot.return_value = b"\xff\xd8\xff\xe0fakejpeg"
    session.get_active_page.return_value = page
    runtime = ToolRuntime(session)
    runtime.directory = tmp_path
    shot = runtime.capture()
    page.screenshot.assert_called_once_with(
        type="jpeg", quality=75, scale="css", animations="disabled", timeout=5000
    )
    assert shot["artifact_path"].endswith(".jpg")
    assert runtime.pending_image.startswith("data:image/jpeg;base64,")

    # 3. Clean fresh tab only when owns_session=True, no retry_feedback, and active tab is non-blank
    fresh_session = Mock()
    fresh_session.get_pages.return_value = [SimpleNamespace(url="https://unsplash.com/photos/123")]
    fresh_session.get_active_page.return_value = SimpleNamespace(url="https://unsplash.com/photos/123")
    with patch("browser_agent.task_manager.BrowserSessionManager", return_value=fresh_session), patch(
        "browser_agent.task_manager.BrowserObservationManager"
    ), patch("browser_agent.task_manager.BrowserToolRegistry") as mock_reg, patch(
        "browser_agent.task_manager.BrowserExecutionController.run"
    ), patch("browser_agent.task_manager.trace_run"):
        mock_reg.return_value.describe_compact.return_value = ""
        mock_reg.return_value.runtime.directory = tmp_path
        mock_reg.return_value.runtime.artifacts = []
        BrowserTaskManager.run(BrowserTask(objective="New task"), session_manager=None)
    fresh_session.new_tab.assert_called_once()

    # Retries keep inspecting the current active tab instead of opening another blank tab
    retry_session = Mock()
    retry_session.get_pages.return_value = [SimpleNamespace(url="https://unsplash.com/photos/123")]
    retry_session.get_active_page.return_value = SimpleNamespace(url="https://unsplash.com/photos/123")
    with patch("browser_agent.task_manager.BrowserSessionManager", return_value=retry_session), patch(
        "browser_agent.task_manager.BrowserObservationManager"
    ), patch("browser_agent.task_manager.BrowserToolRegistry") as mock_reg, patch(
        "browser_agent.task_manager.BrowserExecutionController.run"
    ), patch("browser_agent.task_manager.trace_run"):
        mock_reg.return_value.describe_compact.return_value = ""
        mock_reg.return_value.runtime.directory = tmp_path
        mock_reg.return_value.runtime.artifacts = []
        BrowserTaskManager.run(
            BrowserTask(
                objective="Retry task",
                instructions=["CORRECTION FROM PREVIOUS ATTEMPT: click download"],
            ),
            session_manager=None,
        )
    retry_session.new_tab.assert_not_called()


def test_benchmark_suite_spec_and_metric_extraction(tmp_path):
    assert len(BENCHMARK_TASKS) == 12
    assert sorted(BENCHMARK_TASKS) == list(range(1, 13))
    slugs = [spec.slug for spec in BENCHMARK_TASKS.values()]
    assert len(set(slugs)) == 12

    b_trace = tmp_path / "browser.jsonl"
    b_trace.write_text(
        "\n".join([
            json.dumps({"phase": "LLM", "event": "request_started", "data": {"prompt_chars": 12000}}),
            json.dumps({"phase": "LLM", "event": "response_received", "data": {"usage": {"prompt_tokens": 3000, "cached_tokens": 600, "completion_tokens": 120, "reasoning_tokens": 0}}}),
            json.dumps({"phase": "TOOL", "event": "tool_call_completed", "data": {"tool_name": "download_url", "success": True}}),
        ]) + "\n",
        encoding="utf-8",
    )
    d_trace = tmp_path / "desktop.jsonl"
    d_trace.write_text(
        "\n".join([
            json.dumps({"phase": "LLM", "event": "request_started", "data": {"prompt_chars": 4000, "system_chars": 1000}}),
            json.dumps({"phase": "LLM", "event": "response_received", "data": {"usage": {"prompt_tokens": 1000, "cached_tokens": 400, "completion_tokens": 80, "reasoning_tokens": 0}}}),
        ]) + "\n",
        encoding="utf-8",
    )
    m_trace = tmp_path / "main.jsonl"
    m_trace.write_text(
        "\n".join([
            json.dumps({"phase": "LLM", "event": "request_started", "data": {"total_prompt_chars": 2000}}),
            json.dumps({"phase": "LLM", "event": "response_received", "data": {"usage": {"prompt_tokens": 500, "cached_tokens": 0, "completion_tokens": 90}}}),
            json.dumps({"phase": "SCHEDULER", "event": "step_dispatched", "data": {"step_id": "s1", "task": {"attempt": 1}}}),
            json.dumps({"phase": "SCHEDULER", "event": "step_dispatched", "data": {"step_id": "s1", "task": {"attempt": 2}}}),
            json.dumps({"phase": "PLANNING", "event": "replanned", "data": {"reason": "retry"}}),
            json.dumps({"phase": "WORKER", "event": "worker_report_extracted", "data": {"agent_type": "BROWSER", "trace_path": str(b_trace)}}),
            json.dumps({"phase": "WORKER", "event": "worker_report_extracted", "data": {"agent_type": "DESKTOP", "trace_path": str(d_trace)}}),
        ]) + "\n",
        encoding="utf-8",
    )

    fake_result = SimpleNamespace(
        status=SimpleNamespace(value="COMPLETED"),
        steps_completed=2,
        steps_total=2,
        steps_failed=0,
        trace_path=str(m_trace),
        trace_html_path=None,
        errors=[],
    )
    metrics = extract_run_metrics(BENCHMARK_TASKS[2], fake_result, 42.5)
    assert metrics["success"] is True
    assert metrics["wall_time_s"] == 42.5
    assert metrics["llm_calls"] == 3
    assert metrics["prompt_tokens"] == 4500
    assert metrics["cached_tokens"] == 1000
    assert metrics["completion_tokens"] == 290
    assert metrics["cache_hit_pct"] == 22.2
    assert metrics["retries"] == 1
    assert metrics["replans"] == 1

    md = format_markdown_report([metrics])
    assert "tourist_images" in md
    assert "`COMPLETED`" in md


def test_desktop_tracer_preserves_token_counts_and_benchmark_tolerates_redacted(tmp_path):
    from desktop_agent.tracer import _safe_value

    cleaned = _safe_value({
        "usage": {
            "prompt_tokens": 1200,
            "cached_tokens": 400,
            "completion_tokens": 55,
            "reasoning_tokens": 0,
            "total_tokens": 1255,
        },
        "api_token": "top-secret",
    })
    assert cleaned["usage"]["prompt_tokens"] == 1200
    assert cleaned["usage"]["cached_tokens"] == 400
    assert cleaned["api_token"] == "<redacted>"

    redacted_trace = tmp_path / "desk_redacted.jsonl"
    redacted_trace.write_text(
        json.dumps({
            "phase": "LLM",
            "event": "response_received",
            "data": {"usage": {"prompt_tokens": "<redacted>", "cached_tokens": "<redacted>"}},
        }) + "\n",
        encoding="utf-8",
    )
    m_trace = tmp_path / "main_redacted.jsonl"
    m_trace.write_text(
        json.dumps({
            "phase": "WORKER",
            "event": "worker_report_extracted",
            "data": {"agent_type": "DESKTOP", "trace_path": str(redacted_trace)},
        }) + "\n",
        encoding="utf-8",
    )
    res = SimpleNamespace(
        status=SimpleNamespace(value="COMPLETED"),
        steps_completed=1,
        steps_total=1,
        steps_failed=0,
        trace_path=str(m_trace),
        trace_html_path=None,
        errors=[],
    )
    metrics = extract_run_metrics(BENCHMARK_TASKS[1], res, 10.0)
    assert metrics["prompt_tokens"] == 0
    assert metrics["success"] is True


def test_task1_speedups_env_path_resolution_skip_scan_and_atomic_guide(tmp_path, monkeypatch):
    from desktop_agent.tools.system import SystemTools
    from desktop_agent.agent import DesktopAgent
    from desktop_agent.models import OutcomeEvaluation

    # 1. SystemTools read_file/write_file expands $HOME, $env:VAR, %VAR%
    monkeypatch.setenv("ATLAS_TEST_DIR", str(tmp_path))
    tools = SystemTools()
    assert tools.write_file("$env:ATLAS_TEST_DIR/sub/info.txt", "ok-env") is True
    assert tools.read_file("%ATLAS_TEST_DIR%/sub/info.txt") == "ok-env"
    assert tools.read_file("$env:atlas_test_dir/sub/info.txt") == "ok-env"

    # 2. Capability guide keeps write + verify atomic in ONE DESKTOP step
    assert "ONE DESKTOP step" in _CAPABILITY_GUIDE
    assert "resolved full Windows paths" in _CAPABILITY_GUIDE

    # 3. TaskManager skips MilestoneEvaluator.scan_and_skip_satisfied_milestones on WINDOW_LIST (requires_gui=False)
    trajectory = LocalTrajectory(
        objective="PowerShell task",
        milestones=[Milestone(description="Run script", completion_condition="Done", requires_action=False)],
    )
    obs = DesktopObservation(scope=ObservationScope.WINDOW_LIST)
    with patch("desktop_agent.agent.LocalPlanner.create_trajectory", return_value=trajectory), patch(
        "desktop_agent.agent.ObservationManager.acquire", return_value=obs
    ), patch(
        "desktop_agent.agent.MilestoneEvaluator.scan_and_skip_satisfied_milestones"
    ) as mock_scan, patch(
        "desktop_agent.agent.ExecutionController.run"
    ), patch(
        "desktop_agent.agent.VerificationManager.verify",
        return_value=OutcomeEvaluation(objective_achieved=True, evidence=[], unmet_conditions=[]),
    ):
        DesktopAgent.execute_task("Create file", context={"requires_gui": False})
    mock_scan.assert_not_called()

    # 4. DesktopLLMEngine respects DESKTOP_EXECUTION_MODELS and passes temperature=0.0, max_tokens
    monkeypatch.setenv("DESKTOP_EXECUTION_MODELS", "openai/zai.glm-4.7-flash")
    fake_client = Mock()
    fake_client.chat.completions.create.return_value = SimpleNamespace(
        model="zai.glm-4.7-flash",
        id="id1",
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="{}"))],
    )
    with patch.object(DesktopLLMEngine, "get_client", return_value=fake_client), patch(
        "desktop_agent.llm.record_event"
    ):
        DesktopLLMEngine.call("ping")
    kwargs = fake_client.chat.completions.create.call_args.kwargs
    assert kwargs["model"] == "zai.glm-4.7-flash"
    assert kwargs["temperature"] == 0.0
    assert kwargs["max_tokens"] == 2048
