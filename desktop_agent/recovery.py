from typing import List, Optional
import hashlib
import json

from .models import ActionRecord, AgentStatus, DesktopAgentState, ToolCall, ToolResult
from .planner import LocalPlanner
from .tracer import record_event
from .tools.system import is_read_only_powershell


class LoopGuard:
    @staticmethod
    def is_read_only(tool_call: ToolCall) -> bool:
        if tool_call.tool_name in {
            "get_active_window_info",
            "get_clipboard_content",
            "get_cursor_position",
            "get_screenshot",
            "get_ui_tree",
            "list_all_windows",
            "find_applications",
            "list_processes",
            "read_file",
            "wait_until",
        }:
            return True
        if tool_call.tool_name != "run_powershell":
            return False
        return is_read_only_powershell(tool_call.arguments.get("command", ""))

    @staticmethod
    def detect_loop(history: List[ActionRecord]) -> Optional[str]:
        if len(history) < 3:
            return None

        recent = history[-3:]
        if (
            recent[0].tool_call.tool_name
            == recent[1].tool_call.tool_name
            == recent[2].tool_call.tool_name
            and recent[0].tool_call.arguments
            == recent[1].tool_call.arguments
            == recent[2].tool_call.arguments
        ):
            if any(not record.tool_result.success for record in recent):
                return "Repeating failed action"
            if not LoopGuard.is_read_only(recent[0].tool_call):
                return "Repeating exact same action"
        return None

    @staticmethod
    def detect_no_progress(state: DesktopAgentState) -> Optional[str]:
        if state.last_action_read_only and state.consecutive_failures == 0:
            return None
        if state.total_actions >= 3 and state.no_progress_steps >= 3:
            return "No new desktop state or tool evidence after repeated actions"
        return None

    @staticmethod
    def record_tool_progress(
        state: DesktopAgentState, tool_call: ToolCall, result: ToolResult
    ) -> None:
        read_only = LoopGuard.is_read_only(tool_call)
        state.last_action_read_only = read_only
        if not result.success:
            state.tool_progress = False
            state.read_only_repeat_count = 0
            return
        payload = {
            "tool": tool_call.tool_name,
            "arguments": tool_call.arguments,
            "status": result.status.value,
            "output": result.output,
            "stderr": result.metadata.get("stderr"),
            "error": result.error.message if result.error else None,
        }
        signature = hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        same_result = signature == state.last_tool_progress_signature
        state.tool_progress = not same_result
        state.read_only_repeat_count = (
            state.read_only_repeat_count + 1
            if read_only and same_result
            else 0
        )
        state.last_tool_progress_signature = signature


class RecoveryManager:
    @staticmethod
    def attempt_recovery(state: DesktopAgentState, reason: str):
        new_trajectory = LocalPlanner.replan(state, reason)
        if new_trajectory:
            state.trajectory = new_trajectory
            state.status = AgentStatus.EXECUTING
            record_event(
                "STATE",
                "status_changed",
                status=state.status,
                reason="recovery_replanned",
            )
            state.consecutive_failures = 0
            state.no_progress_steps = 0
        else:
            state.status = AgentStatus.FAILED
            state.terminal_reason = f"Recovery could not continue after {reason}."
            state.verification_feedback = state.terminal_reason
            record_event(
                "STATE",
                "status_changed",
                status=state.status,
                reason="recovery_failed",
            )
