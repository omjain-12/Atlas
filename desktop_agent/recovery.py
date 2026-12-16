from typing import List, Optional
import hashlib
import json

from .models import ActionRecord, AgentStatus, DesktopAgentState, ToolCall, ToolResult
from .planner import LocalPlanner
from .tracer import record_event


class LoopGuard:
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
            return "Repeating exact same action"
        return None

    @staticmethod
    def detect_no_progress(state: DesktopAgentState) -> Optional[str]:
        if state.total_actions >= 3 and state.no_progress_steps >= 3:
            return "No new desktop state or tool evidence after repeated actions"
        return None

    @staticmethod
    def record_tool_progress(
        state: DesktopAgentState, tool_call: ToolCall, result: ToolResult
    ) -> None:
        if not result.success:
            state.tool_progress = False
            return
        payload = {
            "tool": tool_call.tool_name,
            "arguments": tool_call.arguments,
            "status": result.status.value,
            "output": result.output,
        }
        signature = hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        state.tool_progress = signature != state.last_tool_progress_signature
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
            record_event(
                "STATE",
                "status_changed",
                status=state.status,
                reason="recovery_failed",
            )
