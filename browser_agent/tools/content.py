import re
from typing import Any, Dict
from urllib.parse import urlparse

from ..adapters import AdapterRegistry

CONTENT_JS = r"""
() => {
    const root = document.querySelector('.mw-parser-output') ||
        document.querySelector('article, main, [role="main"]') || document.body;
    if (!root) return {text: '', headings: []};
    const clone = root.cloneNode(true);
    clone.querySelectorAll('script,style,nav,footer,aside,noscript,[hidden],[aria-hidden="true"],.sidebar,.navbox,.infobox,.mw-editsection')
        .forEach(node => node.remove());
    const blockTags = new Set(['div', 'p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'pre', 'td', 'th', 'tr', 'section', 'article', 'header', 'main', 'blockquote']);
    function extractText(node) {
        if (!node) return '';
        if (node.nodeType === Node.TEXT_NODE) return node.textContent || '';
        if (node.nodeType !== Node.ELEMENT_NODE) return '';
        const tag = node.tagName.toLowerCase();
        const parts = [];
        for (const child of node.childNodes) {
            const chunk = extractText(child);
            if (chunk) parts.push(chunk);
        }
        const joined = parts.join(blockTags.has(tag) ? '\n' : ' ');
        return blockTags.has(tag) ? `\n${joined}\n` : joined;
    }
    const text = extractText(clone);
    return {
        text: text.replace(/[ \t]+/g, ' ').replace(/ *\n */g, '\n').replace(/\n{3,}/g, '\n\n').trim(),
        headings: Array.from(root.querySelectorAll('h1,h2,h3'))
            .map(n => n.textContent.trim()).filter(Boolean).slice(0, 60)
    };
}
"""

ACTIVE_EDITOR_JS = r"""
() => {
    const isEditable = (el) => {
        if (!el) return false;
        const tag = el.tagName.toLowerCase();
        const role = (el.getAttribute('role') || '').toLowerCase();
        const type = (el.getAttribute('type') || '').toLowerCase();
        if (tag === 'textarea' || el.isContentEditable) return true;
        if (tag === 'input' && !['button','submit','reset','checkbox','radio','file','hidden'].includes(type)) return true;
        return role === 'textbox' || role === 'searchbox' || role === 'combobox';
    };

    const active = document.activeElement;
    let activeInfo = null;
    if (active && active !== document.body && active !== document.documentElement) {
        const typeAttr = (active.getAttribute('type') || '').toLowerCase();
        const raw = typeAttr === 'password' ? '[REDACTED]' : (active.value ?? active.innerText ?? '');
        const ref = active.getAttribute('data-browser-agent-ref');
        activeInfo = {
            tag_name: active.tagName.toLowerCase(),
            role: active.getAttribute('role') || '',
            label: active.getAttribute('aria-label') || active.getAttribute('placeholder') || '',
            name: active.getAttribute('name') || '',
            element_ref: ref !== null ? Number(ref) : null,
            is_editable: isEditable(active),
            is_contenteditable: Boolean(active.isContentEditable),
            value_preview: String(raw).trim().slice(0, 200),
            in_frame: false,
            frame_id: 'main',
            frame_url: window.location.href
        };
    }

    const textareas = Array.from(document.querySelectorAll('textarea'));
    const hiddenTextareas = textareas.filter(t => {
        const r = t.getBoundingClientRect();
        const s = window.getComputedStyle(t);
        return r.width <= 2 || r.height <= 2 || s.opacity === '0' || r.right < 0 || r.bottom < 0;
    }).length;

    const markers = [];
    if (document.querySelector('.ace_editor')) markers.push('ace');
    if (document.querySelector('.monaco-editor')) markers.push('monaco');
    if (document.querySelector('.cm-editor, .CodeMirror')) markers.push('codemirror');
    if (document.querySelector('iframe.docs-texteventtarget-iframe')) markers.push('docs_texteventtarget');
    if (document.querySelector('.kix-appview-editor')) markers.push('google_docs');
    if (document.querySelector('#waffle-grid-container')) markers.push('google_sheets');
    if (document.querySelector('.punch-viewer-container, #workspace-container')) markers.push('google_slides');
    if (document.querySelector('.ProseMirror')) markers.push('prosemirror');
    if (document.querySelector('.ql-editor')) markers.push('quill');
    if (document.querySelector('.tox-edit-area')) markers.push('tinymce');
    if (document.querySelector('[data-slate-editor="true"]')) markers.push('slate');

    return {
        active_element: activeInfo,
        contenteditable_count: document.querySelectorAll('[contenteditable="true"], [contenteditable=""]').length,
        hidden_textarea_count: hiddenTextareas,
        canvas_count: document.querySelectorAll('canvas').length,
        iframe_count: document.querySelectorAll('iframe').length,
        editor_markers: markers
    };
}
"""


def document_id(page):
    if urlparse(page.url).hostname != "docs.google.com":
        return None
    match = re.search(r"/document/d/([^/]+)", page.url)
    return match.group(1) if match else None


def read_content(page, scope="main"):
    adapter = AdapterRegistry.match(page)
    if adapter is not None:
        return adapter.read_content(page, scope=scope)
    if scope == "body":
        return {
            "text": page.locator("body").inner_text(timeout=10000),
            "headings": [],
            "source": "body",
        }
    return {**page.evaluate(CONTENT_JS), "source": "main"}


def focus_editor(page):
    adapter = AdapterRegistry.match(page)
    if adapter is not None:
        return adapter.focus_editor(page)
    raise ValueError("No editor adapter matched the current page.")


def active_editor_context(page: Any) -> Dict[str, Any]:
    """Inspect active focus across main document and same-origin frames plus editor markers."""
    data = page.evaluate(ACTIVE_EDITOR_JS) or {}
    active = data.get("active_element")

    if active is None or active.get("tag_name") == "iframe":
        try:
            all_frames = list(page.frames)
            main_frame = getattr(page, "main_frame", all_frames[0] if all_frames else None)
            main_netloc = urlparse(getattr(page, "url", "")).netloc.lower()
            for idx, frame in enumerate(all_frames):
                if frame == main_frame:
                    continue
                f_url = frame.url or ""
                f_netloc = urlparse(f_url).netloc.lower()
                if f_netloc and main_netloc and f_netloc != main_netloc:
                    continue
                try:
                    inner = frame.evaluate(ACTIVE_EDITOR_JS) or {}
                    if inner.get("active_element"):
                        f_active = dict(inner["active_element"])
                        f_active["in_frame"] = True
                        f_active["frame_id"] = f"frame-{idx}"
                        f_active["frame_url"] = f_url
                        active = f_active
                        break
                except Exception:
                    continue
        except Exception:
            pass

    data["active_element"] = active
    adapter = AdapterRegistry.match(page)
    if adapter is not None:
        data["adapter"] = adapter.inspect(page)
    return data
