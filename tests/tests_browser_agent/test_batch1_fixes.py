from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.agent_state import AgentState, AgentType, TaskStep
from agent.context import _CAPABILITY_GUIDE
from agent.worker_adapter import WorkerAdapter, _build_worker_budget, _compact_error
from browser_agent import llm as browser_llm_module
from browser_agent.context import ContextManager
from browser_agent.loop_guard import LoopGuard
from browser_agent.message_manager import MessageManager
from browser_agent.models import (
    BrowserAgentState,
    BrowserObservation,
    BrowserTask,
    ElementNode,
    ErrorType,
    ExecutionError,
    PageCapability,
    ToolCall,
    ToolResult,
)
from browser_agent.tools.artifact_tools import ArtifactTools
from browser_agent.tools.base import ToolRuntime
from browser_agent.tools.inspection_tools import InspectionTools
from browser_agent.tools.registry import BrowserToolRegistry


def _make_registry():
    page = Mock()
    page.url = "https://example.com"
    page.title.return_value = "Example"
    page.is_closed.return_value = False
    session = Mock()
    session.get_active_page.return_value = page
    session.get_pages.return_value = [page]
    return BrowserToolRegistry(session), page


def test_evaluate_wraps_return_and_surfaces_real_js_error():
    _, page = _make_registry()
    cdp = Mock()
    page.context.new_cdp_session.return_value = cdp
    runtime = SimpleNamespace(session=SimpleNamespace(get_active_page=lambda: page))
    tools = InspectionTools(runtime)

    # First call fails with Illegal return statement; wrapped retry succeeds
    cdp.send.side_effect = [
        {
            "exceptionDetails": {
                "text": "Uncaught",
                "exception": {"description": "SyntaxError: Illegal return statement"},
            }
        },
        {"result": {"value": ["https://images.example.com/a.jpg"]}},
    ]
    out = tools.evaluate("const a = ['https://images.example.com/a.jpg']; return a;")
    assert out == ["https://images.example.com/a.jpg"]
    assert cdp.send.call_count == 2
    assert cdp.send.call_args_list[1][0][1]["expression"].startswith("(() => {")
    cdp.detach.assert_called_once()

    # Genuine JS error returns real exception description, not bare "Uncaught"
    cdp.reset_mock()
    cdp.send.side_effect = [
        {
            "exceptionDetails": {
                "text": "Uncaught",
                "exception": {"description": "TypeError: document.querySelctor is not a function"},
            }
        }
    ]
    with pytest.raises(ValueError, match="querySelctor"):
        tools.evaluate("document.querySelctor('img')")
    cdp.detach.assert_called_once()


def test_find_elements_script_requests_image_metadata():
    _, page = _make_registry()
    page.eval_on_selector_all.return_value = {
        "matched_count": 1,
        "truncated": False,
        "assigned_refs": [],
        "elements": [
            {
                "tag": "img",
                "label": "Taj Mahal",
                "src": "https://images.example.com/taj.jpg",
                "natural_size": [1200, 800],
                "parent_href": "https://example.com/photo/taj",
            }
        ],
    }
    runtime = SimpleNamespace(
        session=SimpleNamespace(get_active_page=lambda: page),
        observation=None,
        page=None,
        handles={},
    )
    out = InspectionTools(runtime).find_elements("img", limit=10)
    script = page.eval_on_selector_all.call_args[0][1]
    assert "currentSrc" in script
    assert "naturalWidth" in script
    assert "[data-uri]" in script
    assert "closest('a[href]')" in script
    assert out["elements"][0]["src"] == "https://images.example.com/taj.jpg"


def test_compact_dom_and_static_tools_in_system_message():
    registry, _ = _make_registry()
    obs = BrowserObservation(
        url="https://example.com",
        dom_elements=[
            ElementNode(
                element_ref=37,
                tag_name="a",
                text="Beautiful Mysore Palace",
                label="Beautiful Mysore Palace",
                href="/photo/beautiful-mysore-palace-4134644/",
                attributes={"href": "/photo/beautiful-mysore-palace-4134644/", "role": ""},
                in_viewport=True,
                bounding_box={"x": 100, "y": 200, "width": 300, "height": 200},
            )
        ],
        total_interactive_elements=1,
        included_interactive_elements=1,
        has_blocking_overlay=True,
    )
    state = BrowserAgentState(
        task=BrowserTask(objective="Find photo"),
        current_observation=obs,
    )
    mm = MessageManager(state.task)
    messages = ContextManager.build_messages(state, registry, mm)

    assert "Registered tools:" in messages[0]["content"]
    assert "Response JSON schema:" in messages[0]["content"]
    assert "find_elements(" in messages[0]["content"]
    assert len(registry.describe_compact()) < len(json.dumps(registry.describe())) / 2

    payload = json.loads(messages[-1]["content"])
    assert "available_tools" not in payload
    assert "output_schema" not in payload
    elems = payload["browser_state"]["interactive_elements"]
    assert isinstance(elems[0], str)
    assert elems[0].startswith('[37] a "Beautiful Mysore Palace"')
    assert "bounding_box" not in elems[0]
    assert "overlay_warning" in payload["browser_state"]


def test_browser_llm_logs_full_metrics_and_usage(monkeypatch):
    events = []
    fake_trace = SimpleNamespace(
        sanitize_messages_for_trace=lambda msgs: (msgs, []),
        record_event=lambda phase, event, **kwargs: events.append((phase, event, kwargs)),
    )
    monkeypatch.setattr(browser_llm_module, "_trace_mod", lambda: fake_trace)

    fake_usage = SimpleNamespace(
        prompt_tokens=1200,
        completion_tokens=150,
        total_tokens=1350,
        prompt_tokens_details=SimpleNamespace(cached_tokens=800),
        completion_tokens_details=SimpleNamespace(reasoning_tokens=40),
        model_dump=lambda: {"prompt_tokens": 1200, "completion_tokens": 150, "total_tokens": 1350},
    )
    fake_resp = SimpleNamespace(
        id="resp-123",
        model="served-glm-5",
        system_fingerprint="fp-abc",
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(
                    content='{"actions":[{"name":"go_back","parameters":{}}]}',
                    reasoning_content="Checking options.",
                ),
            )
        ],
        usage=fake_usage,
    )
    monkeypatch.setattr(browser_llm_module.litellm, "completion", lambda **kwargs: fake_resp)

    state_json = json.dumps(
        {"task": {"objective": "x"}, "browser_state": {"interactive_elements": ["[0] a \"Go\""]}}
    )
    browser_llm_module.LLMEngine.decide(
        [{"role": "system", "content": "SYS"}, {"role": "user", "content": state_json}],
        model_name="configured-glm-5",
    )

    req = [kw for _, ev, kw in events if ev == "request_started"][0]
    rsp = [kw for _, ev, kw in events if ev == "response_received"][0]
    assert req["system_chars"] == 3
    assert req["state_chars"] == len(state_json)
    assert req["prompt_chars"] == 3 + len(state_json)
    assert req["response_format"] == {"type": "json_object"}
    assert "browser_state" in req["state_key_chars"]
    assert "interactive_elements" in req["browser_state_key_chars"]
    assert rsp["response_model"] == "served-glm-5"
    assert rsp["response_id"] == "resp-123"
    assert rsp["usage"]["cached_tokens"] == 800
    assert rsp["usage"]["reasoning_tokens"] == 40
    assert rsp["reasoning_chars"] == len("Checking options.")
    assert rsp["reasoning_content"] == "Checking options."


def test_worker_adapter_subtracts_elapsed_and_compacts_errors():
    state = AgentState(max_time_seconds=900)
    state.start_time = datetime.now(timezone.utc) - timedelta(seconds=820)
    fake_browser = SimpleNamespace(__module__="browser_agent.agent")
    budget = _build_worker_budget(AgentType.BROWSER, state, fake_browser)
    assert budget is not None
    assert 30 <= budget.max_time_seconds <= 85

    raw_pw_err = (
        "ElementHandle.click: Timeout 10000ms exceeded.\nCall log:\n"
        "  - attempting click action\n"
        "  - scrolling into view\n"
        '  - <img src="x" class="PhotoZoom"/> from <div class="ReactModalPortal"> intercepts pointer events\n'
        + ("  - retrying click action\n" * 50)
    )
    compacted = _compact_error(raw_pw_err)
    assert len(compacted) <= 260
    assert "ReactModalPortal" in compacted
    assert "intercepts pointer events" in compacted
    assert "retrying click action" not in compacted

    step = TaskStep(id="s1", description="Search", agent_type=AgentType.BROWSER)
    result = SimpleNamespace(
        status="COMPLETED",
        summary="done",
        answer="",
        outcome=None,
        errors=[
            SimpleNamespace(type="SYSTEM_ERROR", message=raw_pw_err, is_retriable=True),
            SimpleNamespace(type="SYSTEM_ERROR", message=raw_pw_err, is_retriable=True),
        ],
        execution_metadata=None,
        artifacts=[],
    )
    report = WorkerAdapter.extract_report(step, result)
    assert len(report.errors) == 1
    assert len(report.errors[0]) < 300


def test_loop_guard_normalizes_ids_detects_modal_and_ping_pong():
    obs = BrowserObservation(url="https://example.com", page_capability=PageCapability.NORMAL_DOM)

    # Normalizes changing observation_id / screenshot_id
    r1 = SimpleNamespace(
        tool_call=ToolCall(tool_name="click", arguments={"x": 580, "y": 250, "screenshot_id": "s1"}),
        tool_result=ToolResult(success=True, output={"visual_action": True}),
        page_fingerprint="fp1",
    )
    r2 = SimpleNamespace(
        tool_call=ToolCall(tool_name="click", arguments={"x": 580, "y": 250, "screenshot_id": "s2"}),
        tool_result=ToolResult(success=True, output={"visual_action": True}),
        page_fingerprint="fp1",
    )
    r3 = SimpleNamespace(
        tool_call=ToolCall(tool_name="click", arguments={"x": 580, "y": 250, "screenshot_id": "s3"}),
        tool_result=ToolResult(success=True, output={"visual_action": True}),
        page_fingerprint="fp1",
    )
    msg = LoopGuard.detect_loop([r1, r2, r3], obs)
    assert msg is not None and "Escape" in msg

    # Detects modal intercept immediately
    modal_err = SimpleNamespace(
        tool_call=ToolCall(tool_name="click", arguments={"element_ref": 53, "observation_id": "o1"}),
        tool_result=ToolResult(
            success=False,
            error=ExecutionError(
                type=ErrorType.SYSTEM_ERROR,
                message="ReactModalPortal intercepts pointer events",
            ),
        ),
        page_fingerprint="fp1",
    )
    msg_modal = LoopGuard.detect_loop([modal_err], obs)
    assert msg_modal is not None and "Escape" in msg_modal

    # Detects 4-step alternating ping-pong with screenshot click
    a1 = SimpleNamespace(
        tool_call=ToolCall(tool_name="click", arguments={"element_ref": 53, "observation_id": "o1"}),
        tool_result=ToolResult(success=False),
        page_fingerprint="fp1",
    )
    b1 = SimpleNamespace(
        tool_call=ToolCall(tool_name="click", arguments={"x": 930, "y": 460, "screenshot_id": "s1"}),
        tool_result=ToolResult(success=True),
        page_fingerprint="fp1",
    )
    a2 = SimpleNamespace(
        tool_call=ToolCall(tool_name="click", arguments={"element_ref": 53, "observation_id": "o2"}),
        tool_result=ToolResult(success=False),
        page_fingerprint="fp1",
    )
    b2 = SimpleNamespace(
        tool_call=ToolCall(tool_name="click", arguments={"x": 930, "y": 460, "screenshot_id": "s2"}),
        tool_result=ToolResult(success=True),
        page_fingerprint="fp1",
    )
    msg_pp = LoopGuard.detect_loop([a1, b1, a2, b2], obs)
    assert msg_pp is not None and "Alternating" in msg_pp and "Escape" in msg_pp


def test_download_url_saves_media_and_rejects_html_or_traversal(tmp_path):
    session = Mock()
    page = Mock()
    page.url = "https://example.com"
    session.get_active_page.return_value = page
    session.get_pages.return_value = [page]
    session.downloads_dir = tmp_path / "downloads"
    session._unique_download_path = lambda name: session.downloads_dir / name

    runtime = ToolRuntime(session)
    runtime.directory = tmp_path / "run"
    runtime.directory.mkdir(parents=True, exist_ok=True)
    tools = ArtifactTools(runtime)

    page.context.request.get.return_value = SimpleNamespace(
        status=200,
        ok=True,
        headers={"content-type": "image/jpeg"},
        body=lambda: b"\xff\xd8\xff\xe0fakejpeg",
    )
    res = tools.download_url("https://images.example.com/taj.jpg", "Taj_Mahal.jpg")
    saved = Path(res["path"])
    assert saved.is_file() and saved.read_bytes().startswith(b"\xff\xd8\xff")
    assert res["evidence_id"] in runtime.evidence

    # Rejects HTML error page when saving an image
    page.context.request.get.return_value = SimpleNamespace(
        status=200,
        ok=True,
        headers={"content-type": "text/html; charset=utf-8"},
        body=lambda: b"<html>Forbidden</html>",
    )
    with pytest.raises(ValueError, match="HTML"):
        tools.download_url("https://images.example.com/blocked.jpg", "blocked.jpg")

    # Path traversal is stripped to safe basename
    page.context.request.get.return_value = SimpleNamespace(
        status=200,
        ok=True,
        headers={"content-type": "image/png"},
        body=lambda: b"pngdata",
    )
    res2 = tools.download_url("https://images.example.com/a.png", "../../evil.png", save_to_downloads=True)
    assert Path(res2["path"]) == session.downloads_dir / "evil.png"


def test_capability_guide_forbids_browser_os_menus():
    assert "CANNOT see or click Chrome native OS right-click" in _CAPABILITY_GUIDE
    assert "requires_gui=false" in _CAPABILITY_GUIDE
    assert "download_url" in _CAPABILITY_GUIDE


def test_click_unpacks_xy_list_and_right_click_warns():
    registry, page = _make_registry()
    page.evaluate.return_value = {"width": 1280, "height": 800, "x": 0, "y": 0}
    page.screenshot.return_value = b"pngbytes"
    shot = registry.execute(ToolCall(tool_name="screenshot", arguments={})).output
    shot_id = shot["screenshot_id"]

    res_click = registry.execute(
        ToolCall(
            tool_name="click",
            arguments={"x": [250, 420], "y": 420, "screenshot_id": shot_id},
        )
    )
    assert res_click.success
    page.mouse.click.assert_called_with(250.0, 420.0, button="left", click_count=1)

    res_rc = registry.execute(
        ToolCall(
            tool_name="right_click",
            arguments={"x": [750, 350], "screenshot_id": shot_id},
        )
    )
    assert res_rc.success
    assert "cannot be seen or clicked" in res_rc.output["warning"]


def test_message_manager_masks_old_bulky_tool_results():
    mm = MessageManager(BrowserTask(objective="Find images"))
    mm.record_tool_result("find_elements", "X" * 9000)
    mm.record_decision('{"actions":[{"name":"scroll"}]}')
    mm.record_tool_result("scroll", "ok")
    mm.record_decision('{"actions":[{"name":"find_elements"}]}')
    mm.record_tool_result("find_elements", "Y" * 9000)

    # First bulky find_elements (>4 messages back) should be collapsed; newest kept (capped at 4000)
    assert mm._history[0]["content"].startswith("[Earlier find_elements output collapsed")
    assert len(mm._history[-1]["content"]) < 4200


def test_capture_falls_back_to_cdp_on_screenshot_timeout(tmp_path):
    session = Mock()
    page = Mock()
    page.url = "https://www.google.com/search"
    page.evaluate.return_value = {"width": 1280, "height": 800, "x": 0, "y": 0}
    page.screenshot.side_effect = TimeoutError("Page.screenshot: Timeout 5000ms exceeded. waiting for fonts")
    cdp = Mock()
    cdp.send.return_value = {"data": "cG5nYnl0ZXM="}
    page.context.new_cdp_session.return_value = cdp
    session.get_active_page.return_value = page

    runtime = ToolRuntime(session)
    runtime.directory = tmp_path
    shot = runtime.capture()
    assert shot["screenshot_id"].startswith("shot-")
    cdp.send.assert_called_once_with(
        "Page.captureScreenshot", {"format": "jpeg", "quality": 75, "fromSurface": True}
    )
    cdp.detach.assert_called_once()
    assert Path(shot["artifact_path"]).read_bytes() == b"pngbytes"
