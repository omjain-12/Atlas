import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from browser_agent import (
    BrowserAgent,
    BrowserSessionManager,
    BrowserTask,
    TaskBudget,
    execution,
)
from browser_agent.adapters import (
    AceEditorAdapter,
    AdapterRegistry,
    GoogleDocsAdapter,
    GoogleSheetsAdapter,
    GoogleSlidesAdapter,
    MonacoAdapter,
)
from browser_agent.classifier import classify_page
from browser_agent.context import ContextManager
from browser_agent.execution import BrowserExecutionController
from browser_agent.llm import LLMEngine
from browser_agent.loop_guard import LoopGuard
from browser_agent.message_manager import MessageManager
from browser_agent.models import (
    AccessibilityNode,
    AgentStatus,
    BrowserAgentState,
    BrowserObservation,
    EditorSignal,
    ElementNode,
    FrameRef,
    PageCapability,
    TaskStatus,
    ToolCall,
    VerificationLevel,
)
from browser_agent.observation import BrowserObservationManager
from browser_agent.recovery import RecoveryManager
from browser_agent.result import ResultManager
from browser_agent.tools.base import ToolRuntime
from browser_agent.tools.registry import BrowserToolRegistry


def _patch_runtime_dir(monkeypatch, tmp_path):
    original = ToolRuntime.__init__

    def initialize(self, session):
        original(self, session)
        self.directory = tmp_path

    monkeypatch.setattr(ToolRuntime, "__init__", initialize)


@pytest.fixture
def mock_registry(tmp_path, monkeypatch):
    _patch_runtime_dir(monkeypatch, tmp_path)
    page = Mock()
    page.url = "https://example.com"
    page.title.return_value = "Example"
    page.is_closed.return_value = False
    session = Mock()
    session.get_active_page.return_value = page
    session.get_pages.return_value = [page]
    return BrowserToolRegistry(session)


@pytest.fixture(scope="module")
def browser_session():
    session = BrowserSessionManager(headless=True)
    try:
        yield session
    finally:
        session.stop()


def test_no_runtime_dependency_on_browser_use():
    root = Path(__file__).resolve().parents[2] / "browser_agent"
    for py_file in root.rglob("*.py"):
        if "tests" in py_file.parts:
            continue
        text = py_file.read_text(encoding="utf-8")
        assert "browser_use" not in text
        assert "browser-use-main" not in text


def test_domain_filtering_respects_domains_and_capabilities(mock_registry):
    from browser_agent.tools.base import action

    @action(domains=("docs.example.com",))
    def scoped_tool():
        return {"ok": True}

    mock_registry._register("scoped_tool", scoped_tool, scoped_tool.tool_options)
    assert "scoped_tool" not in {d["name"] for d in mock_registry.describe()}
    blocked = mock_registry.execute(ToolCall(tool_name="scoped_tool", arguments={}))
    assert not blocked.success

    mock_registry.session.get_active_page().url = "https://docs.example.com/1"
    assert "scoped_tool" in {d["name"] for d in mock_registry.describe()}
    allowed = mock_registry.execute(ToolCall(tool_name="scoped_tool", arguments={}))
    assert allowed.success


def test_classifier_covers_all_capability_classes():
    cap, _, _ = classify_page(
        EditorSignal(editor_markers=["ace"]), [], [], "", {"width": 1280, "height": 800}, []
    )
    assert cap == PageCapability.CODE_EDITOR

    cap, _, _ = classify_page(
        EditorSignal(editor_markers=["google_docs"]), [], [], "", {"width": 1280, "height": 800}, []
    )
    assert cap == PageCapability.RICH_DOCUMENT_EDITOR

    cap, _, _ = classify_page(
        EditorSignal(large_canvas_count=1, canvas_count=1),
        [],
        [],
        "",
        {"width": 1280, "height": 800},
        [],
    )
    assert cap == PageCapability.CANVAS_APPLICATION

    cap, _, _ = classify_page(
        EditorSignal(virtualized_markers=["aria_grid"]),
        [],
        [],
        "",
        {"width": 1280, "height": 800},
        [],
    )
    assert cap == PageCapability.VIRTUALIZED_APPLICATION

    cap, _, _ = classify_page(
        EditorSignal(),
        [],
        [FrameRef(frame_id="frame-1", has_editable=True, interactive_count=2)],
        "",
        {"width": 1280, "height": 800},
        [],
    )
    assert cap == PageCapability.IFRAME_APPLICATION

    ax_nodes = [
        AccessibilityNode(node_id=str(i), role="button", name=f"Btn {i}")
        for i in range(6)
    ]
    cap, _, _ = classify_page(
        EditorSignal(), [], [], "", {"width": 1280, "height": 800}, ax_nodes
    )
    assert cap == PageCapability.ACCESSIBILITY_RICH_APPLICATION

    dom = [ElementNode(element_ref=0, tag_name="button", text="Submit")]
    cap, _, _ = classify_page(
        EditorSignal(), dom, [], "Hello world", {"width": 1280, "height": 800}, []
    )
    assert cap == PageCapability.NORMAL_DOM

    cap, _, _ = classify_page(
        EditorSignal(has_visual_content=True),
        [],
        [],
        "",
        {"width": 1280, "height": 800},
        [],
    )
    assert cap == PageCapability.VISUAL_ONLY


def test_context_trims_history_before_observation_and_marks_truncation(mock_registry):
    elements = [
        ElementNode(
            element_ref=i,
            tag_name="button",
            text="X" * 100,
            label="L" * 100,
            href=f"https://example.com/{i}/" + ("p" * 100),
        )
        for i in range(300)
    ]
    obs = BrowserObservation(
        url="https://example.com",
        dom_elements=elements,
        total_interactive_elements=300,
        included_interactive_elements=300,
        page_text="A" * 5000,
    )
    state = BrowserAgentState(
        task=BrowserTask(objective="Inspect large page"),
        current_observation=obs,
    )
    serialized = ContextManager.build(state, mock_registry)
    parsed = json.loads(serialized)
    assert len(serialized) <= ContextManager.MAX_STATE_CHARS
    assert parsed["browser_state"]["observation_truncated"] is True


def test_stale_screenshot_rejected_for_coordinate_tools(mock_registry):
    page = mock_registry.session.get_active_page()
    page.evaluate.return_value = {"width": 1280, "height": 800, "x": 0, "y": 0}
    page.screenshot.return_value = b"pngbytes"
    shot = mock_registry.execute(ToolCall(tool_name="screenshot", arguments={}))
    assert shot.success
    shot_id = shot.output["screenshot_id"]

    # Changed scroll position invalidates screenshot
    page.evaluate.return_value = {"width": 1280, "height": 800, "x": 0, "y": 300}
    for tool_name, args in (
        ("click", {"x": 100, "y": 100, "screenshot_id": shot_id}),
        ("double_click", {"x": 100, "y": 100, "screenshot_id": shot_id}),
        ("right_click", {"x": 100, "y": 100, "screenshot_id": shot_id}),
        ("move_pointer", {"x": 100, "y": 100, "screenshot_id": shot_id}),
        (
            "drag",
            {
                "start_x": 10,
                "start_y": 10,
                "end_x": 100,
                "end_y": 100,
                "screenshot_id": shot_id,
            },
        ),
    ):
        res = mock_registry.execute(ToolCall(tool_name=tool_name, arguments=args))
        assert not res.success
        assert "expired" in res.error.message.lower() or "changed" in res.error.message.lower()
        page.mouse.click.assert_not_called()
        page.mouse.move.assert_not_called()


def test_screenshot_expiry_and_url_change_rejected(mock_registry):
    page = mock_registry.session.get_active_page()
    page.evaluate.return_value = {"width": 1280, "height": 800, "x": 0, "y": 0}
    page.screenshot.return_value = b"pngbytes"
    shot = mock_registry.execute(ToolCall(tool_name="screenshot", arguments={})).output
    shot_id = shot["screenshot_id"]

    # Force expiry
    mock_registry.runtime.screenshots[shot_id]["expires_monotonic"] = time.monotonic() - 1
    expired = mock_registry.execute(
        ToolCall(tool_name="click", arguments={"x": 20, "y": 20, "screenshot_id": shot_id})
    )
    assert not expired.success

    # Fresh screenshot rejected on URL change
    shot2 = mock_registry.execute(ToolCall(tool_name="screenshot", arguments={})).output
    page.url = "https://example.com/other"
    changed = mock_registry.execute(
        ToolCall(
            tool_name="move_pointer",
            arguments={"x": 20, "y": 20, "screenshot_id": shot2["screenshot_id"]},
        )
    )
    assert not changed.success


def test_structured_run_directory_and_artifact_safety(mock_registry):
    res = mock_registry.execute(
        ToolCall(
            tool_name="write_file",
            arguments={"file_name": "notes.md", "content": "Deep learning"},
        )
    )
    assert res.success
    assert (mock_registry.runtime.artifacts_dir / "notes.md").is_file()
    read_back = mock_registry.execute(
        ToolCall(tool_name="read_file", arguments={"file_name": "notes.md"})
    )
    assert read_back.success
    assert read_back.output["text"] == "Deep learning"

    escape = mock_registry.execute(
        ToolCall(
            tool_name="write_file",
            arguments={"file_name": "../../escape.txt", "content": "bad"},
        )
    )
    assert not escape.success


def test_live_dom_iframe_accessibility_canvas_and_editors(browser_session, tmp_path, monkeypatch):
    _patch_runtime_dir(monkeypatch, tmp_path)
    page = browser_session.get_active_page()
    registry = BrowserToolRegistry(browser_session)
    observer = BrowserObservationManager(browser_session, task_id="live-matrix")

    # 1. Normal DOM + forms + upload + scroll + double/right click + wait_for
    page.set_content("""
        <main>
            <h1>Atlas Test</h1>
            <input id="name" aria-label="Full Name" />
            <input id="pwd" type="password" value="secret123" aria-label="Password" />
            <select id="sel" aria-label="Choice">
                <option value="a">Alpha</option>
                <option value="b">Beta</option>
            </select>
            <input id="up" type="file" />
            <div id="box" style="width:120px;height:40px;background:#ccc;" ondblclick="this.dataset.dbl='1'" oncontextmenu="event.preventDefault(); this.dataset.ctx='1'">Target</div>
            <div style="height:1800px;"></div>
            <button id="bottom-btn" style="margin-top:20px;">Bottom Button</button>
        </main>
    """)
    page.evaluate("document.getElementById('pwd').focus()")
    obs = observer.observe()
    registry.bind(obs)
    assert obs.page_capability == PageCapability.NORMAL_DOM
    assert obs.screenshot_ref is None
    assert obs.focused_element is not None
    assert obs.focused_element.value_preview == "[REDACTED]"

    name_ref = next(e.element_ref for e in obs.dom_elements if e.attributes.get("id") == "name")
    sel_ref = next(e.element_ref for e in obs.dom_elements if e.attributes.get("id") == "sel")
    up_ref = next(e.element_ref for e in obs.dom_elements if e.attributes.get("id") == "up")

    inp = registry.execute(
        ToolCall(
            tool_name="input",
            arguments={"element_ref": name_ref, "observation_id": obs.observation_id, "text": "Ada"},
        )
    )
    assert inp.success and inp.output["verified"] is True
    assert inp.verification_level == VerificationLevel.VERIFIED

    dd = registry.execute(
        ToolCall(
            tool_name="select_dropdown",
            arguments={"element_ref": sel_ref, "observation_id": obs.observation_id, "option_text": "Beta"},
        )
    )
    assert dd.success and dd.output["selected_values"] == ["b"]

    registry.execute(
        ToolCall(tool_name="write_file", arguments={"file_name": "sample.txt", "content": "ok"})
    )
    up = registry.execute(
        ToolCall(
            tool_name="upload_file",
            arguments={"element_ref": up_ref, "observation_id": obs.observation_id, "file_name": "sample.txt"},
        )
    )
    assert up.success and up.output["files"] == ["sample.txt"]

    # Accessibility & frames & editor inspection + scroll_to_element
    bottom_ref = next(
        e.element_ref for e in obs.dom_elements if e.attributes.get("id") == "bottom-btn"
    )
    scrolled = registry.execute(
        ToolCall(
            tool_name="scroll_to_element",
            arguments={"element_ref": bottom_ref, "observation_id": obs.observation_id},
        )
    )
    assert scrolled.success and scrolled.output["scrolled"] is True

    ax = registry.execute(ToolCall(tool_name="inspect_accessibility", arguments={"max_nodes": 30}))
    assert ax.success and ax.output["included_nodes"] > 0

    frames = registry.execute(ToolCall(tool_name="inspect_frames", arguments={}))
    assert frames.success and frames.output["total_frames"] >= 1

    # 2. Same-origin iframe application
    page.set_content("""
        <iframe id="app" srcdoc='
            <html><body>
                <button id="inside-btn">Inside</button>
                <div id="inside-ed" contenteditable="true">Init</div>
                <script>
                    document.getElementById("inside-btn").addEventListener("click", function() {
                        this.textContent = "Clicked";
                    });
                </script>
            </body></html>
        '></iframe>
    """)
    page.wait_for_timeout(150)
    obs_iframe = observer.observe()
    registry.bind(obs_iframe)
    assert obs_iframe.page_capability == PageCapability.IFRAME_APPLICATION
    inside_btn = next(
        e.element_ref for e in obs_iframe.dom_elements if e.frame_id != "main" and e.tag_name == "button"
    )
    clicked = registry.execute(
        ToolCall(
            tool_name="click",
            arguments={"element_ref": inside_btn, "observation_id": obs_iframe.observation_id},
        )
    )
    assert clicked.success
    assert "Clicked" in page.frames[1].locator("#inside-btn").inner_text()

    # 3. Canvas application + screenshot + coordinate mouse + drag
    page.set_content("""
        <canvas id="board" width="900" height="600" style="border:1px solid #000"></canvas>
        <script>
            const c = document.getElementById('board');
            window.__events = [];
            c.addEventListener('click', e => window.__events.push('click:' + e.offsetX + ',' + e.offsetY));
            c.addEventListener('dblclick', () => window.__events.push('dblclick'));
            c.addEventListener('contextmenu', e => { e.preventDefault(); window.__events.push('right'); });
            c.addEventListener('mouseup', () => window.__events.push('mouseup'));
        </script>
    """)
    obs_canvas = observer.observe()
    registry.bind(obs_canvas)
    assert obs_canvas.page_capability == PageCapability.CANVAS_APPLICATION

    shot = registry.execute(ToolCall(tool_name="screenshot", arguments={})).output
    shot_id = shot["screenshot_id"]
    assert Path(shot["artifact_path"]).is_file()
    assert registry.execute(
        ToolCall(tool_name="move_pointer", arguments={"x": 90, "y": 90, "screenshot_id": shot_id})
    ).success
    assert registry.execute(
        ToolCall(tool_name="click", arguments={"x": 120, "y": 140, "screenshot_id": shot_id})
    ).success
    assert registry.execute(
        ToolCall(tool_name="double_click", arguments={"x": 120, "y": 140, "screenshot_id": shot_id})
    ).success
    assert registry.execute(
        ToolCall(tool_name="right_click", arguments={"x": 120, "y": 140, "screenshot_id": shot_id})
    ).success
    assert registry.execute(
        ToolCall(
            tool_name="drag",
            arguments={"start_x": 50, "start_y": 50, "end_x": 200, "end_y": 200, "screenshot_id": shot_id},
        )
    ).success
    events = page.evaluate("window.__events")
    assert "dblclick" in events and "right" in events and "mouseup" in events

    # 4. CodeMirror & Ace & Monaco adapters
    page.set_content("""
        <div class="cm-editor">
            <div class="cm-content" contenteditable="true"><div class="cm-line">print(1)</div></div>
        </div>
    """)
    obs_cm = observer.observe()
    registry.bind(obs_cm)
    assert obs_cm.page_capability == PageCapability.CODE_EDITOR
    assert obs_cm.editor_signals.active_adapter == "codemirror"
    fa = registry.execute(ToolCall(tool_name="focus_active", arguments={"focus_editor": True}))
    assert fa.success and fa.output["focus_result"]["focused"] is True
    assert registry.execute(ToolCall(tool_name="send_keys", arguments={"keys": "End"})).success
    ins = registry.execute(ToolCall(tool_name="insert_text", arguments={"text": " + 2"}))
    assert ins.success and ins.output["verified"] is True
    cm_text = registry.execute(ToolCall(tool_name="read_page_content", arguments={})).output["text"]
    assert "print(1)" in cm_text and "+ 2" in cm_text

    page.set_content("""
        <div class="ace_editor"><textarea class="ace_text-input"></textarea><div class="ace_line">x = 42</div></div>
    """)
    assert isinstance(AdapterRegistry.match(page), AceEditorAdapter)
    assert registry.execute(ToolCall(tool_name="inspect_editor", arguments={})).output["adapter"]["adapter"] == "ace"

    page.set_content("""
        <div class="monaco-editor"><textarea class="inputarea"></textarea><div class="view-line">let y = 7;</div></div>
    """)
    assert isinstance(AdapterRegistry.match(page), MonacoAdapter)

    # 5. Virtualized list/grid
    page.set_content("""
        <div role="grid" aria-rowcount="5000" aria-colcount="10">
            <div role="row"><div role="gridcell">A1</div></div>
        </div>
    """)
    obs_virt = observer.observe()
    assert obs_virt.page_capability == PageCapability.VIRTUALIZED_APPLICATION

    # 6. Accessibility-rich shadow DOM (sparse light DOM, rich AX tree)
    page.set_content("""
        <div id="host"></div>
        <script>
            const shadow = document.getElementById('host').attachShadow({mode: 'open'});
            shadow.innerHTML = ['One', 'Two', 'Three', 'Four', 'Five']
                .map(n => `<button>${n}</button>`).join('');
        </script>
    """)
    obs_ax = observer.observe()
    assert obs_ax.page_capability == PageCapability.ACCESSIBILITY_RICH_APPLICATION
    assert len(obs_ax.accessibility_nodes) >= 5


def test_tab_protection_and_stable_ids(browser_session, tmp_path, monkeypatch):
    _patch_runtime_dir(monkeypatch, tmp_path)
    registry = BrowserToolRegistry(browser_session)
    tabs1 = registry.execute(ToolCall(tool_name="list_tabs", arguments={})).output["tabs"]
    first_id = tabs1[0]["tab_id"]

    # Cannot close the last remaining tab
    last_close = registry.execute(ToolCall(tool_name="close_tab", arguments={"tab_id": first_id}))
    assert not last_close.success

    # Mark protected after authoring; open a second tab and close protected only with force=True
    registry.runtime.mark_protected_tab()
    extra = browser_session.get_active_page().context.new_page()
    try:
        protected_try = registry.execute(ToolCall(tool_name="close_tab", arguments={"tab_id": first_id}))
        assert not protected_try.success
        tabs2 = registry.execute(ToolCall(tool_name="list_tabs", arguments={})).output["tabs"]
        extra_id = next(t["tab_id"] for t in tabs2 if t["tab_id"] != first_id)
        assert registry.execute(ToolCall(tool_name="close_tab", arguments={"tab_id": extra_id})).success
    finally:
        if not extra.is_closed():
            extra.close()


def test_execution_recovery_vision_escalation_and_human_handoff(tmp_path, monkeypatch):
    _patch_runtime_dir(monkeypatch, tmp_path)

    page = Mock()
    page.url = "https://canvas.example.com"
    page.title.return_value = "Canvas App"
    page.is_closed.return_value = False
    page.evaluate.return_value = {"width": 1280, "height": 800, "x": 0, "y": 0}
    page.screenshot.return_value = b"png-bytes"
    session = Mock()
    session.get_active_page.return_value = page
    session.get_pages.return_value = [page]

    registry = BrowserToolRegistry(session)
    observer = Mock()
    observer.observe.side_effect = [
        BrowserObservation(
            url=page.url,
            page_capability=PageCapability.CANVAS_APPLICATION,
            editor_signals=EditorSignal(canvas_count=1, large_canvas_count=1),
        ),
        BrowserObservation(
            url=page.url,
            page_capability=PageCapability.CANVAS_APPLICATION,
            editor_signals=EditorSignal(canvas_count=1, large_canvas_count=1),
        ),
    ]

    captured_models = []

    def decide(messages, model_name=None):
        captured_models.append((model_name, isinstance(messages[-1]["content"], list)))
        if len(captured_models) == 1:
            return LLMEngine.parse_response(
                json.dumps(
                    {
                        "memory": "Canvas requires visual click",
                        "actions": [{"name": "inspect_frames", "parameters": {}}],
                    }
                )
            )
        return LLMEngine.parse_response(
            json.dumps(
                {
                    "needs_human": True,
                    "human_reason": "Please solve the CAPTCHA on the canvas.",
                }
            )
        )

    monkeypatch.setenv("ATLAS_VISION_MODEL", "vision-test-model")
    monkeypatch.setattr(LLMEngine, "decide", decide)

    state = BrowserAgentState(
        task=BrowserTask(objective="Complete canvas step", budget=TaskBudget(max_actions=10))
    )
    BrowserExecutionController.run(state, observer, registry, MessageManager(state.task))

    assert state.status == AgentStatus.WAITING_FOR_HUMAN
    assert captured_models[0] == ("vision-test-model", True)
    assert state.memory_notes == ["Canvas requires visual click"]
    assert state.human_intervention.context["screenshot_id"].startswith("shot-")
    assert (tmp_path / "observations.jsonl").is_file()
    assert (tmp_path / "actions.jsonl").is_file()

    result = ResultManager.build(state)
    assert result.status == TaskStatus.WAITING_FOR_HUMAN
    assert result.execution_metadata.human_interventions == 1


def test_google_adapters_match_only_expected_surface():
    docs_page = Mock()
    docs_page.url = "https://docs.google.com/document/d/abc123/edit"
    docs_page.evaluate.return_value = True
    assert GoogleDocsAdapter().matches(docs_page)

    login_page = Mock()
    login_page.url = "https://accounts.google.com/v3/signin"
    assert not GoogleDocsAdapter().matches(login_page)

    sheets_page = Mock()
    sheets_page.url = "https://docs.google.com/spreadsheets/d/xyz/edit"
    sheets_page.evaluate.return_value = True
    assert GoogleSheetsAdapter().matches(sheets_page)

    slides_page = Mock()
    slides_page.url = "https://docs.google.com/presentation/d/pqr/edit"
    slides_page.evaluate.return_value = True
    assert GoogleSlidesAdapter().matches(slides_page)


def test_loop_guard_and_recovery_escalation():
    obs = BrowserObservation(url="https://example.com", page_capability=PageCapability.NORMAL_DOM)
    state = BrowserAgentState(task=BrowserTask(objective="Click button"))
    state.current_observation = obs
    assert RecoveryManager.attempt_recovery(state, "Loop detected") is True
    assert "inspect_accessibility" in state.last_loop_warning

    rec = SimpleNamespace(
        tool_call=ToolCall(tool_name="click", arguments={"element_ref": 1, "observation_id": "o1"}),
        tool_result=SimpleNamespace(success=False),
        page_fingerprint="fp1",
    )
    msg = LoopGuard.detect_loop([rec, rec, rec], obs)
    assert msg is not None


def test_task_manager_writes_result_json_and_preserves_cdp_chrome(tmp_path, monkeypatch):
    from browser_agent import task_manager
    from browser_agent.llm import LLMEngine

    _patch_runtime_dir(monkeypatch, tmp_path)

    page = Mock()
    page.url = "https://example.com"
    page.title.return_value = "Example Domain"
    page.is_closed.return_value = False
    page.viewport_size = {"width": 1280, "height": 800}
    page.evaluate.return_value = {
        "elements": [{"element_ref": 0, "tag_name": "a", "text": "More info"}],
        "page_text": "Example Domain body text for reading and verification.",
        "headings": ["Example Domain"],
        "viewport": {"width": 1280, "height": 800},
        "scroll": {"x": 0, "y": 0},
        "total_interactive_elements": 1,
        "included_interactive_elements": 1,
        "observation_truncated": False,
        "ready_state": "complete",
        "editor_signals": {},
    }
    page.query_selector.return_value = Mock()

    fake_session = Mock()
    fake_session._owns_browser = False
    fake_session.get_active_page.return_value = page
    fake_session.get_pages.return_value = [page]
    fake_session.get_page_errors.return_value = []
    fake_session.navigate.return_value = page

    monkeypatch.setattr(task_manager, "BrowserSessionManager", lambda **kwargs: fake_session)

    step = {"n": 0}

    def decide(messages, model_name=None):
        step["n"] += 1
        if step["n"] == 1:
            return LLMEngine.parse_response(
                json.dumps({"actions": [{"name": "navigate", "parameters": {"url": "https://example.com"}}]})
            )
        # Grab evidence id from prompt payload
        state_json = json.loads(messages[-1]["content"])
        ev_ids = list(state_json["evidence_ids"].keys())
        return LLMEngine.parse_response(
            json.dumps(
                {
                    "actions": [
                        {
                            "name": "done",
                            "parameters": {"answer": "Opened example.com", "evidence_ids": ev_ids},
                        }
                    ]
                }
            )
        )

    monkeypatch.setattr(LLMEngine, "decide", decide)
    monkeypatch.setattr(execution, "verify_completion", lambda s, c: (True, "Navigation observed."))

    res = BrowserAgent.execute_task("Open example.com")
    assert res.status == TaskStatus.COMPLETED
    assert res.outcome.verification_level == VerificationLevel.VERIFIED
    assert (tmp_path / "result.json").is_file()
    fake_session.stop.assert_called_once()
    fake_session.shutdown_browser.assert_not_called()


def test_task6_style_custom_dropdown_pointer_inputs_and_dpi_coords(
    browser_session, tmp_path, monkeypatch
):
    _patch_runtime_dir(monkeypatch, tmp_path)
    context = browser_session._browser.new_context(
        viewport={"width": 1000, "height": 600},
        device_scale_factor=1.5,
    )
    page = context.new_page()
    orig_get_active = browser_session.get_active_page
    orig_get_pages = browser_session.get_pages
    monkeypatch.setattr(browser_session, "get_active_page", lambda: page)
    monkeypatch.setattr(browser_session, "get_pages", lambda: [page])
    try:
        registry = BrowserToolRegistry(browser_session)
        observer = BrowserObservationManager(browser_session, task_id="task6-regression")

        # Simulate React/ixigo patterns:
        # 1) Active field switches only on pointer click (fill without click routes to active field)
        # 2) Floating div[role="listitem"] dropdown items without role="option"
        # 3) Non-native cursor:pointer date div + portal content outside <main>
        page.set_content("""
            <main>
                <h1>Train Search</h1>
                <p>Find trains</p>
                <input id="origin" placeholder="Enter Origin" />
                <input id="dest" placeholder="Enter Destination" />
                <div id="date-box" style="cursor:pointer;width:240px;height:40px;border:1px solid #999;" onclick_ignored="1">
                    Departure Date: Sat, 19 Dec
                </div>
                <div id="dropdown" style="position:absolute;z-index:20;overflow-y:auto;width:300px;max-height:200px;display:none;">
                    <div class="row" role="listitem"><p>Kharagpur Jn (KGP)</p></div>
                    <div class="row" role="listitem"><p>Puri (PURI)</p></div>
                </div>
                <div id="portal-note" style="display:none;">hidden</div>
                <button id="search-btn">Search</button>
            </main>
            <div id="body-portal">Special Tatkal Quota Info</div>
            <script>
                let activeField = null;
                const origin = document.getElementById('origin');
                const dest = document.getElementById('dest');
                const dd = document.getElementById('dropdown');
                origin.addEventListener('click', () => { activeField = 'origin'; });
                dest.addEventListener('click', () => { activeField = 'dest'; });
                origin.addEventListener('input', () => {
                    if (activeField === 'origin') dd.style.display = 'block';
                });
                dest.addEventListener('input', () => {
                    if (activeField !== 'dest') {
                        origin.value = dest.value;
                        dest.value = '';
                        return;
                    }
                    dd.style.display = 'block';
                });
                document.querySelectorAll('[role="listitem"]').forEach(item => {
                    item.addEventListener('click', () => {
                        if (activeField === 'origin') origin.value = item.innerText.trim();
                        if (activeField === 'dest') dest.value = item.innerText.trim();
                        dd.style.display = 'none';
                    });
                });
                document.getElementById('date-box').addEventListener('click', () => {
                    document.getElementById('date-box').dataset.opened = '1';
                });
                document.getElementById('search-btn').addEventListener('click', () => {
                    window.__searched = [origin.value, dest.value];
                });
            </script>
        """)

        obs1 = observer.observe()
        registry.bind(obs1)

        origin_ref = next(e.element_ref for e in obs1.dom_elements if e.placeholder == "Enter Origin")
        dest_ref = next(e.element_ref for e in obs1.dom_elements if e.placeholder == "Enter Destination")
        date_el = next((e for e in obs1.dom_elements if "Departure Date" in (e.text or "")), None)
        assert date_el is not None

        # focus() no longer fails with unexpected keyword argument 'timeout'
        foc = registry.execute(
            ToolCall(tool_name="focus", arguments={"element_ref": origin_ref, "observation_id": obs1.observation_id})
        )
        assert foc.success and foc.output["focused"] is True

        # input() clicks before filling, triggering activeField='origin' and opening dropdown
        inp_origin = registry.execute(
            ToolCall(tool_name="input", arguments={"element_ref": origin_ref, "observation_id": obs1.observation_id, "text": "Kharagpur"})
        )
        assert inp_origin.success and inp_origin.output["verified"] is True

        obs2 = observer.observe()
        registry.bind(obs2)
        kgp_opt = next((e for e in obs2.dom_elements if "Kharagpur Jn (KGP)" in (e.text or "")), None)
        assert kgp_opt is not None
        assert registry.execute(
            ToolCall(tool_name="click", arguments={"element_ref": kgp_opt.element_ref, "observation_id": obs2.observation_id})
        ).success
        assert page.locator("#origin").input_value() == "Kharagpur Jn (KGP)"

        # Destination input() must NOT overwrite origin
        obs3 = observer.observe()
        registry.bind(obs3)
        dest_ref3 = next(e.element_ref for e in obs3.dom_elements if e.placeholder == "Enter Destination")
        inp_dest = registry.execute(
            ToolCall(tool_name="input", arguments={"element_ref": dest_ref3, "observation_id": obs3.observation_id, "text": "Puri"})
        )
        assert inp_dest.success
        assert page.locator("#origin").input_value() == "Kharagpur Jn (KGP)"
        assert page.locator("#dest").input_value() == "Puri"

        # find_elements returns clickable element_refs for visible matches
        obs4 = observer.observe()
        registry.bind(obs4)
        found = registry.execute(
            ToolCall(tool_name="find_elements", arguments={"selector": "#dropdown [role='listitem']"})
        )
        assert found.success
        puri_match = next(el for el in found.output["elements"] if "Puri (PURI)" in el["text"])
        assert puri_match["element_ref"] is not None
        assert registry.execute(
            ToolCall(tool_name="click", arguments={"element_ref": puri_match["element_ref"], "observation_id": obs4.observation_id})
        ).success
        assert page.locator("#dest").input_value() == "Puri (PURI)"

        # search_page finds both div text in <main> and body portal text outside <main>
        assert registry.execute(ToolCall(tool_name="search_page", arguments={"pattern": "Departure Date"})).output["matched_count"] >= 1
        assert registry.execute(ToolCall(tool_name="search_page", arguments={"pattern": "Special Tatkal Quota"})).output["matched_count"] == 1

        # Screenshot scale='css' produces 1000x600 CSS pixel PNG despite device_scale_factor=1.5
        from PIL import Image
        import io
        shot = registry.execute(ToolCall(tool_name="screenshot", arguments={})).output
        with Image.open(shot["artifact_path"]) as im:
            assert im.size == (1000, 600)

        # Normalized visual click hits #date-box cleanly
        box = page.locator("#date-box").bounding_box()
        norm_x = (box["x"] + box["width"] / 2) / 1000.0 * 1000.0
        norm_y = (box["y"] + box["height"] / 2) / 600.0 * 1000.0
        assert registry.execute(
            ToolCall(
                tool_name="click",
                arguments={"x": norm_x, "y": norm_y, "screenshot_id": shot["screenshot_id"], "normalized": True},
            )
        ).success
        assert page.evaluate("document.getElementById('date-box').dataset.opened") == "1"
    finally:
        monkeypatch.setattr(browser_session, "get_active_page", orig_get_active)
        monkeypatch.setattr(browser_session, "get_pages", orig_get_pages)
        context.close()


def test_spa_rerender_re_resolution_and_post_nav_settle(
    browser_session, tmp_path, monkeypatch
):
    _patch_runtime_dir(monkeypatch, tmp_path)
    context = browser_session._browser.new_context(viewport={"width": 1000, "height": 600})
    page = context.new_page()
    orig_get_active = browser_session.get_active_page
    orig_get_pages = browser_session.get_pages
    monkeypatch.setattr(browser_session, "get_active_page", lambda: page)
    monkeypatch.setattr(browser_session, "get_pages", lambda: [page])

    try:
        html = """<!doctype html><html><body>
        <div id="sidebar" style="position:relative;padding:20px;">
            <a id="inbox-slot" href="#inbox" aria-label="Inbox 9629 unread"
               onclick="window.__inboxClicks=(window.__inboxClicks||0)+1; return false;"
               style="display:inline-block;padding:6px 12px;">Inbox</a>
        </div>
        <div id="modal-slot" style="position:relative;padding:20px;">
            <button id="save-btn" style="padding:6px 12px;">Save Draft</button>
        </div>
        <script>
            setTimeout(() => {
                const btn = document.createElement('button');
                btn.id = 'hydrated-btn';
                btn.textContent = 'Hydrated Action';
                document.body.appendChild(btn);
            }, 90);
        </script>
        </body></html>"""
        from urllib.parse import quote

        page.goto("data:text/html," + quote(html))

        observer = BrowserObservationManager(browser_session)
        registry = BrowserToolRegistry(browser_session)
        obs = observer.observe()
        registry.bind(obs)

        # Post-navigation settle captured the element hydrated 90ms after load
        assert any(e.text == "Hydrated Action" for e in obs.dom_elements)

        inbox_ref = next(e.element_ref for e in obs.dom_elements if e.text == "Inbox")
        save_ref = next(e.element_ref for e in obs.dom_elements if e.text == "Save Draft")

        # Simulate Gmail re-rendering Inbox link (old DOM node replaced with updated unread count)
        page.evaluate("""() => {
            const slot = document.getElementById('sidebar');
            const fresh = document.createElement('a');
            fresh.href = '#inbox';
            fresh.setAttribute('aria-label', 'Inbox 9628 unread');
            fresh.textContent = 'Inbox';
            fresh.style.display = 'inline-block';
            fresh.style.padding = '6px 12px';
            fresh.onclick = () => { window.__inboxClicks = (window.__inboxClicks || 0) + 1; return false; };
            slot.innerHTML = '';
            slot.appendChild(fresh);

            const modal = document.getElementById('modal-slot');
            modal.innerHTML = '<button style="padding:6px 12px;">Delete Forever</button>';
        }""")

        # Replaced Inbox link recovers cleanly and executes click
        res_ok = registry.execute(
            ToolCall(tool_name="click", arguments={"element_ref": inbox_ref, "observation_id": obs.observation_id})
        )
        assert res_ok.success
        assert page.evaluate("window.__inboxClicks") == 1

        # Completely different button in the same spot must NOT be clicked
        res_bad = registry.execute(
            ToolCall(tool_name="click", arguments={"element_ref": save_ref, "observation_id": obs.observation_id})
        )
        assert not res_bad.success
        assert "no longer available" in res_bad.error.message
    finally:
        monkeypatch.setattr(browser_session, "get_active_page", orig_get_active)
        monkeypatch.setattr(browser_session, "get_pages", orig_get_pages)
        context.close()


def test_downloads_routed_to_configured_downloads_dir(tmp_path):
    from browser_agent.chrome import ChromeProcessManager
    from browser_agent.session import DEFAULT_DOWNLOADS_DIR

    assert DEFAULT_DOWNLOADS_DIR == Path(r"C:\Users\omjai\Downloads")

    dl_dir = tmp_path / "downloads"
    profile_dir = tmp_path / "profile"
    prefs_file = profile_dir / "Default" / "Preferences"
    prefs_file.parent.mkdir(parents=True, exist_ok=True)
    prefs_file.write_text('{"browser": {"check_default_browser": false}}', encoding="utf-8")

    chrome_mgr = ChromeProcessManager(
        executable_path="chrome.exe",
        user_data_dir=str(profile_dir),
        downloads_dir=dl_dir,
    )
    chrome_mgr.ensure_download_preferences()
    prefs = json.loads(prefs_file.read_text(encoding="utf-8"))
    assert prefs["browser"]["check_default_browser"] is False
    assert prefs["download"]["default_directory"] == str(dl_dir)
    assert prefs["download"]["prompt_for_download"] is False
    assert prefs["savefile"]["default_directory"] == str(dl_dir)

    session = BrowserSessionManager(headless=True, downloads_dir=dl_dir)
    try:
        page = session.get_active_page()
        page.set_content(
            '<a id="dl" href="data:text/plain,hello-download" download="report.txt">Download</a>'
        )
        page.click("#dl")
        page.wait_for_timeout(300)
        page.click("#dl")
        page.wait_for_timeout(300)

        first = dl_dir / "report.txt"
        second = dl_dir / "report (1).txt"
        assert first.is_file() and first.read_text(encoding="utf-8") == "hello-download"
        assert second.is_file() and second.read_text(encoding="utf-8") == "hello-download"
        assert session.get_downloads() == [str(first), str(second)]
    finally:
        session.stop()



