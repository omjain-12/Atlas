import base64
import hashlib
import json
import os
import stat
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from capabilities.action_ledger import ActionOutcomeLedger
from capabilities.collection_contract import CollectedRecordSet
from capabilities.runtime_flags import flag_enabled

from ..models import (
    InteractionMethod,
    RiskLevel,
    ScreenshotRef,
    VerificationLevel,
)

_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_READ_ONLY_PREFIXES = ("inputs/", "inputs\\", "retained/", "retained\\", "screenshots/", "screenshots\\", "downloads/", "downloads\\")
_WRITABLE_PREFIXES = ("artifacts/", "artifacts\\", "outputs/", "outputs\\")
_PLUMBING_NAMES = {"actions.jsonl", "observations.jsonl", "result.json", "manifest.json", "trace.jsonl", "trace.html"}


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
        if (el.closest && el.closest('[aria-hidden="true"]')) return false;
        const r = el.getBoundingClientRect();
        const st = window.getComputedStyle(el);
        return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none' && st.opacity !== '0';
    };
    const getDialogScope = (el) => {
        const d = el.closest('[role="dialog"], dialog, [role="alertdialog"], [aria-modal="true"]');
        if (!d) return '';
        const h = d.querySelector('h1, h2, h3, [role="heading"]');
        return (d.getAttribute('aria-label') || (h ? h.innerText : '') || d.getAttribute('role') || 'dialog').replace(/\\s+/g, ' ').trim().slice(0, 80);
    };
    const getRecordIdentity = (el) => {
        const rec = el.closest('[data-id], [data-key], [data-row-id], [data-record-id], [data-asin], [data-job-id], [data-item-id], tr, [role="row"], [role="listitem"], article, [role="article"]');
        if (!rec) return '';
        for (const attr of ['data-id', 'data-key', 'data-row-id', 'data-record-id', 'data-asin', 'data-job-id', 'data-item-id', 'id']) {
            const val = rec.getAttribute(attr);
            if (val) return `${attr}:${val.slice(0, 60)}`;
        }
        const h = rec.querySelector('h1, h2, h3, h4, a[href], td, [role="gridcell"]');
        const txt = ((h ? h.innerText : rec.innerText) || '').replace(/\\s+/g, ' ').trim().slice(0, 60);
        return txt ? `text:${txt}` : '';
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
    const wantDialogScope = norm(desc.dialogScope);
    const wantRecordId = norm(desc.recordIdentity);
    const bbox = desc.bbox;
    const ox = bbox ? bbox.x + bbox.width / 2 : null;
    const oy = bbox ? bbox.y + bbox.height / 2 : null;

    const candidates = Array.from(document.querySelectorAll(tag));
    const scored = [];

    for (const el of candidates) {
        if (!isVisible(el)) continue;

        if (wantDialogScope) {
            const elDialog = norm(getDialogScope(el));
            if (!elDialog) continue;
        }
        if (wantRecordId) {
            const elRecord = norm(getRecordIdentity(el));
            if (elRecord && elRecord !== wantRecordId) continue;
        }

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

    if (desc.returnNode) {
        return best.el;
    }
    best.el.setAttribute('data-browser-agent-ref', String(desc.refId));
    return true;
}
"""


class ToolRuntime:
    SCREENSHOT_TTL_SECONDS = 120.0

    def __init__(
        self,
        session,
        attempt_dir: Optional[str | Path] = None,
        context: Optional[Dict[str, Any]] = None,
    ):
        self.session = session
        self.observation = None
        self.page = None
        self.handles = {}
        self.element_nodes = {}
        self.tabs = {}
        self.protected_tabs = set()
        self.pending_image = None
        self.pending_image_meta = None
        self.screenshots = {}
        self.evidence = {}
        self.observations = {}
        self.saved = {}
        self.completion = None
        self.artifacts = []
        self.input_grants: Dict[str, Dict[str, Any]] = {}
        self.text_grants: Dict[str, Dict[str, Any]] = {}
        self.upload_handles: Dict[str, Dict[str, Any]] = {}
        self.upload_milestones: List[Dict[str, Any]] = []
        self._has_attempt_dir = bool(attempt_dir)
        self.directory = (
            Path(attempt_dir)
            if attempt_dir
            else (
                Path(__file__).resolve().parents[2]
                / "data"
                / "browser-runs"
                / uuid.uuid4().hex
            )
        )
        self.directory.mkdir(parents=True, exist_ok=True)
        self.action_ledger = ActionOutcomeLedger(self.directory / "action_ledger.json")
        self.collection_set = CollectedRecordSet()
        self.observed_urls: set[str] = set()
        self.execution_contract: Dict[str, Any] = {}
        self.halted_objects: set[str] = set()
        self.memory_grant_id: Optional[str] = None
        self.memory_grant_recheck: Optional[Any] = None
        self.ephemeral_memory_context: Optional[Dict[str, Any]] = None
        if context:
            self.configure_inputs(context)
            if isinstance(context, dict):
                if context.get("memory_grant_id"):
                    self.memory_grant_id = str(context["memory_grant_id"])
                if callable(context.get("memory_grant_recheck")):
                    self.memory_grant_recheck = context["memory_grant_recheck"]
                if isinstance(context.get("ephemeral_step_context"), dict):
                    self.ephemeral_memory_context = dict(context["ephemeral_step_context"])
                    raw_grants = self.ephemeral_memory_context.get("text_grants") or {}
                    if isinstance(raw_grants, dict):
                        for src_id, text_val in raw_grants.items():
                            self.text_grants[str(src_id)] = {
                                "text": str(text_val),
                                "artifact_id": str(src_id),
                                "ephemeral_memory": True,
                            }
                if isinstance(context.get("execution_contract"), dict):
                    self.execution_contract = dict(context["execution_contract"])
                raw_recons = context.get("pending_reconciliations")
                if isinstance(raw_recons, list) and raw_recons:
                    self.action_ledger.upsert_many(raw_recons)
                for obj in context.get("halted_objects") or []:
                    if obj:
                        self.halted_objects.add(str(obj))
                prior_col = context.get("prior_collection_state")
                if isinstance(prior_col, dict):
                    self._load_prior_collection_state(prior_col)

    @property
    def inputs_dir(self) -> Path:
        return self.directory / "inputs"

    @property
    def downloads_dir(self) -> Path:
        return self.directory / "downloads"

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
        try:
            from memory.retention import scrub_diagnostic_payload, should_suppress_trace_persistence

            if should_suppress_trace_persistence():
                return
        except Exception:
            scrub_diagnostic_payload = lambda x, **kw: x
        path = self.directory / "observations.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        snapshot = scrub_diagnostic_payload(
            {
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
        )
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
        try:
            from memory.retention import scrub_diagnostic_payload, should_suppress_trace_persistence

            if should_suppress_trace_persistence():
                return
        except Exception:
            scrub_diagnostic_payload = lambda x, **kw: x
        path = self.directory / "actions.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        obs = self.observation
        entry = scrub_diagnostic_payload(
            {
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
        )
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._register_artifact(path)

    def write_result(self, task_result) -> None:
        try:
            from memory.retention import scrub_diagnostic_payload, should_suppress_trace_persistence

            if should_suppress_trace_persistence():
                return
        except Exception:
            scrub_diagnostic_payload = lambda x, **kw: x
        path = self.directory / "result.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = scrub_diagnostic_payload(task_result.model_dump(mode="json"))
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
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
        scoped_enabled = flag_enabled("ATLAS_SCOPED_LOCATORS_ENABLED", True)

        if scoped_enabled and hasattr(scope, "evaluate_handle"):
            obs_id = getattr(self.observation, "observation_id", "") if self.observation else ""
            try:
                js_handle = scope.evaluate_handle(
                    "({obsId, elId}) => { const m = window.__atlasObsNodesByObs && window.__atlasObsNodesByObs.get(obsId); return (m && m.get(elId)) || null; }",
                    {"obsId": str(obs_id or "default"), "elId": element_ref},
                )
                el_handle = js_handle.as_element() if js_handle is not None else None
                if el_handle is not None and self._is_connected(el_handle):
                    self.handles[element_ref] = el_handle
                    return el_handle
            except Exception:
                pass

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
            "dialogScope": getattr(node, "dialog_scope", "") or "",
            "recordIdentity": getattr(node, "record_identity", "") or "",
            "bbox": getattr(node, "bounding_box", None),
        }
        if scoped_enabled and hasattr(scope, "evaluate_handle"):
            try:
                js_handle = scope.evaluate_handle(RE_RESOLVE_ELEMENT_JS, {**descriptor, "returnNode": True})
                el_handle = js_handle.as_element() if js_handle is not None else None
                if el_handle is not None and self._is_connected(el_handle):
                    self.handles[element_ref] = el_handle
                    return el_handle
            except Exception:
                pass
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
        eager_bind = not flag_enabled("ATLAS_SCOPED_LOCATORS_ENABLED", True)
        for element in observation.dom_elements:
            self.element_nodes[element.element_ref] = element
            if not eager_bind:
                continue
            scope = frame_map.get(element.frame_id, self.page)
            try:
                handle = scope.query_selector(
                    f'[data-browser-agent-ref="{element.element_ref}"]'
                )
            except Exception:
                handle = None
            if handle:
                self.handles[element.element_ref] = handle

        obs_url = getattr(observation, "url", "") or ""
        if obs_url:
            self.record_observed_url(obs_url, source="navigation")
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

    def record_observed_url(self, url: Optional[str], *, source: str = "observed_link") -> str:
        norm = self.collection_set.record_url(url, source=source)
        if norm:
            self.observed_urls.add(norm)
        return norm

    def _load_prior_collection_state(self, payload: Dict[str, Any]) -> None:
        raw_records = payload.get("records")
        if not isinstance(raw_records, list):
            return
        for rec in raw_records:
            if isinstance(rec, dict) and rec.get("url") and rec.get("url_grounded"):
                self.record_observed_url(
                    str(rec["url"]),
                    source=str(rec.get("url_source") or "prior_state"),
                )
        self.collection_set.upsert_records(raw_records, ground_urls=False)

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
        try:
            from memory.retention import get_retention_context, scrub_diagnostic_payload, should_suppress_trace_persistence

            rctx = get_retention_context()
            if should_suppress_trace_persistence(rctx):
                self.evidence[key] = {"kind": "retained", "ephemeral": True}
                return key
            if rctx is not None and rctx.diagnostic_mode == "minimized":
                data = scrub_diagnostic_payload(data, rctx)
        except Exception:
            pass
        self.retained_dir.mkdir(parents=True, exist_ok=True)
        path = self.retained_dir / f"{key}.json"
        path.write_text(
            json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8"
        )
        self.saved[key] = path
        self._register_artifact(path)
        return key

    @staticmethod
    def _is_reparse_or_symlink(path: Path) -> bool:
        try:
            if path.is_symlink():
                return True
            if os.name == "nt" and path.exists():
                st = os.lstat(path)
                return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)
        except OSError:
            return True
        return False

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _origin_of(url: Optional[str]) -> str:
        if not url:
            return ""
        parsed = urlparse(str(url).strip())
        if not parsed.scheme or not parsed.netloc:
            return ""
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"

    def configure_inputs(self, context: Optional[Dict[str, Any]]) -> None:
        if not isinstance(context, dict):
            return
        self.inputs_dir.mkdir(parents=True, exist_ok=True)

        raw_text_grants = context.get("text_grants") or {}
        if isinstance(raw_text_grants, dict):
            for source_id, payload in raw_text_grants.items():
                if isinstance(payload, str):
                    self.text_grants[str(source_id)] = {"text": payload, "artifact_id": str(source_id)}
                elif isinstance(payload, dict) and isinstance(payload.get("text"), str):
                    self.text_grants[str(source_id)] = dict(payload)

        for grant in context.get("input_grants") or []:
            if not isinstance(grant, dict):
                continue
            grant_id = str(grant.get("grant_id") or "")
            if grant_id:
                self.input_grants[grant_id] = dict(grant)
            mode = grant.get("delivery_mode")
            if mode == "inline_text" and isinstance(grant.get("inline_text"), str):
                key = str(grant.get("artifact_id") or grant_id)
                self.text_grants[key] = {
                    "text": grant["inline_text"],
                    "artifact_id": str(grant.get("artifact_id") or key),
                    "grant_id": grant_id,
                    "display_name": str(grant.get("display_name") or ""),
                }
                if grant_id:
                    self.text_grants[grant_id] = self.text_grants[key]
            elif mode in {"staged_readonly_file", "upload_handle"}:
                staged_rel = str(grant.get("staged_rel_path") or "")
                staged_src = grant.get("staged_path")
                if staged_rel:
                    rel_inner = staged_rel.split("/", 1)[1] if staged_rel.startswith(("inputs/", "inputs\\")) else staged_rel
                    dest = self._safe_path(self.inputs_dir, rel_inner)
                    if staged_src and Path(staged_src).is_file():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        if Path(os.path.realpath(str(staged_src))) != Path(os.path.realpath(str(dest))):
                            dest.write_bytes(Path(staged_src).read_bytes())
                        expected = grant.get("pinned_sha256")
                        if expected and self._sha256_file(dest) != expected:
                            dest.unlink(missing_ok=True)
                            raise ValueError(f"Staged input hash mismatch for grant {grant_id}")
                        grant = {**grant, "staged_path": str(dest)}
                        if grant_id:
                            self.input_grants[grant_id] = dict(grant)
                if mode == "upload_handle" or "upload_to_origin" in (grant.get("allowed_operations") or []):
                    handle_key = grant_id or str(grant.get("artifact_id") or "")
                    if handle_key:
                        self.upload_handles[handle_key] = dict(grant)

        raw_uploads = context.get("upload_handles") or {}
        if isinstance(raw_uploads, dict):
            for handle_id, spec in raw_uploads.items():
                if isinstance(spec, dict):
                    self.upload_handles[str(handle_id)] = dict(spec)

    def revalidate_memory_grant(
        self,
        *,
        operation: str = "",
        target_url: str = "",
        target_account: Optional[str] = None,
    ) -> Optional[Any]:
        if callable(self.memory_grant_recheck):
            return self.memory_grant_recheck(
                operation=operation,
                target_url=target_url,
                target_account=target_account,
            )
        return None

    def resolve_text_grant(self, source_id: str) -> str:
        entry = self.text_grants.get(str(source_id or "").strip())
        if entry is None:
            raise ValueError(f"Unknown or unauthorized text source_id: {source_id}")
        if entry.get("ephemeral_memory") or self.memory_grant_recheck is not None:
            try:
                page_url = str(getattr(self.session.get_active_page(), "url", "") or "")
            except Exception:
                page_url = ""
            self.revalidate_memory_grant(operation="resolve_text_grant", target_url=page_url)
        return str(entry["text"])

    def resolve_upload_handle(
        self,
        handle_id: str,
        current_url: str,
        current_account: Optional[str] = None,
    ) -> tuple[Path, Dict[str, Any]]:
        spec = self.upload_handles.get(str(handle_id or "").strip())
        if spec is None:
            raise ValueError(f"Unknown or unauthorized upload_handle: {handle_id}")
        if "upload_to_origin" not in (spec.get("allowed_operations") or ["upload_to_origin"]):
            raise ValueError(f"Input grant {handle_id} does not authorize website uploads.")
        expected_origin = self._origin_of(spec.get("target_origin"))
        actual_origin = self._origin_of(current_url)
        if expected_origin and actual_origin != expected_origin:
            raise ValueError(
                f"Upload origin mismatch: authorized {expected_origin}, current page is {actual_origin or 'unknown'}."
            )
        expected_account = spec.get("target_account")
        if expected_account and current_account and str(expected_account).strip() != str(current_account).strip():
            raise ValueError("Upload account mismatch; resolve before transfer.")

        raw_path = spec.get("staged_path") or spec.get("staged_rel_path")
        if not raw_path:
            raise ValueError(f"Upload handle {handle_id} has no staged file.")
        path = Path(raw_path)
        if not path.is_absolute():
            rel = str(raw_path)
            if rel.startswith(("inputs/", "inputs\\")):
                rel = rel.split("/", 1)[1] if "/" in rel else rel.split("\\", 1)[1]
            path = self._safe_path(self.inputs_dir, rel)
        if not path.is_file():
            raise ValueError(f"Staged upload file missing for {handle_id}.")
        expected_sha = spec.get("pinned_sha256")
        if expected_sha and self._sha256_file(path) != expected_sha:
            raise ValueError(f"Staged upload bytes no longer match pinned hash for {handle_id}.")
        return path, spec

    def _safe_path(self, base: Path, name: str) -> Path:
        raw = str(name or "").strip()
        if not raw:
            raise ValueError("File name cannot be empty.")
        rel = Path(raw)
        if rel.is_absolute():
            raise ValueError("Absolute paths are not allowed inside the browser workspace.")

        root = Path(os.path.realpath(str(base)))
        probe = base
        for part in rel.parts:
            if part in ("", "."):
                continue
            if part == "..":
                raise ValueError("File must remain inside this run's artifact directory.")
            probe = probe / part
            if probe.exists() and self._is_reparse_or_symlink(probe):
                raise ValueError("Symlinks and junctions are not allowed in the browser workspace.")

        candidate = Path(os.path.realpath(str(base / rel)))
        if candidate == root:
            raise ValueError("File must remain inside this run's artifact directory.")
        try:
            if os.path.commonpath([str(root), str(candidate)]) != str(root):
                raise ValueError("File must remain inside this run's artifact directory.")
        except ValueError as exc:
            raise ValueError("File must remain inside this run's artifact directory.") from exc
        return candidate

    def file(self, name: str) -> Path:
        return self._safe_path(self.directory, name)

    def input_file(self, name: str) -> Path:
        clean = str(name)
        if clean.startswith(("inputs/", "inputs\\")):
            clean = clean.split("/", 1)[1] if "/" in clean else clean.split("\\", 1)[1]
        return self._safe_path(self.inputs_dir, clean)

    def scratch_file(self, name: str) -> Path:
        clean = str(name)
        if clean.startswith(("scratch/", "scratch\\")):
            clean = clean.split("/", 1)[1] if "/" in clean else clean.split("\\", 1)[1]
        return self._safe_path(self.scratch_dir, clean)

    def artifact_file(self, name: str) -> Path:
        clean = str(name)
        if clean.startswith(_READ_ONLY_PREFIXES):
            raise ValueError("Cannot write into read-only input, retained, or runtime directories.")
        if Path(clean).name.lower() in _PLUMBING_NAMES and "/" not in clean and "\\" not in clean:
            raise ValueError("Cannot overwrite runtime metadata file.")
        if clean.startswith(("scratch/", "scratch\\")):
            return self.scratch_file(clean)
        if clean.startswith(_WRITABLE_PREFIXES):
            clean = clean.split("/", 1)[1] if "/" in clean else clean.split("\\", 1)[1]
        return self._safe_path(self.artifacts_dir, clean)

    def resolve_write(self, name: str, *, must_exist: bool = False) -> Path:
        clean = str(name or "").strip()
        if not clean:
            raise ValueError("File name cannot be empty.")
        if clean.startswith(_READ_ONLY_PREFIXES):
            raise ValueError("Cannot modify read-only input or retained files.")
        if Path(clean).name.lower() in _PLUMBING_NAMES and "/" not in clean and "\\" not in clean:
            raise ValueError("Cannot modify runtime metadata file.")

        if clean.startswith(("scratch/", "scratch\\")):
            target = self.scratch_file(clean)
            if must_exist and not target.is_file():
                raise ValueError(f"Writable file does not exist: {clean}")
            return target

        if clean.startswith(_WRITABLE_PREFIXES):
            inner = clean.split("/", 1)[1] if "/" in clean else clean.split("\\", 1)[1]
            target = self._safe_path(self.artifacts_dir, inner)
            if must_exist and not target.is_file():
                raise ValueError(f"Writable file does not exist: {clean}")
            return target

        if not must_exist:
            return self.artifact_file(clean)

        for base in (self.artifacts_dir, self.scratch_dir, self.directory):
            candidate = self._safe_path(base, clean)
            if candidate.is_file():
                real_cand = os.path.realpath(str(candidate))
                for protected in (self.inputs_dir, self.retained_dir, self.screenshots_dir, self.downloads_dir):
                    real_prot = os.path.realpath(str(protected))
                    if os.path.commonpath([real_prot, real_cand]) == real_prot:
                        raise ValueError("Cannot modify read-only input or retained files.")
                if candidate.parent == Path(os.path.realpath(str(self.directory))) and candidate.name.lower() in _PLUMBING_NAMES:
                    raise ValueError("Cannot modify runtime metadata file.")
                return candidate

        for protected in (self.inputs_dir, self.retained_dir):
            cand = self._safe_path(protected, clean)
            if cand.is_file():
                raise ValueError("Cannot modify read-only input or retained files.")
        raise ValueError(f"Writable file does not exist: {clean}")

    def resolve_read(self, name: str) -> Path:
        clean = str(name or "").strip()
        if clean.startswith(("inputs/", "inputs\\")):
            return self.input_file(clean)
        if clean.startswith(("scratch/", "scratch\\")):
            return self.scratch_file(clean)
        if clean.startswith(_WRITABLE_PREFIXES):
            inner = clean.split("/", 1)[1] if "/" in clean else clean.split("\\", 1)[1]
            return self._safe_path(self.artifacts_dir, inner)
        if clean.startswith(("downloads/", "downloads\\")):
            inner = clean.split("/", 1)[1] if "/" in clean else clean.split("\\", 1)[1]
            return self._safe_path(self.downloads_dir, inner)
        for base in (
            self.inputs_dir,
            self.directory,
            self.artifacts_dir,
            self.scratch_dir,
            self.retained_dir,
            self.downloads_dir,
        ):
            candidate = self._safe_path(base, clean)
            if candidate.is_file():
                return candidate
        return self.file(clean)

    def workspace_files(self) -> list[Dict[str, Any]]:
        """List workspace files across inputs (read-only), scratch, artifacts, and downloads."""
        entries: list[Dict[str, Any]] = []
        for scope, base, ro in (
            ("inputs", self.inputs_dir, True),
            ("scratch", self.scratch_dir, False),
            ("artifacts", self.artifacts_dir, False),
            ("downloads", self.downloads_dir, True),
        ):
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*")):
                if path.is_file():
                    entries.append(
                        {
                            "name": path.relative_to(self.directory).as_posix(),
                            "scope": scope,
                            "read_only": ro,
                            "bytes": path.stat().st_size,
                        }
                    )
        return entries[-30:]

    def _apply_som_overlay(
        self, raw_bytes: bytes, dimensions: Dict[str, Any]
    ) -> tuple[bytes, int]:
        if not flag_enabled("ATLAS_ENABLE_SOM", False) or not self.observation:
            return raw_bytes, 0
        elements = [
            el
            for el in (self.observation.dom_elements or [])
            if getattr(el, "is_visible", True)
            and getattr(el, "in_viewport", False)
            and isinstance(getattr(el, "bounding_box", None), dict)
            and el.bounding_box.get("width", 0) > 2
            and el.bounding_box.get("height", 0) > 2
        ][:40]
        if not elements:
            return raw_bytes, 0
        try:
            import io
            from PIL import Image, ImageDraw

            im = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
            vw = max(float(dimensions.get("width") or im.width), 1.0)
            vh = max(float(dimensions.get("height") or im.height), 1.0)
            sx = im.width / vw
            sy = im.height / vh
            draw = ImageDraw.Draw(im)
            count = 0
            for el in elements:
                bb = el.bounding_box
                x1 = max(0, int(round(bb["x"] * sx)))
                y1 = max(0, int(round(bb["y"] * sy)))
                x2 = min(im.width - 1, int(round((bb["x"] + bb["width"]) * sx)))
                y2 = min(im.height - 1, int(round((bb["y"] + bb["height"]) * sy)))
                if x2 <= x1 or y2 <= y1:
                    continue
                draw.rectangle([x1, y1, x2, y2], outline=(220, 38, 38), width=2)
                tag = f"[{el.element_ref}]"
                tx = x1
                ty = max(0, y1 - 14)
                draw.rectangle([tx, ty, min(im.width - 1, tx + len(tag) * 7 + 4), ty + 14], fill=(220, 38, 38))
                draw.text((tx + 2, ty + 1), tag, fill=(255, 255, 255))
                count += 1
            buf = io.BytesIO()
            fmt = "JPEG" if raw_bytes.startswith(b"\xff\xd8\xff") else "PNG"
            im.save(buf, format=fmt)
            return buf.getvalue(), count
        except Exception:
            return raw_bytes, 0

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
        som_enabled = flag_enabled("ATLAS_ENABLE_SOM", False)
        som_count = 0
        if som_enabled:
            raw_bytes, som_count = self._apply_som_overlay(raw_bytes, dimensions)
        is_jpeg = raw_bytes.startswith(b"\xff\xd8\xff")
        ext = "jpg" if is_jpeg else "png"
        mime = "image/jpeg" if is_jpeg else "image/png"
        try:
            from memory.retention import should_suppress_screenshot_persistence

            suppress_shot = should_suppress_screenshot_persistence()
        except Exception:
            suppress_shot = False
        artifact_path_str = ""
        if not suppress_shot:
            self.screenshots_dir.mkdir(parents=True, exist_ok=True)
            path = self._safe_path(self.screenshots_dir, f"{shot_id}.{ext}")
            path.write_bytes(raw_bytes)
            artifact_path_str = str(path)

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
            som_enabled=som_enabled,
            som_marks_count=som_count,
            captured_at=now,
            expires_at=now + timedelta(seconds=self.SCREENSHOT_TTL_SECONDS),
            artifact_path=artifact_path_str,
        )
        data_url = f"data:{mime};base64," + base64.b64encode(raw_bytes).decode()
        self.screenshots[shot_id] = {
            "ref": shot_ref,
            "page": page,
            "page_id": page_id,
            "url": page.url,
            "dimensions": dimensions,
            "crop_region": None,
            "som_enabled": som_enabled,
            "raw_bytes": raw_bytes,
            "data_url": data_url,
            "expires_monotonic": time.monotonic() + self.SCREENSHOT_TTL_SECONDS,
        }
        self.pending_image = data_url
        self.pending_image_meta = {
            "screenshot_id": shot_id,
            "crop_region": None,
            "som_enabled": som_enabled,
            "som_marks_count": som_count,
            "width": int(dimensions["width"]),
            "height": int(dimensions["height"]),
        }
        if artifact_path_str:
            self._register_artifact(Path(artifact_path_str))
        return shot_ref.model_dump(mode="json")

    def crop(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        screenshot_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not flag_enabled("ATLAS_CROPPED_VISION_ENABLED", True):
            raise ValueError("Cropped vision screenshots are disabled by configuration.")
        if width <= 0 or height <= 0:
            raise ValueError("Crop width and height must be positive integers.")
        page = self.session.get_active_page()
        parent_shot = None
        if screenshot_id:
            parent_shot, current = self.validate_screenshot(screenshot_id)
            if parent_shot.get("crop_region"):
                raise ValueError("Pass full-viewport screenshot_id or omit screenshot_id when cropping.")
        else:
            current = page.evaluate(
                "({width:innerWidth,height:innerHeight,x:scrollX,y:scrollY})"
            )
        vp_w = int(current["width"])
        vp_h = int(current["height"])
        if x < 0 or y < 0 or x + width > vp_w or y + height > vp_h:
            raise ValueError(
                f"Crop region ({x}, {y}, {width}x{height}) exceeds viewport bounds ({vp_w}x{vp_h})."
            )

        crop_bytes: Optional[bytes] = None
        if parent_shot is not None:
            raw_parent = parent_shot.get("raw_bytes")
            parent_art = getattr(parent_shot["ref"], "artifact_path", "") or ""
            parent_path = Path(parent_art) if parent_art else None
            if raw_parent or (parent_path is not None and parent_path.is_file()):
                try:
                    import io
                    from PIL import Image

                    im = Image.open(io.BytesIO(raw_parent)) if raw_parent else Image.open(parent_path)
                    sx = im.width / max(float(vp_w), 1.0)
                    sy = im.height / max(float(vp_h), 1.0)
                    box = (
                        int(round(x * sx)),
                        int(round(y * sy)),
                        max(int(round(x * sx)) + 1, int(round((x + width) * sx))),
                        max(int(round(y * sy)) + 1, int(round((y + height) * sy))),
                    )
                    cropped = im.crop(box)
                    buf = io.BytesIO()
                    cropped.save(buf, format="PNG")
                    crop_bytes = buf.getvalue()
                except Exception:
                    crop_bytes = None

        if crop_bytes is None:
            try:
                crop_bytes = bytes(
                    page.screenshot(
                        clip={"x": x, "y": y, "width": width, "height": height},
                        type="png",
                        scale="css",
                        timeout=5000,
                    )
                )
            except Exception:
                full = self.capture()
                return self.crop(x, y, width, height, screenshot_id=full["screenshot_id"])

        shot_id = "shot-" + uuid.uuid4().hex[:10]
        is_jpeg = crop_bytes.startswith(b"\xff\xd8\xff")
        ext = "jpg" if is_jpeg else "png"
        mime = "image/jpeg" if is_jpeg else "image/png"
        try:
            from memory.retention import should_suppress_screenshot_persistence

            suppress_shot = should_suppress_screenshot_persistence()
        except Exception:
            suppress_shot = False
        artifact_path_str = ""
        if not suppress_shot:
            self.screenshots_dir.mkdir(parents=True, exist_ok=True)
            path = self._safe_path(self.screenshots_dir, f"{shot_id}.{ext}")
            path.write_bytes(crop_bytes)
            artifact_path_str = str(path)

        now = datetime.now(timezone.utc)
        page_id = self.page_identity(page)
        crop_region = {"x": int(x), "y": int(y), "width": int(width), "height": int(height)}
        shot_ref = ScreenshotRef(
            screenshot_id=shot_id,
            page_id=page_id,
            url=page.url,
            viewport={"width": vp_w, "height": vp_h},
            scroll={"x": int(current["x"]), "y": int(current["y"])},
            crop_region=crop_region,
            captured_at=now,
            expires_at=now + timedelta(seconds=self.SCREENSHOT_TTL_SECONDS),
            artifact_path=artifact_path_str,
        )
        data_url = f"data:{mime};base64," + base64.b64encode(crop_bytes).decode()
        self.screenshots[shot_id] = {
            "ref": shot_ref,
            "page": page,
            "page_id": page_id,
            "url": page.url,
            "dimensions": current,
            "crop_region": crop_region,
            "som_enabled": False,
            "raw_bytes": crop_bytes,
            "data_url": data_url,
            "expires_monotonic": time.monotonic() + self.SCREENSHOT_TTL_SECONDS,
        }
        self.pending_image = data_url
        self.pending_image_meta = {
            "screenshot_id": shot_id,
            "crop_region": crop_region,
            "som_enabled": False,
            "som_marks_count": 0,
            "width": int(width),
            "height": int(height),
        }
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
        crop = shot.get("crop_region")
        bound_w = int(crop["width"]) if crop else int(current["width"])
        bound_h = int(crop["height"]) if crop else int(current["height"])
        if x is not None or y is not None:
            if x is None or y is None or not (0 <= x < bound_w and 0 <= y < bound_h):
                label = "cropped screenshot" if crop else "viewport"
                raise ValueError(
                    f"Coordinates ({x}, {y}) are outside the {label} ({bound_w}x{bound_h}). "
                    f"Pass CSS pixels in x=0..{bound_w - 1}, y=0..{bound_h - 1}, "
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
        """Validate a screenshot (or crop) and resolve coordinates to viewport CSS pixels."""
        if x is None or y is None:
            raise ValueError("Both x and y coordinates are required.")
        if not normalized:
            shot, current = self.validate_screenshot(screenshot_id, x=x, y=y)
            crop = shot.get("crop_region")
            if crop:
                vp_w = max(int(current["width"]), 1)
                vp_h = max(int(current["height"]), 1)
                return (
                    min(int(crop["x"]) + int(round(x)), vp_w - 1),
                    min(int(crop["y"]) + int(round(y)), vp_h - 1),
                )
            return int(round(x)), int(round(y))
        shot, current = self.validate_screenshot(screenshot_id)
        if not (0 <= x <= 1000 and 0 <= y <= 1000):
            raise ValueError(
                f"Normalized coordinates ({x}, {y}) must be between 0 and 1000."
            )
        crop = shot.get("crop_region")
        vp_w = max(int(current["width"]), 1)
        vp_h = max(int(current["height"]), 1)
        if crop:
            cw = max(int(crop["width"]), 1)
            ch = max(int(crop["height"]), 1)
            lx = min(max(int(round(x * cw / 1000.0)), 0), cw - 1)
            ly = min(max(int(round(y * ch / 1000.0)), 0), ch - 1)
            return min(int(crop["x"]) + lx, vp_w - 1), min(int(crop["y"]) + ly, vp_h - 1)
        px = min(max(int(round(x * vp_w / 1000.0)), 0), vp_w - 1)
        py = min(max(int(round(y * vp_h / 1000.0)), 0), vp_h - 1)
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
