# State Architecture and Lifecycle

## Current Progress

We have officially established the data structures for the **Hierarchical Delegation (Multi-Agent)** architecture. The Pydantic state models for the orchestrator and the domain-specific workers have been fully defined.

### 1. The Three Core States

- **`AgentState`** (`agent/agent_state.py`): The Main Orchestrator. It tracks the high-level goal, the `plan` (list of `PlanItem`), and manages `shared_workspace` for data handoff between workers. It keeps a semantic `history` of completed tasks. It has zero knowledge of DOMs or UI trees.
- **`BrowserState`** (`capabilities/browser/browser_state.py`): The Web Worker. Tracks the `delegated_task`, `local_plan`, `tabs`, `viewport`, and a mapped dictionary of `interactable_elements` (DOM). It also contains a local `domain_memory`.
- **`DesktopState`** (`capabilities/desktop/desktop_state.py`): The Windows Worker. Tracks the OS-level `open_windows`, `active_window_handle`, `screen_resolution`, and a mapped dictionary of `interactable_elements` (UIA tree). It also contains a local `domain_memory`.

---

## Operational Guidelines & Lifecycle

When implementing the agent logic that uses these states, adhere to the following rules to ensure optimal context management and memory persistence:

1. **The "Hybrid" State Lifecycle (Do NOT create fresh states per task)**
   - Initialize the state objects exactly **once** per session (e.g., `browser_state = BrowserState()`).
   - When a new task is delegated to a worker, **do not** instantiate a new state object. Instead, reuse the existing object.
   - **Wipe task-specific fields** for the new task: You must clear `delegated_task`, `local_plan`, `errors`, and `interactable_elements` so the agent starts with a fresh mind and no stale UI references.
   - **Retain long-term fields**: Leave `domain_memory`, `tabs`, and `open_windows` intact. This allows the worker to remember things it learned in Task 1 when executing Task 5.

2. **Data Handoff (Cross-Domain)**
   - If the Browser Agent needs to pass data to the Desktop Agent (e.g., a downloaded file path), it must write that data to `AgentState.shared_workspace`.
   - The Main Agent is responsible for providing this workspace to the next worker.

3. **Domain Memory (Intra-Domain)**
   - If a worker needs to remember something specific to its own domain for future tasks (e.g., a tricky XPath, or preferred search engine), it writes to its own `domain_memory`. Do not clutter the global shared workspace with this.

4. **Optimizing History (Preventing Token Bloat)**
   - **Never** store raw DOMs, accessibility trees, or `interactable_elements` in the history.
   - When a worker finishes, it returns a semantic `TaskResult` (e.g., "Logged into portal"). This is stored in `AgentState.history`.
   - The Main Agent reads these summaries to understand past context without blowing up its context window.
