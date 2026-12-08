from .models import DesktopAgentState, AgentStatus
from .planner import LocalPlanner
from .observability import record_event


class RecoveryManager:
    @staticmethod
    def attempt_recovery(state: DesktopAgentState, reason: str):
        """
        Decides which recovery level to apply.
        Currently simple: replan, if out of budget, wait for human.
        """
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
