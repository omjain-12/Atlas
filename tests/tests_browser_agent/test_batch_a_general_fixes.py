from datetime import datetime, timedelta, timezone
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from browser_agent.context import ContextManager
from browser_agent.execution import BrowserExecutionController
from browser_agent.llm import LLMResponse, LLMResponseType
from browser_agent.loop_guard import LoopGuard
from browser_agent.message_manager import MessageManager
from browser_agent.models import (
    AgentOutput,
    AgentStatus,
    BrowserAgentState,
    BrowserObservation,
    BrowserTask,
    ElementNode,
    ErrorType,
    ExecutionError,
    ScreenshotRef,
    ToolCall,
    ToolResult,
)
from browser_agent.recovery import RecoveryManager
from browser_agent.tools.base import ToolRuntime
from browser_agent.tools.core_tools import CoreTools


def _record(tool_name, args, success=True, error_msg="", fp="fp1"):
    err = (
        ExecutionError(type=ErrorType.VALIDATION_ERROR, message=error_msg)
        if error_msg
        else None
    )
    return SimpleNamespace(
        tool_call=ToolCall(tool_name=tool_name, arguments=args),
        tool_result=ToolResult(success=success, output={} if success else None, error=err),
        page_fingerprint=fp,
    )


def _obs(with_screenshot=False):
    now = datetime.now(timezone.utc)
    shot = (
        ScreenshotRef(
            screenshot_id="shot-123",
            artifact_path="C:/tmp/shot.jpg",
            dimensions={"width": 1535, "height": 730, "x": 0, "y": 0},
            expires_at=now + timedelta(seconds=30),
        )
        if with_screenshot
        else None
    )
    return BrowserObservation(
        url="https://example.com/list",
        title="Example",
        page_identity="p1",
        active_tab_id="tab-1",
        viewport_size={"width": 1535, "height": 730},
        page_fingerprint="fp1",
        screenshot_ref=shot,
    )


def test_loop_guard_detects_repeated_failed_coordinate_action_and_counts():
    r1 = _record(
        "click",
        {"x": 760, "y": 945, "screenshot_id": "shot-1"},
        success=False,
        error_msg="Coordinates (760, 945) are outside the viewport (1535x730).",
    )
    r2 = _record(
        "click",
        {"x": 760, "y": 945, "screenshot_id": "shot-2"},
        success=False,
        error_msg="Coordinates (760, 945) are outside the viewport (1535x730).",
    )
    msg = LoopGuard.detect_loop([r1, r2], _obs(with_screenshot=True))
    assert msg is not None
    assert "normalized=true" in msg
    assert "element_ref" in msg
    assert LoopGuard.repeated_failure_count([r1, r2]) == 2
    assert LoopGuard.repeated_failure_count([r1, r2, _record("scroll", {"direction": "down"})]) == 0


def test_loop_guard_detects_repeated_failed_generic_action():
    r1 = _record("click", {"element_ref": 9, "observation_id": "o1"}, False, "Element detached")
    r2 = _record("click", {"element_ref": 9, "observation_id": "o2"}, False, "Element detached")
    msg = LoopGuard.detect_loop([r1, r2], _obs())
    assert msg is not None
    assert "Do NOT retry the same call" in msg
    assert "Element detached" in msg


def test_loop_guard_detects_repeated_read_only_calls_and_across_scroll():
    read1 = _record("read_page_content", {"scope": "main", "start": 0, "max_chars": 8000})
    read2 = _record("read_page_content", {"scope": "main", "start": 0, "max_chars": 8000})
    msg = LoopGuard.detect_loop([read1, read2], _obs())
    assert msg is not None
    assert "next_start" in msg
    assert "search_page" in msg

    scroll = _record("scroll", {"direction": "down", "pages": 0.5})
    msg_after_scroll = LoopGuard.detect_loop([read1, scroll, read2], _obs())
    assert msg_after_scroll is not None
    assert "read_page_content" in msg_after_scroll

    s1 = _record("search_page", {"pattern": "python"})
    s2 = _record("search_page", {"pattern": "python"})
    msg_search = LoopGuard.detect_loop([s1, s2], _obs())
    assert msg_search is not None
    assert "search_page" in msg_search


def test_validate_screenshot_and_normalized_errors_are_self_correcting():
    page = Mock()
    page.url = "https://example.com"
    page.evaluate.return_value = {"width": 1535, "height": 730, "x": 0, "y": 0}
    session = Mock()
    session.get_active_page.return_value = page
    runtime = ToolRuntime(session=session)
    runtime.page_identity = lambda _p: "pid-1"
    runtime.screenshots["shot-1"] = {
        "page": page,
        "page_id": "pid-1",
        "url": "https://example.com",
        "dimensions": {"width": 1535, "height": 730, "x": 0, "y": 0},
        "expires_monotonic": time.monotonic() + 60,
    }

    with pytest.raises(ValueError) as exc:
        runtime.validate_screenshot("shot-1", x=760, y=945)
    err = str(exc.value)
    assert "(760, 945)" in err
    assert "1535x730" in err
    assert "x=0..1534" in err
    assert "y=0..729" in err
    assert "normalized=true" in err

    with pytest.raises(ValueError) as exc_norm:
        runtime.resolve_coordinates("shot-1", x=1200, y=500, normalized=True)
    assert "(1200, 500)" in str(exc_norm.value)
    assert "0 and 1000" in str(exc_norm.value)


def test_wait_for_network_idle_returns_soft_warning_when_loaded():
    page = Mock()
    page.url = "https://example.com"
    page.wait_for_load_state.side_effect = RuntimeError("Timeout 10000ms exceeded.")
    page.evaluate.return_value = "complete"
    session = Mock()
    session.get_active_page.return_value = page
    tools = CoreTools(SimpleNamespace(session=session))

    res = tools.wait_for("network_idle", timeout_ms=5000)
    assert res["condition_met"] is False
    assert res["page_loaded"] is True
    assert res["ready_state"] == "complete"
    assert "background network" in res["warning"]

    page.evaluate.return_value = "loading"
    with pytest.raises(TimeoutError) as exc:
        tools.wait_for("network_idle", timeout_ms=5000)
    assert "readyState is still 'loading'" in str(exc.value)


def test_context_includes_datetime_full_href_and_persistent_coordinate_guide():
    state = BrowserAgentState(
        task=BrowserTask(objective="Test task"),
        current_observation=_obs(with_screenshot=True),
    )
    prompt = ContextManager.build_state_prompt(state, registry=None)
    payload = json.loads(prompt)
    assert "current_datetime" in payload
    dt = datetime.fromisoformat(payload["current_datetime"])
    assert dt.tzinfo is not None
    assert "coordinate_guide" in payload["browser_state"]
    assert "1535x730" in payload["browser_state"]["coordinate_guide"]
    assert "x=0..1534, y=0..729" in payload["browser_state"]["coordinate_guide"]

    long_href = (
        "https://www.example.com/jobs/very-long-listing-slug-for-some-company-name-"
        "and-location-with-multiple-segments-and-tracking-parameters-to-exceed-120-chars-987654321099"
    )
    assert len(long_href) > 150
    el = ElementNode(element_ref=1, tag_name="a", text="Apply", href=long_href)
    compact = ContextManager._format_element_compact(el)
    assert long_href in compact

    js_el = ElementNode(element_ref=2, tag_name="a", text="Click", href="javascript:void(0)")
    assert "href=" not in ContextManager._format_element_compact(js_el)

    data_el = ElementNode(element_ref=3, tag_name="a", text="Data", href="data:text/plain,abc")
    assert "href=" not in ContextManager._format_element_compact(data_el)


def test_recovery_preserves_actionable_loop_warning():
    state = BrowserAgentState(
        task=BrowserTask(objective="Click button"),
        current_observation=_obs(with_screenshot=True),
    )
    warning = (
        "Repeated invalid coordinate action (click) failed twice: outside the viewport. "
        "Use element_ref or normalized=true."
    )
    assert RecoveryManager.attempt_recovery(state, warning) is True
    assert state.last_loop_warning == warning
    assert "inspect_editor" not in state.last_loop_warning


def test_execution_controller_runs_loop_guard_on_failures_and_aborts_repeated_failure():
    obs = _obs(with_screenshot=True)
    obs_manager = Mock()
    obs_manager.observe.return_value = obs

    runtime = SimpleNamespace(
        pending_image=None,
        saved=[],
        evidence={},
        observations={},
        artifacts=[],
        completion={},
        workspace_files=lambda: [],
        capture=lambda: {},
        trace_observation=lambda _obs: None,
        trace=lambda *a, **k: None,
    )
    registry = Mock()
    registry.session = Mock()
    registry.session.get_downloads.return_value = []
    registry.runtime = runtime
    registry.describe_compact.return_value = ""
    registry.execute.return_value = ToolResult(
        success=False,
        error=ExecutionError(
            type=ErrorType.VALIDATION_ERROR,
            message="Coordinates (760, 945) are outside the viewport (1535x730).",
            is_retriable=True,
        ),
        metadata={"mutating": True, "ends_batch": True, "duration_ms": 1.0},
    )

    bad_click_resp = LLMResponse(
        type=LLMResponseType.ACTIONS,
        output=AgentOutput(
            next_goal="Click banner",
            actions=[
                ToolCall(
                    tool_name="click",
                    arguments={"x": 760, "y": 945, "screenshot_id": "shot-123"},
                )
            ],
        ),
    )

    state = BrowserAgentState(
        task=BrowserTask(objective="Dismiss banner"),
        current_observation=obs,
    )
    msg_mgr = MessageManager(state.task)

    with (
        patch("browser_agent.execution.LLMEngine.decide", return_value=bad_click_resp),
        patch("browser_agent.execution.record_event"),
        patch("browser_agent.execution.BrowserExecutionController._maybe_capture_screenshot"),
    ):
        BrowserExecutionController._run_loop(state, obs_manager, registry, msg_mgr)

    assert state.status == AgentStatus.FAILED
    assert state.total_actions == 4
    assert any("failed 4 times" in e.message for e in state.errors)
    assert state.last_loop_warning is not None
    assert "normalized=true" in state.last_loop_warning
