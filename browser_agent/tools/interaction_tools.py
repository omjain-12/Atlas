import re
from typing import List, Literal, Optional, Union

from capabilities.budget import clamp_timeout_ms
from capabilities.runtime_flags import flag_enabled

from ..adapters import AdapterRegistry
from ..models import InteractionMethod, RiskLevel, VerificationLevel
from .base import action
from .content import active_editor_context

_MODIFIER_ALIASES = {
    "ctrl": "Control",
    "control": "Control",
    "controlormeta": "ControlOrMeta",
    "ctrlormeta": "ControlOrMeta",
    "cmd": "Meta",
    "command": "Meta",
    "win": "Meta",
    "super": "Meta",
    "meta": "Meta",
    "alt": "Alt",
    "opt": "Alt",
    "option": "Alt",
    "shift": "Shift",
}
_KEY_ALIASES = {
    "enter": "Enter",
    "return": "Enter",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "bksp": "Backspace",
    "backspace": "Backspace",
    "del": "Delete",
    "delete": "Delete",
    "ins": "Insert",
    "insert": "Insert",
    "space": "Space",
    "spacebar": "Space",
    "home": "Home",
    "end": "End",
    "pgup": "PageUp",
    "pageup": "PageUp",
    "pgdn": "PageDown",
    "pagedown": "PageDown",
    "up": "ArrowUp",
    "arrowup": "ArrowUp",
    "down": "ArrowDown",
    "arrowdown": "ArrowDown",
    "left": "ArrowLeft",
    "arrowleft": "ArrowLeft",
    "right": "ArrowRight",
    "arrowright": "ArrowRight",
}


class InteractionTools:
    def __init__(self, runtime):
        self.runtime = runtime

    @action(interaction_method=InteractionMethod.DOM)
    def focus(self, element_ref: int, observation_id: str):
        """Focus a current observed input or editable target."""
        handle = self.runtime.target(element_ref, observation_id)
        if hasattr(handle, "scroll_into_view_if_needed"):
            try:
                handle.scroll_into_view_if_needed(timeout=5000)
            except Exception:
                pass
        handle.focus()
        focused = handle.evaluate("(el) => el === el.ownerDocument.activeElement")
        if not focused:
            handle.evaluate("(el) => el.focus()")
            focused = handle.evaluate("(el) => el === el.ownerDocument.activeElement")
        if not focused:
            raise RuntimeError("Target did not receive focus.")
        return {
            "focused": True,
            "element_ref": element_ref,
            "verification_level": VerificationLevel.OBSERVED.value,
        }

    @action(mutating=False, interaction_method=InteractionMethod.ACCESSIBILITY)
    def focus_active(self, focus_editor: bool = False):
        """Inspect active focus across frames and editor markers; optionally focus a detected editor."""
        page = self.runtime.session.get_active_page()
        if focus_editor:
            adapter = AdapterRegistry.match(page)
            if adapter is not None:
                focus_result = adapter.focus_editor(page)
                context = active_editor_context(page)
                context["focus_result"] = focus_result
                context["interaction_method"] = InteractionMethod.ADAPTER.value
                context["verification_level"] = VerificationLevel.OBSERVED.value
                return context

            focused_generic = page.evaluate(
                """() => {
                    const candidate = document.querySelector('[contenteditable="true"], textarea, input:not([type="hidden"])');
                    if (!candidate) return false;
                    candidate.focus();
                    return document.activeElement === candidate;
                }"""
            )
            context = active_editor_context(page)
            context["focus_result"] = {"focused": bool(focused_generic), "target": "generic_editable"}
            context["interaction_method"] = InteractionMethod.KEYBOARD.value
            return context

        return active_editor_context(page)

    @staticmethod
    def _unpack_xy(
        x: Optional[Union[float, List[float]]],
        y: Optional[float],
    ) -> tuple[Optional[float], Optional[float]]:
        if isinstance(x, (list, tuple)):
            if len(x) != 2:
                raise ValueError("Coordinate list x must have exactly 2 numbers [x, y].")
            if y is not None and float(y) != float(x[1]):
                raise ValueError("Provide x and y as separate numbers, or a single [x, y] pair.")
            return float(x[0]), float(x[1])
        return x, y

    def _perform_click(
        self,
        element_ref: Optional[int],
        observation_id: Optional[str],
        x: Optional[Union[float, List[float]]],
        y: Optional[float],
        screenshot_id: Optional[str],
        button: Literal["left", "right", "middle"],
        click_count: int,
        normalized: bool = False,
    ):
        if not 1 <= click_count <= 3:
            raise ValueError("click_count must be between 1 and 3.")

        x, y = self._unpack_xy(x, y)
        has_element = element_ref is not None
        has_coords = x is not None or y is not None or screenshot_id is not None
        if has_element and has_coords:
            raise ValueError("Provide either element_ref/observation_id or x/y/screenshot_id, not both.")
        if not has_element and not has_coords:
            raise ValueError("Provide element_ref+observation_id or x+y+screenshot_id.")

        page = self.runtime.session.get_active_page()
        before = page.url
        old_pages = self.runtime.session.get_pages()

        if has_element:
            handle = self.runtime.target(element_ref, observation_id)
            fast_hit = flag_enabled("ATLAS_FAST_HIT_TEST_ENABLED", True)
            click_timeout_ms = clamp_timeout_ms(3000 if fast_hit else 10000, minimum_ms=500)
            hit_info = None
            if fast_hit:
                if hasattr(handle, "scroll_into_view_if_needed"):
                    try:
                        handle.scroll_into_view_if_needed(timeout=1500)
                    except Exception:
                        pass
                try:
                    raw_hit = handle.evaluate(
                        """(el) => {
                            const r = el.getBoundingClientRect();
                            if (r.width <= 0 || r.height <= 0) return {status: 'invisible'};
                            const cx = Math.min(Math.max(r.left + r.width / 2, 1), Math.max(window.innerWidth - 1, 1));
                            const cy = Math.min(Math.max(r.top + r.height / 2, 1), Math.max(window.innerHeight - 1, 1));
                            const hits = document.elementsFromPoint(cx, cy);
                            if (!hits || !hits.length) return {status: 'ok', cx, cy, insideChild: false};
                            const top = hits[0];
                            if (top === el || el.contains(top) || top.contains(el)) {
                                return {status: 'ok', cx, cy, insideChild: top !== el && el.contains(top)};
                            }
                            const dialog = top.closest('[role="dialog"], dialog, [role="alertdialog"], [aria-modal="true"], [class*="modal" i], [class*="overlay" i], [class*="backdrop" i]');
                            const blocker = dialog || top;
                            const role = blocker.getAttribute('aria-label') || blocker.getAttribute('role') || blocker.tagName.toLowerCase();
                            const text = (blocker.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 140);
                            return {status: 'blocked', cx, cy, blockerRole: role, blockerTag: blocker.tagName.toLowerCase(), blockerText: text, isDialog: Boolean(dialog)};
                        }"""
                    )
                    if isinstance(raw_hit, dict) and "status" in raw_hit:
                        hit_info = raw_hit
                except Exception:
                    hit_info = None

            if isinstance(hit_info, dict) and hit_info.get("status") == "blocked":
                purpose = hit_info.get("blockerText") or hit_info.get("blockerTag") or "overlay"
                role = hit_info.get("blockerRole") or "surface"
                raise RuntimeError(
                    f"Target click blocked by {role} ({purpose}) at ({round(hit_info['cx'])}, {round(hit_info['cy'])}). "
                    "Inspect its purpose and interact inside it or dismiss it explicitly."
                )

            try:
                if click_count == 2 and button == "left":
                    handle.dblclick(timeout=click_timeout_ms)
                else:
                    handle.click(button=button, click_count=click_count, timeout=click_timeout_ms)
            except Exception:
                if isinstance(hit_info, dict) and hit_info.get("status") == "ok" and hit_info.get("insideChild"):
                    page.mouse.click(hit_info["cx"], hit_info["cy"], button=button, click_count=click_count)
                else:
                    raise
            method = InteractionMethod.DOM
            visual_action = False
        else:
            px, py = self.runtime.resolve_coordinates(
                screenshot_id, x=x, y=y, normalized=normalized
            )
            page.mouse.click(px, py, button=button, click_count=click_count)
            method = InteractionMethod.SCREENSHOT
            visual_action = True

        new_pages = [p for p in self.runtime.session.get_pages() if p not in old_pages]
        if new_pages:
            self.runtime.session.switch_tab(
                self.runtime.session.get_pages().index(new_pages[-1])
            )
        return {
            "executed": True,
            "before_url": before,
            "url": self.runtime.session.get_active_page().url,
            "new_tabs": len(new_pages),
            "button": button,
            "click_count": click_count,
            "visual_action": visual_action,
            "interaction_method": method.value,
            "verified": False,
            "verification_level": VerificationLevel.EXECUTED.value,
        }

    @action(ends_batch=True, interaction_method=InteractionMethod.DOM)
    def click(
        self,
        element_ref: Optional[int] = None,
        observation_id: Optional[str] = None,
        x: Optional[Union[float, List[float]]] = None,
        y: Optional[float] = None,
        screenshot_id: Optional[str] = None,
        button: Literal["left", "right", "middle"] = "left",
        click_count: int = 1,
        normalized: bool = False,
    ):
        """Click EITHER a current element (element_ref+observation_id) OR fresh screenshot coordinates (x+y+screenshot_id), never both. Coordinates are CSS viewport pixels unless normalized=True (0..1000)."""
        return self._perform_click(
            element_ref, observation_id, x, y, screenshot_id, button, click_count, normalized
        )

    @action(ends_batch=True, interaction_method=InteractionMethod.DOM)
    def double_click(
        self,
        element_ref: Optional[int] = None,
        observation_id: Optional[str] = None,
        x: Optional[Union[float, List[float]]] = None,
        y: Optional[float] = None,
        screenshot_id: Optional[str] = None,
        normalized: bool = False,
    ):
        """Double-click EITHER a current element OR fresh screenshot coordinates, never both. Coordinates are CSS viewport pixels unless normalized=True (0..1000)."""
        return self._perform_click(
            element_ref, observation_id, x, y, screenshot_id, "left", 2, normalized
        )

    @action(ends_batch=True, interaction_method=InteractionMethod.DOM)
    def right_click(
        self,
        element_ref: Optional[int] = None,
        observation_id: Optional[str] = None,
        x: Optional[Union[float, List[float]]] = None,
        y: Optional[float] = None,
        screenshot_id: Optional[str] = None,
        normalized: bool = False,
    ):
        """Right-click EITHER a current element OR fresh screenshot coordinates, never both. Warning: native browser OS context menus cannot be seen or clicked by Playwright."""
        res = self._perform_click(
            element_ref, observation_id, x, y, screenshot_id, "right", 1, normalized
        )
        res["warning"] = (
            "Native browser OS context menus (e.g. 'Save image as') cannot be seen or clicked by Playwright. "
            "Use download_url or DOM links/buttons instead."
        )
        return res

    @action(ends_batch=True, interaction_method=InteractionMethod.SCREENSHOT)
    def move_pointer(
        self,
        x: Union[float, List[float]],
        y: Optional[float] = None,
        screenshot_id: str = "",
        normalized: bool = False,
    ):
        """Move the mouse pointer to fresh screenshot coordinates (CSS viewport pixels unless normalized=True for 0..1000)."""
        x, y = self._unpack_xy(x, y)
        px, py = self.runtime.resolve_coordinates(
            screenshot_id, x=x, y=y, normalized=normalized
        )
        page = self.runtime.session.get_active_page()
        page.mouse.move(px, py)
        return {
            "executed": True,
            "x": px,
            "y": py,
            "visual_action": True,
            "interaction_method": InteractionMethod.SCREENSHOT.value,
            "verification_level": VerificationLevel.EXECUTED.value,
        }

    @action(ends_batch=True, interaction_method=InteractionMethod.MOUSE)
    def drag(
        self,
        start_element_ref: Optional[int] = None,
        end_element_ref: Optional[int] = None,
        observation_id: Optional[str] = None,
        start_x: Optional[float] = None,
        start_y: Optional[float] = None,
        end_x: Optional[float] = None,
        end_y: Optional[float] = None,
        screenshot_id: Optional[str] = None,
        steps: int = 10,
        normalized: bool = False,
    ):
        """Drag between two observed elements OR two fresh screenshot coordinates (CSS viewport pixels unless normalized=True for 0..1000)."""
        if not 1 <= steps <= 30:
            raise ValueError("steps must be between 1 and 30.")
        page = self.runtime.session.get_active_page()

        if start_element_ref is not None and end_element_ref is not None:
            start_handle = self.runtime.target(start_element_ref, observation_id)
            end_handle = self.runtime.target(end_element_ref, observation_id)
            s_box = start_handle.bounding_box()
            e_box = end_handle.bounding_box()
            if not s_box or not e_box:
                raise ValueError("Both drag elements must have visible bounding boxes.")
            sx = round(s_box["x"] + s_box["width"] / 2)
            sy = round(s_box["y"] + s_box["height"] / 2)
            ex = round(e_box["x"] + e_box["width"] / 2)
            ey = round(e_box["y"] + e_box["height"] / 2)
            method = InteractionMethod.DOM
        else:
            sx, sy = self.runtime.resolve_coordinates(
                screenshot_id, x=start_x, y=start_y, normalized=normalized
            )
            ex, ey = self.runtime.resolve_coordinates(
                screenshot_id, x=end_x, y=end_y, normalized=normalized
            )
            method = InteractionMethod.SCREENSHOT

        page.mouse.move(sx, sy)
        page.mouse.down()
        page.mouse.move(ex, ey, steps=steps)
        page.mouse.up()
        return {
            "executed": True,
            "start": {"x": sx, "y": sy},
            "end": {"x": ex, "y": ey},
            "interaction_method": method.value,
            "verification_level": VerificationLevel.EXECUTED.value,
        }

    @action(ends_batch=False, interaction_method=InteractionMethod.DOM)
    def input(
        self,
        element_ref: int,
        observation_id: str,
        text: str = "",
        clear: bool = True,
        source_id: Optional[str] = None,
    ):
        """Fill a known input/editable target (from literal text or authorized source_id); read back to verify."""
        page_url = ""
        try:
            page_url = str(getattr(self.runtime.session.get_active_page(), "url", "") or "")
        except Exception:
            page_url = ""
        self.runtime.revalidate_memory_grant(operation="input", target_url=page_url)
        if source_id:
            text = self.runtime.resolve_text_grant(source_id)
        handle = self.runtime.target(element_ref, observation_id)
        meta = handle.evaluate(
            """(el) => {
                const tag = el.tagName.toLowerCase();
                const type = (el.getAttribute('type') || '').toLowerCase();
                const role = (el.getAttribute('role') || '').toLowerCase();
                const editable = Boolean(
                    el.isContentEditable ||
                    tag === 'textarea' ||
                    (tag === 'input' && !['button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'hidden'].includes(type)) ||
                    ['textbox', 'searchbox', 'combobox'].includes(role)
                );
                return {
                    isPassword: type === 'password',
                    previous: el.value ?? el.innerText ?? '',
                    editable,
                    nativeOnly: tag === 'input' && ['date', 'datetime-local', 'month', 'week', 'time', 'color', 'range'].includes(type),
                };
            }"""
        )
        is_password = bool(meta.get("isPassword"))
        previous = str(meta.get("previous") or "")
        expected = text if clear else previous + text

        if not meta.get("editable") or meta.get("nativeOnly"):
            handle.fill(expected, timeout=10000)
        else:
            page = self.runtime.session.get_active_page()
            # Click to activate pointer/React state and open autocomplete popups, then type via keyboard.
            try:
                handle.click(timeout=2000)
            except Exception:
                handle.focus()
            if clear:
                if previous:
                    page.keyboard.press("ControlOrMeta+a")
                    page.keyboard.press("Backspace")
            elif previous:
                page.keyboard.press("End")
            if text:
                page.keyboard.insert_text(text)

            actual = handle.evaluate("(el) => el.value ?? el.innerText ?? ''")
            if actual != expected:
                handle.fill(expected, timeout=10000)

        actual = handle.evaluate("(el) => el.value ?? el.innerText ?? ''")
        if actual != expected:
            raise RuntimeError("Input was sent but the field value did not match.")
        self.runtime.mark_protected_tab()
        redact_evidence_value = is_password
        try:
            from memory.retention import get_retention_context

            rctx = get_retention_context()
            if rctx is not None and (rctx.content_suppressed or rctx.diagnostic_mode == "minimized"):
                redact_evidence_value = True
        except Exception:
            pass
        evidence_payload = {
            "url": self.runtime.session.get_active_page().url,
            "characters": len(actual),
            "value": "[REDACTED]" if redact_evidence_value else actual,
            "element_ref": element_ref,
        }
        if source_id:
            evidence_payload["source_id"] = source_id
        evidence_id = self.runtime.remember_evidence(
            "input",
            evidence_payload,
            verification_level=VerificationLevel.VERIFIED,
        )
        return {
            "verified": True,
            "verification_level": VerificationLevel.VERIFIED.value,
            "characters": len(actual),
            "evidence_id": evidence_id,
        }

    @action(ends_batch=True, interaction_method=InteractionMethod.KEYBOARD)
    def insert_text(self, text: str = "", source_id: Optional[str] = None):
        """Insert exact text (directly or from authorized source_id) into the focused editor without using clipboard."""
        page = self.runtime.session.get_active_page()
        self.runtime.revalidate_memory_grant(
            operation="insert_text",
            target_url=str(getattr(page, "url", "") or ""),
        )
        if source_id:
            text = self.runtime.resolve_text_grant(source_id)
        if not text or len(text) > 50000:
            raise ValueError("Text must contain 1–50000 characters.")
        adapter = AdapterRegistry.match(page)

        if adapter is not None:
            before = adapter.read_content(page).get("text", "")
            adapter.focus_editor(page)
            page.keyboard.insert_text(text)
            verification = adapter.verify_change(page, text, before_text=before)
            verified = bool(verification.get("verified"))
            method = InteractionMethod.ADAPTER
        else:
            context = active_editor_context(page)
            active = context.get("active_element")
            if not active or not active.get("is_editable"):
                active_tag = active.get("tag_name") if active else "none"
                raise ValueError(f"Focus an input or editor before inserting text (active={active_tag}).")
            page.keyboard.insert_text(text)
            updated = active_editor_context(page).get("active_element") or {}
            actual = updated.get("value_preview", "")
            frame_id = active.get("frame_id", "main")
            if frame_id == "main":
                actual = page.evaluate(
                    "() => document.activeElement?.value ?? document.activeElement?.innerText ?? ''"
                )
            elif hasattr(self.runtime, "_frame_map"):
                target_frame = self.runtime._frame_map(page).get(frame_id)
                if target_frame is not None:
                    try:
                        frame_val = target_frame.evaluate(
                            "() => document.activeElement?.value ?? document.activeElement?.innerText ?? ''"
                        )
                        if isinstance(frame_val, str) and frame_val:
                            actual = frame_val
                    except Exception:
                        pass
            verified = " ".join(text.split()) in " ".join(str(actual).split())
            method = InteractionMethod.KEYBOARD

        if not verified:
            return {
                "executed": True,
                "verified": False,
                "verification_level": VerificationLevel.EXECUTED.value,
                "interaction_method": method.value,
                "characters_sent": len(text),
                "message": "Insertion could not be verified. Read content before retrying to avoid duplicates.",
            }

        self.runtime.mark_protected_tab(page)
        ev_data = {"url": page.url, "characters": len(text), "text": text}
        if source_id:
            ev_data["source_id"] = source_id
        key = self.runtime.remember_evidence(
            "insert_text",
            ev_data,
            verification_level=VerificationLevel.VERIFIED,
        )
        return {
            "executed": True,
            "verified": True,
            "verification_level": VerificationLevel.VERIFIED.value,
            "interaction_method": method.value,
            "characters": len(text),
            "evidence_id": key,
        }

    @staticmethod
    def _normalize_keys(keys: str) -> str:
        raw_parts = [p.strip() for p in keys.split("+") if p.strip()]
        if not raw_parts:
            return keys
        normalized_mods = [
            _MODIFIER_ALIASES.get(part.lower(), part)
            for part in raw_parts[:-1]
        ]
        raw_key = raw_parts[-1]
        lower_key = raw_key.lower()
        if lower_key in _KEY_ALIASES:
            key = _KEY_ALIASES[lower_key]
        elif re.fullmatch(r"f([1-9]|1[0-2])", lower_key):
            key = lower_key.upper()
        elif len(raw_key) == 1 and normalized_mods and "Shift" not in normalized_mods and raw_key.isalpha():
            key = raw_key.lower()
        else:
            key = raw_key
        return "+".join([*normalized_mods, key])

    @action(ends_batch=True, interaction_method=InteractionMethod.KEYBOARD)
    def send_keys(self, keys: str):
        """Press a key/shortcut such as Enter, Tab, Control+A (aliases like Ctrl+A normalized). Use insert_text for sentences."""
        resolved_keys = (
            self._normalize_keys(keys)
            if flag_enabled("ATLAS_NORMALIZE_SHORTCUTS_ENABLED", True)
            else keys
        )
        parts = resolved_keys.split("+")
        modifiers = {"Control", "ControlOrMeta", "Alt", "Shift", "Meta"}
        key = parts[-1]
        named = {
            "Enter",
            "Escape",
            "Tab",
            "Backspace",
            "Delete",
            "Insert",
            "Space",
            "Home",
            "End",
            "PageUp",
            "PageDown",
            "ArrowUp",
            "ArrowDown",
            "ArrowLeft",
            "ArrowRight",
        }
        if not all(p in modifiers for p in parts[:-1]) or not (
            len(key) == 1 or key in named or re.fullmatch(r"F([1-9]|1[0-2])", key)
        ):
            raise ValueError(
                "Invalid key/shortcut. Use insert_text(text) to enter sentences."
            )
        self.runtime.session.get_active_page().keyboard.press(resolved_keys)
        return {
            "executed": True,
            "keys": resolved_keys,
            "verified": False,
            "verification_level": VerificationLevel.EXECUTED.value,
        }

    @action(ends_batch=True, interaction_method=InteractionMethod.MOUSE)
    def scroll(
        self,
        direction: Literal["up", "down", "left", "right"],
        pages: float = 1,
        element_ref: Optional[int] = None,
        observation_id: Optional[str] = None,
    ):
        """Scroll the page or a current observed nested scroll container."""
        if not 0 < pages <= 10:
            raise ValueError("pages must be greater than 0 and at most 10.")
        sign = 1 if direction in {"down", "right"} else -1
        horizontal = direction in {"left", "right"}
        delta = pages * sign

        if element_ref is None:
            page = self.runtime.session.get_active_page()
            if horizontal:
                result = page.evaluate(
                    "(n) => {scrollBy(innerWidth*n, 0); return {x:scrollX,y:scrollY}}",
                    delta,
                )
            else:
                result = page.evaluate(
                    "(n) => {scrollBy(0, innerHeight*n); return {x:scrollX,y:scrollY}}",
                    delta,
                )
        else:
            handle = self.runtime.target(element_ref, observation_id)
            if horizontal:
                result = handle.evaluate(
                    "(el,n) => {el.scrollBy(el.clientWidth*n,0); return {x:el.scrollLeft,y:el.scrollTop}}",
                    delta,
                )
            else:
                result = handle.evaluate(
                    "(el,n) => {el.scrollBy(0,el.clientHeight*n); return {x:el.scrollLeft,y:el.scrollTop}}",
                    delta,
                )
        return {
            "executed": True,
            "position": result,
            "verification_level": VerificationLevel.OBSERVED.value,
        }

    @action(ends_batch=True, interaction_method=InteractionMethod.DOM)
    def scroll_to_text(self, text: str):
        """Scroll the first visible text match into view quickly without failing on hidden nodes."""
        page = self.runtime.session.get_active_page()
        scrolled_via_js = False
        try:
            scrolled_via_js = bool(
                page.evaluate(
                    """(needle) => {
                        const target = (needle || '').trim().toLowerCase();
                        if (!target) return false;
                        const root = document.querySelector('main, article, [role="main"]') || document.body;
                        if (!root) return false;
                        const isVisible = (el) => {
                            if (!el) return false;
                            const s = window.getComputedStyle(el);
                            if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
                            const r = el.getBoundingClientRect();
                            return r.width > 0 && r.height > 0;
                        };
                        const headings = Array.from(root.querySelectorAll('h1, h2, h3, h4, h5, h6, [id]'));
                        for (const el of headings) {
                            if (isVisible(el) && (el.innerText || '').toLowerCase().includes(target)) {
                                el.scrollIntoView({block: 'center', behavior: 'instant'});
                                return true;
                            }
                        }
                        const walker = document.createTreeWalker(document.body || root, NodeFilter.SHOW_TEXT);
                        let node;
                        while ((node = walker.nextNode())) {
                            if (!(node.nodeValue || '').toLowerCase().includes(target)) continue;
                            const parent = node.parentElement;
                            if (isVisible(parent)) {
                                parent.scrollIntoView({block: 'center', behavior: 'instant'});
                                return true;
                            }
                        }
                        return false;
                    }""",
                    text,
                )
            )
        except Exception:
            scrolled_via_js = False

        if scrolled_via_js:
            return {
                "visible": True,
                "scrolled": True,
                "verification_level": VerificationLevel.OBSERVED.value,
            }

        try:
            matches = page.get_by_text(text, exact=False)
            locator = matches.locator("visible=true").first if hasattr(matches, "locator") else matches.first
            locator.scroll_into_view_if_needed(timeout=2500)
            return {
                "visible": bool(locator.is_visible()),
                "scrolled": True,
                "verification_level": VerificationLevel.OBSERVED.value,
            }
        except Exception:
            return {
                "visible": False,
                "scrolled": False,
                "hint": f"No visible match for {text!r}; use search_page(pattern=...) or read_page_content(section=...).",
                "verification_level": VerificationLevel.OBSERVED.value,
            }

    @action(ends_batch=True, interaction_method=InteractionMethod.DOM)
    def scroll_to_element(self, element_ref: int, observation_id: str):
        """Reveal an observed element and return its updated bounding box."""
        handle = self.runtime.target(element_ref, observation_id)
        handle.scroll_into_view_if_needed(timeout=10000)
        box = handle.bounding_box()
        return {
            "scrolled": True,
            "element_ref": element_ref,
            "bounding_box": box,
            "verification_level": VerificationLevel.OBSERVED.value,
        }

    @action(ends_batch=True, interaction_method=InteractionMethod.DOM)
    def hover(self, element_ref: int, observation_id: str):
        """Hover over a current observed element."""
        self.runtime.target(element_ref, observation_id).hover(timeout=10000)
        return {"executed": True}

    @action(mutating=False, interaction_method=InteractionMethod.DOM)
    def get_dropdown_options(self, element_ref: int, observation_id: str):
        """Read options from a native select element."""
        return self.runtime.target(element_ref, observation_id).evaluate(
            "(el) => Array.from(el.options || []).map(o => ({label:o.label,value:o.value}))"
        )

    @action(ends_batch=False, interaction_method=InteractionMethod.DOM)
    def select_dropdown(self, element_ref: int, observation_id: str, option_text: str):
        """Select a native dropdown option by label and return its selected value."""
        handle = self.runtime.target(element_ref, observation_id)
        selected = handle.select_option(label=option_text, timeout=10000)
        verified = bool(selected)
        result = {
            "verified": verified,
            "verification_level": (
                VerificationLevel.VERIFIED.value
                if verified
                else VerificationLevel.EXECUTED.value
            ),
            "selected_values": selected,
        }
        if verified:
            result["evidence_id"] = self.runtime.remember_evidence(
                "select_dropdown",
                {
                    "url": self.runtime.session.get_active_page().url,
                    "element_ref": element_ref,
                    "selected_values": selected,
                },
                verification_level=VerificationLevel.VERIFIED,
            )
        return result

    @action(
        ends_batch=True,
        risk_level=RiskLevel.MEDIUM,
        interaction_method=InteractionMethod.DOM,
    )
    def upload_file(
        self,
        element_ref: int,
        observation_id: str,
        file_name: Optional[str] = None,
        upload_handle: Optional[str] = None,
        trigger_chooser: bool = False,
        in_memory: bool = False,
    ):
        """Upload an authorized file via upload_handle or workspace file_name to an input or file chooser."""
        page = self.runtime.session.get_active_page()
        page_url = str(getattr(page, "url", "") or "")
        display_name = ""
        media_type = "application/octet-stream"
        resolved_handle_id = upload_handle

        if upload_handle:
            path, spec = self.runtime.resolve_upload_handle(upload_handle, page_url)
            display_name = str(spec.get("display_name") or path.name)
            media_type = str(spec.get("media_type") or media_type)
        else:
            if not file_name:
                raise ValueError("Provide upload_handle or file_name.")
            if getattr(self.runtime, "upload_handles", None):
                matched_id = None
                for hid, spec in self.runtime.upload_handles.items():
                    if file_name in {
                        spec.get("display_name"),
                        spec.get("staged_rel_path"),
                        spec.get("staged_path"),
                        spec.get("artifact_id"),
                    }:
                        matched_id = hid
                        break
                if matched_id is None:
                    raise ValueError("Uploading requires an authorized upload_handle bound to this destination origin.")
                path, spec = self.runtime.resolve_upload_handle(matched_id, page_url)
                resolved_handle_id = matched_id
                display_name = str(spec.get("display_name") or path.name)
                media_type = str(spec.get("media_type") or media_type)
            elif str(file_name).strip().startswith(("inputs/", "inputs\\")):
                raise ValueError("Uploading staged inputs requires an authorized upload_handle.")
            else:
                path = self.runtime.resolve_read(file_name)
                if not path.is_file():
                    raise ValueError("Artifact does not exist.")
                display_name = path.name

        handle = self.runtime.target(element_ref, observation_id)
        payload = (
            {"name": display_name, "mimeType": media_type, "buffer": path.read_bytes()}
            if in_memory
            else str(path)
        )

        el_meta = None
        if not trigger_chooser:
            try:
                raw_meta = handle.evaluate(
                    "(el) => ({tag: (el.tagName || '').toLowerCase(), type: (el.getAttribute('type') || '').toLowerCase()})"
                )
                if isinstance(raw_meta, dict) and "tag" in raw_meta:
                    el_meta = raw_meta
            except Exception:
                el_meta = None

        use_chooser = trigger_chooser or (
            isinstance(el_meta, dict)
            and not (el_meta.get("tag") == "input" and el_meta.get("type") == "file")
        )
        names: List[str] = []
        if use_chooser:
            with page.expect_file_chooser(timeout=10000) as chooser_info:
                handle.click(timeout=10000)
            chooser_info.value.set_files(payload)
            names = [display_name]
            selected = True
        else:
            handle.set_input_files(payload, timeout=10000)
            raw_names = handle.evaluate("(el) => Array.from(el.files || []).map(f => f.name)")
            names = list(raw_names) if isinstance(raw_names, (list, tuple)) else []
            selected = display_name in names or path.name in names

        milestones = {
            "file_selected": bool(selected),
            "import_completed": False,
            "workbook_verified": False,
        }
        if hasattr(self.runtime, "upload_milestones"):
            self.runtime.upload_milestones.append(
                {
                    "upload_handle": resolved_handle_id,
                    "url": page_url,
                    "file": display_name,
                    "milestones": dict(milestones),
                }
            )
        result = {
            "verified": bool(selected),
            "verification_level": (
                VerificationLevel.VERIFIED.value
                if selected
                else VerificationLevel.EXECUTED.value
            ),
            "files": names,
            "milestones": milestones,
        }
        if resolved_handle_id:
            result["upload_handle"] = resolved_handle_id
        if selected:
            result["evidence_id"] = self.runtime.remember_evidence(
                "upload_file",
                {
                    "url": page_url,
                    "element_ref": element_ref,
                    "files": names,
                    "upload_handle": resolved_handle_id,
                    "milestones": milestones,
                },
                verification_level=VerificationLevel.VERIFIED,
            )
        return result

    @action(ends_batch=False, interaction_method=InteractionMethod.DOM)
    def select_combobox_option(
        self,
        element_ref: int,
        observation_id: str,
        option_text: str,
        filter_text: Optional[str] = None,
    ):
        """Select an option in a custom WAI-ARIA combobox/listbox or native <select> control and verify selection."""
        if not flag_enabled("ATLAS_WIDGET_HANDLERS_ENABLED", True):
            return self.select_dropdown(
                element_ref=element_ref,
                observation_id=observation_id,
                option_text=option_text,
            )
        if not option_text or not option_text.strip():
            raise ValueError("option_text cannot be empty.")

        handle = self.runtime.target(element_ref, observation_id)
        tag = str(handle.evaluate("(el) => (el.tagName || '').toLowerCase()") or "")
        if tag == "select":
            return self.select_dropdown(
                element_ref=element_ref,
                observation_id=observation_id,
                option_text=option_text,
            )

        page = self.runtime.session.get_active_page()
        want = option_text.strip()
        meta = handle.evaluate(
            """(el) => ({
                expanded: el.getAttribute('aria-expanded') === 'true',
                controls: el.getAttribute('aria-controls') || el.getAttribute('aria-owns') || '',
                before: (el.value ?? el.innerText ?? el.textContent ?? '').trim(),
            })"""
        )
        if not meta.get("expanded"):
            handle.click(timeout=clamp_timeout_ms(3000))
        if filter_text:
            try:
                page.keyboard.insert_text(filter_text)
            except Exception:
                handle.evaluate(
                    """(el, txt) => {
                        const ctrlId = el.getAttribute('aria-controls') || el.getAttribute('aria-owns') || '';
                        const scope = ctrlId ? document.getElementById(ctrlId) : null;
                        const inp = (el.tagName === 'INPUT' ? el : null)
                            || (scope ? scope.querySelector('input') : null)
                            || document.querySelector('[role="listbox"] input, [role="dialog"] input');
                        if (inp) { inp.focus(); inp.value = txt; inp.dispatchEvent(new Event('input', {bubbles: true})); }
                    }""",
                    filter_text,
                )

        matched = page.evaluate(
            """(args) => {
                const {want, controlsId} = args;
                const needle = want.toLowerCase();
                let containers = [];
                if (controlsId) {
                    for (const cid of controlsId.split(/\\s+/).filter(Boolean)) {
                        const node = document.getElementById(cid);
                        if (node) containers.push(node);
                    }
                }
                if (!containers.length) {
                    containers = Array.from(document.querySelectorAll('[role="listbox"], [role="menu"]')).filter(c => {
                        const r = c.getBoundingClientRect();
                        const st = window.getComputedStyle(c);
                        return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden';
                    });
                }
                const options = [];
                for (const c of containers) {
                    for (const opt of c.querySelectorAll('[role="option"], [role="menuitem"], li, button')) {
                        const r = opt.getBoundingClientRect();
                        const st = window.getComputedStyle(opt);
                        if (r.width <= 0 || r.height <= 0 || st.display === 'none' || st.visibility === 'hidden') continue;
                        const txt = (opt.innerText || opt.textContent || opt.getAttribute('aria-label') || '').trim();
                        if (txt) options.push({el: opt, text: txt, lower: txt.toLowerCase()});
                    }
                }
                if (!options.length) return {found: false, reason: 'No visible listbox/menu options opened.'};
                const exact = options.find(o => o.lower === needle);
                const partial = exact || options.find(o => o.lower.includes(needle));
                if (!partial) {
                    return {found: false, available: options.slice(0, 10).map(o => o.text)};
                }
                partial.el.scrollIntoView({block: 'nearest'});
                partial.el.click();
                const selectedAttr = partial.el.getAttribute('aria-selected') === 'true'
                    || partial.el.getAttribute('aria-checked') === 'true';
                return {found: true, chosen: partial.text, selectedAttr};
            }""",
            {"want": want, "controlsId": str(meta.get("controls") or "")},
        )
        if not isinstance(matched, dict) or not matched.get("found"):
            avail = matched.get("available", []) if isinstance(matched, dict) else []
            reason = (matched or {}).get("reason") or (
                f"Option {want!r} not found among open options: {avail}"
            )
            raise ValueError(reason)

        after = str(
            handle.evaluate(
                "(el) => (el.value ?? el.innerText ?? el.textContent ?? '').trim()"
            )
            or ""
        )
        chosen = str(matched.get("chosen") or want)
        verified = bool(
            matched.get("selectedAttr")
            or want.lower() in after.lower()
            or chosen.lower() in after.lower()
            or (after and after != str(meta.get("before") or ""))
        )
        if verified:
            self.runtime.mark_protected_tab()
        ev_id = self.runtime.remember_evidence(
            "select_combobox_option",
            {
                "url": page.url,
                "element_ref": element_ref,
                "option": chosen,
                "control_text": after[:200],
            },
            verification_level=(
                VerificationLevel.VERIFIED if verified else VerificationLevel.EXECUTED
            ),
        )
        return {
            "verified": verified,
            "verification_level": (
                VerificationLevel.VERIFIED.value
                if verified
                else VerificationLevel.EXECUTED.value
            ),
            "selected_option": chosen,
            "control_value": after,
            "evidence_id": ev_id,
        }
