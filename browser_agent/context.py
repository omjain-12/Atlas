import json
from typing import Any, Dict, List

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
        current_state = ContextManager.build_state_prompt(state, registry)
        result = messages.build(current_state)
        if registry.runtime.pending_image:
            obs = state.current_observation
            vp = obs.viewport_size if obs else {}
            w = vp.get("width")
            h = vp.get("height")
            coord_hint = (
                f"Attached screenshot matches viewport {w}x{h} CSS pixels. "
                if w and h
                else "Attached screenshot matches viewport CSS pixels. "
            ) + (
                "For coordinate actions (click/double_click/right_click/move_pointer/drag), "
                "pass ONLY x, y, screenshot_id (NEVER also pass element_ref/observation_id). "
                "Use CSS pixels (0..width-1, 0..height-1), or set normalized=true if using 0..1000 coordinates."
            )
            result[-1]["content"] = [
                {"type": "text", "text": f"{current_state}\n\n[Vision Coordinate Guide]\n{coord_hint}"},
                {
                    "type": "image_url",
                    "image_url": {"url": registry.runtime.pending_image},
                },
            ]
            registry.runtime.pending_image = None
        return result

    @staticmethod
    def build(state: BrowserAgentState, registry: Any = None) -> str:
        return ContextManager.build_state_prompt(state, registry)

    @staticmethod
    def build_state_prompt(state: BrowserAgentState, registry: Any) -> str:
        observation = state.current_observation
        task = state.task
        browser_state = ContextManager._observation(observation)
        payload: Dict[str, Any] = {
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
                    "result": str(record.tool_result.output)[:1200]
                    if record.tool_result.success
                    else record.tool_result.error.message
                    if record.tool_result.error
                    else None,
                }
                for record in state.action_history[-8:]
            ],
            "recent_errors": [error.message for error in state.errors[-5:]],
            "loop_warning": state.last_loop_warning,
            "retained_content": list(registry.runtime.saved) if registry else [],
            "workspace_files": (
                registry.runtime.workspace_files()
                if registry and hasattr(registry.runtime, "workspace_files")
                else []
            ),
            "evidence_ids": (
                {
                    key: entry.get("kind")
                    for key, entry in list(registry.runtime.evidence.items())[-16:]
                }
                if registry
                else {}
            ),
            "available_tools": registry.describe() if registry else [],
            "output_schema": {
                "evaluation": "what the current state means",
                "memory": "short durable status/pointers only (save extracted records in scratch/ files, not here)",
                "next_goal": "the next observable state to reach",
                "plan": ["optional ordered milestones"],
                "actions": [
                    {
                        "name": "registered tool name",
                        "parameters": "validated tool arguments",
                    }
                ],
                "completion": "Call done in actions with answer, keys from evidence_ids (or observed observation_id), and optional report_file when saved to a workspace file.",
                "needs_human": False,
                "human_reason": "exact reason and action requested if human help is required",
                "replan": False,
                "replan_reason": "reason if the current strategy is blocked",
            },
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
    def _observation(observation: BrowserObservation | None) -> Dict[str, Any]:
        if observation is None:
            return {}
        return {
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
            "capability_signals": observation.capability_signals,
            "observation_confidence": observation.observation_confidence,
            "focused_element": (
                observation.focused_element.model_dump()
                if observation.focused_element
                else None
            ),
            "frames": [frame.model_dump() for frame in observation.frames[:15]],
            "editor_signals": observation.editor_signals.model_dump(),
            "accessibility_summary": observation.accessibility_summary,
            "accessibility_nodes": [
                node.model_dump() for node in observation.accessibility_nodes[:60]
            ],
            "accessibility_truncated": observation.accessibility_truncated,
            "browser_errors": observation.browser_errors[-5:],
            "page_text": observation.page_text[:6000],
            "headings": observation.headings[:50],
            "collection_scope": observation.collection_scope,
            "total_interactive_elements": observation.total_interactive_elements,
            "included_interactive_elements": observation.included_interactive_elements,
            "observation_truncated": observation.observation_truncated,
            "interactive_elements": [
                element.model_dump() for element in observation.dom_elements
            ],
            "screenshot_ref": (
                observation.screenshot_ref.model_dump(mode="json")
                if observation.screenshot_ref
                else None
            ),
            "screenshot_path": observation.screenshot_path,
        }
