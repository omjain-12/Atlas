from .models import AgentStatus, BrowserAgentState, PageCapability
from .planner import LocalPlanner


class RecoveryManager:
    @staticmethod
    def escalation_hint(state: BrowserAgentState) -> str:
        obs = state.current_observation
        cap = obs.page_capability if obs else PageCapability.UNKNOWN
        recent_tools = [r.tool_call.tool_name for r in state.action_history[-3:]]
        if cap in {PageCapability.CANVAS_APPLICATION, PageCapability.VISUAL_ONLY}:
            return "Use screenshot + visual coordinates or request human help if blocked."
        if "inspect_accessibility" not in recent_tools and cap in {
            PageCapability.ACCESSIBILITY_RICH_APPLICATION,
            PageCapability.VIRTUALIZED_APPLICATION,
            PageCapability.NORMAL_DOM,
        }:
            return "Escalate to inspect_accessibility or scroll to reveal hidden controls."
        if "inspect_editor" not in recent_tools:
            return "Escalate to inspect_editor and focus_active, then use insert_text/send_keys."
        if "screenshot" not in recent_tools:
            return "Escalate to screenshot for visual inspection, or request human help if blocked."
        return "Change strategy or set needs_human=true if the page is blocked."

    @staticmethod
    def attempt_recovery(state: BrowserAgentState, reason: str) -> bool:
        reason_lower = (reason or "").lower()
        already_actionable = any(
            marker in reason_lower
            for marker in (
                "outside the viewport",
                "normalized=true",
                "read_page_content",
                "do not retry the same call",
            )
        )
        message = reason.strip() if already_actionable else f"{reason} {RecoveryManager.escalation_hint(state)}".strip()
        if not LocalPlanner.mark_replan(state, message):
            state.status = AgentStatus.FAILED
            return False
        state.status = AgentStatus.EXECUTING
        state.consecutive_failures = 0
        state.last_loop_warning = message
        return True
