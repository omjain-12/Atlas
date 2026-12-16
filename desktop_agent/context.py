from typing import List, Optional, Any
import inspect
import os
from .models import (
    DesktopAgentState,
    ActionRecord,
    LocalTrajectory,
    Observation,
    MilestoneStatus,
)


class ContextManager:
    @staticmethod
    def build(state: DesktopAgentState, registry=None) -> str:
        current_milestone = None
        if state.trajectory:
            for m in state.trajectory.milestones:
                if m.milestone_id == state.current_milestone_id:
                    current_milestone = m
                    break

        return ContextManager.format_prompt(
            task_objective=state.task.objective,
            expected_outcome=state.task.expected_outcome,
            constraints=state.task.constraints,
            instructions=state.task.instructions,
            trajectory=ContextManager.format_trajectory(state.trajectory),
            current_milestone=(
                current_milestone.description if current_milestone else "None"
            ),
            milestone_condition=(
                current_milestone.completion_condition if current_milestone else "None"
            ),
            current_state=ContextManager.format_observation(state.current_observation),
            recent_actions=ContextManager.format_evidence(state),
            recent_errors=ContextManager.format_last_n_errors(state.errors, n=3),
            warnings=ContextManager.get_warnings(state),
            budget_remaining=state.task.budget.max_actions - state.total_actions,
            tools=ContextManager.format_tools(registry) if registry else "No tools available.",
        )

    @staticmethod
    def format_prompt(**kwargs) -> str:
        return f"""
[System Prompt]
You are a Desktop Agent.

# Available Tools
You have access to the following tools. To perform an action, use one of these tools EXACTLY as named and provide the correct arguments.

{kwargs.get('tools')}

# Window Reference Contract
Window tools use the agent's WindowRef schema. Use the lowercase keys shown here:
{{"hwnd": 123456, "title": "Calculator", "process_id": 1234, "process_name": "CalculatorApp.exe", "automation_id": ""}}
Prefer the exact `hwnd` from the current observation. Do not use UI Automation keys such as `Name` or `AutomationId` inside `window_ref`.
For element tools, use lowercase ElementRef keys such as `name`, `control_type`, `automation_id`, and optionally `window_ref`.

[Task]
Objective: {kwargs.get('task_objective')}
Expected Outcome: {kwargs.get('expected_outcome')}
Constraints: {kwargs.get('constraints')}
Instructions: {kwargs.get('instructions')}

[Trajectory Overview]
{kwargs.get('trajectory')}

[Current Phase]
Active Milestone: {kwargs.get('current_milestone')}
Completion Condition: {kwargs.get('milestone_condition')}

[Recent History]
{kwargs.get('recent_actions')}

[Errors]
{kwargs.get('recent_errors')}

[Current Observation]
{kwargs.get('current_state')}

[Warnings]
{kwargs.get('warnings')}

Budget Remaining: {kwargs.get('budget_remaining')} actions

# Output Format
Respond ONLY with one JSON object. Choose exactly one of these schemas:

1. To call one tool:
{{
  "tool_call": {{
    "tool_name": "name_of_tool_from_available_tools",
    "arguments": {{"argument_name": "value"}}
  }},
  "intent": "Explain what you are trying to do"
}}

2. If the current milestone is satisfied:
{{
  "milestone_satisfied": true,
  "evidence": "Explain how the observation proves the milestone is complete"
}}

3. If you are stuck and need human help:
{{
  "needs_human": true,
  "reason": "Explain what you need from the user"
}}

4. If the entire task is complete:
{{
  "task_complete": true,
  "answer": "A concise answer for the user",
  "evidence": "Explain how the observation proves the objective",
  "action_ids": [],
  "observation_ids": []
}}

5. For a short sequence of safe actions in the same application:
{{
  "tool_calls": [
    {{"tool_name": "name_of_tool", "arguments": {{"argument_name": "value"}}}}
  ],
  "intent": "Explain the sequence"
}}
Use at most four actions in one sequence. Keep all actions in the current
foreground application and stop when an action changes the active window.
Batch predictable input steps when their targets are already observed. Check the
result after the sequence. Keep launches, waits and observations as single calls.

The JSON keys above are parsed exactly by desktop_agent.llm.LLMEngine.parse_response.

[Your Turn]
Prefer task_complete when evidence answers the original request. Respect explicit
actions and timing. A failed lookup can answer a question about visibility.
Existing results do not prove you typed, calculated, inspected processes or waited
in this run. Perform requested actions and verify their effects.
When UI controls are missing and vision is available, call get_screenshot(analyze=true).
For a screenshot file/path request, use analyze=false (the default).
In visual mode a fresh full-desktop image accompanies subsequent decisions.
Use image pixel coordinates for mouse_click only when the target is clearly
visible. Prefer observed element references. Reobserve after navigation.
Report only what was observed. Otherwise gather the missing evidence.
Cite the recorded IDs supporting completion. For a window report, cite the
observation ID. For explicit actions, cite the relevant tool call IDs.
After verification rejects completion, address its feedback before retrying.
"""

    @staticmethod
    def format_tools(registry) -> str:
        """Describe the registered tools in a compact format."""
        if not registry or not getattr(registry, "tools", None):
            return "No tools available."

        lines = []
        for name, func in registry.tools.items():
            doc = (inspect.getdoc(func) or "No description provided.").splitlines()[0]
            signature = inspect.signature(func)
            args = []
            for parameter_name, parameter in signature.parameters.items():
                if parameter_name == "self":
                    continue
                annotation = parameter.annotation
                type_name = (
                    annotation.__name__
                    if isinstance(annotation, type)
                    else str(annotation)
                )
                if type_name == "_empty":
                    type_name = "Any"
                required = (
                    "Required"
                    if parameter.default is inspect.Parameter.empty
                    else f"Optional (default={parameter.default!r})"
                )
                args.append(f"    - {parameter_name} ({type_name}, {required})")

            signature_text = ", ".join(
                argument.strip().lstrip("- ") for argument in args
            ) or "no arguments"
            lines.append(f"- {name}({signature_text}) — {doc}")

        return "\n\n".join(lines)

    @staticmethod
    def format_trajectory(trajectory: Optional[LocalTrajectory]) -> str:
        if not trajectory:
            return "No trajectory available."

        lines = []
        for i, m in enumerate(trajectory.milestones):
            prefix = (
                "[->]" if m.status == MilestoneStatus.ACTIVE else f"[{m.status.value}]"
            )
            lines.append(f"{prefix} {i+1}. {m.description}")
        return "\n".join(lines)

    @staticmethod
    def format_observation(obs: Optional[Observation]) -> str:
        if not obs:
            return "No observation available."

        if obs.active_window:
            active_window = ContextManager.format_window_ref(obs.active_window)
        else:
            active_window = "None"
        res = f"Observation ID: {obs.observation_id}\nActive Window: {active_window}\n"
        if obs.windows:
            res += "Open Windows:\n"
            for window in obs.windows:
                res += f" - {ContextManager.format_window_ref(window)}\n"
        if obs.ui_tree and obs.ui_tree.tree:
            res += "UI Tree:\n"
            visible_elements = [
                element
                for element in obs.ui_tree.tree
                if element.ref.name or element.ref.automation_id or element.value
            ]
            if os.environ.get("DESKTOP_AGENT_UI_FORMAT") == "legacy":
                for element in visible_elements[:80]:
                    name = element.ref.name or ""
                    ctype = element.ref.control_type or ""
                    automation_id = element.ref.automation_id or ""
                    focused = "(focused)" if element.is_focused else ""
                    enabled = "enabled" if element.is_enabled else "disabled"
                    res += (
                        f" - {ctype} '{name}' automation_id='{automation_id}' "
                        f"{enabled} {focused} value={element.value!r}\n"
                    )
                omitted = max(0, len(visible_elements) - 80)
            else:
                remaining = 6000
                omitted = 0
                for index, element in enumerate(visible_elements):
                    ref = element.ref
                    parts = [ref.control_type or "", repr(ref.name or "")]
                    if ref.automation_id:
                        parts.append(f"automation_id={ref.automation_id!r}")
                    if element.is_focused:
                        parts.append("focused")
                    if not element.is_enabled:
                        parts.append("disabled")
                    if element.value is not None:
                        parts.append(f"value={element.value!r}")
                    row = " - " + " ".join(parts) + "\n"
                    if len(row) > remaining:
                        omitted = len(visible_elements) - index
                        break
                    res += row
                    remaining -= len(row)
            if omitted:
                res += f" - ... {omitted} more named elements\n"
            if obs.ui_tree.truncated:
                res += "UI traversal was truncated. Request a deeper tree if needed.\n"
        return res

    @staticmethod
    def format_window_ref(window) -> str:
        """Format the canonical window identity that the LLM can reuse."""
        return (
            f"hwnd={window.hwnd!r}, title={window.title!r}, "
            f"process_id={window.process_id!r}, "
            f"process_name={window.process_name!r}, "
            f"automation_id={window.automation_id!r}"
        )

    @staticmethod
    def format_evidence(state: DesktopAgentState) -> str:
        history = state.action_history
        retained = [
            record for record in history[:-5]
            if record.tool_call.tool_name in {"read_file", "list_processes", "wait_until", "get_screenshot"}
        ]
        records = retained[-4:] + history[-5:]
        return ContextManager.format_last_n_actions(records, len(records))

    @staticmethod
    def format_last_n_actions(history: List[ActionRecord], n: int) -> str:
        if not history:
            return "No recent actions."

        recent = history[-n:]
        lines = []
        seen = {}
        for i, record in enumerate(reversed(recent)):
            status = "Success" if record.tool_result.success else "Failed"
            status = f"{status}/{record.tool_result.status.value}"
            output = ContextManager.format_output(record)
            if len(output) > 200:
                if output in seen:
                    output = f"Same output as action -{seen[output]}"
                else:
                    seen[output] = i + 1
            error = record.tool_result.error
            elapsed = record.tool_result.metadata.get("elapsed_seconds")
            if elapsed is not None:
                status += f" ({elapsed:.3f}s)"
            lines.append(
                f"Action -{i+1}: {record.tool_call.tool_name}({record.tool_call.arguments}) -> {status}\n"
                f"  Action ID: {record.tool_call.call_id}\n"
                f"  Output: {output}\n"
                f"  Error: {error}"
            )
        return "\n".join(lines)

    @staticmethod
    def format_output(record: ActionRecord) -> str:
        call = record.tool_call
        value = record.tool_result.output
        if call.tool_name == "list_processes" and isinstance(value, list):
            rows = [f"{p.get('name')} pid={p.get('pid')}" for p in value[:60]]
            if len(value) > 60:
                rows.append(f"[{len(value)-60} omitted. Retry with name filter.]")
            return "\n".join(rows) or "No matching processes"
        text = str(value)
        limit = 16000 if call.tool_name == "read_file" else 2000
        if len(text) <= limit:
            return text
        hint = ""
        if call.tool_name == "read_file":
            offset = call.arguments.get("offset", 0) + limit
            hint = f" Continue with offset={offset}."
        return f"{text[:limit]}\n[Truncated by {len(text)-limit} characters.{hint}]"

    @staticmethod
    def format_last_n_errors(errors: List[Any], n: int) -> str:
        if not errors:
            return "None"
        recent = errors[-n:]
        return "\n".join([f"- {e.type.value}: {e.message}" for e in recent])

    @staticmethod
    def get_warnings(state: DesktopAgentState) -> str:
        vision = "available" if os.environ.get("DESKTOP_AGENT_VISION_MODEL") else "unavailable"
        return f"Screenshot vision is {vision}. " + (state.verification_feedback or "")
