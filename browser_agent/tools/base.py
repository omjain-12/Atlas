import base64
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from ..models import (
    InteractionMethod,
    RiskLevel,
    ScreenshotRef,
    VerificationLevel,
)


def action(
    *,
    ends_batch: bool = False,
    domains: tuple = (),
    capabilities: tuple = (),
    timeout_ms: int = 10000,
    mutating: bool = True,
    risk_level: RiskLevel = RiskLevel.LOW,
    interaction_method: Optional[InteractionMethod] = None,
):
    def decorate(function):
        function.tool_options = {
            "ends_batch": ends_batch,
            "domains": domains,
            "capabilities": capabilities,
            "timeout_ms": timeout_ms,
            "mutating": mutating,
            "risk_level": risk_level,
            "interaction_method": interaction_method,
        }
        return function

    return decorate


RE_RESOLVE_ELEMENT_JS = """
(desc) => {
    const tag = (desc.tagName || '').toLowerCase();
    if (!tag) return false;

    const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
    const stripNums = (s) => norm(s).replace(/\\b\\d+\\b/g, '#');
    const tokenOverlap = (a, b) => {
        const ta = norm(a).split(' ').filter(t => t.length > 2);
        const tb = new Set(norm(b).split(' ').filter(t => t.length > 2));
        if (!ta.length || !tb.size) return 0;
        let hits = 0;
        for (const t of ta) if (tb.has(t)) hits++;
        return hits / Math.max(ta.length, tb.size);
    };
    const isVisible = (el) => {
        const r = el.getBoundingClientRect();
        const st = window.getComputedStyle(el);
        return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none';
    };

    const wantRole = norm(desc.role);
    const wantType = norm(desc.type);
    const wantId = String(desc.id || '');
    const wantName = String(desc.name || '');
    const wantHref = String(desc.href || '');
    const wantPlaceholder = String(desc.placeholder || '');
    const wantAria = String(desc.ariaLabel || '');
    const wantText = String(desc.text || '');
    const wantLabel = String(desc.label || '');
    const bbox = desc.bbox;
    const ox = bbox ? bbox.x + bbox.width / 2 : null;
    const oy = bbox ? bbox.y + bbox.height / 2 : null;

    const candidates = Array.from(document.querySelectorAll(tag));
    const scored = [];

    for (const el of candidates) {
        if (!isVisible(el)) continue;

        const elRole = norm(el.getAttribute('role'));
        if (wantRole && elRole !== wantRole) continue;
        if (tag === 'input' && wantType) {
            const elType = norm(el.getAttribute('type') || 'text');
            if (elType !== wantType) continue;
        }

        const elId = el.id || '';
        const elName = el.getAttribute('name') || '';
        const elHref = el.getAttribute('href') || '';
        const elPlaceholder = el.getAttribute('placeholder') || '';
        const elAria = el.getAttribute('aria-label') || '';
        const elText = (elTypeIsPassword(el) ? '' : (el.innerText || el.value || '')).trim().slice(0, 500);

        let identityScore = 0;
        let strongUnique = false;
        const idMatch = Boolean(wantId && elId === wantId);
        if (idMatch) {
            identityScore += 120;
            strongUnique = true;
        }
        const hrefMatch = Boolean(wantHref && wantHref !== '#' && !wantHref.startsWith('javascript:') && elHref === wantHref);
        if (hrefMatch) identityScore += 80;
        if (wantName && elName === wantName) identityScore += 60;
        if (wantPlaceholder && elPlaceholder === wantPlaceholder) identityScore += 60;

        if (wantText) {
            if (norm(elText) === norm(wantText)) identityScore += 70;
            else if (stripNums(elText) === stripNums(wantText)) identityScore += 55;
            else if (tokenOverlap(elText, wantText) >= 0.55) identityScore += 45;
        }
        if (wantAria) {
            if (norm(elAria) === norm(wantAria)) identityScore += 70;
            else if (stripNums(elAria) === stripNums(wantAria)) identityScore += 60;
            else if (tokenOverlap(elAria, wantAria) >= 0.55) identityScore += 40;
        } else if (wantLabel) {
            const candidateLabel = elAria || elPlaceholder || elText || elName;
            if (norm(candidateLabel) === norm(wantLabel)) identityScore += 60;
            else if (stripNums(candidateLabel) === stripNums(wantLabel)) identityScore += 50;
            else if (tokenOverlap(candidateLabel, wantLabel) >= 0.55) identityScore += 35;
        }

        if (identityScore === 0) continue;

        const rect = el.getBoundingClientRect();
        let spatialScore = 0;
        let dist = 0;
        if (ox !== null && oy !== null) {
            const cx = rect.x + window.scrollX + rect.width / 2;
            const cy = rect.y + window.scrollY + rect.height / 2;
            dist = Math.hypot(cx - ox, cy - oy);
            if (!strongUnique && !(hrefMatch && wantText && norm(elText) === norm(wantText)) && dist > 180) {
                continue;
            }
            if (dist <= 25) spatialScore += 45;
            else if (dist <= 80) spatialScore += 25;
            else if (dist <= 200) spatialScore += 5;
            else spatialScore -= 40;

            if (Math.abs(rect.width - bbox.width) <= 20 && Math.abs(rect.height - bbox.height) <= 12) {
                spatialScore += 15;
            }
        }

        const total = identityScore + spatialScore;
        if (total >= 90) {
            scored.push({el, total, dist});
        }
    }

    function elTypeIsPassword(el) {
        return norm(el.getAttribute('type')) === 'password';
    }

    if (!scored.length) return false;
    scored.sort((a, b) => (b.total - a.total) || (a.dist - b.dist));
    const best = scored[0];
    if (scored.length > 1 && (best.total - scored[1].total) < 15) {
        return false;
    }

    best.el.setAttribute('data-browser-agent-ref', String(desc.refId));
    return true;
}
"""


class ToolRuntime:
    SCREENSHOT_TTL_SECONDS = 120.0

    def __init__(self, session):
        self.session = session
        self.observation = None
        self.page = None
        self.handles = {}
        self.element_nodes = {}
        self.tabs = {}
        self.protected_tabs = set()
        self.pending_image = None
        self.screenshots = {}
        self.evidence = {}
        self.observations = {}
        self.saved = {}
        self.completion = None
        self.artifacts = []
        self.directory = (
            Path(__file__).resolve().parents[2]
            / "data"
            / "browser-runs"
            / uuid.uuid4().hex
        )
        self.directory.mkdir(parents=True, exist_ok=True)

    @property
    def screenshots_dir(self) -> Path:
        return self.directory / "screenshots"

    @property
    def retained_dir(self) -> Path:
        return self.directory / "retained"

    @property
    def artifacts_dir(self) -> Path:
        return self.directory / "artifacts"

    @property
    def scratch_dir(self) -> Path:
        return self.directory / "scratch"

    def _register_artifact(self, path: Path) -> None:
        text = str(path)
        if text not in self.artifacts:
            self.artifacts.append(text)

    def trace_observation(self, observation) -> None:
        path = self.directory / "observations.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        snapshot = {
            "observation_id": observation.observation_id,
            "timestamp": observation.timestamp.isoformat(),
            "url": observation.url,
            "title": observation.title,
            "page_identity": observation.page_identity,
            "active_tab_id": observation.active_tab_id,
            "page_fingerprint": observation.page_fingerprint,
            "page_capability": observation.page_capability.value,
            "capability_confidence": observation.capability_confidence,
            "capability_signals": observation.capability_signals,
            "observation_confidence": observation.observation_confidence,
            "total_interactive_elements": observation.total_interactive_elements,
            "included_interactive_elements": observation.included_interactive_elements,
            "observation_truncated": observation.observation_truncated,
            "frames_count": len(observation.frames),
            "editor_signals": observation.editor_signals.model_dump(mode="json"),
            "focused_element": (
                observation.focused_element.model_dump(mode="json")
                if observation.focused_element
                else None
            ),
            "browser_errors": observation.browser_errors[-5:],
            "screenshot_id": (
                observation.screenshot_ref.screenshot_id
                if observation.screenshot_ref
                else None
            ),
        }
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(snapshot, ensure_ascii=False) + "\n")
        self._register_artifact(path)

    def trace(
        self,
        tool_call,
        result,
        step_number: int = 0,
        milestone_id: str = "",
        duration_ms: float = 0.0,
        evidence_ids: Optional[list[str]] = None,
    ) -> None:
        path = self.directory / "actions.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        obs = self.observation
        entry = {
            "timestamp": time.time(),
            "step": step_number,
            "milestone_id": milestone_id,
            "tool_name": tool_call.tool_name,
            "arguments": tool_call.arguments,
            "tab_id": obs.active_tab_id if obs else None,
            "url": obs.url if obs else "",
            "page_fingerprint": obs.page_fingerprint if obs else "",
            "observation_id": obs.observation_id if obs else None,
            "interaction_method": (
                result.interaction_method.value if result.interaction_method else None
            ),
            "verification_level": (
                result.verification_level.value if result.verification_level else None
            ),
            "evidence_ids": evidence_ids or [],
            "duration_ms": round(duration_ms, 2),
            "ends_batch": bool(result.metadata.get("ends_batch", False)),
            "call": tool_call.model_dump(mode="json"),
            "result": result.model_dump(mode="json"),
        }
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._register_artifact(path)

    def write_result(self, task_result) -> None:
        path = self.directory / "result.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(task_result.model_dump_json(indent=2), encoding="utf-8")
        self._register_artifact(path)

    def page_identity(self, page=None) -> str:
        target = page or self.session.get_active_page()
        for key, existing in self.tabs.items():
            if existing == target:
                return key
        key = "tab-" + uuid.uuid4().hex[:8]
        self.tabs[key] = target
        return key

    def mark_protected_tab(self, page=None) -> str:
        tab_id = self.page_identity(page)
        self.protected_tabs.add(tab_id)
        return tab_id

    def tab_refs(self):
        pages = self.session.get_pages()
        active_page = self.session.get_active_page()
        for page in pages:
            if page not in self.tabs.values():
                self.tabs["tab-" + uuid.uuid4().hex[:8]] = page
        refs = []
        for key, page in self.tabs.items():
            if page in pages and not page.is_closed():
                try:
                    title = page.title()
                    url = page.url
                except Exception:
                    title, url = "", ""
                refs.append(
                    {
                        "tab_id": key,
                        "title": title,
                        "url": url,
                        "active": page == active_page,
                    }
                )
        return refs

    def _frame_map(self, page) -> Dict[str, Any]:
        frame_map = {"main": page}
        try:
            all_frames = list(page.frames)
            main_frame = getattr(page, "main_frame", all_frames[0] if all_frames else None)
            for idx, frame in enumerate(all_frames):
                if frame != main_frame:
                    frame_map[f"frame-{idx}"] = frame
        except Exception:
            pass
        return frame_map

    @staticmethod
    def _is_connected(handle: Any) -> bool:
        if handle is None:
            return False
        try:
            return bool(handle.evaluate("(el) => el.isConnected"))
        except Exception:
            return False

    def _recover_element_handle(self, element_ref: int) -> Any:
        node = self.element_nodes.get(element_ref)
        if node is None or self.page is None:
            return None
        scope = self._frame_map(self.page).get(node.frame_id, self.page)

        try:
            direct = scope.query_selector(f'[data-browser-agent-ref="{element_ref}"]')
        except Exception:
            direct = None
        if direct and self._is_connected(direct):
            self.handles[element_ref] = direct
            return direct

        attrs = getattr(node, "attributes", None) or {}
        descriptor = {
            "refId": element_ref,
            "tagName": (getattr(node, "tag_name", "") or "").lower(),
            "role": (getattr(node, "role", "") or attrs.get("role") or "").lower(),
            "id": attrs.get("id") or "",
            "name": attrs.get("name") or "",
            "href": attrs.get("href") or getattr(node, "href", "") or "",
            "type": (attrs.get("type") or getattr(node, "type", "") or "").lower(),
            "ariaLabel": attrs.get("aria_label") or "",
            "placeholder": attrs.get("placeholder") or getattr(node, "placeholder", "") or "",
            "text": (getattr(node, "text", "") or "").strip(),
            "label": (getattr(node, "label", "") or "").strip(),
            "bbox": getattr(node, "bounding_box", None),
        }
        try:
            matched = scope.evaluate(RE_RESOLVE_ELEMENT_JS, descriptor)
        except Exception:
            matched = False
        if matched is not True:
            return None

        try:
            recovered = scope.query_selector(f'[data-browser-agent-ref="{element_ref}"]')
        except Exception:
            recovered = None
        if recovered and self._is_connected(recovered):
            self.handles[element_ref] = recovered
            return recovered
        return None

    def bind(self, observation) -> None:
        for handle in self.handles.values():
            try:
                handle.dispose()
            except Exception:
                pass
        self.handles = {}
        self.element_nodes = {}
        self.observation = observation
        obs_id = getattr(observation, "observation_id", None)
        if obs_id:
            created = getattr(observation, "timestamp", None)
            self.observations[obs_id] = {
                "kind": "observation",
                "observation_id": obs_id,
                "url": getattr(observation, "url", "") or "",
                "title": getattr(observation, "title", "") or "",
                "verification_level": VerificationLevel.OBSERVED.value,
                "created_at": created.isoformat() if created else datetime.now(timezone.utc).isoformat(),
                "page_text_preview": (getattr(observation, "page_text", "") or "")[:16000],
            }
            while len(self.observations) > 30:
                self.observations.pop(next(iter(self.observations)), None)
        self.page = self.session.get_active_page()

        frame_map = self._frame_map(self.page)
        for element in observation.dom_elements:
            self.element_nodes[element.element_ref] = element
            scope = frame_map.get(element.frame_id, self.page)
            try:
                handle = scope.query_selector(
                    f'[data-browser-agent-ref="{element.element_ref}"]'
                )
            except Exception:
                handle = None
            if handle:
                self.handles[element.element_ref] = handle

        tab_id = self.page_identity(self.page)
        observation.page_identity = tab_id
        observation.active_tab_id = tab_id
        refs = self.tab_refs()
        if refs:
            from ..models import TabRef

            observation.tabs = [TabRef(**ref) for ref in refs]

    def target(self, element_ref: int, observation_id: str):
        if not self.observation or observation_id != self.observation.observation_id:
            raise ValueError(
                "Stale observation_id. Use the newest browser observation."
            )
        page = self.session.get_active_page()
        if page != self.page or page.url != self.observation.url:
            raise ValueError(
                "Page changed. Observe again before using element references."
            )
        handle = self.handles.get(element_ref)
        if self._is_connected(handle):
            return handle
        recovered = self._recover_element_handle(element_ref)
        if recovered is not None:
            return recovered
        raise ValueError("Element is no longer available. Observe again.")

    def remember_evidence(
        self,
        kind: str,
        data: Dict[str, Any],
        verification_level: VerificationLevel = VerificationLevel.OBSERVED,
    ) -> str:
        key = "evidence-" + uuid.uuid4().hex[:10]
        self.evidence[key] = {
            "kind": kind,
            "verification_level": verification_level.value,
            "created_at": datetime.now(timezone.utc).isoformat(),
            **data,
        }
        return key

    def resolve_evidence(self, key: str) -> Optional[Dict[str, Any]]:
        """Resolve an exact evidence/observation key or unique >=8-char prefix."""
        exact = self.evidence.get(key) or self.observations.get(key)
        if exact is not None:
            return exact
        cleaned = str(key or "").strip()
        if len(cleaned) >= 8:
            matches = [
                record
                for pool in (self.evidence, self.observations)
                for k, record in pool.items()
                if str(k).startswith(cleaned)
            ]
            if len(matches) == 1:
                return matches[0]
        return None

    def retain(self, data: Any) -> str:
        key = "content-" + uuid.uuid4().hex[:10]
        self.retained_dir.mkdir(parents=True, exist_ok=True)
        path = self.retained_dir / f"{key}.json"
        path.write_text(
            json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8"
        )
        self.saved[key] = path
        self._register_artifact(path)
        return key

    def _safe_path(self, base: Path, name: str) -> Path:
        if not name or not str(name).strip():
            raise ValueError("File name cannot be empty.")
        root = base.resolve()
        candidate = (base / name).resolve()
        if candidate == root or not candidate.is_relative_to(root):
            raise ValueError("File must remain inside this run's artifact directory.")
        return candidate

    def file(self, name: str) -> Path:
        return self._safe_path(self.directory, name)

    def scratch_file(self, name: str) -> Path:
        clean = str(name)
        if clean.startswith(("scratch/", "scratch\\")):
            clean = clean.split("/", 1)[1] if "/" in clean else clean.split("\\", 1)[1]
        return self._safe_path(self.scratch_dir, clean)

    def artifact_file(self, name: str) -> Path:
        clean = str(name)
        if clean.startswith(("scratch/", "scratch\\")):
            return self.scratch_file(clean)
        if clean.startswith(("artifacts/", "artifacts\\")):
            clean = clean.split("/", 1)[1] if "/" in clean else clean.split("\\", 1)[1]
        return self._safe_path(self.artifacts_dir, clean)

    def resolve_read(self, name: str) -> Path:
        for base in (
            self.directory,
            self.artifacts_dir,
            self.scratch_dir,
            self.retained_dir,
        ):
            candidate = self._safe_path(base, name)
            if candidate.is_file():
                return candidate
        return self.file(name)

    def workspace_files(self) -> list[Dict[str, Any]]:
        """List user-written files in scratch/ and artifacts/ for prompt visibility."""
        entries: list[Dict[str, Any]] = []
        for scope, base in (
            ("scratch", self.scratch_dir),
            ("artifacts", self.artifacts_dir),
        ):
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*")):
                if path.is_file():
                    entries.append(
                        {
                            "name": path.relative_to(self.directory).as_posix(),
                            "scope": scope,
                            "bytes": path.stat().st_size,
                        }
                    )
        return entries[-25:]

    def capture(self) -> Dict[str, Any]:
        page = self.session.get_active_page()
        shot_id = "shot-" + uuid.uuid4().hex[:10]
        dimensions = page.evaluate(
            "({width:innerWidth,height:innerHeight,x:scrollX,y:scrollY})"
        )
        try:
            data = page.screenshot(
                type="jpeg",
                quality=75,
                scale="css",
                animations="disabled",
                timeout=5000,
            )
        except TypeError:
            try:
                data = page.screenshot(scale="css")
            except TypeError:
                data = page.screenshot()
        except Exception as exc:
            if "Timeout" in type(exc).__name__ or "Timeout" in str(exc):
                cdp = page.context.new_cdp_session(page)
                try:
                    res = cdp.send(
                        "Page.captureScreenshot",
                        {"format": "jpeg", "quality": 75, "fromSurface": True},
                    )
                    data = base64.b64decode(res["data"])
                finally:
                    cdp.detach()
            else:
                raise
        if not isinstance(data, (bytes, bytearray)):
            raise RuntimeError("Browser screenshot did not return image bytes.")
        raw_bytes = bytes(data)
        is_jpeg = raw_bytes.startswith(b"\xff\xd8\xff")
        ext = "jpg" if is_jpeg else "png"
        mime = "image/jpeg" if is_jpeg else "image/png"
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        path = self._safe_path(self.screenshots_dir, f"{shot_id}.{ext}")
        path.write_bytes(raw_bytes)

        now = datetime.now(timezone.utc)
        page_id = self.page_identity(page)
        shot_ref = ScreenshotRef(
            screenshot_id=shot_id,
            page_id=page_id,
            url=page.url,
            viewport={
                "width": int(dimensions["width"]),
                "height": int(dimensions["height"]),
            },
            scroll={"x": int(dimensions["x"]), "y": int(dimensions["y"])},
            captured_at=now,
            expires_at=now + timedelta(seconds=self.SCREENSHOT_TTL_SECONDS),
            artifact_path=str(path),
        )
        self.screenshots[shot_id] = {
            "ref": shot_ref,
            "page": page,
            "page_id": page_id,
            "url": page.url,
            "dimensions": dimensions,
            "expires_monotonic": time.monotonic() + self.SCREENSHOT_TTL_SECONDS,
        }
        self.pending_image = f"data:{mime};base64," + base64.b64encode(raw_bytes).decode()
        self._register_artifact(path)
        return shot_ref.model_dump(mode="json")

    def validate_screenshot(
        self,
        screenshot_id: Optional[str],
        x: Optional[int] = None,
        y: Optional[int] = None,
    ) -> tuple[Dict[str, Any], Dict[str, Any]]:
        if not screenshot_id:
            raise ValueError("Coordinate actions require a screenshot_id.")
        page = self.session.get_active_page()
        shot = self.screenshots.get(screenshot_id)
        if (
            not shot
            or shot["page"] != page
            or shot["page_id"] != self.page_identity(page)
            or shot["url"] != page.url
        ):
            raise ValueError("Coordinate action requires a screenshot of this active page.")
        current = page.evaluate(
            "({width:innerWidth,height:innerHeight,x:scrollX,y:scrollY})"
        )
        if current != shot["dimensions"] or time.monotonic() > shot["expires_monotonic"]:
            raise ValueError(
                "Screenshot expired or viewport/scroll changed. Take another screenshot."
            )
        if x is not None or y is not None:
            if (
                x is None
                or y is None
                or not (0 <= x < current["width"] and 0 <= y < current["height"])
            ):
                width = current["width"]
                height = current["height"]
                raise ValueError(
                    f"Coordinates ({x}, {y}) are outside the viewport ({width}x{height}). "
                    f"Pass CSS pixels in x=0..{width - 1}, y=0..{height - 1}, "
                    "set normalized=true for 0..1000 coordinates, "
                    "or use element_ref+observation_id instead."
                )
        return shot, current

    def resolve_coordinates(
        self,
        screenshot_id: Optional[str],
        x: Optional[float],
        y: Optional[float],
        normalized: bool = False,
    ) -> tuple[int, int]:
        """Validate a screenshot and resolve viewport or 0-1000 normalized coordinates to CSS pixels."""
        if x is None or y is None:
            raise ValueError("Both x and y coordinates are required.")
        if not normalized:
            _, _ = self.validate_screenshot(screenshot_id, x=x, y=y)
            return int(round(x)), int(round(y))
        _, current = self.validate_screenshot(screenshot_id)
        if not (0 <= x <= 1000 and 0 <= y <= 1000):
            raise ValueError(
                f"Normalized coordinates ({x}, {y}) must be between 0 and 1000."
            )
        width = max(int(current["width"]), 1)
        height = max(int(current["height"]), 1)
        px = min(max(int(round(x * width / 1000.0)), 0), width - 1)
        py = min(max(int(round(y * height / 1000.0)), 0), height - 1)
        return px, py

    def host(self) -> str:
        return urlparse(self.session.get_active_page().url).hostname or ""


def bounded(value: Any, limit: int = 18000) -> Any:
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return value
    return {
        "preview": text[: limit - 200],
        "truncated": True,
        "original_characters": len(text),
    }
