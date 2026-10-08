from typing import List, Optional, Any
import inspect
from .models import (
    BrowserAgentState,
    ActionRecord,
    LocalTrajectory,
    BrowserObservation,
    MilestoneStatus,
)


class ContextManager:
    @staticmethod
    def build(state: BrowserAgentState, registry=None) -> str:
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
            trajectory=ContextManager.format_trajectory(state.trajectory),
            current_milestone=(
                current_milestone.description if current_milestone else "None"
            ),
            milestone_condition=(
                current_milestone.completion_condition if current_milestone else "None"
            ),
            history=ContextManager.format_history(state.action_history),
            observation=ContextManager.format_observation(state.current_observation),
            viewport_info=ContextManager.format_viewport_info(state.current_observation),
            errors=ContextManager.format_errors(state.errors),
            tools=ContextManager.format_tools(registry) if registry else "No tools available.",
        )

    @staticmethod
    def format_tools(registry) -> str:
        if not registry or not registry.tools:
            return "No tools available."
        
        lines = []
        for name, func in registry.tools.items():
            doc = inspect.getdoc(func) or "No description provided."
            sig = inspect.signature(func)
            
            # Format arguments
            args = []
            for param_name, param in sig.parameters.items():
                if param_name == 'self':
                    continue
                type_name = param.annotation.__name__ if hasattr(param.annotation, '__name__') else str(param.annotation)
                if type_name == "_empty":
                    type_name = "Any"
                
                required = "Optional" if param.default != inspect.Parameter.empty else "Required"
                args.append(f"    - {param_name} ({type_name}, {required})")
                
            args_str = "\n".join(args) if args else "    (No arguments)"
            
            lines.append(f"Tool: {name}")
            lines.append(f"Description: {doc}")
            lines.append(f"Arguments:\n{args_str}\n")
            
        return "\n".join(lines)

    @staticmethod
    def format_prompt(
        task_objective: str,
        expected_outcome: Optional[str],
        constraints: List[str],
        trajectory: str,
        current_milestone: str,
        milestone_condition: str,
        history: str,
        observation: str,
        viewport_info: str,
        errors: str,
        tools: str,
    ) -> str:
        return f"""You are a Browser capability agent.

# Available Tools
You have access to the following tools. To perform an action, you must use one of these tools EXACTLY as named, and provide the correct arguments.

{tools}

# Objective
{task_objective}
Expected: {expected_outcome or 'N/A'}
Constraints: {', '.join(constraints) if constraints else 'None'}

# Base Observation
{observation}

# --- DYNAMIC STATE ---

# Current Viewport
{viewport_info}

# Trajectory
{trajectory}

# Current Milestone
{current_milestone}
Condition to satisfy: {milestone_condition}

# Recent Errors
{errors}

# Action History
{history}

# Output Format
Respond ONLY in JSON. Choose ONE of the following formats:

1. To call one or more tools (actions will be executed in order):
{{
  "intent": "Explain what you are trying to do",
  "tool_calls": [
    {{
      "tool_name": "name_of_tool_from_available_tools_list",
      "arguments": {{"arg1": "value1"}}
    }}
  ]
}}

2. If the current milestone is satisfied:
{{
  "milestone_satisfied": true,
  "evidence": "Explain how the observation proves the milestone is complete"
}}

3. If the environment changed or the approach failed and you need replanning:
{{
  "needs_replanning": true,
  "reason": "Explain why the current milestone is no longer valid or achievable"
}}

4. If you are stuck and need human help:
{{
  "needs_human": true,
  "reason": "Explain what you need from the user"
}}

Decide the next action to achieve the current milestone based on the observation.
"""

    @staticmethod
    def format_trajectory(trajectory: Optional[LocalTrajectory]) -> str:
        if not trajectory:
            return "No trajectory"
        lines = []
        for m in trajectory.milestones:
            mark = "[x]" if m.status == MilestoneStatus.SATISFIED else "[ ]"
            if m.status == MilestoneStatus.ACTIVE:
                mark = "[>]"
            lines.append(f"{mark} {m.description}")
        return "\n".join(lines)

    @staticmethod
    def format_history(history: List[ActionRecord]) -> str:
        if not history:
            return "No history"
        lines = []
        for r in history[-5:]:
            lines.append(f"Intent: {r.llm_intent}")
            lines.append(f"Action: {r.tool_call.tool_name}({r.tool_call.arguments})")
            lines.append(
                f"Result: Success={r.tool_result.success}, Output={r.tool_result.output}"
            )
            lines.append("---")
        return "\n".join(lines)

    @staticmethod
    def format_observation(obs: Optional[BrowserObservation]) -> str:
        if not obs:
            return "No observation available"
        lines = [
            f"URL: {obs.url}",
            f"Title: {obs.title}",
            f"Active Tab ID: {obs.active_tab_id}",
            "Interactive Elements:",
        ]
        for el in obs.dom_elements:
            lines.append(
                f"[{el.element_ref}] {el.tag_name} - {el.text} - {el.attributes}"
            )
        return "\n".join(lines)

    @staticmethod
    def format_viewport_info(obs: Optional[BrowserObservation]) -> str:
        if not obs:
            return "No viewport info"
        visible_ids = [str(el.element_ref) for el in obs.dom_elements if el.in_viewport]
        if not visible_ids:
            return "No interactive elements are currently visible in the viewport."
        return f"Currently visible element IDs in viewport: {', '.join(visible_ids)}"

    @staticmethod
    def format_errors(errors: List[Any]) -> str:
        if not errors:
            return "None"
        return "\n".join(f"- {e.type}: {e.message}" for e in errors[-3:])
