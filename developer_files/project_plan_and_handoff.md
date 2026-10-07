# Atlas Project Plan & Handoff Notes

## Current Status & Architectural Decisions

- **Architecture:** We are moving forward with **Approach 2: Hierarchical Delegation**.
- **Structure:** There is 1 Main Agent (Orchestrator) and multiple Capability Agents (Browser, Desktop).
- **State:** The Pydantic state models are defined and ready to use (`agent_state.py`, `browser_state.py`, `desktop_state.py`).

## Next Steps / Project Plan

The following components need to be built next:

1. **The Main Agent Engine (`agent/loop/...`)**
   - Needs to instantiate `AgentState`.
   - Needs an LLM loop to read the user's objective, break it down into `PlanItem`s, and decide which capability to invoke.
   - Needs to handle the delegation: passing the task description and `shared_workspace` to the worker.

2. **The Worker Engines (`capabilities/browser/...` and `capabilities/desktop/...`)**
   - Needs a class that holds the persistent state object (e.g., `BrowserAgent(state=BrowserState())`).
   - Needs a loop to read the `delegated_task`, parse the current environment (DOM/UIA), map the elements, and query a local LLM to execute an action.
   - Needs to return a structured `TaskResult` upon success or failure.

3. **Lifecycle Management Logic**
   - Implement the "wiping" mechanism described in `state_architecture_and_lifecycle.md` before a worker accepts a new delegated task.

## Important Notes for the Next Developer / Agent

- **Element Mapping is Mandatory:** The LLM cannot handle massive HTML DOMs or raw UIA trees. You _must_ map interactive elements to an integer index (e.g., `12: Submit Button`) before sending the state to the LLM. The state models already support this via the `interactable_elements` dictionary.
- **Physical Environments:** The state models are just data. You will need to wire them up to the actual underlying libraries (e.g., Playwright for browser, UIAutomation for Windows). The physical environment (the browser process itself) must remain alive across delegated tasks to match the long-lived state objects.
- **Look to Existing Repos:** If you need to know how to parse a DOM or a UIA tree, look inside the `browser-use-main` and `Windows-Use` directories respectively. The extraction logic is already written there.
