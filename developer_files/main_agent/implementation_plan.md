# Main Agent Orchestrator Implementation

This plan outlines the steps to translate the pseudocode and conceptual architecture into the actual Python implementation of the Main Agent.

## Objective

Build the core state machine, memory management, and parallel delegation logic for the Main Agent, allowing it to dynamically route tasks to the `BrowserAgent` and `DesktopAgent`.

## Open Questions

> [!WARNING] Async vs Sync Execution
> The pseudocode relies heavily on `asyncio` to run parallel tasks (`BrowserAgent.execute_task`). Are your current `DesktopAgent` and `BrowserAgent` entry points asynchronous (e.g. `async def run(...)`), or are they synchronous? If they are synchronous, we will need to wrap them in `asyncio.to_thread` or refactor them to support async execution in the Main Agent.

## Proposed Changes

### `agent/` Package

This folder will serve as the home for the Main Agent (matching the pattern of `browser_agent` and `desktop_agent`).

---

### 1. State Models

#### [MODIFY] `agent/agent_state.py`

- **Replace `PlanItem` with `TaskStep`**: Add DAG-specific fields: `dependencies` (list of IDs), `requires_gui` (bool), `agent_type` (BROWSER/DESKTOP), and `retry_count`.
- **Update `AgentState`**:
  - Add `gui_is_locked` (Mutex).
  - Add `artifact_registry` (Dict for paths).
  - Add `completed_steps_log` (List of summarized completed tasks for context compression).
  - Expand `AgentStatus` enum to include `DELEGATING`, `WAITING_FOR_WORKERS`, `EVALUATING`, `ERROR_RECOVERY`, etc.

### 2. Planning Logic

#### [NEW] `agent/planner.py`

- **`MainPlanner` Class**:
  - `update_plan(state: AgentState)`: Calls the LLM to generate or mutate the `state.plan` DAG. Will inject the `completed_steps_log` and `artifact_registry` into the system prompt to keep context tight.

### 3. Execution & State Machine

#### [NEW] `agent/execution.py`

- **`MainExecutionController` Class**:
  - `run(state: AgentState)`: The main `async while` loop representing the state machine.
  - `dispatch_ready_tasks()`: Scans `state.plan` for ready tasks, checks `gui_is_locked` mutex, injects artifacts, and spawns `asyncio.create_task()` calls to sub-agents.
  - `evaluate_results()`: Processes `TaskResult`s from sub-agents. Handles circuit breakers (retries), releases the GUI lock, registers new artifacts, and triggers memory compression if the log grows too large.
  - `compress_memory()`: Uses the LLM to rollup older steps into a concise summary.

### 4. Public Entry Point

#### [NEW] `agent/agent.py`

- **`MainAgent` Class**:
  - `run(objective: str) -> MainTaskResult`: Initializes the `AgentState` and starts the `MainExecutionController`.

## Verification Plan

### Manual Verification

1. We will write a simple test script that triggers the `MainAgent` with a dual-agent task (e.g., "Search the web for a recipe and save it to a desktop notepad file").
2. Verify that the Main Agent correctly builds the DAG, delegates the browser task first, waits for completion, registers the artifact/text, acquires the GUI lock, and delegates to the desktop agent.
