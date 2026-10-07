# Browser Agent Implementation Plan

## 1. Existing Architecture Understanding

Our overall system (`Atlas`) utilizes a multi-agent delegation pattern.
The **Main Agent** acts as the orchestrator, taking the user's high-level request, maintaining the overall task state, and delegating specific sub-tasks to specialized capability agents.

Currently, the **Desktop Agent** is implemented with the following architecture:

- **Agent Interface**: Exposes a `run(DesktopTask)` method.
- **Planned + Reactive Loop**: The `DesktopTask` is broken down into a `LocalTrajectory` of observable `Milestones` via a planning LLM call.
- **Execution Controller**: Reactively loops to satisfy the currently active milestone. It gathers observations, passes context to the LLM, executes a `ToolCall`, checks for stagnation using a `LoopGuard`, and advances the milestone once satisfied.
- **State Management**: Encapsulated in `DesktopAgentState`, isolating its context from the Main Agent.

## 2. Browser Agent vs. Browser Capability

**Decision**: The Browser implementation should follow the **Agent architecture** (`Main Agent -> Browser Agent -> Browser Capability -> Browser Tools`).

**Reasoning**:

1. **Consistency**: Aligning with the existing `DesktopAgent` ensures the `Main Agent` interacts uniformly with all capabilities (dispatching tasks, receiving results).
2. **Context Isolation**: Web navigation requires a highly specific prompt (understanding DOM structures, CSS, JavaScript interactions). If the `Main Agent` handled this directly, its context window would be bloated with DOM maps and accessibility trees, degrading its ability to reason about the overall user goal.
3. **Autonomy & Latency**: A browser task (e.g., "Find 3 AI videos on YouTube") involves many micro-actions (typing, clicking, waiting for AJAX, scrolling). Delegating this to a `BrowserAgent` allows it to run a tight, fast reactive loop without polling the `Main Agent` for every mouse click, saving token costs and reducing latency.

## 3. Architecture Evaluation: Planned vs. Reactive

Based on the `browser-use` reference and our requirements, we evaluated:

- **Fully Reactive**: Excellent for dynamic pages but prone to getting lost or forgetting the objective. Very high token cost.
- **Fully Planned**: Fails immediately upon encountering unexpected states (e.g., cookie banners, A/B tests).
- **Planned + Reactive (Hybrid)**: This is the optimal architecture and matches the `DesktopAgent`. The `BrowserAgent` will generate a high-level plan (`LocalTrajectory` of `Milestones`) and use reactive execution (Observe -> Act) to achieve each milestone. It must also support explicit **local replanning** if the environment changes or an approach fails.

## 4. State Design and Ownership

To avoid duplicated or conflicting state, we define clear boundaries:

| State / Data                 | Owner                                 | Description                                                                                 |
| :--------------------------- | :------------------------------------ | :------------------------------------------------------------------------------------------ |
| **Overall User Goal**        | `Main Agent` / `Task State`           | The overarching objective spanning multiple capabilities.                                   |
| **Browser Task Plan**        | `Browser Agent` / `BrowserAgentState` | The local trajectory (milestones) specific to the browser task.                             |
| **Browser Session & Tabs**   | `Browser State` (Playwright)          | Current browser/session reality (ground truth of open pages, history).                      |
| **Current URL / Page Title** | `Browser State` (Playwright)          | Live properties of the active tab.                                                          |
| **DOM & Screenshots**        | `Browser Observation`                 | Latest captured representation of the environment, not necessarily persistent ground truth. |
| **Task Progress / Evidence** | `Browser Agent` / `Milestone`         | E.g., "Video URL extracted". Stored as satisfaction evidence.                               |
| **Action Success/Failure**   | `Action Record` (History)             | The result of a specific tool execution (e.g., "Click successful").                         |
| **Stagnation / Loop Status** | `BrowserAgentState`                   | Tracked via `LoopGuard` analyzing the `Action Record` history.                              |

## 5. Browser Tool Surface

Following the `browser_tools_plan.md`, tools are structured for the LLM to interact with the environment effectively, avoiding brittle CSS selectors.

### Navigation

- `navigate(url, new_tab=False)`: Navigates to a URL.
- `go_back()`, `go_forward()`, `refresh()`: Standard navigation.
- `wait(seconds)`: Yields execution to let animations/AJAX settle.

### Interaction

- `click(element_ref)`: Clicks an element based on the integer index provided in the observation.
- `input(element_ref, text, clear=True)`: Types into a field.
- `send_keys(keys)`: Sends raw keyboard shortcuts.
- `scroll(direction, amount)`: Scrolls the active page.
- `select_dropdown(element_ref, option_text)`: Selects a native option.
- `hover(element_ref)`: Moves the mouse cursor over an element.
- `upload_file(element_ref, file_path)`: Attaches a local file to a file input.

### Observation & Inspection

- `observe()`: **(Internal System Step, Not an LLM Tool)** The `BrowserExecutionController` automatically calls this to capture the latest environment representation before and after actions.
- `get_page_info()`: Lightweight URL/Title check without full DOM parsing.
- `search_page(pattern)`: Fast text search avoiding LLM overhead.
- `extract_data(query, schema)`: A specialized extraction service (not an agent layer). It uses a secondary/smaller LLM call to map DOM text to a JSON schema, returning the result directly to the Browser Agent.
- `find_elements(selector)` & `get_dropdown_options()`: Optional/secondary tools for advanced inspection.

### Tab Management

- `list_tabs()`: Returns IDs, Titles, and URLs of open tabs.
- `switch_tab(tab_id)`: Changes the active context pointer.
- `close_tab(tab_id)`: Closes a specific tab.

## 6. Execution Loop (Pseudo-code)

```python
class BrowserAgent:
    def run(self, task: BrowserTask) -> BrowserTaskResult:
        state = BrowserAgentState(task=task)

        # 1. Planning Phase
        state.trajectory = LocalPlanner.create_trajectory(task)

        # 2. Execution Phase
        while state.status == AgentStatus.EXECUTING:
            if state.total_actions >= task.budget.max_actions:
                return self.fail_task(state, "Budget exceeded")

            # Automatically Observe Environment (Internal Controller Action)
            state.current_observation = BrowserObservationManager.observe(active_tab)

            # Milestone Evaluation
            active_milestone = LocalPlanner.get_active_milestone(state)
            if MilestoneEvaluator.is_satisfied(active_milestone, state.current_observation):
                LocalPlanner.advance(state)
                continue # Re-evaluate next milestone

            # Decision Making
            context = ContextManager.build(state)
            llm_response = LLMEngine.decide(context)

            # Action Execution
            if llm_response.is_tool_call():
                result = ToolExecutor.execute(llm_response.tool_call)

                # Update History & State
                state.action_history.append(ActionRecord(observation, tool_call, result))

                # Loop Detection
                if LoopGuard.detect(state.action_history):
                    RecoveryManager.attempt_recovery(state)

            elif llm_response.is_milestone_satisfied():
                LocalPlanner.advance(state, evidence=llm_response.evidence)

            elif llm_response.needs_replanning():
                # Explicit Local Replanning: Environment changed or approach failed
                state.trajectory = LocalPlanner.replan(state, reason=llm_response.reason)

        return ResultManager.build(state)
```

## 7. Real-World Execution Examples

### Example 1: YouTube Research

**Goal**: Find suitable AI videos and extract URLs.

1. **Planning**:
   - M1: Navigate to YouTube and search for "AI videos".
   - M2: Open 3 candidate videos.
   - M3: Evaluate and extract URLs of suitable videos.
2. **Reactive Execution**:
   - For M1: Agent controller automatically observes, sees search bar `[12]`. Agent calls `input(12, "AI videos")`, then `send_keys("Enter")`.
   - For M2: Controller observes results. Agent sees 3 video links `[45], [52], [61]`. Agent calls `click(45)` which navigates. Controller observes, agent waits, uses `go_back()`, clicks next.
   - For M3: Uses `get_page_info()` to grab URLs, sets milestone as satisfied with evidence.

### Example 2: Amazon Product Comparison

**Goal**: Compare 3 laptops.

1. **Planning**:
   - M1: Search for laptops.
   - M2: Open top 3 results in new tabs.
   - M3: Extract specs from each tab.
2. **Reactive Execution**:
   - M2: Instead of navigating away, agent uses `navigate(url, new_tab=True)` for each extracted link.
   - M3: Agent uses `list_tabs()`, then iterates via `switch_tab(tab_id)`. On each tab, it uses the `extract_data(query="laptop specs", schema=...)` extraction service.

## 8. Components to Implement

1. **`BrowserAgentState` & Models**: Pydantic schemas mimicking Desktop models, adjusted for DOM instead of UI Trees.
2. **`BrowserSessionManager`**: Playwright context wrapper managing the browser lifecycle, tabs, and page pointers.
3. **`DOMParser` & Script Injection**: JavaScript injected into the active page to extract interactive elements and build the `element_ref` map (heavily referencing `browser-use`'s extraction logic).
4. **`BrowserToolRegistry`**: Implementation of the tool surface (click, input, navigate, upload_file, hover) backed by Playwright.
5. **`BrowserExecutionController`**: The main loop matching the Desktop Agent's logic but with explicit replanning and automatic observations.

## 9. Integration with Main Agent

**Architectural Rule**:

- **`BrowserTaskResult`**: The result of executing the delegated browser task. It returns _evidence_ (e.g., extracted data, screenshots, error status) of the completed local objective.
- **`Main TaskState`**: The overall progress of the user's entire task. The Browser Agent should _never_ attempt to own or update the global task progress.

**Flow**:

- The Main Agent imports `BrowserAgent`.
- When the Main Agent creates a plan involving the web, it formulates a `BrowserTask(objective="...", budget=...)`.
- It calls `BrowserAgent.run(task)` synchronously (or awaits it).
- `BrowserAgent` executes autonomously and returns a `BrowserTaskResult` containing the extracted evidence, allowing the Main Agent to update the `Main TaskState` and proceed to the next capability (e.g., `DesktopAgent`).
