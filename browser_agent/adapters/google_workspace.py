import re
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from ..models import EditorSignal, PageCapability
from .base import EditorAdapter


def _safe_eval(page: Any, script: str, default: Any = None) -> Any:
    try:
        return page.evaluate(script)
    except Exception:
        return default


def _google_doc_id(url: str, segment: str) -> Optional[str]:
    if urlparse(url).hostname != "docs.google.com":
        return None
    match = re.search(rf"/{segment}/d/([^/]+)", url)
    return match.group(1) if match else None


class GoogleDocsAdapter(EditorAdapter):
    name = "google_docs"
    app_type = "Google Docs"
    site_specific = True
    capabilities = (PageCapability.RICH_DOCUMENT_EDITOR,)

    def matches(self, page: Any, signals: Optional[EditorSignal] = None) -> bool:
        if signals and (
            "google_docs" in signals.editor_markers
            or "docs_texteventtarget" in signals.editor_markers
        ):
            return bool(_google_doc_id(getattr(page, "url", ""), "document"))
        doc_id = _google_doc_id(getattr(page, "url", ""), "document")
        if not doc_id:
            return False
        has_dom = _safe_eval(
            page,
            "() => Boolean(document.querySelector('iframe.docs-texteventtarget-iframe, .kix-appview-editor'))",
            False,
        )
        return has_dom is True

    def inspect(self, page: Any) -> Dict[str, Any]:
        doc_id = _google_doc_id(getattr(page, "url", ""), "document")
        info = _safe_eval(
            page,
            """() => ({
                has_editor_iframe: Boolean(document.querySelector('iframe.docs-texteventtarget-iframe')),
                has_kix: Boolean(document.querySelector('.kix-appview-editor')),
                title: (document.querySelector('.docs-title-input')?.value || '').trim()
            })""",
            {},
        )
        return {
            "adapter": self.name,
            "app_type": self.app_type,
            "document_id": doc_id,
            **(info if isinstance(info, dict) else {}),
        }

    def focus_editor(self, page: Any) -> Dict[str, Any]:
        if not _google_doc_id(getattr(page, "url", ""), "document"):
            raise ValueError("Google Docs editor is not open on this page.")
        frame = page.frame_locator("iframe.docs-texteventtarget-iframe")
        editor = frame.locator('[contenteditable="true"]')
        editor.wait_for(state="attached", timeout=10000)
        editor.focus(timeout=10000)
        if not editor.evaluate("(el) => el === el.ownerDocument.activeElement"):
            raise RuntimeError("Google Docs editor did not receive focus.")
        return {"focused": True, "target": "document_editor", "adapter": self.name}

    def read_content(self, page: Any, scope: str = "main") -> Dict[str, Any]:
        doc_id = _google_doc_id(getattr(page, "url", ""), "document")
        if doc_id:
            try:
                response = page.context.request.get(
                    f"https://docs.google.com/document/d/{doc_id}/export?format=txt",
                    timeout=15000,
                )
                if response.ok and "text/html" not in response.headers.get("content-type", ""):
                    return {
                        "text": response.text(),
                        "headings": [],
                        "source": "document_text_export",
                    }
            except Exception:
                pass
        fallback = _safe_eval(
            page,
            """() => {
                const nodes = document.querySelectorAll('[role="textbox"], [contenteditable="true"], .kix-paragraphrenderer');
                return Array.from(nodes).map(n => (n.innerText || n.textContent || '').trim()).filter(Boolean).join('\\n');
            }""",
            "",
        )
        return {
            "text": str(fallback or ""),
            "headings": [],
            "source": "document_dom_fallback",
        }

    def verify_change(
        self,
        page: Any,
        expected_text: str,
        before_text: Optional[str] = None,
    ) -> Dict[str, Any]:
        norm_expected = " ".join(expected_text.split())
        actual = ""
        for attempt in range(6):
            if attempt > 0:
                page.wait_for_timeout(1000)
            actual = self.read_content(page).get("text", "")
            norm_actual = " ".join(actual.split())
            if norm_expected in norm_actual and (before_text is None or actual != before_text):
                return {
                    "verified": True,
                    "actual_chars": len(actual),
                    "source": "document_text_export",
                }
        return {
            "verified": False,
            "actual_chars": len(actual),
            "source": "document_text_export",
        }


class GoogleSheetsAdapter(EditorAdapter):
    name = "google_sheets"
    app_type = "Google Sheets"
    site_specific = True
    capabilities = (PageCapability.VIRTUALIZED_APPLICATION, PageCapability.RICH_DOCUMENT_EDITOR)

    def matches(self, page: Any, signals: Optional[EditorSignal] = None) -> bool:
        if signals and "google_sheets" in signals.editor_markers:
            return True
        if not _google_doc_id(getattr(page, "url", ""), "spreadsheets"):
            return False
        has_dom = _safe_eval(
            page,
            "() => Boolean(document.querySelector('#waffle-grid-container, .cell-input, #t-name-box'))",
            False,
        )
        return has_dom is True

    def inspect(self, page: Any) -> Dict[str, Any]:
        info = _safe_eval(
            page,
            """() => {
                const nameBox = document.querySelector('#t-name-box');
                const formula = document.querySelector('.cell-input');
                return {
                    active_cell: nameBox ? (nameBox.value || nameBox.textContent || '').trim() : '',
                    formula_text: formula ? (formula.innerText || formula.textContent || '').trim() : '',
                    has_grid: Boolean(document.querySelector('#waffle-grid-container'))
                };
            }""",
            {},
        )
        return {
            "adapter": self.name,
            "app_type": self.app_type,
            **(info if isinstance(info, dict) else {}),
        }

    def focus_editor(self, page: Any) -> Dict[str, Any]:
        target = page.locator(".cell-input").first
        if target.count() > 0:
            target.focus(timeout=5000)
            return {"focused": True, "target": "formula_bar", "adapter": self.name}
        grid = page.locator("#waffle-grid-container").first
        grid.wait_for(state="attached", timeout=5000)
        grid.focus(timeout=5000)
        return {"focused": True, "target": "sheets_grid", "adapter": self.name}

    def read_content(self, page: Any, scope: str = "main") -> Dict[str, Any]:
        doc_id = _google_doc_id(getattr(page, "url", ""), "spreadsheets")
        if doc_id:
            try:
                response = page.context.request.get(
                    f"https://docs.google.com/spreadsheets/d/{doc_id}/export?format=csv",
                    timeout=10000,
                )
                if response.ok and "text/html" not in response.headers.get("content-type", ""):
                    return {
                        "text": response.text(),
                        "headings": [],
                        "source": "spreadsheet_csv_export",
                    }
            except Exception:
                pass
        state = self.inspect(page)
        parts = [
            f"Active cell: {state.get('active_cell', '')}" if state.get("active_cell") else "",
            f"Formula bar: {state.get('formula_text', '')}" if state.get("formula_text") else "",
        ]
        return {
            "text": "\n".join(p for p in parts if p),
            "headings": [],
            "source": "sheets_dom",
        }


class GoogleSlidesAdapter(EditorAdapter):
    name = "google_slides"
    app_type = "Google Slides"
    site_specific = True
    capabilities = (PageCapability.RICH_DOCUMENT_EDITOR, PageCapability.CANVAS_APPLICATION)

    def matches(self, page: Any, signals: Optional[EditorSignal] = None) -> bool:
        if signals and "google_slides" in signals.editor_markers:
            return True
        if not _google_doc_id(getattr(page, "url", ""), "presentation"):
            return False
        has_dom = _safe_eval(
            page,
            "() => Boolean(document.querySelector('.punch-viewer-container, #workspace-container, #filmstrip'))",
            False,
        )
        return has_dom is True

    def inspect(self, page: Any) -> Dict[str, Any]:
        info = _safe_eval(
            page,
            """() => ({
                has_workspace: Boolean(document.querySelector('#workspace-container')),
                has_filmstrip: Boolean(document.querySelector('#filmstrip')),
                has_editor_iframe: Boolean(document.querySelector('iframe.docs-texteventtarget-iframe'))
            })""",
            {},
        )
        return {
            "adapter": self.name,
            "app_type": self.app_type,
            **(info if isinstance(info, dict) else {}),
        }

    def focus_editor(self, page: Any) -> Dict[str, Any]:
        iframe = page.locator("iframe.docs-texteventtarget-iframe")
        if iframe.count() > 0:
            editor = page.frame_locator("iframe.docs-texteventtarget-iframe").locator('[contenteditable="true"]')
            editor.focus(timeout=5000)
            return {"focused": True, "target": "slides_text_editor", "adapter": self.name}
        workspace = page.locator("#workspace-container").first
        workspace.wait_for(state="attached", timeout=5000)
        workspace.focus(timeout=5000)
        return {"focused": True, "target": "slides_workspace", "adapter": self.name}

    def read_content(self, page: Any, scope: str = "main") -> Dict[str, Any]:
        text = _safe_eval(
            page,
            """() => {
                const nodes = document.querySelectorAll('.sketchy-text-content-wrapper text, .punch-viewer-speakernotes-text, [role="textbox"]');
                return Array.from(nodes).map(n => (n.textContent || '').trim()).filter(Boolean).join('\\n');
            }""",
            "",
        )
        return {
            "text": str(text or ""),
            "headings": [],
            "source": "slides_dom",
        }
