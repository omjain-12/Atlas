import hashlib
import os
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
import uuid

from loguru import logger

from capabilities.runtime_flags import flag_enabled

from .accessibility import fetch_accessibility_tree
from .adapters import AdapterRegistry
from .classifier import classify_page, classify_surface_regions
from .models import (
    BrowserObservation,
    EditorSignal,
    ElementNode,
    FocusedElementInfo,
    FrameRef,
    ObservationConfig,
    PageCapability,
    TabRef,
)
from .session import BrowserSessionManager


BUILD_DOM_TREE_JS = """
({margin, maxElements, maxTextChars, maxHeadings, includeOffscreenImportant, frameId, refOffset, mutateDomRefs, scopeToActiveDialog, observationId}) => {
    const shouldMutateRefs = mutateDomRefs !== false;
    const obsKey = String(observationId || 'default');
    if (!window.__atlasObsNodesByObs) {
        window.__atlasObsNodesByObs = new Map();
    }
    if (refOffset === 0) {
        window.__atlasObsNodesByObs.set(obsKey, new Map());
        if (window.__atlasObsNodesByObs.size > 6) {
            const oldest = window.__atlasObsNodesByObs.keys().next().value;
            window.__atlasObsNodesByObs.delete(oldest);
        }
    } else if (!window.__atlasObsNodesByObs.has(obsKey)) {
        window.__atlasObsNodesByObs.set(obsKey, new Map());
    }
    const obsNodeMap = window.__atlasObsNodesByObs.get(obsKey);
    if (shouldMutateRefs) {
        const previousRefs = document.querySelectorAll('[data-browser-agent-ref]');
        previousRefs.forEach(element => element.removeAttribute('data-browser-agent-ref'));
    }

    const candidates = [];
    const interactiveTags = new Set(['a', 'button', 'input', 'select', 'textarea']);
    const importantRoles = new Set([
        'button', 'link', 'textbox', 'combobox', 'menuitem', 'menuitemcheckbox',
        'menuitemradio', 'searchbox', 'tab', 'checkbox', 'radio', 'switch',
        'option', 'slider', 'treeitem'
    ]);
    const nativeControlSelector = 'a, button, input, select, textarea, [role="button"], [role="link"], [role="textbox"], [role="combobox"], [role="menuitem"], [role="option"]';
    const viewportWidth = window.innerWidth || 0;
    const viewportHeight = window.innerHeight || 0;

    function visible(element) {
        if (element.closest && element.closest('[aria-hidden="true"]')) return false;
        const rect = element.getBoundingClientRect();
        const style = window.getComputedStyle(element);
        return rect.width > 0 && rect.height > 0 &&
            style.visibility !== 'hidden' && style.display !== 'none' && style.opacity !== '0';
    }

    const dialogCandidates = Array.from(document.querySelectorAll(
        '[role="dialog"][aria-modal="true"], dialog[open], [role="alertdialog"], .ReactModal__Overlay, .ReactModalPortal [class*="modal" i]'
    )).filter(d => visible(d));
    const activeDialogEl = dialogCandidates.length ? dialogCandidates[dialogCandidates.length - 1] : null;
    let activeDialog = null;
    if (activeDialogEl) {
        const dHeading = activeDialogEl.querySelector('h1, h2, h3, [role="heading"]');
        const dLabel = (activeDialogEl.getAttribute('aria-label') || (dHeading ? dHeading.innerText : '') || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
        const dText = (activeDialogEl.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 180);
        activeDialog = {
            role: activeDialogEl.getAttribute('role') || activeDialogEl.tagName.toLowerCase(),
            label: dLabel,
            purpose: dLabel || dText
        };
    }

    function getDialogScope(element) {
        const d = element.closest('[role="dialog"], dialog, [role="alertdialog"], [aria-modal="true"]');
        if (!d) return '';
        const h = d.querySelector('h1, h2, h3, [role="heading"]');
        return (d.getAttribute('aria-label') || (h ? h.innerText : '') || d.getAttribute('role') || 'dialog').replace(/\\s+/g, ' ').trim().slice(0, 80);
    }

    function getRecordIdentity(element) {
        const rec = element.closest('[data-id], [data-key], [data-row-id], [data-record-id], [data-asin], [data-job-id], [data-item-id], tr, [role="row"], [role="listitem"], article, [role="article"]');
        if (!rec) return '';
        for (const attr of ['data-id', 'data-key', 'data-row-id', 'data-record-id', 'data-asin', 'data-job-id', 'data-item-id', 'id']) {
            const val = rec.getAttribute(attr);
            if (val) return `${attr}:${val.slice(0, 60)}`;
        }
        const h = rec.querySelector('h1, h2, h3, h4, a[href], td, [role="gridcell"]');
        const txt = ((h ? h.innerText : rec.innerText) || '').replace(/\\s+/g, ' ').trim().slice(0, 60);
        return txt ? `text:${txt}` : '';
    }

    function isEditable(element) {
        const tag = element.tagName.toLowerCase();
        const role = (element.getAttribute('role') || '').toLowerCase();
        const type = (element.getAttribute('type') || '').toLowerCase();
        if (tag === 'textarea' || element.isContentEditable) return true;
        if (tag === 'input' && !['button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'hidden'].includes(type)) {
            return true;
        }
        return role === 'textbox' || role === 'searchbox' || role === 'combobox';
    }

    function inFloatingContainer(element) {
        let cur = element.parentElement;
        for (let i = 0; i < 6 && cur && cur !== document.body; i++) {
            const st = window.getComputedStyle(cur);
            const role = (cur.getAttribute('role') || '').toLowerCase();
            if (role === 'listbox' || role === 'menu' || role === 'dialog') return true;
            if ((st.position === 'absolute' || st.position === 'fixed') &&
                (st.overflowY === 'auto' || st.overflowY === 'scroll' || st.zIndex !== 'auto')) {
                return true;
            }
            cur = cur.parentElement;
        }
        return false;
    }

    function isInteractive(element, style, interactiveAncestor) {
        const tag = element.tagName.toLowerCase();
        const role = (element.getAttribute('role') || '').toLowerCase();
        if (interactiveTags.has(tag) ||
            element.hasAttribute('onclick') ||
            element.isContentEditable ||
            importantRoles.has(role)) {
            return true;
        }
        if (tag === 'html' || tag === 'body') return false;
        const tabIdx = element.getAttribute('tabindex');
        if (tabIdx !== null && tabIdx !== '-1') return true;
        if (element.closest('a, button, select, textarea')) return false;

        const rect = element.getBoundingClientRect();
        const text = (element.innerText || '').trim();
        const hasSemanticLabel = Boolean(
            text || element.getAttribute('aria-label') || element.getAttribute('data-testid')
        );
        if (!hasSemanticLabel) return false;

        // Custom dropdown/menu rows (e.g. React div[role="listitem"] or li inside floating popups)
        if ((role === 'listitem' || tag === 'li') &&
            rect.height <= 140 && rect.width <= 720 &&
            !element.querySelector(nativeControlSelector) &&
            inFloatingContainer(element)) {
            return true;
        }

        // Clickable non-native controls styled with cursor: pointer
        if (style && style.cursor === 'pointer' &&
            rect.width <= viewportWidth * 0.85 && rect.height <= 260 &&
            !element.querySelector(nativeControlSelector)) {
            if (!interactiveAncestor) return true;
            const aRect = interactiveAncestor.getBoundingClientRect();
            const isSubControl = element.children.length <= 2 &&
                rect.width < aRect.width * 0.65 &&
                Boolean(element.getAttribute('data-testid') || element.getAttribute('aria-label'));
            if (isSubControl) return true;
        }
        return false;
    }

    function isImportant(element) {
        const tag = element.tagName.toLowerCase();
        const role = (element.getAttribute('role') || '').toLowerCase();
        const label = `${element.getAttribute('aria-label') || ''} ${element.getAttribute('placeholder') || ''}`.toLowerCase();
        return ['input', 'button', 'select', 'textarea'].includes(tag) ||
            element.isContentEditable ||
            importantRoles.has(role) || label.includes('search') ||
            ((role === 'listitem' || tag === 'li') && inFloatingContainer(element));
    }

    function inArea(rect, areaMargin) {
        return rect.bottom >= -areaMargin && rect.top <= viewportHeight + areaMargin &&
            rect.right >= -areaMargin && rect.left <= viewportWidth + areaMargin;
    }

    function inViewport(rect) {
        return rect.bottom >= 0 && rect.top <= viewportHeight &&
            rect.right >= 0 && rect.left <= viewportWidth;
    }

    function walk(node, interactiveAncestor) {
        if (node.nodeType !== Node.ELEMENT_NODE) return;
        const style = window.getComputedStyle(node);
        let nextAncestor = interactiveAncestor;
        if (visible(node) && isInteractive(node, style, interactiveAncestor)) {
            const rect = node.getBoundingClientRect();
            const important = isImportant(node);
            const buffered = inArea(rect, margin);
            if (buffered || (includeOffscreenImportant && important)) {
                const inMain = Boolean(node.closest('main, article, [role="main"]'));
                const floatingBonus = inFloatingContainer(node) ? 20000 : 0;
                const centerDistance = Math.abs((rect.top + rect.height / 2) - viewportHeight / 2);
                const isPassword = (node.getAttribute('type') || '').toLowerCase() === 'password';
                const rawText = isPassword ? '' : (node.innerText || node.value || '');
                const text = rawText.trim().slice(0, 500);
                const priority =
                    (inViewport(rect) ? 100000 : 0) +
                    (important ? 30000 : 0) +
                    floatingBonus +
                    (inMain ? 10000 : 0) +
                    (text ? 1000 : 0) - centerDistance;
                candidates.push({node, rect, important, inViewport: inViewport(rect), priority});
            }
            nextAncestor = node;
        }
        for (const child of node.children) walk(child, nextAncestor);
    }

    if (document.body) walk(document.body, null);
    let pool = candidates;
    if (scopeToActiveDialog && activeDialogEl) {
        const dialogScoped = candidates.filter(c => activeDialogEl.contains(c.node));
        if (dialogScoped.length > 0) {
            pool = dialogScoped;
        }
    }
    pool.sort((a, b) => b.priority - a.priority);
    const selected = pool.slice(0, maxElements);

    const elements = selected.map((candidate, index) => {
        const element = candidate.node;
        const rect = candidate.rect;
        const refId = refOffset + index;
        obsNodeMap.set(refId, element);
        if (shouldMutateRefs) {
            element.setAttribute('data-browser-agent-ref', refId);
        }
        const typeAttr = (element.getAttribute('type') || '').toLowerCase();
        const isPassword = typeAttr === 'password';
        const ariaLabel = element.getAttribute('aria-label') || '';
        const placeholder = element.getAttribute('placeholder') || '';
        const role = element.getAttribute('role') || '';
        const href = element.getAttribute('href') || '';
        const rawText = isPassword ? '' : (element.innerText || element.value || '');
        const text = rawText.trim().slice(0, 500);
        const label = (ariaLabel || placeholder || text || element.getAttribute('name') || '').slice(0, 200);
        const dialogScope = getDialogScope(element);
        const recordIdentity = getRecordIdentity(element);
        const inActiveDialog = Boolean(activeDialogEl && activeDialogEl.contains(element));
        return {
            element_ref: refId,
            tag_name: element.tagName.toLowerCase(),
            text,
            role,
            label,
            placeholder,
            type: typeAttr,
            href: href.slice(0, 500),
            is_editable: isEditable(element),
            frame_id: frameId,
            dialog_scope: dialogScope,
            record_identity: recordIdentity,
            in_active_dialog: inActiveDialog,
            attributes: {
                href,
                type: typeAttr,
                name: element.getAttribute('name') || '',
                id: element.getAttribute('id') || '',
                placeholder,
                aria_label: ariaLabel,
                role
            },
            is_interactive: true,
            is_visible: true,
            in_viewport: candidate.inViewport,
            bounding_box: {
                x: Math.round(rect.x + window.scrollX),
                y: Math.round(rect.y + window.scrollY),
                width: Math.round(rect.width),
                height: Math.round(rect.height)
            }
        };
    });

    const contentRoot = document.querySelector('main, article, [role="main"]') || document.body;
    let pageText = '';
    if (contentRoot) {
        const contentClone = contentRoot.cloneNode(true);
        contentClone.querySelectorAll('script, style, nav, footer, aside, noscript').forEach(node => node.remove());
        pageText = (contentClone.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, maxTextChars);
    }
    const headings = Array.from(contentRoot?.querySelectorAll('h1, h2, h3') || [])
        .map(node => (node.innerText || '').replace(/\\s+/g, ' ').trim())
        .filter(Boolean)
        .slice(0, maxHeadings);

    const canvases = Array.from(document.querySelectorAll('canvas'));
    const largeCanvases = canvases.filter(c => {
        const r = c.getBoundingClientRect();
        return r.width >= 240 && r.height >= 160 && (
            r.width * r.height >= Math.max(viewportWidth * viewportHeight * 0.25, 45000)
        );
    });
    const textareas = Array.from(document.querySelectorAll('textarea'));
    const hiddenTextareas = textareas.filter(t => {
        const r = t.getBoundingClientRect();
        const s = window.getComputedStyle(t);
        return r.width <= 2 || r.height <= 2 || s.opacity === '0' || r.right < 0 || r.bottom < 0;
    });

    const editorMarkers = [];
    if (document.querySelector('.ace_editor')) editorMarkers.push('ace');
    if (document.querySelector('.monaco-editor')) editorMarkers.push('monaco');
    if (document.querySelector('.cm-editor, .CodeMirror')) editorMarkers.push('codemirror');
    if (document.querySelector('iframe.docs-texteventtarget-iframe')) editorMarkers.push('docs_texteventtarget');
    if (document.querySelector('.kix-appview-editor')) editorMarkers.push('google_docs');
    if (document.querySelector('#waffle-grid-container')) editorMarkers.push('google_sheets');
    if (document.querySelector('.punch-viewer-container, #workspace-container')) editorMarkers.push('google_slides');
    if (document.querySelector('.ProseMirror')) editorMarkers.push('prosemirror');
    if (document.querySelector('.ql-editor')) editorMarkers.push('quill');
    if (document.querySelector('.tox-edit-area')) editorMarkers.push('tinymce');
    if (document.querySelector('[data-slate-editor="true"]')) editorMarkers.push('slate');

    const virtualizedMarkers = [];
    if (document.querySelector('[aria-rowcount], [aria-colcount]')) virtualizedMarkers.push('aria_grid_counts');
    if (document.querySelector('[aria-setsize]')) virtualizedMarkers.push('aria_setsize');
    if (document.querySelector('[role="grid"], [role="treegrid"]')) virtualizedMarkers.push('aria_grid');
    if (document.querySelector('[class*="virtual"], [data-testid*="virtual"]')) virtualizedMarkers.push('virtual_container');

    const active = document.activeElement;
    let focusedElement = null;
    if (active && active !== document.body && active !== document.documentElement) {
        const r = active.getBoundingClientRect();
        const typeAttr = (active.getAttribute('type') || '').toLowerCase();
        const rawVal = typeAttr === 'password' ? '[REDACTED]' : (active.value ?? active.innerText ?? '');
        const refAttr = active.getAttribute('data-browser-agent-ref');
        focusedElement = {
            tag_name: active.tagName.toLowerCase(),
            role: active.getAttribute('role') || '',
            label: active.getAttribute('aria-label') || active.getAttribute('placeholder') || '',
            name: active.getAttribute('name') || '',
            element_ref: refAttr !== null ? Number(refAttr) : null,
            is_editable: isEditable(active),
            is_contenteditable: Boolean(active.isContentEditable),
            in_frame: frameId !== 'main',
            frame_id: frameId,
            frame_url: window.location.href,
            value_preview: String(rawVal).trim().slice(0, 160),
            bounding_box: {
                x: Math.round(r.x),
                y: Math.round(r.y),
                width: Math.round(r.width),
                height: Math.round(r.height)
            }
        };
    }

    const bodyRect = document.body ? document.body.getBoundingClientRect() : {width: 0, height: 0};
    const hasVisualContent = canvases.length > 0 ||
        Boolean(document.querySelector('svg, img, video')) ||
        (bodyRect.width > 0 && bodyRect.height > 0 && Boolean((document.body?.innerText || '').trim()));

    const hasBlockingOverlay = Boolean(activeDialogEl);

    return {
        elements,
        page_text: pageText,
        headings,
        viewport: {width: viewportWidth, height: viewportHeight},
        scroll: {x: Math.round(window.scrollX), y: Math.round(window.scrollY)},
        total_interactive_elements: pool.length,
        included_interactive_elements: elements.length,
        observation_truncated: pool.length > elements.length,
        ready_state: document.readyState,
        has_blocking_overlay: hasBlockingOverlay,
        active_dialog: activeDialog,
        editor_signals: {
            canvas_count: canvases.length,
            large_canvas_count: largeCanvases.length,
            contenteditable_count: document.querySelectorAll('[contenteditable="true"], [contenteditable=""]').length,
            hidden_textarea_count: hiddenTextareas.length,
            iframe_count: document.querySelectorAll('iframe').length,
            virtualized_markers: virtualizedMarkers,
            editor_markers: editorMarkers,
            has_visual_content: hasVisualContent
        },
        focused_element: focusedElement
    };
}
"""


FRAME_INSPECT_JS = """
() => {
    const active = document.activeElement;
    const isInput = active && active !== document.body && active !== document.documentElement;
    const editableCount = document.querySelectorAll('input, textarea, [contenteditable="true"], [contenteditable=""]').length;
    const interactiveCount = document.querySelectorAll('a, button, input, select, textarea, [role="button"], [role="textbox"]').length;
    const signals = [];
    if (editableCount > 0) signals.push('editable');
    if (document.querySelector('canvas')) signals.push('canvas');
    let focused = null;
    if (isInput) {
        const typeAttr = (active.getAttribute('type') || '').toLowerCase();
        const rawVal = typeAttr === 'password' ? '[REDACTED]' : (active.value ?? active.innerText ?? '');
        focused = {
            tag_name: active.tagName.toLowerCase(),
            role: active.getAttribute('role') || '',
            label: active.getAttribute('aria-label') || active.getAttribute('placeholder') || '',
            name: active.getAttribute('name') || '',
            is_editable: Boolean(active.isContentEditable || ['INPUT', 'TEXTAREA'].includes(active.tagName)),
            is_contenteditable: Boolean(active.isContentEditable),
            value_preview: String(rawVal).trim().slice(0, 160)
        };
    }
    return {
        has_editable: editableCount > 0,
        interactive_count: interactiveCount,
        signals,
        focused
    };
}
"""


def _origin(url: str) -> str:
    parsed = urlparse(url or "")
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}".lower()
    return ""


def collect_frames(page: Any) -> tuple[List[FrameRef], Optional[FocusedElementInfo]]:
    frames_out: List[FrameRef] = []
    inner_focus: Optional[FocusedElementInfo] = None
    try:
        raw_frames = list(page.frames)
        main_frame = getattr(page, "main_frame", raw_frames[0] if raw_frames else None)
    except Exception:
        return [], None

    main_origin = _origin(getattr(page, "url", ""))
    for idx, frame in enumerate(raw_frames[:25]):
        is_main = frame == main_frame
        frame_id = "main" if is_main else f"frame-{idx}"
        frame_url = ""
        frame_name = ""
        try:
            frame_url = frame.url or ""
            frame_name = frame.name or ""
        except Exception:
            pass
        frame_origin = _origin(frame_url)
        same_origin = (
            is_main
            or not frame_origin
            or not main_origin
            or frame_origin == main_origin
        )
        has_editable = False
        interactive_count = 0
        signals: List[str] = []
        if not is_main and same_origin:
            try:
                info = frame.evaluate(FRAME_INSPECT_JS) or {}
                has_editable = bool(info.get("has_editable", False))
                interactive_count = int(info.get("interactive_count", 0))
                signals = list(info.get("signals") or [])
                if info.get("focused") and inner_focus is None:
                    f = info["focused"]
                    inner_focus = FocusedElementInfo(
                        **f,
                        in_frame=True,
                        frame_id=frame_id,
                        frame_url=frame_url,
                    )
            except Exception:
                signals.append("inaccessible")
        elif not same_origin:
            signals.append("cross_origin")

        frames_out.append(
            FrameRef(
                frame_id=frame_id,
                name=frame_name[:100],
                url=frame_url[:500],
                origin=frame_origin,
                same_origin=same_origin,
                is_main=is_main,
                has_editable=has_editable,
                interactive_count=interactive_count,
                signals=signals,
            )
        )
    return frames_out, inner_focus


DOM_SETTLE_JS = """
({quietMs, maxWaitMs}) => new Promise((resolve) => {
    const start = Date.now();
    const finish = (settled) => resolve({settled, waitedMs: Date.now() - start});
    const root = document.body || document.documentElement;
    if (!root || typeof MutationObserver === 'undefined') {
        finish(true);
        return;
    }
    let quietTimer = null;
    let maxTimer = null;
    const observer = new MutationObserver(() => {
        clearTimeout(quietTimer);
        quietTimer = setTimeout(() => {
            observer.disconnect();
            clearTimeout(maxTimer);
            finish(true);
        }, quietMs);
    });
    observer.observe(root, {childList: true, subtree: true, attributes: true});
    quietTimer = setTimeout(() => {
        observer.disconnect();
        clearTimeout(maxTimer);
        finish(true);
    }, quietMs);
    maxTimer = setTimeout(() => {
        observer.disconnect();
        clearTimeout(quietTimer);
        finish(false);
    }, maxWaitMs);
})
"""


class BrowserObservationManager:
    def __init__(
        self,
        session_manager: BrowserSessionManager,
        task_id: str = "",
        config: Optional[ObservationConfig] = None,
    ):
        self.session = session_manager
        self.task_id = task_id
        self.config = config or ObservationConfig(
            max_elements=int(os.environ.get("ATLAS_OBSERVATION_MAX_ELEMENTS", "250")),
            viewport_margin=float(os.environ.get("ATLAS_OBSERVATION_VIEWPORT_MARGIN", "1.0")),
            max_text_chars=int(os.environ.get("ATLAS_OBSERVATION_MAX_TEXT_CHARS", "16000")),
            max_headings=int(os.environ.get("ATLAS_OBSERVATION_MAX_HEADINGS", "50")),
            max_accessibility_nodes=int(os.environ.get("ATLAS_OBSERVATION_MAX_AX_NODES", "120")),
            include_offscreen_important=os.environ.get("ATLAS_OBSERVATION_OFFSCREEN_IMPORTANT", "1") == "1",
        )
        self.element_limit = self.config.max_elements
        self.viewport_margin = self.config.viewport_margin
        self._screenshots_enabled = os.environ.get("ATLAS_AGENT_SCREENSHOTS", "0") == "1"
        self._last_url: Optional[str] = None

    def _wait_for_dom_settle(self, page: Any, after_mutation: bool = False) -> None:
        current_url = getattr(page, "url", None)
        if not current_url:
            return
        if not after_mutation and current_url == self._last_url:
            return
        if str(current_url).startswith(("about:", "chrome:")):
            return
        try:
            page.evaluate(DOM_SETTLE_JS, {"quietMs": 150, "maxWaitMs": 550})
        except Exception:
            pass

    def observe(self, include_accessibility: bool = False, after_mutation: bool = False) -> BrowserObservation:
        page = self.session.get_active_page()
        self._wait_for_dom_settle(page, after_mutation=after_mutation)
        self._last_url = getattr(page, "url", None)
        pages = self.session.get_pages()
        tabs = []
        active_tab_id = None
        for index, current_page in enumerate(pages):
            try:
                title = current_page.title()
                url = current_page.url
            except Exception:
                title, url = "", ""
            is_active = current_page == page
            tabs.append(TabRef(tab_id=index, title=title, url=url, active=is_active))
            if is_active:
                active_tab_id = index

        payload: Dict[str, Any] = {}
        browser_errors: List[str] = []
        if hasattr(self.session, "get_page_errors"):
            browser_errors.extend(self.session.get_page_errors(page)[-10:])

        scoped_locators = flag_enabled("ATLAS_SCOPED_LOCATORS_ENABLED", True)
        obs_uuid = str(uuid.uuid4())
        try:
            viewport_size = page.viewport_size or {"width": 1280, "height": 900}
            payload = (
                page.evaluate(
                    BUILD_DOM_TREE_JS,
                    {
                        "margin": max(0.0, self.config.viewport_margin) * max(viewport_size["height"], 1),
                        "maxElements": max(1, self.config.max_elements),
                        "maxTextChars": max(500, self.config.max_text_chars),
                        "maxHeadings": max(5, self.config.max_headings),
                        "includeOffscreenImportant": self.config.include_offscreen_important,
                        "frameId": "main",
                        "refOffset": 0,
                        "mutateDomRefs": not scoped_locators,
                        "scopeToActiveDialog": scoped_locators,
                        "observationId": obs_uuid,
                    },
                )
                or {}
            )
        except Exception as exc:
            browser_errors.append(str(exc))

        page_text = str(payload.get("page_text", ""))
        elements = [ElementNode(**item) for item in payload.get("elements", [])]
        raw_signals = payload.get("editor_signals") or {}
        editor_signals = EditorSignal(**raw_signals) if isinstance(raw_signals, dict) else EditorSignal()

        frames, inner_focus = collect_frames(page)
        if not editor_signals.iframe_count and len(frames) > 1:
            editor_signals.iframe_count = len(frames) - 1

        # Collect interactive elements inside same-origin non-main frames when main DOM is not full.
        remaining = max(0, self.config.max_elements - len(elements))
        total_interactive = int(payload.get("total_interactive_elements", len(elements)))
        truncated = bool(payload.get("observation_truncated", False))
        if remaining > 0 and len(frames) > 1:
            try:
                all_frames = list(page.frames)
                main_frame = getattr(page, "main_frame", all_frames[0] if all_frames else None)
                for idx, frame in enumerate(all_frames):
                    if frame == main_frame or remaining <= 0:
                        continue
                    frame_id = f"frame-{idx}"
                    frame_ref = next((f for f in frames if f.frame_id == frame_id), None)
                    if not frame_ref or not frame_ref.same_origin or not frame_ref.interactive_count:
                        continue
                    try:
                        frame_payload = frame.evaluate(
                            BUILD_DOM_TREE_JS,
                            {
                                "margin": max(0.0, self.config.viewport_margin) * 600,
                                "maxElements": remaining,
                                "maxTextChars": 2000,
                                "maxHeadings": 10,
                                "includeOffscreenImportant": True,
                                "frameId": frame_id,
                                "refOffset": len(elements),
                                "mutateDomRefs": not scoped_locators,
                                "scopeToActiveDialog": scoped_locators,
                                "observationId": obs_uuid,
                            },
                        ) or {}
                        frame_els = [ElementNode(**item) for item in frame_payload.get("elements", [])]
                        elements.extend(frame_els)
                        total_interactive += int(frame_payload.get("total_interactive_elements", len(frame_els)))
                        truncated = truncated or bool(frame_payload.get("observation_truncated", False))
                        remaining = max(0, self.config.max_elements - len(elements))
                        if frame_els and not page_text and frame_payload.get("page_text"):
                            page_text = str(frame_payload["page_text"])[: self.config.max_text_chars]
                    except Exception:
                        continue
            except Exception:
                pass

        focused_raw = payload.get("focused_element")
        focused_element = (
            FocusedElementInfo(**focused_raw) if isinstance(focused_raw, dict) else None
        )
        if inner_focus is not None and (
            focused_element is None or focused_element.tag_name == "iframe"
        ):
            focused_element = inner_focus

        adapter = AdapterRegistry.match(page, editor_signals)
        if adapter:
            editor_signals.active_adapter = adapter.name
            editor_signals.likely_app_type = adapter.app_type

        viewport = payload.get("viewport", {}) or (page.viewport_size or {})
        should_fetch_ax = (
            include_accessibility
            or len(elements) < 8
            or bool(editor_signals.virtualized_markers)
            or editor_signals.contenteditable_count > 0
            or editor_signals.large_canvas_count > 0
        )

        accessibility_nodes = []
        ax_truncated = False
        ax_summary = None
        if should_fetch_ax:
            accessibility_nodes, ax_total, ax_truncated, ax_source = fetch_accessibility_tree(
                page, max_nodes=self.config.max_accessibility_nodes
            )
            ax_summary = (
                f"{len(accessibility_nodes)}/{ax_total} nodes via {ax_source}"
                if ax_total
                else f"empty ({ax_source})"
            )
        else:
            ax_summary = "skipped (strong DOM coverage; use inspect_accessibility if needed)"

        capability, cap_confidence, cap_signals = classify_page(
            editor_signals=editor_signals,
            dom_elements=elements,
            frames=frames,
            page_text=page_text,
            viewport_size=viewport,
            accessibility_nodes=accessibility_nodes,
        )
        has_blocking_overlay = bool(payload.get("has_blocking_overlay", False))
        surface_regions = classify_surface_regions(
            editor_signals=editor_signals,
            dom_elements=elements,
            has_blocking_overlay=has_blocking_overlay,
        )

        ready_state = payload.get("ready_state", "complete")
        obs_confidence = 0.95
        if ready_state == "loading":
            obs_confidence -= 0.25
        if browser_errors:
            obs_confidence -= 0.1
        if capability == PageCapability.UNKNOWN:
            obs_confidence -= 0.3
        obs_confidence = max(0.1, round(obs_confidence, 2))

        fingerprint_source = (
            f"{page.url}|{len(elements)}|{capability.value}|"
            f"{focused_element.tag_name if focused_element else ''}|{page_text[:3000]}"
        )
        fingerprint = hashlib.sha256(fingerprint_source.encode("utf-8")).hexdigest()[:16]

        try:
            title = page.title()
        except Exception:
            title = ""

        logger.debug(
            "Observed url={} capability={} elements={}/{} text_chars={} truncated={}",
            page.url,
            capability.value,
            len(elements),
            total_interactive,
            len(page_text),
            truncated,
        )

        return BrowserObservation(
            observation_id=obs_uuid,
            url=page.url,
            title=title,
            tabs=tabs,
            active_tab_id=active_tab_id,
            dom_elements=elements,
            viewport_size=viewport,
            scroll_position=payload.get("scroll", {}),
            page_text=page_text,
            browser_errors=browser_errors,
            page_fingerprint=fingerprint,
            headings=payload.get("headings", []),
            total_interactive_elements=total_interactive,
            included_interactive_elements=len(elements),
            observation_truncated=truncated,
            page_capability=capability,
            capability_confidence=cap_confidence,
            capability_signals=cap_signals,
            observation_confidence=obs_confidence,
            focused_element=focused_element,
            frames=frames,
            editor_signals=editor_signals,
            accessibility_summary=ax_summary,
            accessibility_nodes=accessibility_nodes,
            accessibility_truncated=ax_truncated,
            has_blocking_overlay=has_blocking_overlay,
            active_dialog=payload.get("active_dialog") if isinstance(payload.get("active_dialog"), dict) else None,
            surface_regions=surface_regions,
        )
