import time
from types import SimpleNamespace
from unittest.mock import Mock

from playwright.sync_api import sync_playwright
import pytest

from browser_agent.classifier import classify_surface_regions
from browser_agent.models import EditorSignal, ElementNode, ToolCall
from browser_agent.observation import BrowserObservationManager
from browser_agent.tools.core_tools import CoreTools
from browser_agent.tools.registry import BrowserToolRegistry


class _StaticPageSession:
    def __init__(self, page):
        self._page = page
        self._downloads = []

    def get_active_page(self):
        return self._page

    def get_pages(self):
        return [self._page]

    def get_page_errors(self, page=None):
        return []

    def get_downloads(self):
        return []

    def get_download_records(self):
        return list(self._downloads)


def test_scoped_nonmutating_locators_and_rerender_protection(tmp_path):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1000, "height": 700})
            page.set_content("""
                <div id="list">
                    <div data-id="rec-1" class="row"><span>Alpha</span> <button>Edit</button></div>
                    <div data-id="rec-2" class="row"><span>Beta</span> <button>Edit</button></div>
                </div>
                <script>
                    window.clicked = [];
                    document.querySelectorAll('.row').forEach(row => {
                        const id = row.getAttribute('data-id');
                        row.querySelector('button').addEventListener('click', () => window.clicked.push(id));
                    });
                </script>
            """)
            session = _StaticPageSession(page)
            observer = BrowserObservationManager(session)
            registry = BrowserToolRegistry(session, attempt_dir=tmp_path)

            obs = observer.observe()
            registry.bind(obs)

            # Scoped locators do NOT mutate the DOM with data-browser-agent-ref
            assert page.evaluate("() => document.querySelectorAll('[data-browser-agent-ref]').length") == 0

            beta_btn = next(el for el in obs.dom_elements if el.tag_name == "button" and "rec-2" in el.record_identity)
            assert beta_btn.record_identity == "data-id:rec-2"

            # Rerender & reorder rows so rec-2 replaces node and swaps to top
            page.evaluate("""() => {
                const list = document.getElementById('list');
                list.innerHTML = `
                    <div data-id="rec-2" class="row"><span>Beta</span> <button>Edit</button></div>
                    <div data-id="rec-1" class="row"><span>Alpha</span> <button>Edit</button></div>
                `;
                list.querySelectorAll('.row').forEach(row => {
                    const id = row.getAttribute('data-id');
                    row.querySelector('button').addEventListener('click', () => window.clicked.push(id));
                });
            }""")

            res = registry.execute(
                ToolCall(tool_name="click", arguments={"element_ref": beta_btn.element_ref, "observation_id": obs.observation_id})
            )
            assert res.success is True
            assert page.evaluate("() => window.clicked") == ["rec-2"]

            # Remove rec-2 completely -> must fail cleanly rather than clicking rec-1!
            page.evaluate("""() => {
                const list = document.getElementById('list');
                list.innerHTML = '<div data-id="rec-1" class="row"><span>Alpha</span> <button>Edit</button></div>';
            }""")
            obs2 = observer.observe()
            registry.bind(obs2)
            beta_ref2 = next(
                el for el in obs2.dom_elements if el.tag_name == "button"
            )
            # Reorder check against stale element_nodes from obs1
            registry.bind(obs)
            res_missing = registry.execute(
                ToolCall(tool_name="click", arguments={"element_ref": beta_btn.element_ref, "observation_id": obs.observation_id})
            )
            assert res_missing.success is False
            assert page.evaluate("() => window.clicked") == ["rec-2"]
        finally:
            browser.close()


def test_blocked_click_diagnoses_fast_and_child_span_clicks_cleanly(tmp_path):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1000, "height": 700})
            page.set_content("""
                <button id="bg-btn" style="position:fixed; left:40px; top:40px; width:120px; height:40px;">Save</button>
                <div role="dialog" aria-modal="true" aria-label="Import CSV"
                     style="position:fixed; inset:0; background:rgba(0,0,0,0.4); display:flex; align-items:center; justify-content:center;">
                    <div style="background:white; padding:20px;">
                        <h2>Import CSV</h2>
                        <button id="child-btn"><span class="icon">Upload</span></button>
                    </div>
                </div>
                <script>
                    window.childClicked = false;
                    document.getElementById('child-btn').addEventListener('click', () => { window.childClicked = true; });
                </script>
            """)
            session = _StaticPageSession(page)
            observer = BrowserObservationManager(session)
            registry = BrowserToolRegistry(session, attempt_dir=tmp_path)

            obs = observer.observe()
            assert obs.has_blocking_overlay is True
            assert obs.active_dialog is not None
            assert "Import CSV" in obs.active_dialog["purpose"]
            # Active dialog scoping filters out occluded background button
            assert all(el.attributes.get("id") != "bg-btn" for el in obs.dom_elements)

            # Clicking dialog button with child span succeeds
            child_btn = next(el for el in obs.dom_elements if el.attributes.get("id") == "child-btn")
            registry.bind(obs)
            res_ok = registry.execute(
                ToolCall(tool_name="click", arguments={"element_ref": child_btn.element_ref, "observation_id": obs.observation_id})
            )
            assert res_ok.success is True
            assert page.evaluate("() => window.childClicked") is True

            # Manually bind occluded background button -> fast hit-test fails in <500ms with dialog diagnostic
            obs.dom_elements.append(
                ElementNode(
                    element_ref=99,
                    tag_name="button",
                    text="Save",
                    attributes={"id": "bg-btn"},
                    bounding_box={"x": 40, "y": 40, "width": 120, "height": 40},
                )
            )
            registry.bind(obs)
            t0 = time.monotonic()
            res_blocked = registry.execute(
                ToolCall(tool_name="click", arguments={"element_ref": 99, "observation_id": obs.observation_id})
            )
            elapsed = time.monotonic() - t0
            assert res_blocked.success is False
            assert elapsed < 1.0
            assert "Import CSV" in res_blocked.error.message
        finally:
            browser.close()


def test_shortcut_normalization_and_iframe_editor_focus(tmp_path):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1000, "height": 700})
            page.set_content("""
                <iframe id="editor-frame" srcdoc="<!doctype html><html><body><div id='ed' contenteditable='true'>Initial text</div></body></html>"></iframe>
            """)
            page.wait_for_timeout(100)
            session = _StaticPageSession(page)
            registry = BrowserToolRegistry(session, attempt_dir=tmp_path)

            # Focus inside same-origin frame editor and verify insert_text reads back from frame
            frame = next(f for f in page.frames if f != page.main_frame)
            frame.locator("#ed").focus()
            ins = registry.execute(ToolCall(tool_name="insert_text", arguments={"text": " plus update"}))
            assert ins.success is True
            assert ins.output["verified"] is True

            # Shortcut aliases normalize properly
            sel_all = registry.execute(ToolCall(tool_name="send_keys", arguments={"keys": "Ctrl+A"}))
            assert sel_all.success is True
            assert sel_all.output["keys"] == "Control+a"

            esc = registry.execute(ToolCall(tool_name="send_keys", arguments={"keys": "Esc"}))
            assert esc.success is True
            assert esc.output["keys"] == "Escape"

            bad = registry.execute(ToolCall(tool_name="send_keys", arguments={"keys": "Click the save button"}))
            assert bad.success is False
        finally:
            browser.close()


def test_wait_for_visible_first_and_new_conditions(tmp_path):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 800, "height": 600})
            page.set_content("""
                <span style="display:none">Status Ready</span>
                <div id="vis">Status Ready</div>
                <div id="save-banner">All changes saved</div>
            """)
            session = _StaticPageSession(page)
            session._downloads.append({"path": str(tmp_path / "out.csv"), "suggested_filename": "out.csv", "completed": True})
            registry = BrowserToolRegistry(session, attempt_dir=tmp_path)
            core = CoreTools(registry.runtime)

            assert core.wait_for("text", "Status Ready", timeout_ms=1500)["condition_met"] is True
            assert core.wait_for("saved_state", "", timeout_ms=1500)["condition_met"] is True
            assert core.wait_for("download_completed", "out.csv", timeout_ms=1500)["condition_met"] is True
        finally:
            browser.close()


def test_mixed_surface_regions_classification():
    regions = classify_surface_regions(
        EditorSignal(large_canvas_count=1, canvas_count=1),
        [ElementNode(element_ref=1, tag_name="button", text="File", in_active_dialog=True)],
        has_blocking_overlay=True,
    )
    assert regions["workspace"] == "canvas"
    assert regions["toolbar"] == "dom"
    assert regions["active_dialog"] == "dom"
