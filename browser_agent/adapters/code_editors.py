from typing import Any, Dict, Optional

from ..models import EditorSignal, PageCapability
from .base import EditorAdapter


def _safe_eval(page: Any, script: str, default: Any = None) -> Any:
    try:
        return page.evaluate(script)
    except Exception:
        return default


class AceEditorAdapter(EditorAdapter):
    name = "ace"
    app_type = "Ace Code Editor"
    capabilities = (PageCapability.CODE_EDITOR,)

    def matches(self, page: Any, signals: Optional[EditorSignal] = None) -> bool:
        if signals and "ace" in signals.editor_markers:
            return True
        return _safe_eval(page, "() => Boolean(document.querySelector('.ace_editor'))", False) is True

    def inspect(self, page: Any) -> Dict[str, Any]:
        info = _safe_eval(
            page,
            """() => {
                const el = document.querySelector('.ace_editor');
                const input = document.querySelector('.ace_text-input');
                return {
                    editor_count: document.querySelectorAll('.ace_editor').length,
                    input_focused: document.activeElement === input,
                    line_count: document.querySelectorAll('.ace_line').length,
                    has_ace_api: Boolean(window.ace && el)
                };
            }""",
            {},
        )
        return {"adapter": self.name, "app_type": self.app_type, **(info or {})}

    def focus_editor(self, page: Any) -> Dict[str, Any]:
        target = page.locator(".ace_text-input").first
        target.wait_for(state="attached", timeout=5000)
        target.focus(timeout=5000)
        if not target.evaluate("(el) => el === el.ownerDocument.activeElement"):
            raise RuntimeError("Ace editor input did not receive focus.")
        return {"focused": True, "target": "ace_text_input", "adapter": self.name}

    def read_content(self, page: Any, scope: str = "main") -> Dict[str, Any]:
        text = _safe_eval(
            page,
            """() => {
                const el = document.querySelector('.ace_editor');
                if (window.ace && el) {
                    try { return window.ace.edit(el).getValue(); } catch (e) {}
                }
                return Array.from(document.querySelectorAll('.ace_line'))
                    .map(n => n.textContent || '')
                    .join('\\n');
            }""",
            "",
        )
        return {"text": str(text or ""), "headings": [], "source": "ace_editor"}


class MonacoAdapter(EditorAdapter):
    name = "monaco"
    app_type = "Monaco Code Editor"
    capabilities = (PageCapability.CODE_EDITOR,)

    def matches(self, page: Any, signals: Optional[EditorSignal] = None) -> bool:
        if signals and "monaco" in signals.editor_markers:
            return True
        return _safe_eval(page, "() => Boolean(document.querySelector('.monaco-editor'))", False) is True

    def inspect(self, page: Any) -> Dict[str, Any]:
        info = _safe_eval(
            page,
            """() => {
                const input = document.querySelector('.monaco-editor textarea.inputarea');
                return {
                    editor_count: document.querySelectorAll('.monaco-editor').length,
                    input_focused: document.activeElement === input,
                    line_count: document.querySelectorAll('.monaco-editor .view-line').length,
                    has_monaco_api: Boolean(window.monaco && window.monaco.editor)
                };
            }""",
            {},
        )
        return {"adapter": self.name, "app_type": self.app_type, **(info or {})}

    def focus_editor(self, page: Any) -> Dict[str, Any]:
        target = page.locator(".monaco-editor textarea.inputarea").first
        target.wait_for(state="attached", timeout=5000)
        target.focus(timeout=5000)
        if not target.evaluate("(el) => el === el.ownerDocument.activeElement"):
            raise RuntimeError("Monaco editor input did not receive focus.")
        return {"focused": True, "target": "monaco_inputarea", "adapter": self.name}

    def read_content(self, page: Any, scope: str = "main") -> Dict[str, Any]:
        text = _safe_eval(
            page,
            """() => {
                if (window.monaco && window.monaco.editor && window.monaco.editor.getModels) {
                    const models = window.monaco.editor.getModels();
                    if (models && models.length) return models[0].getValue();
                }
                return Array.from(document.querySelectorAll('.monaco-editor .view-line'))
                    .map(n => n.textContent || '')
                    .join('\\n');
            }""",
            "",
        )
        return {"text": str(text or ""), "headings": [], "source": "monaco_editor"}


class CodeMirrorAdapter(EditorAdapter):
    name = "codemirror"
    app_type = "CodeMirror Editor"
    capabilities = (PageCapability.CODE_EDITOR,)

    def matches(self, page: Any, signals: Optional[EditorSignal] = None) -> bool:
        if signals and "codemirror" in signals.editor_markers:
            return True
        return (
            _safe_eval(
                page,
                "() => Boolean(document.querySelector('.cm-editor, .CodeMirror'))",
                False,
            )
            is True
        )

    def inspect(self, page: Any) -> Dict[str, Any]:
        info = _safe_eval(
            page,
            """() => {
                const cm6 = document.querySelector('.cm-editor .cm-content');
                const cm5 = document.querySelector('.CodeMirror textarea');
                return {
                    cm6_count: document.querySelectorAll('.cm-editor').length,
                    cm5_count: document.querySelectorAll('.CodeMirror').length,
                    input_focused: document.activeElement === cm6 || document.activeElement === cm5
                };
            }""",
            {},
        )
        return {"adapter": self.name, "app_type": self.app_type, **(info or {})}

    def focus_editor(self, page: Any) -> Dict[str, Any]:
        cm6 = page.locator('.cm-editor .cm-content[contenteditable="true"]').first
        if cm6.count() > 0:
            cm6.focus(timeout=5000)
            if not cm6.evaluate("(el) => el === el.ownerDocument.activeElement"):
                raise RuntimeError("CodeMirror 6 editor did not receive focus.")
            return {"focused": True, "target": "codemirror6", "adapter": self.name}

        cm5 = page.locator(".CodeMirror textarea").first
        cm5.wait_for(state="attached", timeout=5000)
        cm5.focus(timeout=5000)
        if not cm5.evaluate("(el) => el === el.ownerDocument.activeElement"):
            raise RuntimeError("CodeMirror 5 editor did not receive focus.")
        return {"focused": True, "target": "codemirror5", "adapter": self.name}

    def read_content(self, page: Any, scope: str = "main") -> Dict[str, Any]:
        text = _safe_eval(
            page,
            """() => {
                const cm5 = document.querySelector('.CodeMirror');
                if (cm5 && cm5.CodeMirror && cm5.CodeMirror.getValue) {
                    return cm5.CodeMirror.getValue();
                }
                const cm6Lines = document.querySelectorAll('.cm-editor .cm-line');
                if (cm6Lines.length) {
                    return Array.from(cm6Lines).map(n => n.textContent || '').join('\\n');
                }
                const cm6 = document.querySelector('.cm-editor .cm-content');
                if (cm6) return cm6.innerText || cm6.textContent || '';
                return Array.from(document.querySelectorAll('.CodeMirror-line'))
                    .map(n => n.textContent || '')
                    .join('\\n');
            }""",
            "",
        )
        return {"text": str(text or ""), "headings": [], "source": "codemirror"}
