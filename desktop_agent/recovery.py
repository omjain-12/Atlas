from typing import List, Optional

from .models import ActionRecord, AgentStatus, DesktopAgentState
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
        else:
            state.status = AgentStatus.FAILED
            record_event(
                "STATE",
                "status_changed",
                status=state.status,
                reason="recovery_failed",
            )
