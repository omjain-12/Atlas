import contextvars
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent import AgentState, AgentStatus, AgentType, MainAgent, TaskStep, TaskStepStatus
from agent.agent_state import WorkerReport
from agent.context import _CAPABILITY_GUIDE
from agent.execution import MainExecutionController
from agent.llm import MainLLMEngine
from agent.verification import MainVerifier
from agent.worker_adapter import WorkerAdapter
from browser_agent import execution as browser_execution
from browser_agent.context import ContextManager as BrowserContextManager
from browser_agent.execution import BrowserExecutionController
from browser_agent.llm import LLMEngine as BrowserLLMEngine
from browser_agent.message_manager import MessageManager
from browser_agent.models import (
    AgentStatus as BrowserAgentStatus,
    BrowserAgentState,
    BrowserObservation,
    BrowserTask,
    PageCapability,
)
from browser_agent.tools.content import CONTENT_JS
from browser_agent.tools.inspection_tools import InspectionTools
from browser_agent.tools.interaction_tools import InteractionTools
from browser_agent.tools.registry import BrowserToolRegistry
from browser_agent.verification import verify_completion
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
from desktop_agent.verifier import VerificationManager


def _make_browser_registry(tmp_path):
    page = Mock()
    page.url = "https://en.wikipedia.org/wiki/Python_(programming_language)"
    page.title.return_value = "Python"
    page.is_closed.return_value = False
    session = Mock()
    session.get_active_page.return_value = page
    session.get_pages.return_value = [page]
    registry = BrowserToolRegistry(session)
    registry.runtime.directory = tmp_path
    return registry, session, page


def test_evidence_ids_prefix_resolution_and_head_tail_previews(tmp_path):
    registry, _, _ = _make_browser_registry(tmp_path)
    runtime = registry.runtime

    # 3.1b: bind stores up to 16,000 chars per observation
    long_text = "HEAD-" + ("a" * 13000) + "-KEYFACT-" + ("b" * 3500)
    assert len(long_text) > 16000
    obs1 = BrowserObservation(
        url="https://example.com/page1",
        title="Page 1",
        page_text=long_text,
        page_capability=PageCapability.NORMAL_DOM,
    )
    runtime.bind(obs1)
    assert len(runtime.observations[obs1.observation_id]["page_text_preview"]) == 16000
    assert "-KEYFACT-" in runtime.observations[obs1.observation_id]["page_text_preview"]

    # 3.1c: _head_tail_preview retains head + tail beyond limit
    preview = BrowserContextManager._head_tail_preview(long_text, limit=6000, tail_chars=1500)
    assert len(preview) <= 6000
    assert preview.startswith("HEAD-")
    assert preview.endswith("b" * 100)
    tail_only_long = ("a" * 5200) + "-TAIL_KEY-" + ("b" * 800)
    preview_tail = BrowserContextManager._head_tail_preview(tail_only_long, limit=5000, tail_chars=1500)
    assert "..." in preview
    assert "-TAIL_KEY-" in preview_tail

    # 3.1c: resolve_evidence accepts full UUID and unique >=8-char prefix across evidence + observations
    ev_id = runtime.remember_evidence("extract_facts", {"fact": "Tail fact"})
    obs2 = BrowserObservation(
        url="https://example.com/page2",
        title="Page 2",
        page_text="Second page body",
        page_capability=PageCapability.NORMAL_DOM,
    )
    runtime.bind(obs2)

    assert runtime.resolve_evidence(ev_id)["fact"] == "Tail fact"
    assert runtime.resolve_evidence(ev_id[:8])["fact"] == "Tail fact"
    assert runtime.resolve_evidence(obs1.observation_id[:8])["url"] == "https://example.com/page1"
    # Too short (<8 chars) is rejected cleanly
    assert runtime.resolve_evidence(ev_id[:7]) is None

    # Build state prompt exposes full UUIDs in evidence_ids across distinct URLs
    b_state = BrowserAgentState(
        task=BrowserTask(objective="Inspect pages"),
        current_observation=obs2,
    )
    payload = json.loads(BrowserContextManager.build_state_prompt(b_state, registry=registry))
    assert "evidence_ids" in payload
    ids_by_id = payload["evidence_ids"]
    assert ev_id in ids_by_id
    assert obs1.observation_id in ids_by_id
    assert obs2.observation_id in ids_by_id
    assert "https://example.com/page1" in ids_by_id[obs1.observation_id]


def test_verify_completion_preserves_tail_up_to_16k():
    tail_marker = "FINAL_BIRTH_YEAR_1965"
    large_text = ("x" * 14500) + tail_marker + ("y" * 500)
    obs = BrowserObservation(url="https://example.com", title="Bio")
    state = BrowserAgentState(
        task=BrowserTask(objective="Find birth year"),
        current_observation=obs,
    )
    completion = {
        "answer": "Found 1965",
        "success": True,
        "evidence": [{"observation_id": "obs-1", "page_text_preview": large_text}],
    }
    captured = {}

    def fake_call(messages, **kwargs):
        captured["messages"] = messages
        return '{"verified": true, "reason": "Observed 1965"}'

    with patch("browser_agent.verification.LLMEngine.call", side_effect=fake_call):
        ok, _ = verify_completion(state, completion)

    assert ok is True
    assert tail_marker in captured["messages"][1]["content"]


def test_content_js_retains_infobox_and_read_page_section_jumps(tmp_path):
    # 3.2a: infobox/aside/sidebar must not be stripped
    assert "infobox" not in CONTENT_JS
    assert "aside" not in CONTENT_JS
    assert ".sidebar" not in CONTENT_JS
    assert ".navbox" in CONTENT_JS

    registry, _, _ = _make_browser_registry(tmp_path)
    full_text = ("Intro text " * 200) + "\n## Release History\nPython 3.0 arrived in 2008.\n" + ("Tail " * 100)
    tools = InspectionTools(registry.runtime)
    with patch("browser_agent.tools.inspection_tools.read_content", return_value={"text": full_text}):
        res = tools.read_page_content(scope="main", max_chars=200, section="Release History")

    assert res["matched_section"] == "Release History"
    assert res["start"] > 0
    assert "Release History" in res["text"]


def test_scroll_to_text_uses_fast_js_and_returns_clean_miss(tmp_path):
    registry, _, page = _make_browser_registry(tmp_path)
    tools = InteractionTools(registry.runtime)

    # 3.3: Fast JS path finds heading/text (returns truthy bool) and skips Playwright's slow get_by_text fallback
    page.evaluate.return_value = True
    found = tools.scroll_to_text("Features")
    assert found["visible"] is True
    assert found["scrolled"] is True
    page.get_by_text.assert_not_called()

    # 3.3: Missing text returns clean non-fatal dict instead of 10s SYSTEM_ERROR raise
    page.evaluate.return_value = False
    locator = Mock()
    locator.scroll_into_view_if_needed.side_effect = TimeoutError("Timeout 2500ms exceeded")
    page.get_by_text.return_value.locator.return_value.first = locator

    missed = tools.scroll_to_text("Nonexistent Section")
    assert missed["visible"] is False
    assert missed["scrolled"] is False
    assert "hint" in missed


def test_done_rejections_escalate_and_fail_even_with_switch_tab(tmp_path, monkeypatch):
    from browser_agent.models import TabRef

    registry, session, page = _make_browser_registry(tmp_path)
    page2 = Mock()
    page2.url = "https://example.com/other"
    page2.title.return_value = "Other"
    page2.is_closed.return_value = False
    session.get_pages.return_value = [page, page2]
    session.switch_tab.return_value = page2

    tabs = [
        TabRef(tab_id="tab-1", title="Python", url=page.url, active=True),
        TabRef(tab_id="tab-2", title="Other", url=page2.url, active=False),
    ]
    obs = BrowserObservation(
        url=page.url,
        title="Python",
        tabs=tabs,
        active_tab_id="tab-1",
        page_text="Summary",
        page_capability=PageCapability.NORMAL_DOM,
    )
    observer = Mock()
    observer.observe.return_value = obs
    registry.runtime.tabs["tab-1"] = page
    registry.runtime.tabs["tab-2"] = page2

    ev_id = registry.runtime.remember_evidence("obs", {"url": page.url, "page_text_preview": "Summary"})

    decisions = [
        {"actions": [{"name": "done", "parameters": {"answer": "Incomplete 1", "evidence_ids": [ev_id]}}]},
        {"actions": [{"name": "switch_tab", "parameters": {"tab_id": "tab-2"}}]},
        {"actions": [{"name": "done", "parameters": {"answer": "Incomplete 2", "evidence_ids": [ev_id]}}]},
        {"actions": [{"name": "done", "parameters": {"answer": "Incomplete 3", "evidence_ids": [ev_id]}}]},
        {"actions": [{"name": "done", "parameters": {"answer": "Incomplete 4", "evidence_ids": [ev_id]}}]},
    ]
    decision_iter = iter(decisions)
    monkeypatch.setattr(BrowserLLMEngine, "decide", lambda *a, **kw: BrowserLLMEngine.parse_response(json.dumps(next(decision_iter))))
    monkeypatch.setattr(browser_execution, "verify_completion", lambda *a, **kw: (False, "Missing required items"))

    recovery_spy = Mock(return_value="Try reading full table")
    monkeypatch.setattr(browser_execution.RecoveryManager, "attempt_recovery", recovery_spy)

    state = BrowserAgentState(task=BrowserTask(objective="Collect all rows"))
    BrowserExecutionController.run(state, observer, registry, MessageManager(state.task))

    assert state.status == BrowserAgentStatus.FAILED
    assert state.done_rejections == 4
    # Escalated at 2nd rejection even though switch_tab happened between rejection 1 and 2
    assert recovery_spy.call_count >= 1


def test_main_agent_grace_window_upstream_abort_and_contextvar_propagation():
    # 3.7b: Grace window when browser/GUI steps completed and only MAIN or non-GUI DESKTOP remains
    s_done = TaskStep(id="s1", description="Browse", agent_type=AgentType.BROWSER, status=TaskStepStatus.COMPLETED)
    s_main = TaskStep(id="s2", description="Synthesize", agent_type=AgentType.MAIN, status=TaskStepStatus.PENDING)
    s_desk_ps = TaskStep(id="s3", description="Save", agent_type=AgentType.DESKTOP, status=TaskStepStatus.PENDING, requires_gui=False)
    s_browser = TaskStep(id="s4", description="Another browse", agent_type=AgentType.BROWSER, status=TaskStepStatus.PENDING)

    state_grace = AgentState(max_time_seconds=120.0)
    state_grace.plan = [s_done, s_main, s_desk_ps]
    assert MainExecutionController._effective_max_time_seconds(state_grace, {}) == 210.0
    assert MainExecutionController._effective_max_time_seconds(state_grace, {"s1": object()}) == 120.0

    state_no_grace = AgentState(max_time_seconds=120.0)
    state_no_grace.plan = [s_done, s_browser]
    assert MainExecutionController._effective_max_time_seconds(state_no_grace, {}) == 120.0

    # 3.6c: INSUFFICIENT_UPSTREAM_DATA causes _execute_main_step to fail cleanly
    step_syn = TaskStep(
        id="s2",
        description="Synthesize URLs",
        agent_type=AgentType.MAIN,
        dependencies=["s1"],
        status=TaskStepStatus.RUNNING,
    )
    state_syn = AgentState()
    state_syn.task.objective = "Compile URLs"
    state_syn.plan = [s_done, step_syn]
    with patch(
        "agent.execution.MainLLMEngine.call",
        return_value=json.dumps({
            "content": "INSUFFICIENT_UPSTREAM_DATA: Missing URLs",
            "summary": "Insufficient data",
        }),
    ):
        report = MainExecutionController._execute_main_step(step_syn, step_syn.description, state_syn)
    assert report.status == "FAILED"
    assert any("INSUFFICIENT_UPSTREAM_DATA" in e for e in report.errors)

    # 3.7a: contextvars propagate into ThreadPoolExecutor step execution
    trace_tag = contextvars.ContextVar("trace_tag", default="")
    seen = {}

    class TagBrowserAgent:
        def execute_task(self, objective, **kwargs):
            seen["tag"] = trace_tag.get()
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary="Done",
                answer="Done",
                outcome=None,
                errors=[],
                execution_metadata=None,
                artifacts=[],
            )

    llm_responses = iter([
        json.dumps({
            "steps": [{
                "id": "s1",
                "description": "Open site",
                "agent_type": "BROWSER",
                "dependencies": [],
                "requires_gui": True,
            }]
        }),
        json.dumps({"step_succeeded": True, "summary": "Ok", "rejection_reason": "", "needs_replanning": False}),
        json.dumps({"objective_achieved": True, "answer": "Done", "evidence": ["Ok"], "unmet_conditions": []}),
    ])
    token = trace_tag.set("active-main-trace")
    try:
        with patch.object(MainLLMEngine, "call", side_effect=lambda *a, **kw: next(llm_responses)):
            res = MainAgent(browser_agent=TagBrowserAgent(), desktop_agent=None).run("Open site")
    finally:
        trace_tag.reset(token)

    assert res.status == AgentStatus.COMPLETED
    assert seen["tag"] == "active-main-trace"


def test_worker_handoff_verifier_preview_and_desktop_verifier(tmp_path):
    csv_file = tmp_path / "metrics.csv"
    csv_file.write_text("country,growth\nIndia,6.5%\nUS,2.8%\n", encoding="utf-8")

    # 3.6a + 3.6b: MAIN handoff receives distinct summary, evidence, and small CSV preview
    up_step = TaskStep(
        id="s1",
        description="Gather data",
        agent_type=AgentType.BROWSER,
        status=TaskStepStatus.COMPLETED,
        result_summary="Collected India & US GDP growth",
        answer="Final extracted numbers",
        produced_artifacts={"metrics.csv": str(csv_file)},
        worker_report=WorkerReport(
            status="COMPLETED",
            summary="Collected India & US GDP growth",
            answer="Final extracted numbers",
            evidence=["IMF page showed India 6.5%", "US 2.8%"],
            artifacts={"metrics.csv": str(csv_file)},
        ),
    )
    main_step = TaskStep(
        id="s2",
        description="Write executive brief",
        agent_type=AgentType.MAIN,
        dependencies=["s1"],
    )
    state = AgentState()
    state.task.objective = f"Summarize into report using {csv_file}"
    state.plan = [up_step, main_step]
    state.artifact_registry["metrics"] = str(csv_file)

    handoff = WorkerAdapter._build_upstream_handoff(main_step, state)
    assert "Collected India & US GDP growth" in handoff
    assert "[Evidence]" in handoff
    assert "IMF page showed India 6.5%" in handoff
    assert "[File metrics.csv]" in handoff
    assert "country,growth" in handoff

    # 3.6a retry: DESKTOP retry gets Test-Path hint in build_task_kwargs
    desk_retry = TaskStep(
        id="s3",
        description="Move downloaded file",
        agent_type=AgentType.DESKTOP,
        dependencies=["s1"],
        retry_count=1,
        retry_feedback=["Missing destination file"],
    )
    state.plan.append(desk_retry)
    fake_desktop = SimpleNamespace(execute_task=lambda objective, instructions=None, constraints=None, expected_outcome=None, context=None, budget=None: None)
    desk_kwargs = WorkerAdapter.build_task_kwargs(desk_retry, desk_retry.description, state, fake_desktop)
    assert any("Test-Path" in line for line in desk_kwargs["instructions"])

    # 3.7c: MainVerifier._verify_files_on_disk includes content_preview for small text artifacts
    disk_facts = MainVerifier._verify_files_on_disk(state)
    assert disk_facts["metrics"]["exists"] is True
    assert "India,6.5%" in disk_facts["metrics"]["content_preview"]

    # 3.8 + P8: Desktop verifier ignores upstream "write" text & allows read-only verify goals
    obs = DesktopObservation(scope=ObservationScope.WINDOW_LIST, focused_window="PowerShell")
    m = Milestone(description="Read report", completion_condition="File contents read")
    d_state = DesktopAgentState(
        task=DesktopTask(
            objective="Verify report.txt exists on Desktop and read its contents",
            instructions=[
                'Upstream task data: {"note": "previous step will write file"}',
                "CORRECTION FROM PREVIOUS ATTEMPT: ensure read_file is used",
            ],
            context={"requires_gui": False},
        ),
        trajectory=LocalTrajectory(
            objective="Verify report.txt",
            milestones=[m],
        ),
        current_observation=obs,
        action_history=[
            DesktopActionRecord(
                step_number=1,
                milestone_id=m.milestone_id,
                llm_intent="Read report file",
                observation=obs,
                tool_call=DesktopToolCall(tool_name="read_file", arguments={"path": str(csv_file)}),
                tool_result=DesktopToolResult(success=True, output="country,growth"),
            )
        ],
    )
    req_ids = VerificationManager.required_action_ids(d_state)
    assert req_ids is None

    # Draft-only Gmail guidance stays non-blocking
    assert "requires_human_approval=false" in _CAPABILITY_GUIDE
