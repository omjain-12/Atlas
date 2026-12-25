from __future__ import annotations

import base64
import io
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from browser_agent.context import ContextManager
from browser_agent.llm import LLMEngine
from browser_agent.message_manager import MessageManager
from browser_agent.models import (
    AccessibilityNode,
    BrowserAgentState,
    BrowserObservation,
    BrowserTask,
    ElementNode,
    ToolCall,
)
from browser_agent.observation import BrowserObservationManager
from browser_agent.tools.inspection_tools import InspectionTools
from browser_agent.tools.interaction_tools import InteractionTools
from browser_agent.tools.registry import BrowserToolRegistry


def _png_bytes(width: int = 1280, height: int = 800, color=(240, 240, 240)) -> bytes:
    im = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class _FakePage:
    def __init__(self, url: str = "https://app.example.com/canvas"):
        self.url = url
        self.frames = []
        self.main_frame = self
        self.width = 1280
        self.height = 800
        self.scroll_x = 0
        self.scroll_y = 0

    def is_closed(self):
        return False

    def title(self):
        return "Canvas"

    def evaluate(self, script, arg=None):
        if "innerWidth" in script:
            return {"width": self.width, "height": self.height, "x": self.scroll_x, "y": self.scroll_y}
        return {}

    def screenshot(self, **kwargs):
        clip = kwargs.get("clip")
        if clip:
            return _png_bytes(int(clip["width"]), int(clip["height"]), color=(180, 200, 220))
        return _png_bytes(self.width, self.height)

    def query_selector_all(self, selector):
        return []

    def set_default_timeout(self, timeout):
        return None


class _FakeSession:
    def __init__(self, page):
        self.page = page

    def get_active_page(self):
        return self.page

    def get_pages(self):
        return [self.page]


def test_cropped_screenshot_coordinate_mapping_and_stale_rejection(tmp_path):
    page = _FakePage()
    session = _FakeSession(page)
    registry = BrowserToolRegistry(session, attempt_dir=tmp_path)
    obs = BrowserObservation(
        observation_id="obs_crop",
        url=page.url,
        title="Canvas",
        viewport_size={"width": 1280, "height": 800},
    )
    registry.runtime.bind(obs)

    full = registry.runtime.capture()
    assert full["crop_region"] is None
    assert full["som_enabled"] is False

    crop_res = registry.execute(
        ToolCall(
            tool_name="crop_screenshot",
            arguments={"x": 200, "y": 150, "width": 400, "height": 200, "screenshot_id": full["screenshot_id"]},
        )
    )
    assert crop_res.success is True
    crop_ref = crop_res.output
    assert crop_ref["crop_region"] == {"x": 200, "y": 150, "width": 400, "height": 200}
    cropped_img = Image.open(crop_ref["artifact_path"])
    assert cropped_img.size == (400, 200)

    # Pixel-space and normalized coordinates inside the crop map accurately to viewport coordinates.
    assert registry.runtime.resolve_coordinates(crop_ref["screenshot_id"], 50, 25, normalized=False) == (250, 175)
    assert registry.runtime.resolve_coordinates(crop_ref["screenshot_id"], 500, 500, normalized=True) == (400, 250)

    # Out-of-crop local coordinates are rejected clearly.
    with pytest.raises(ValueError, match="outside the cropped screenshot"):
        registry.runtime.resolve_coordinates(crop_ref["screenshot_id"], 450, 25, normalized=False)

    # Scrolling invalidates stale crop screenshot.
    page.scroll_y = 120
    with pytest.raises(ValueError, match="expired or viewport/scroll changed"):
        registry.runtime.resolve_coordinates(crop_ref["screenshot_id"], 50, 25, normalized=False)


def test_compact_vision_locator_uses_isolated_call_and_maps_coordinates(tmp_path):
    page = _FakePage()
    session = _FakeSession(page)
    registry = BrowserToolRegistry(session, attempt_dir=tmp_path)
    obs = BrowserObservation(observation_id="obs_vis", url=page.url, title="Canvas")
    registry.runtime.bind(obs)

    captured_calls = []

    def fake_call_with_meta(messages, model_name=None, max_tokens=None):
        captured_calls.append({"messages": messages, "model_name": model_name, "max_tokens": max_tokens})
        return json.dumps(
            {
                "found": True,
                "x": 500,
                "y": 500,
                "normalized": True,
                "target_description": "Red Submit Icon",
                "confidence": 0.96,
            }
        ), "stop"

    with patch.object(LLMEngine, "_call_with_meta", side_effect=fake_call_with_meta):
        res = registry.execute(
            ToolCall(
                tool_name="locate_visual_target",
                arguments={
                    "target_description": "Red Submit Icon",
                    "crop_x": 100,
                    "crop_y": 200,
                    "crop_width": 300,
                    "crop_height": 100,
                },
            )
        )
    assert res.success is True
    out = res.output

    assert len(captured_calls) == 1
    # Single-turn isolated vision prompt with no conversation history.
    assert len(captured_calls[0]["messages"]) == 1
    assert out["found"] is True
    assert out["x"] == 250  # 100 + 300 * 0.5
    assert out["y"] == 250  # 200 + 100 * 0.5
    assert registry.runtime.pending_image is None


def test_optional_som_overlay_toggle(tmp_path, monkeypatch):
    page = _FakePage()
    session = _FakeSession(page)
    registry = BrowserToolRegistry(session, attempt_dir=tmp_path)
    obs = BrowserObservation(
        observation_id="obs_som",
        url=page.url,
        title="Canvas",
        viewport_size={"width": 1280, "height": 800},
        dom_elements=[
            ElementNode(
                element_ref=7,
                tag_name="button",
                text="Save",
                in_viewport=True,
                bounding_box={"x": 40, "y": 50, "width": 120, "height": 40},
            )
        ],
    )
    registry.runtime.bind(obs)

    monkeypatch.setenv("ATLAS_ENABLE_SOM", "1")
    shot = registry.runtime.capture()
    assert shot["som_enabled"] is True
    assert shot["som_marks_count"] == 1

    task = BrowserTask(objective="Click Save")
    state = BrowserAgentState(task=task, current_observation=obs)
    msgs = ContextManager.build_messages(state, registry, MessageManager(task, tools_spec="[]"))
    last = msgs[-1]["content"]
    assert isinstance(last, list)
    assert "Set-of-Mark" in last[0]["text"]


def test_prompt_observation_compaction_toggle(monkeypatch):
    elements = [
        ElementNode(element_ref=i, tag_name="button", text=f"Btn {i}", in_viewport=True)
        for i in range(25)
    ]
    obs = BrowserObservation(
        observation_id="obs_cmp",
        url="https://example.com",
        page_text="A" * 7000,
        headings=[f"Heading {i}" for i in range(45)],
        accessibility_nodes=[AccessibilityNode(node_id=f"n{i}", role="button", name=f"N{i}") for i in range(55)],
        dom_elements=elements,
    )
    monkeypatch.setenv("ATLAS_COMPACT_OBS_ENABLED", "1")
    compact = ContextManager._observation(obs)
    assert len(compact["headings"]) == 25
    assert len(compact["accessibility_nodes"]) == 40
    assert len(compact["page_text"]) <= 4250

    monkeypatch.setenv("ATLAS_COMPACT_OBS_ENABLED", "0")
    full = ContextManager._observation(obs)
    assert len(full["headings"]) == 45
    assert len(full["accessibility_nodes"]) == 55
    assert len(full["page_text"]) > 5500


def test_aria_combobox_widget_helper_playwright():
    html = """
    <html><body>
      <label id="city-lbl">City</label>
      <button id="city-combo" role="combobox" aria-labelledby="city-lbl"
              aria-expanded="false" aria-controls="city-list" aria-haspopup="listbox"
              style="padding: 8px 16px;">Select city...</button>
      <ul id="city-list" role="listbox" style="display:none; list-style:none; margin:0; padding:4px; border:1px solid #333;">
        <li role="option" data-val="ny">New York</li>
        <li role="option" data-val="au">Austin, TX</li>
        <li role="option" data-val="sf">San Francisco</li>
      </ul>
      <script>
        const btn = document.getElementById('city-combo');
        const list = document.getElementById('city-list');
        btn.addEventListener('click', () => {
          const open = btn.getAttribute('aria-expanded') === 'true';
          btn.setAttribute('aria-expanded', String(!open));
          list.style.display = open ? 'none' : 'block';
        });
        list.querySelectorAll('[role="option"]').forEach(opt => {
          opt.style.padding = '6px';
          opt.style.cursor = 'pointer';
          opt.addEventListener('click', () => {
            list.querySelectorAll('[role="option"]').forEach(o => o.setAttribute('aria-selected', 'false'));
            opt.setAttribute('aria-selected', 'true');
            btn.textContent = opt.textContent;
            btn.setAttribute('aria-expanded', 'false');
            list.style.display = 'none';
          });
        });
      </script>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1000, "height": 700})
        page = context.new_page()
        page.set_content(html)

        class _LiveSession:
            def __init__(self, pg):
                self._pg = pg

            def get_active_page(self):
                return self._pg

            def get_pages(self):
                return [self._pg]

            def get_download_records(self):
                return []

        session = _LiveSession(page)
        obs = BrowserObservationManager(session).observe()
        combo_el = next(el for el in obs.dom_elements if el.role == "combobox")
        registry = BrowserToolRegistry(session)
        registry.bind(obs)

        tool_res = registry.execute(
            ToolCall(
                tool_name="select_combobox_option",
                arguments={
                    "element_ref": combo_el.element_ref,
                    "observation_id": obs.observation_id,
                    "option_text": "Austin, TX",
                },
            )
        )
        assert tool_res.success is True
        res = tool_res.output
        assert res["verified"] is True
        assert res["verification_level"] == "verified"
        assert page.locator("#city-combo").inner_text() == "Austin, TX"
        browser.close()
