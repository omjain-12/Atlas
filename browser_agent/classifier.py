from typing import Dict, List, Tuple

from .models import (
    AccessibilityNode,
    EditorSignal,
    ElementNode,
    FrameRef,
    PageCapability,
)

CODE_EDITOR_MARKERS = {"ace", "monaco", "codemirror"}
RICH_EDITOR_MARKERS = {
    "google_docs",
    "google_sheets",
    "google_slides",
    "prosemirror",
    "tiptap",
    "quill",
    "tinymce",
    "slate",
    "ckeditor",
    "docs_texteventtarget",
}
INTERACTIVE_AX_ROLES = {
    "button",
    "link",
    "textbox",
    "searchbox",
    "combobox",
    "menuitem",
    "menuitemcheckbox",
    "menuitemradio",
    "checkbox",
    "radio",
    "switch",
    "tab",
    "gridcell",
    "row",
    "option",
    "slider",
    "spinbutton",
    "treeitem",
}


def classify_page(
    editor_signals: EditorSignal,
    dom_elements: List[ElementNode],
    frames: List[FrameRef],
    page_text: str,
    viewport_size: dict,
    accessibility_nodes: List[AccessibilityNode],
) -> Tuple[PageCapability, float, List[str]]:
    """Classify the current page interaction surface from observable signals only."""
    markers = set(editor_signals.editor_markers)
    adapter = editor_signals.active_adapter or ""

    code_hits = sorted(markers & CODE_EDITOR_MARKERS)
    if code_hits or adapter in CODE_EDITOR_MARKERS:
        signals = code_hits or [adapter]
        return PageCapability.CODE_EDITOR, 0.95, signals

    rich_hits = sorted(markers & RICH_EDITOR_MARKERS)
    if rich_hits or adapter in {"google_docs", "google_sheets", "google_slides"}:
        signals = rich_hits or [adapter]
        return PageCapability.RICH_DOCUMENT_EDITOR, 0.92, signals

    if editor_signals.hidden_textarea_count > 0 and editor_signals.contenteditable_count > 0:
        return (
            PageCapability.RICH_DOCUMENT_EDITOR,
            0.78,
            ["hidden_textarea", "contenteditable"],
        )

    main_interactive = [el for el in dom_elements if el.frame_id == "main"]
    frame_interactive = [f for f in frames if not f.is_main and (f.has_editable or f.interactive_count > 0)]

    if editor_signals.large_canvas_count > 0 and len(main_interactive) < 15:
        return (
            PageCapability.CANVAS_APPLICATION,
            0.88,
            [f"large_canvas:{editor_signals.large_canvas_count}", f"main_dom:{len(main_interactive)}"],
        )

    if editor_signals.virtualized_markers:
        return (
            PageCapability.VIRTUALIZED_APPLICATION,
            0.82,
            list(editor_signals.virtualized_markers[:5]),
        )

    if frame_interactive and len(main_interactive) < 10:
        return (
            PageCapability.IFRAME_APPLICATION,
            0.84,
            [f"active_frames:{len(frame_interactive)}"],
        )

    named_ax_interactive = [
        node
        for node in accessibility_nodes
        if node.role.lower() in INTERACTIVE_AX_ROLES and (node.name or node.value)
    ]
    if (len(dom_elements) <= 2 and len(named_ax_interactive) >= 4) or (
        len(dom_elements) < 8 and len(named_ax_interactive) >= len(dom_elements) + 4
    ):
        return (
            PageCapability.ACCESSIBILITY_RICH_APPLICATION,
            0.8,
            [f"ax_interactive:{len(named_ax_interactive)}", f"dom:{len(dom_elements)}"],
        )

    if len(dom_elements) > 0 or len(page_text.strip()) > 40:
        confidence = 0.92 if len(dom_elements) >= 3 else 0.75
        return (
            PageCapability.NORMAL_DOM,
            confidence,
            [f"dom:{len(dom_elements)}", f"text_chars:{len(page_text.strip())}"],
        )

    if viewport_size.get("width", 0) > 0 and viewport_size.get("height", 0) > 0 and editor_signals.has_visual_content:
        return PageCapability.VISUAL_ONLY, 0.7, ["visible_surface_without_semantic_dom"]

    return PageCapability.UNKNOWN, 0.3, ["insufficient_signals"]


def classify_surface_regions(
    editor_signals: EditorSignal,
    dom_elements: List[ElementNode],
    has_blocking_overlay: bool = False,
) -> Dict[str, str]:
    """Identify distinct DOM/visual interaction regions on mixed-surface pages."""
    regions: Dict[str, str] = {}
    if dom_elements:
        regions["controls"] = "dom"
    if editor_signals.large_canvas_count > 0:
        regions["workspace"] = "canvas"
        if dom_elements:
            regions["toolbar"] = "dom"
    if has_blocking_overlay or any(el.in_active_dialog for el in dom_elements):
        regions["active_dialog"] = "dom"
    return regions
