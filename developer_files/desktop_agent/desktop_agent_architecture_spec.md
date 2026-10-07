# Desktop Agent Pseudocode & Architecture Specification

This document provides a complete, detailed pseudocode-level implementation plan for the Desktop Agent architecture. It cleanly separates the LLM-exposed capabilities from the Agent Runtime that manages autonomy.

---

## 1. Core Data Models

These models define the semantic contracts used throughout the system.

### `ElementRef`

- **Purpose**: A resilient locator for a UI element, allowing semantic resolution rather than hardcoded coordinates.
- **Fields**:
  - `name: str (optional)`: UIA Name property.
  - `control_type: str (optional)`: UIA ControlType (e.g., "Button", "Edit").
  - `automation_id: str (optional)`: UIA AutomationId.
  - `window_ref: WindowRef (optional)`: Which window this belongs to.
  - `runtime_id: list[int] (optional)`: Unique UIA runtime identifier for the session.
  - `bounding_box: dict (optional)`: `{'x', 'y', 'w', 'h'}` as a fallback physical hint.
- **Lifecycle**: Created by the Observation system, passed to the LLM, and sent back by the LLM in ToolCalls.
- **Resolution Strategy**: When an action receives an `ElementRef`, it queries the current UI tree. If `runtime_id` matches, it's a direct hit. If not, it falls back to matching `window` + `automation_id` -> `name` + `control_type`. Bounding box is only used as a final disambiguation tie-breaker.

### `WindowRef`

- **Fields**: `hwnd: int (optional)`, `title: str (optional)`, `process_name: str (optional)`.

### `UIElement`

- **Fields**: `ref: ElementRef`, `is_enabled: bool`, `is_focused: bool`, `supported_patterns: list[str]` (e.g., Invoke, Value, Toggle).
- **Meaning**: The concrete realization of an element in the _current_ observation.

### `UIState`

- **Fields**: `active_window: WindowRef`, `windows: list[WindowRef]`, `focused_element: ElementRef (optional)`, `tree: list[UIElement]`.

### `ToolCall`

- **Fields**: `tool_name: str`, `arguments: dict`, `call_id: str`. Created by LLM.

### `ToolResult`

- **Fields**: `success: bool`, `output: any`, `error: ExecutionError (optional)`, `execution_method: str`, `metadata: dict`. (See Section 9).

### `AgentState`

- **Fields**: `user_goal: str`, `plan: Plan`, `task_state: TaskState`, `history: list[ActionRecord]`, `step_count: int`. (See Section 10).

### `Plan` & `PlanStep`

- **Fields**: `steps: list[PlanStep]`. `PlanStep` contains: `id: str`, `description: str`, `status: Enum(PENDING, ACTIVE, COMPLETED, FAILED)`.

### `ActionRecord`

- **Fields**: `observation: UIState`, `tool_call: ToolCall`, `result: ToolResult`. Formats the trajectory for Loop Guards and Context.

### `ExecutionError`

- **Fields**: `type: ErrorType`, `message: str`, `is_retriable: bool`.

### `HumanInterventionRequest`

- **Fields**: `reason: str`, `prompt: str`, `context: dict`.

---

## 2. Observation System

The LLM calls these explicitly, but the Agent Runtime also invokes them internally for verification and context gathering.

### `get_ui_tree(window_ref=None)`

- **Purpose**: Returns the structured, semantic layout of the screen.
- **Inputs**: Optional `window_ref`.
- **Pseudocode**:

  ```text
  acquire OS UIA root node
  if window_ref provided:
      resolve window from OS
      set root node to window node

  traverse UIA tree starting from root:
      for each node:
          extract name, control_type, automation_id, runtime_id, rect
          if node is off-screen or invisible: continue
          construct ElementRef
          extract supported patterns (Invoke, Value, Text, etc.)
          construct UIElement

  construct UIState containing the tree
  filter/compress repetitive nodes (e.g., massive lists) to prevent token overflow
  return serialized UIState to LLM
  ```

### `get_screenshot(target="full", window_ref=None)`

- **Pseudocode**:
  ```text
  if target == "window" and window_ref:
      resolve HWND
      capture bounding box of HWND
  else:
      capture all monitors
  downscale or compress image if necessary
  return Base64 or local filepath
  ```

### `get_active_window_info()`

- **Pseudocode**:
  ```text
  query OS for foreground window HWND
  extract title, process ID, bounds
  construct WindowRef
  return WindowRef
  ```

---

## 3. Semantic Interaction Tools

These are the primary, safest ways to manipulate the UI.

### `click_element(element_ref: ElementRef)`

- **Purpose**: Safely invokes an element using the best available method.
- **Pseudocode**:

  ```text
  validate element_ref fields
  current_tree = acquire current UIA tree

  target_node = resolve element_ref against current_tree
  if target_node not found:
      return ToolResult(success=false, error=ElementResolutionError)

  if target_node is not enabled or not visible:
      return ToolResult(success=false, error=ElementStateError("Element not clickable"))

  if "InvokePattern" in target_node.supported_patterns:
      execute UIA Invoke()
      method = "UIA_Invoke"
  elif "TogglePattern" in target_node.supported_patterns:
      execute UIA Toggle()
      method = "UIA_Toggle"
  else:
      # Physical fallback
      x, y = get center of target_node.bounding_box
      OS_mouse_move(x, y)
      OS_mouse_click("left")
      method = "Physical_Fallback"

  return ToolResult(success=true, execution_method=method)
  ```

### `type_in_element(text: str, element_ref: ElementRef)`

- **Pseudocode**:

  ```text
  target_node = resolve element_ref against current UI state

  if "ValuePattern" in target_node.supported_patterns and not read-only:
      execute UIA SetValue(text)
      method = "UIA_SetValue"
  else:
      # Physical fallback
      call focus_element(element_ref)
      if focus fails, return error
      OS_keyboard_type(text)
      method = "Physical_Typing"

  return ToolResult(success=true, execution_method=method)
  ```

### `focus_element(element_ref: ElementRef)`

- **Pseudocode**:
  ```text
  target_node = resolve element_ref
  execute UIA SetFocus() on target_node
  verify foreground element matches target_node
  return ToolResult(success=true)
  ```

---

## 4. Physical Interaction Tools

Used as fallbacks or for legacy/non-native apps.

### `mouse_click(x: int, y: int, button="left")`

- **Validation**: Ensure `x, y` are within valid screen bounds.
- **Pseudocode**:
  ```text
  OS_set_cursor_pos(x, y)
  OS_send_mouse_event(button, down)
  OS_send_mouse_event(button, up)
  return ToolResult(success=true, metadata={"coordinates": (x,y)})
  ```
- **Failures**: Coordinates out of bounds -> Validation error.

### `keyboard_shortcut(keys: list[str])`

- **Validation**: Ensure keys are valid modifiers/keys (e.g., `["CTRL", "C"]`).
- **Pseudocode**:
  ```text
  for key in keys: OS_send_key_event(key, down)
  for key in reverse(keys): OS_send_key_event(key, up)
  return ToolResult(success=true)
  ```

---

## 5. Application Tools

### `launch_application(path_or_uri: str)`

- **Pseudocode**:
  ```text
  validate path_or_uri (e.g., starts with safe protocol or valid path)
  pass to Policy Layer -> check if allowed
  if allowed:
      spawn process detached from agent
      capture process ID
      return ToolResult(success=true, metadata={"pid": process_id})
  else:
      return ToolResult(success=false, error=PolicyDenialError)
  ```

### `close_window(window_ref: WindowRef)`

- **Pseudocode**:
  ```text
  hwnd = resolve window_ref (prefer HWND, fallback to exact title match)
  if multiple matches, resolve to active or topmost
  send WM_CLOSE to hwnd
  return ToolResult(success=true)
  ```

---

## 6. System Tools

### `run_powershell(command: str)`

- **Purpose**: Executes arbitrary OS commands. High risk.
- **Pseudocode**:

  ```text
  Tool Registry receives call
  pass command to Policy Layer
  if Policy == Deny:
      return ToolResult(success=false, error=PolicyDenialError("Command forbidden"))

  execute `powershell.exe -NoProfile -Command "{command}"` with timeout (e.g. 30s)
  capture stdout, stderr, exit_code

  return ToolResult(
      success=(exit_code == 0),
      output={"stdout": stdout, "stderr": stderr},
      execution_method="powershell"
  )
  ```

---

## 7. Synchronization

### `wait_until(condition_type: str, target: dict, timeout: int = 10)`

- **Supported Conditions**: `"element_appears"`, `"element_disappears"`, `"window_appears"`.
- **Pseudocode**:
  ```text
  start_time = now()
  while (now() - start_time) < timeout:
      state = get_ui_tree()

      if condition_type == "element_appears":
          if resolve(target) in state: return ToolResult(success=true)

      elif condition_type == "window_appears":
          if resolve_window(target) in state.windows: return ToolResult(success=true)

      sleep(0.5)

  return ToolResult(success=false, error=TimeoutError)
  ```

---

## 8. Tool Registry

- **Purpose**: The central broker for all LLM ToolCalls.
- **Pseudocode**:

  ```text
  receive ToolCall(name, args) from LLM

  if name not in registered_tools:
      return ToolResult(error=ToolNotFoundError)

  tool_schema = get_schema(name)
  validate args against tool_schema
  if validation fails:
      return ToolResult(error=ValidationError)

  policy_result = PolicyLayer.check(tool_name=name, args=args)
  if policy_result.denied:
      return ToolResult(error=PolicyDenialError(policy_result.reason))

  try:
      result = execute tool function
      return normalize_result(result)
  except OS_Exception as e:
      return ToolResult(error=SystemError(str(e)))
  ```

---

## 9. ToolResult Contract

A unified model returned to the Agent Runtime, and subsequently forwarded to the LLM.

```text
{
  "success": boolean,
  "output": any (string, dict, or null),
  "error": {
      "type": string (e.g., "ElementResolutionError", "PolicyDenial"),
      "message": string
  },
  "metadata": {
      "execution_method": string (e.g., "UIA_Invoke", "Physical_Mouse"),
      "duration_ms": int
  }
}
```

---

## 10. Agent State

The Runtime stores the comprehensive context.

- **Long-term**: `user_goal` (immutable), `plan` (mutable steps).
- **Short-term**: `current_step_id`, `current_observation` (UIState).
- **Trajectory**: `history = [ActionRecord1, ActionRecord2]`.
- **Counters**: `consecutive_failures` (triggers replanning), `total_steps`.

---

## 11. Planning (High-Level + Reactive)

- **Creation**: LLM creates initial Plan based on User Goal. Steps are coarse: `[1. Open Edge, 2. Navigate to Github, 3. Login]`.
- **Tracking**: Plan is managed by Agent Runtime. The LLM does _not_ explicitly call `update_task_progress()`. Instead, when the LLM's response indicates "I have completed step 1", the Runtime transitions Step 1 to `COMPLETED` and updates Context for the next prompt.
- **Mutable**: If the LLM observes Edge is already open, it can choose to skip step 1.

---

## 12. Reactive Agent Loop

The core orchestration loop (internal, not a tool).

```text
initialize AgentState
create initial Plan via LLM

while not Plan.is_complete():
    current_step = Plan.get_active_step()

    # 1. Observe
    current_obs = get_ui_tree() + get_active_window_info()
    AgentState.update_observation(current_obs)

    # 2. Context Construction
    prompt = construct_context(AgentState)

    # 3. Reason & Decide
    llm_response = call_llm(prompt)

    # 4. Handle Decisions
    if llm_response.is_tool_call():
        result = ToolRegistry.execute(llm_response.tool_call)
        AgentState.record_action(current_obs, tool_call, result)

        # Internal Runtime Checks
        if LoopGuard.detect_loop(AgentState.history):
            AgentState.trigger_replanning(reason="Action loop detected")
            continue

        if not result.success:
            AgentState.consecutive_failures += 1
            if AgentState.consecutive_failures > 3:
                AgentState.trigger_replanning(reason="Repeated failures")
        else:
            AgentState.consecutive_failures = 0

    elif llm_response.is_step_complete():
        Plan.mark_complete(current_step)

    elif llm_response.is_goal_complete():
        break

    # Rate limit / bounds check
    if AgentState.total_steps > MAX_STEPS:
        Runtime.transition_to(WAITING_FOR_HUMAN, reason="Max steps exceeded")
```

---

## 13. Loop Guard

Runs automatically after every action.

- **Detection**:

  ```text
  history_tail = last N ActionRecords

  if action N == action N-1 == action N-2:
      return LoopDetected("Repeating exact same action")

  if obs N == obs N-2 AND action N == action N-2:
      return LoopDetected("Oscillating between states (A -> B -> A -> B)")
  ```

- **Outcome**: Does NOT pick the next action. Instead, inserts a high-priority system message into the LLM context: `SYSTEM WARNING: You are stuck in a loop repeating X. You MUST re-evaluate your approach or use a different semantic pattern.`

---

## 14. Verification / Outcome Evaluation

Instead of explicit assertions (`assert_window_focused`), verification relies on the reactive loop:

1. **Observe**: UI state before click.
2. **Act**: `click_element("Save")`.
3. **Observe**: Next iteration of the loop naturally fetches the new UI state.
4. **Evaluate**: The LLM reads the new UI state. If the "Save" dialog is gone, the LLM infers success and moves to the next step. If "Save" is still there, the LLM infers failure and tries a physical click.

---

## 15. Recovery / Replanning

- **Retry**: Handled by LLM natively. If `click_element` fails with `ElementResolutionError`, the LLM sees the error in the context and can retry with a physical `mouse_click`.
- **Recovery**: If `consecutive_failures > 3` or `LoopGuard` trips, the Runtime intervenes. It prompts the LLM to explicitly rewrite the Plan or abandon the current approach.
- **Human Intervention**: If an action is critical (e.g., `close_window` on unsaved work) or the agent is completely stuck, it transitions to `WAITING_FOR_HUMAN`.

---

## 16. Human Intervention

State transition, not a tool.

- **Pseudocode**:
  ```text
  if AgentState.requires_human_intervention():
      set AgentState.status = WAITING_FOR_HUMAN
      pause loop
      send prompt to User UI ("I need you to login to Github, type CONTINUE when done")
      wait for async user input event
      set AgentState.status = RUNNING
      resume loop
  ```

---

## 17. Context Construction

What the LLM sees on each loop iteration:

```text
[System Prompt]
You are a Desktop Agent...

[Current Plan]
[x] 1. Open Notepad
[->] 2. Type "Hello"
[ ] 3. Save as test.txt

[Recent History (Compacted)]
Action -3: launch_app("notepad") -> Success
Action -2: wait_until("window_appears", "Notepad") -> Success
Action -1: focus_element("Text Editor") -> Success

[Current Observation]
Active Window: Notepad
UI Tree:
 - Window "Untitled - Notepad"
   - Edit "Text Editor" (focused)
   - MenuBar

[Runtime Warnings]
None

[Your Turn]
Decide next tool call or mark step complete.
```

---

## 18. Error Handling Taxonomy

1. **ValidationError**: LLM provided bad arguments (e.g., negative coordinates). LLM sees error, retries immediately.
2. **ElementResolutionError**: `ElementRef` doesn't exist in current UI. LLM sees error, must re-observe or use physical coords.
3. **PolicyDenial**: Attempted dangerous action. LLM sees error, must try a safe approach or request Human Intervention.
4. **SystemError**: OS crashed or UIA hung. Agent Runtime catches this, attempts recovery (e.g., restart app) before prompting LLM.

---

## 19. Observability / Debugging

The Runtime logs telemetry to a local sqlite or jsonl file:

- `timestamp, event_type="plan_created", data={plan_steps}`
- `timestamp, event_type="observation", data={ui_tree_hash, active_window}`
- `timestamp, event_type="tool_call", data={tool="click_element", args={...}}`
- `timestamp, event_type="loop_detected", data={pattern="A-B-A"}`

---

## 20. End-to-End Example (Notepad)

**Goal**: "Open Notepad, write Hello World, save to desktop."

**Loop 1**:

- _Observation_: Desktop, no Notepad.
- _LLM Decision_: `launch_application("notepad.exe")`
- _Runtime_: Executes, returns Success.

**Loop 2**:

- _Observation_: Notepad is opening.
- _LLM Decision_: `wait_until("window_appears", {"process_name": "notepad"})`
- _Runtime_: Blocks, succeeds when window appears.

**Loop 3**:

- _Observation_: Notepad active, text area empty.
- _LLM Decision_: `type_in_element("Hello World", {"control_type": "Edit", "window_ref": {"title": "Untitled - Notepad"}})`
- _Runtime_: Resolves element, uses ValuePattern or physical typing, returns Success.

**Loop 4**:

- _Observation_: Text area contains "Hello World".
- _LLM Decision_: `keyboard_shortcut(["CTRL", "S"])` (LLM decides this is faster than clicking File->Save).
- _Runtime_: Executes, returns Success.

**Loop 5**:

- _Observation_: "Save As" dialog is visible.
- _LLM Decision_: `type_in_element("%USERPROFILE%\\Desktop\\hello.txt", {"name": "File name:", "control_type": "Edit"})`
- _Runtime_: Executes, returns Success.

**Loop 6**:

- _Observation_: "Save As" dialog visible, file name populated.
- _LLM Decision_: `click_element({"name": "Save", "control_type": "Button"})`
- _Runtime_: Resolves button, invokes InvokePattern, returns Success.

**Loop 7**:

- _Observation_: "Save As" dialog gone, Notepad title is "hello.txt - Notepad".
- _LLM Decision_: Output: "I have successfully saved the file. Marking step complete."

---

## 21. Repository / File Structure

Based on this architecture, the recommended layout is:

```text
src/
├── agent/                  # Agent Runtime (Autonomy)
│   ├── loop.py             # The core reactive loop orchestration
│   ├── state.py            # AgentState, Plan, History tracking
│   ├── loop_guard.py       # Loop detection logic
│   ├── context.py          # LLM prompt construction
│   └── errors.py           # ExecutionError definitions
│
├── registry/               # Tool Management & Policy
│   ├── tool_registry.py    # Tool schema generation & routing
│   ├── policy_layer.py     # Validation and permission checks
│   └── tool_result.py      # ToolResult contract
│
├── capabilities/           # LLM-facing Tools
│   └── desktop/
│       ├── models.py       # ElementRef, WindowRef, UIState
│       ├── observation.py  # get_ui_tree, get_screenshot
│       ├── interaction.py  # Semantic (click_element) & Physical actions
│       ├── application.py  # launch, close, resize
│       ├── system.py       # powershell, files
│       └── sync.py         # wait_until
```

- **`agent/`**: Unaware of desktop-specifics. Could run a Browser Agent.
- **`registry/`**: The security and routing boundary.
- **`capabilities/desktop/`**: Highly coupled to Windows OS APIs (win32, UIA). Exposed as tools.
