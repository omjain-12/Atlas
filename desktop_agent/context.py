from typing import List, Optional, Any
import hashlib
import inspect
import json
import os
from datetime import datetime, timezone
from .models import (
    DesktopAgentState,
    ActionRecord,
    LocalTrajectory,
    Observation,
    MilestoneStatus,
    ToolCall,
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
            staged_inputs=ContextManager.format_staged_inputs(state.task.context),
            budget_remaining=state.task.budget.max_actions - state.total_actions,
            llm_calls_remaining=max(0, state.task.budget.max_llm_calls - state.llm_calls),
            seconds_remaining=max(0, int(state.task.budget.max_time_seconds - (
                datetime.now(timezone.utc) - state.start_time
            ).total_seconds())),
            tools=ContextManager.format_tools(registry) if registry else "No tools available.",
        )

    @staticmethod
    def format_prompt(**kwargs) -> str:
        return f"""
[Execution Phase]
Choose the next useful action from the current evidence. The shared Atlas system
instructions apply. Prefer task_complete as soon as the original objective is proven.

# Available Tools
You have access to the following tools. To perform an action, use one of these tools EXACTLY as named and provide the correct arguments.

{kwargs.get('tools')}

# Window Reference Contract
Window tools use the agent's WindowRef schema. Use the lowercase keys shown here:
{{"hwnd": 123456, "title": "Calculator", "process_id": 1234, "process_name": "CalculatorApp.exe", "automation_id": ""}}
Prefer the exact `hwnd` from the current observation. Do not use UI Automation keys such as `Name` or `AutomationId` inside `window_ref`.
For element tools, use lowercase ElementRef keys such as `name`, `control_type`, `automation_id`, and optionally `window_ref`.
Copy reference values exactly from the observation, including control_type (for
example ButtonControl, not Button). Scope ambiguous elements with their window_ref.
Use the observed foreground window and focus to route keyboard input. Focus the
intended window or control only when it is not already established by the observation.
keyboard_type sends text to the current focus; it does not focus a field, replace
existing text or submit it automatically. Use the appropriate shortcut when needed.
After navigation or a window transition, use the refreshed observation before
choosing a new target. Use double_click_element when the observed item needs a double-click.

[Task]
Objective: {kwargs.get('task_objective')}
Expected Outcome: {kwargs.get('expected_outcome')}
Task-specific constraints: {kwargs.get('constraints')}
Task-specific instructions: {kwargs.get('instructions')}
{kwargs.get('staged_inputs', '')}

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

Budget Remaining: {kwargs.get('budget_remaining')} actions,
{kwargs.get('llm_calls_remaining', 'unknown')} decision/verification calls,
{kwargs.get('seconds_remaining', 'unknown')} seconds. Leave room for final verification.

# Output Format
Respond ONLY with one JSON object. Choose exactly one of these schemas:

1. To call one tool:
{{
  "tool_call": {{
    "tool_name": "name_of_tool_from_available_tools",
    "arguments": {{"argument_name": "value"}}
  }},
  "intent": "Short purpose of this action"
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
  "intent": "Short purpose of this sequence"
}}
Use at most four actions in one sequence, all with the same batch policy:
- READ_ONLY: independent reads whose arguments are already known. A later call
  cannot use an earlier result within the same sequence.
- INPUT_SEQUENCE: predictable input within the current foreground application,
  with established targets. End the sequence at a navigation, submission or
  window transition that requires observing the result before choosing another action.
- SINGLE_ONLY: run alone. This includes launching, focusing, double-clicking,
  waiting and direct mutations. run_powershell is READ_ONLY only for commands
  the registry recognizes as clearly read-only; otherwise run it alone.
Do not mix policies. Put get_screenshot last. Read-only sequences continue through
independent failures; input sequences stop on failure or active-window change.
Use recorded results to identify which actions actually ran before continuing.

The JSON keys above are parsed exactly by desktop_agent.llm.LLMEngine.parse_response.

[Your Turn]
When UI controls are missing and vision is available, call get_screenshot(analyze=true).
For a screenshot file/path request, use analyze=false (the default).
In visual mode a fresh full-desktop image accompanies subsequent decisions.
Use image pixel coordinates for mouse_click only when the target is clearly
visible. Prefer observed element references.
Cite the recorded IDs supporting completion. For a window report, cite the
observation ID. For explicit actions, cite the relevant tool call IDs.
After verification rejects completion, address its feedback before retrying.
"""

    @staticmethod
    def format_staged_inputs(context: Any) -> str:
        if not isinstance(context, dict):
            return ""
        grants = context.get("input_grants") or []
        if not grants:
            return ""
        lines = ["\nStaged Approved Inputs (read-only):"]
        for grant in grants:
            if not isinstance(grant, dict):
                continue
            path = grant.get("staged_path") or grant.get("staged_rel_path") or ""
            art_id = grant.get("artifact_id") or ""
            name = grant.get("display_name") or ""
            sha = str(grant.get("pinned_sha256") or "")[:12]
            lines.append(f"- {name} (artifact_id={art_id}, sha256={sha}): {path}")
        return "\n".join(lines) if len(lines) > 1 else ""

    @staticmethod
    def format_tools(registry) -> str:
        """Describe the registered tools in a compact format."""
        if not registry or not getattr(registry, "tools", None):
            return "No tools available."

        lines = []
        for name, func in sorted(registry.tools.items(), key=lambda kv: kv[0]):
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
            policy = (
                registry.batch_policy(ToolCall(tool_name=name, arguments={}))
                if callable(getattr(registry, "batch_policy", None)) else "SINGLE_ONLY"
            )
            lines.append(f"- {name}({signature_text}) [{policy}] — {doc}")

        return "\n\n".join(lines)

    @staticmethod
    def tools_schema_hash(registry) -> str:
        formatted = ContextManager.format_tools(registry)
        return hashlib.sha256(formatted.encode("utf-8")).hexdigest()[:16] if formatted else ""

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
                        value = str(element.value)
                        if len(value) > 500:
                            value = value[:500] + "... [value truncated]"
                        parts.append(f"value={value!r}")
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
        recent = history[-5:]
        recent_keys = {
            ContextManager.action_key(record)
            for record in recent
        }
        retained = []
        seen = set(recent_keys)
        for record in reversed(history[:-5]):
            key = ContextManager.action_key(record)
            if key in seen or not record.tool_result.success:
                continue
            retained.append(record)
            seen.add(key)
            if len(retained) == 4:
                break
        records = list(reversed(retained)) + recent
        return ContextManager.format_last_n_actions(records, len(records))

    @staticmethod
    def action_key(record: ActionRecord) -> str:
        return json.dumps(
            {
                "tool": record.tool_call.tool_name,
                "arguments": record.tool_call.arguments,
            },
            sort_keys=True,
            default=str,
        )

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
            stderr = record.tool_result.metadata.get("stderr")
            error_text = str(error) if error else "None"
            if stderr:
                error_text = f"{error_text}\n  stderr: {stderr}"
            lines.append(
                f"Action -{i+1}: {record.tool_call.tool_name}({record.tool_call.arguments}) -> {status}\n"
                f"  Action ID: {record.tool_call.call_id}\n"
                f"  Output: {output}\n"
                f"  Error: {error_text}"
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
        warning = f"Screenshot vision is {vision}."
        if state.read_only_repeat_count >= 2:
            warning += " The latest read-only result is unchanged. Use the existing result or choose a different check."
        if state.verification_feedback:
            warning += f" {state.verification_feedback}"
        return warning
