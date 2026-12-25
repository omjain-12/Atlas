from datetime import datetime
import json
from typing import Any, Dict, List

from capabilities.runtime_flags import flag_enabled

from .message_manager import MessageManager
from .models import BrowserAgentState, BrowserObservation


class ContextManager:
    MAX_STATE_CHARS = 80000

    @staticmethod
    def build_messages(
        state: BrowserAgentState,
        registry: Any,
        messages: MessageManager,
    ) -> List[Dict[str, Any]]:
        if registry and not getattr(messages, "tools_spec", "") and hasattr(registry, "describe_compact"):
            raw_spec = registry.describe_compact(include_all=True)
            if isinstance(raw_spec, str):
                messages.tools_spec = raw_spec
            if hasattr(registry, "tools_schema_hash") and not getattr(messages, "tool_schema_hash", ""):
                raw_hash = registry.tools_schema_hash(include_all=True)
                if isinstance(raw_hash, str):
                    messages.tool_schema_hash = raw_hash
        current_state = ContextManager.build_state_prompt(state, registry)
        result = messages.build(current_state)
        if registry.runtime.pending_image:
            obs = state.current_observation
            meta = getattr(registry.runtime, "pending_image_meta", None) or {}
            crop = meta.get("crop_region") if isinstance(meta, dict) else None
            som_enabled = bool(meta.get("som_enabled")) if isinstance(meta, dict) else False
            if crop:
                w = crop.get("width")
                h = crop.get("height")
                coord_hint = (
                    f"Attached CROPPED screenshot covers viewport region ({crop.get('x')},{crop.get('y')}) "
                    f"with size {w}x{h} CSS pixels (pass x=0..{int(w) - 1}, y=0..{int(h) - 1} + screenshot_id='{meta.get('screenshot_id')}'; "
                    "coordinates automatically map back to full viewport CSS pixels)."
                )
            else:
                vp = obs.viewport_size if obs else {}
                w = meta.get("width") or vp.get("width")
                h = meta.get("height") or vp.get("height")
                coord_hint = (
                    f"Attached screenshot matches viewport {w}x{h} CSS pixels. "
                    if w and h
                    else "Attached screenshot matches viewport CSS pixels. "
                ) + (
                    "For coordinate actions (click/double_click/right_click/move_pointer/drag), "
                    "pass x and y as separate numbers plus screenshot_id (NEVER also pass element_ref/observation_id). "
                    'Example: {"name": "click", "parameters": {"x": 500, "y": 300, "screenshot_id": "shot-..."}}. '
                    "Use CSS pixels (0..width-1, 0..height-1), or set normalized=true if using 0..1000 coordinates."
                )
            if som_enabled:
                coord_hint += " Numbered [ref] Set-of-Mark boxes match interactive DOM element_ref IDs."
            result[-1]["content"] = [
                {"type": "text", "text": f"{current_state}\n\n[Vision Coordinate Guide]\n{coord_hint}"},
                {
                    "type": "image_url",
                    "image_url": {"url": registry.runtime.pending_image},
                },
            ]
            registry.runtime.pending_image = None
            registry.runtime.pending_image_meta = None
        return result

    @staticmethod
    def build(state: BrowserAgentState, registry: Any = None) -> str:
        return ContextManager.build_state_prompt(state, registry)

    @staticmethod
    def _clip_text(text: str, limit: int = 300) -> str:
        return text if len(text) <= limit else text[: limit - 3] + "..."

    @staticmethod
    def _head_tail_preview(text: str, limit: int = 6000, tail_chars: int = 1500) -> str:
        """Keep head plus tail of long page text so bottom sidebars/metadata stay visible."""
        if not text or len(text) <= limit:
            return text
        marker = "\n...[middle omitted; use search_page or read_page_content]...\n"
        head_budget = max(500, limit - tail_chars - len(marker))
        return text[:head_budget] + marker + text[-tail_chars:]

    @staticmethod
    def _format_evidence_ids(registry: Any) -> Dict[str, str]:
        """Expose recent action evidence IDs alongside latest per-URL observation UUIDs."""
        if not registry:
            return {}
        out: Dict[str, str] = {}
        seen_urls: Dict[str, tuple[str, str]] = {}
        observations = getattr(registry.runtime, "observations", {}) or {}
        for obs_id, obs in observations.items():
            url = str(obs.get("url") or "").strip()
            if not url or url.startswith(("about:", "chrome:")):
                continue
            seen_urls[url] = (str(obs_id), str(obs.get("title") or "")[:40])
        for url, (obs_id, title) in list(seen_urls.items())[-6:]:
            short_url = url if len(url) <= 70 else url[:67] + "..."
            out[obs_id] = f"obs:{short_url}" + (f" ({title})" if title else "")
        evidence = getattr(registry.runtime, "evidence", {}) or {}
        for key, entry in list(evidence.items())[-10:]:
            kind = str(entry.get("kind") or "evidence")
            url = str(entry.get("url") or "").strip()
            if url:
                short_url = url if len(url) <= 55 else url[:52] + "..."
                out[str(key)] = f"{kind}:{short_url}"
            else:
                out[str(key)] = kind
        return out

    @staticmethod
    def build_state_prompt(state: BrowserAgentState, registry: Any) -> str:
        observation = state.current_observation
        task = state.task
        browser_state = ContextManager._observation(observation)
        if registry and hasattr(registry.session, "get_downloads"):
            downloads = registry.session.get_downloads()
            if isinstance(downloads, (list, tuple)) and downloads:
                browser_state["recent_downloads"] = [str(p) for p in downloads[-10:]]
        payload: Dict[str, Any] = {
            "current_datetime": datetime.now().astimezone().isoformat(timespec="seconds"),
            "task": {
                "objective": task.objective,
                "instructions": task.instructions,
                "expected_outcome": task.expected_outcome,
                "constraints": task.constraints,
            },
            "step": state.step_number,
            "current_goal": state.current_goal,
            "memory": state.memory_notes[-10:],
            "plan": [
                {"description": item.description, "status": item.status.value}
                for item in state.plan_items
            ],
            "browser_state": browser_state,
            "recent_actions": [
                {
                    "tool": record.tool_call.tool_name,
                    "arguments": record.tool_call.arguments,
                    "method": (
                        record.interaction_method.value
                        if record.interaction_method
                        else None
                    ),
                    "verification": (
                        record.tool_result.verification_level.value
                        if record.tool_result.verification_level
                        else None
                    ),
                    "success": record.tool_result.success,
                    "result": (
                        ContextManager._clip_text(str(record.tool_result.output), 300)
                        if record.tool_result.success
                        else ContextManager._clip_text(str(record.tool_result.error.message), 300)
                        if record.tool_result.error
                        else None
                    ),
                }
                for record in state.action_history[-4:]
            ],
            "recent_errors": [error.message for error in state.errors[-5:]],
            "loop_warning": state.last_loop_warning,
            "retained_content": list(registry.runtime.saved) if registry else [],
            "workspace_files": (
                registry.runtime.workspace_files()
                if registry and hasattr(registry.runtime, "workspace_files")
                else []
            ),
            "input_grants": {
                "text_sources": {
                    sid: {
                        "chars": len(entry.get("text", "")),
                        "display_name": entry.get("display_name", ""),
                    }
                    for sid, entry in (getattr(registry.runtime, "text_grants", {}) or {}).items()
                },
                "upload_handles": {
                    hid: {
                        "display_name": spec.get("display_name", ""),
                        "target_origin": spec.get("target_origin", ""),
                        "staged_rel_path": spec.get("staged_rel_path", ""),
                    }
                    for hid, spec in (getattr(registry.runtime, "upload_handles", {}) or {}).items()
                },
            } if registry and (
                getattr(registry.runtime, "text_grants", None)
                or getattr(registry.runtime, "upload_handles", None)
            ) else {},
            "evidence_ids": ContextManager._format_evidence_ids(registry),
        }
        return ContextManager._bounded_serialize(payload, browser_state)

    @staticmethod
    def _bounded_serialize(
        payload: Dict[str, Any], browser_state: Dict[str, Any]
    ) -> str:
        serialized = json.dumps(payload, ensure_ascii=False, default=str)
        if len(serialized) <= ContextManager.MAX_STATE_CHARS:
            return serialized

        # Trim low-value history before reducing current observation.
        if payload.get("recent_actions"):
            payload["recent_actions"] = payload["recent_actions"][-3:]
            serialized = json.dumps(payload, ensure_ascii=False, default=str)
        if len(serialized) > ContextManager.MAX_STATE_CHARS:
            payload["recent_actions"] = []
            payload["memory"] = payload.get("memory", [])[-3:]
            serialized = json.dumps(payload, ensure_ascii=False, default=str)

        ax_nodes = browser_state.get("accessibility_nodes", [])
        if len(serialized) > ContextManager.MAX_STATE_CHARS and ax_nodes:
            browser_state["accessibility_nodes"] = ax_nodes[:20]
            browser_state["accessibility_truncated"] = True
            serialized = json.dumps(payload, ensure_ascii=False, default=str)

        elements = browser_state.get("interactive_elements", [])
        while len(serialized) > ContextManager.MAX_STATE_CHARS and elements:
            elements = elements[: len(elements) // 2]
            browser_state["interactive_elements"] = elements
            browser_state["observation_truncated"] = True
            serialized = json.dumps(payload, ensure_ascii=False, default=str)

        for text_limit in (4000, 1200, 0):
            if len(serialized) <= ContextManager.MAX_STATE_CHARS:
                break
            if browser_state.get("page_text"):
                browser_state["page_text"] = browser_state["page_text"][:text_limit]
                browser_state["observation_truncated"] = True
                serialized = json.dumps(payload, ensure_ascii=False, default=str)

        if len(serialized) > ContextManager.MAX_STATE_CHARS:
            raise ValueError("Task and tool context exceeds the state budget.")
        return serialized

    @staticmethod
    def _format_element_compact(el: Any) -> str:
        parts = [f"[{el.element_ref}]", el.tag_name]
        if el.role and el.role != el.tag_name:
            parts.append(f"role={el.role}")
        if el.type:
            parts.append(f"type={el.type}")
        if el.is_editable:
            parts.append("editable")
        if el.frame_id and el.frame_id != "main":
            parts.append(f"frame={el.frame_id}")
        if not el.in_viewport:
            parts.append("offscreen")
        text = (el.text or "").replace("\n", " ").strip()[:100]
        label = (el.label or "").replace("\n", " ").strip()[:100]
        if label and label != text:
            parts.append(f'label="{label}"')
        if text:
            parts.append(f'"{text}"')
        if el.placeholder and el.placeholder != label:
            parts.append(f'ph="{el.placeholder[:60]}"')
        if el.href:
            href = el.href[:512]
            if not href.startswith(("javascript:", "data:")):
                parts.append(f'href="{href}"')
        return " ".join(parts)

    @staticmethod
    def _observation(observation: BrowserObservation | None) -> Dict[str, Any]:
        if observation is None:
            return {}
        compact_obs = flag_enabled("ATLAS_COMPACT_OBS_ENABLED", True)
        dom_elements = observation.dom_elements or []
        text_limit = 4200 if (compact_obs and len(dom_elements) > 20) else 6000
        text_tail = 1000 if (compact_obs and len(dom_elements) > 20) else 1500
        ax_limit = 40 if compact_obs else 60
        heading_limit = 25 if compact_obs else 50
        data: Dict[str, Any] = {
            "observation_id": observation.observation_id,
            "url": observation.url,
            "title": observation.title,
            "page_identity": observation.page_identity,
            "tabs": [tab.model_dump() for tab in observation.tabs],
            "active_tab_id": observation.active_tab_id,
            "viewport": observation.viewport_size,
            "scroll": observation.scroll_position,
            "page_fingerprint": observation.page_fingerprint,
            "page_capability": observation.page_capability.value,
            "capability_confidence": observation.capability_confidence,
            "observation_confidence": observation.observation_confidence,
            "page_text": ContextManager._head_tail_preview(observation.page_text, limit=text_limit, tail_chars=text_tail),
            "collection_scope": observation.collection_scope,
            "total_interactive_elements": observation.total_interactive_elements,
            "included_interactive_elements": observation.included_interactive_elements,
            "observation_truncated": observation.observation_truncated,
            "interactive_elements": [
                ContextManager._format_element_compact(element)
                for element in dom_elements
            ],
        }
        if observation.capability_signals:
            data["capability_signals"] = observation.capability_signals
        if observation.focused_element:
            data["focused_element"] = observation.focused_element.model_dump(exclude_none=True)
        if observation.frames:
            data["frames"] = [frame.model_dump() for frame in observation.frames[:15]]
        ed = {
            k: v
            for k, v in observation.editor_signals.model_dump().items()
            if v not in (0, False, None, [], "")
        }
        if ed:
            data["editor_signals"] = ed
        if observation.accessibility_summary:
            data["accessibility_summary"] = observation.accessibility_summary
        if observation.accessibility_nodes:
            data["accessibility_nodes"] = [
                node.model_dump(exclude_none=True) for node in observation.accessibility_nodes[:ax_limit]
            ]
        if observation.accessibility_truncated:
            data["accessibility_truncated"] = True
        if observation.browser_errors:
            data["browser_errors"] = observation.browser_errors[-5:]
        if observation.headings:
            data["headings"] = observation.headings[:heading_limit]
        if observation.screenshot_ref:
            data["screenshot_ref"] = observation.screenshot_ref.model_dump(mode="json")
            vp = observation.viewport_size or {}
            w = vp.get("width")
            h = vp.get("height")
            if w and h:
                data["coordinate_guide"] = (
                    f"Active screenshot matches viewport {w}x{h} CSS pixels "
                    f"(x=0..{w - 1}, y=0..{h - 1}). Pass normalized=true for 0..1000 coordinates, "
                    "or prefer element_ref+observation_id."
                )
        if observation.screenshot_path:
            data["screenshot_path"] = observation.screenshot_path
        if getattr(observation, "has_blocking_overlay", False):
            dialog_info = getattr(observation, "active_dialog", None) or {}
            purpose = dialog_info.get("purpose") or dialog_info.get("label") or ""
            if purpose:
                data["active_dialog"] = dialog_info
                data["overlay_warning"] = (
                    f"An active dialog/overlay ('{purpose}') is open. Interact inside it if it is part of the workflow "
                    "(e.g., import, save, date picker), or close it explicitly only if unrelated."
                )
            else:
                data["overlay_warning"] = (
                    "A modal/dialog overlay is open and may block background clicks. "
                    "Inspect its purpose first; press Escape or close it only if unrelated."
                )
        if getattr(observation, "surface_regions", None):
            data["surface_regions"] = observation.surface_regions
        return data
