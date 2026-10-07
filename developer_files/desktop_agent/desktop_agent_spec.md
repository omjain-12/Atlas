# Desktop Agent — Revised Architecture & Pseudocode Specification

> **Dependency**: The Desktop Tools Layer (`ElementRef`, `ToolRegistry`, observation / interaction / application / system / sync tools) is already defined in `desktop_agent_architecture_spec.md` and is treated here as a black-box capability surface.
>
> **Scope**: This document defines _only_ the Desktop Agent. The Main Agent and Browser Agent are outside scope except for the narrow I/O interface described in Section 1.

---

## Phase 1 — Critical Review of the Previous Specification

Before redesigning, it is worth being explicit about the problems in the previous version.

### Problem 1 — The Plan Dictates Instead of Guides

The previous spec defined `LocalStep` objects with a `status` field and a `get_active_step()` function that the loop pulled on each iteration. This made the execution loop fundamentally step-driven:

```text
while active step exists:
    observe
    ask LLM what to do for THIS STEP
    execute
```

The LLM's job became "execute the current step" rather than "determine what should happen next given the real state of the desktop." This is the wrong inversion of control. The plan was steering the LLM instead of the LLM reasoning about the environment.

### Problem 2 — Step Completion Was LLM-Declared

```text
elif llm_response.type == STEP_COMPLETE:
    LocalPlanner.mark_step_complete(current_step.step_id)
```

Step completion was purely whatever the LLM declared. There was no runtime-level check. The LLM saying "step complete" was sufficient to advance the plan. This is fragile — the LLM may declare completion prematurely, or may never declare it when the environment has clearly moved forward.

### Problem 3 — The "Already Done" Problem Was Unaddressed

If Notepad is already open when the plan starts with "Open Notepad", the old loop would:

1. Observe (Notepad is visible)
2. Present LLM with "Current step: Open Notepad"
3. LLM declares "Step complete"
4. Advance to next step

This works accidentally but is architecturally wrong. The plan step was skipped via LLM judgment rather than via any runtime understanding that the environment was already ahead of the plan.

### Problem 4 — Observation Was Binary (stale/fresh) Not Scoped

The previous Observation Manager only tracked a single `is_stale` flag. Every refresh returned a full UI tree snapshot regardless of what was actually needed. This would cause expensive re-observations in situations where only a simple window check was required.

### Problem 5 — Recovery Was Level-Numbered But Not Trigger-Clear

The 7-level recovery hierarchy mapped levels to conditions, but the mapping was ambiguous. "Level 3 — Alternate action" was triggered by "2 failures on same step", but what constitutes "same step" when steps and actions are conflated? Recovery needs cleaner triggers that are independent of plan step tracking.

### Problem 6 — Verification Happened Only at the End

The previous spec deferred `evaluate_final_objective()` until all plan steps were marked complete. During execution, the LLM was solely responsible for determining whether individual actions achieved their intent. There was no intermediate verification mechanism.

### Problem 7 — "STEP_COMPLETE", "TASK_COMPLETE", "NEEDS_HUMAN" Were LLM Response Types

Making the LLM responsible for declaring these as structured response types means the LLM must understand and comply with a protocol. This creates prompt engineering complexity and fragility. The runtime should derive these states from observable signals where possible.

---

## Phase 2 — Comparing Planning Models

Before redesigning, we need to settle the central question: **what is the right planning abstraction?**

### Option A — Rigid Sequential Steps (rejected)

```text
1. Open Notepad           [PENDING]
2. Type "Hello World"     [PENDING]
3. Save file              [PENDING]
4. Verify result          [PENDING]
```

**Problems**: Already enumerated above. The plan dictates rather than guides. Does not handle environment skipping ahead. Step-tracking state becomes a second model of truth that can diverge from the actual desktop state.

### Option B — Pure Reactive Execution (No Local Plan)

The LLM simply receives the task objective and current desktop state on every iteration and decides what to do next. No plan is created.

**Advantage**: Completely adaptive. The environment is always the single source of truth.

**Problem**: Without any trajectory context, the LLM has no sense of _intended direction_. For long tasks (10–30 actions), it will lose coherence. It may pursue different approaches on different iterations, circle back unnecessarily, or fail to recognize that it is making progress. The LLM also has no structure to reason about whether the task is complete.

**Verdict**: Insufficient for multi-step desktop tasks.

### Option C — Milestones / Phases (Selected)

```text
Milestone 1: Target application is open and ready
Milestone 2: Required content exists in the application
Milestone 3: Output is saved
Milestone 4: Objective is verified
```

Each milestone is an **observable condition**, not an action. The LLM's job on each iteration is:

> "Given the current desktop state, which milestone are we currently working toward? What is the single best next action to move closer to it?"

This separates _what needs to be true_ (milestone) from _how to get there_ (reactive execution).

**Key properties**:

- Milestones do not need to be reached in strict order if the environment has jumped ahead.
- The runtime evaluates milestone completion by asking the LLM (or eventually deterministic heuristics) whether the condition is satisfied, not by waiting for the LLM to declare it.
- Normal variation in _how_ a milestone is reached (different UI path, different tool, different sequence) does not require replanning.
- Replanning only occurs when a milestone itself becomes unreachable or obsolete.

### Option D — Hybrid: Trajectory + Reactive Execution (Closely Related to C)

This is Option C made explicit. The local plan is a **trajectory of milestones** (a high-level intended path through the task). The execution loop is **purely reactive** — it always reasons about the _current desktop state_ and the _current milestone_, not about a sequence of actions.

The distinction between C and D is that D explicitly names the two layers:

- **Trajectory Layer**: Where are we going? (milestones, managed by Local Planner)
- **Execution Layer**: What do we do right now? (reactive LLM loop)

**This is the model we adopt.**

---

## Phase 3 — Revised Architecture

### Core Conceptual Hierarchy

```text
DesktopTask
    ↓
Local Trajectory (list of Milestones)
    ↓
Current Milestone (observable target condition)
    ↓
Current Desktop State (actual environment)
    ↓
LLM Reasoning
    ↓
Next Action
    ↓
Tool Execution
    ↓
New Desktop State
    ↓
Milestone Evaluation  ←──┐
    ↓                     │
Continue                  │
    OR                    │
Advance Milestone ────────┘
    OR
Recover / Replan / Human / Fail
```

### Answering the Central Question

> **If the local planner already produced a plan, who determines what the Desktop Agent does next?**

The answer in this architecture is:

- **The Local Planner** determines _which milestone_ the agent is currently working toward.
- **The LLM** determines _what action to take right now_ given the current milestone and the actual desktop state.
- **The Runtime** determines _whether the current milestone has been reached_ and when to advance.

The LLM never drives plan-level state. The runtime drives plan-level state based on observable evidence.

### Distinguishing Key Concepts

| Concept                  | Definition                                                                              | Owner                          |
| ------------------------ | --------------------------------------------------------------------------------------- | ------------------------------ |
| **Task**                 | The objective received from the Main Agent                                              | Main Agent → Task Manager      |
| **Local Trajectory**     | The ordered list of Milestones the Desktop Agent intends to pass through                | Local Planner                  |
| **Milestone**            | An observable condition that must be true for this phase to be complete. Not an action. | Local Planner                  |
| **Intent**               | The LLM's current understanding of what it is trying to accomplish in this action       | LLM                            |
| **Action**               | A concrete tool call                                                                    | LLM proposes, Runtime executes |
| **Observation**          | The actual current state of the Windows desktop                                         | Observation Manager            |
| **Milestone Evaluation** | Determining whether a milestone's condition is satisfied                                | Runtime + LLM jointly          |
| **Verification**         | Confirming the task objective is ultimately satisfied                                   | Verification Manager           |

---

## Phase 4 — Execution Flow

### Full Lifecycle

```text
Task Received
    ↓
Validate DesktopTask
    ↓
Initialize State
    ↓
Create Local Trajectory (LLM called once for planning)
    ↓
Evaluate Initial Desktop State Against All Milestones
(skip milestones already satisfied by the environment)
    ↓
Select Current Milestone
    ↓
═══════════════════════════════════
REACTIVE EXECUTION LOOP
═══════════════════════════════════
    ↓
Budget Check (actions, time) → if exceeded → fail
    ↓
Observation: refresh if stale, scoped to current need
    ↓
Milestone Evaluation: is the current milestone already satisfied?
    → YES: advance to next milestone, continue loop
    → NO: continue to LLM reasoning
    ↓
Build LLM Context (task, trajectory, current milestone, observation, recent history, warnings)
    ↓
LLM: reason about current state relative to current milestone → propose one action
    ↓
Runtime: validate tool call arguments
    ↓
Runtime: Policy check
    ↓
Runtime: Execute tool → ToolResult
    ↓
Runtime: Record ActionRecord to trajectory
    ↓
Runtime: increment action counter
    ↓
Runtime: mark observation stale
    ↓
Runtime: Loop Guard check → if loop detected → Recovery
    ↓
Runtime: failure counter check → if exceeded → Recovery
    ↓
Continue loop
═══════════════════════════════════
END OF REACTIVE LOOP (milestone exhausted OR task signaled complete)
═══════════════════════════════════
    ↓
Final Verification (objective-level, not milestone-level)
    ↓
Build DesktopTaskResult
    ↓
Return to Main Agent
```

### What Happens With Each LLM Response

The LLM in this architecture has a narrower, cleaner job:

```text
On every iteration, the LLM receives:
  - Task objective
  - Local trajectory (all milestones with completion status)
  - Current active milestone description
  - Current desktop state (compacted UI tree, active window)
  - Recent 5 action records
  - Any runtime warnings (loop detected, budget low, etc.)

The LLM produces exactly ONE of:
  1. A tool call (the next action to take)
  2. A milestone-complete signal with evidence
     ("The application is open. Milestone 1 is satisfied.")
  3. A needs-human signal with reason

The LLM does NOT:
  - Manage step tracking state
  - Declare the task complete (the runtime verifies this)
  - Initiate replanning (the runtime decides when replanning is needed)
  - Control retries directly
```

The key improvement: the LLM is now primarily a _reasoner and actor_, not a _state manager_. The runtime owns all state transitions.

---

## Phase 5 — Full Pseudocode Specification

---

### Data Models

#### `DesktopTask` (unchanged from previous, input contract is correct)

```text
DesktopTask
├── task_id: str                       # Unique ID for traceability
├── objective: str                     # REQUIRED. Clear goal statement.
├── instructions: list[str]            # OPTIONAL. Hints for the planner (not rigid steps).
├── expected_outcome: str              # OPTIONAL. Observable success criterion.
├── constraints: list[str]             # OPTIONAL. Hard rules to preserve.
├── context: dict                      # OPTIONAL. Extra runtime data from Main Agent.
└── budget: TaskBudget
```

#### `TaskBudget`

```text
TaskBudget
├── max_actions: int              # Default: 60
├── max_time_seconds: int         # Default: 300
├── max_consecutive_failures: int # Default: 4
└── max_replans: int              # Default: 2
```

#### `Milestone`

The core planning abstraction. An observable condition, NOT an action.

```text
Milestone
├── milestone_id: str
├── description: str                 # Plain language. e.g. "The target application is open and ready."
├── completion_condition: str        # How to determine if this is satisfied.
│                                    # e.g. "A window from the target application is visible and focused."
├── status: MilestoneStatus          # PENDING | ACTIVE | SATISFIED | SKIPPED | BLOCKED
└── satisfaction_evidence: str       # Populated when satisfied. What was observed that proved it.
```

```text
MilestoneStatus
├── PENDING   — Not yet reached. Not being worked on.
├── ACTIVE    — Currently being worked toward.
├── SATISFIED — Completion condition confirmed true.
├── SKIPPED   — Was already satisfied before it became active (environment ahead of plan).
└── BLOCKED   — Cannot be satisfied; requires replanning or human.
```

#### `LocalTrajectory`

```text
LocalTrajectory
├── trajectory_id: str
├── objective: str                   # Mirrors DesktopTask.objective
├── milestones: list[Milestone]
├── version: int                     # Incremented on each replan
└── created_at: timestamp
```

#### `Observation`

```text
Observation
├── observation_id: str
├── timestamp: timestamp
├── scope: ObservationScope          # UI_TREE | WINDOW_LIST | SCREENSHOT | CLIPBOARD | FULL
├── active_window: WindowRef
├── windows: list[WindowRef]         # Optional, populated when scope includes windows
├── ui_tree: UIState                 # Optional, populated when scope includes UI_TREE
├── screenshot_path: str             # Optional, populated when scope includes SCREENSHOT
└── clipboard: str                   # Optional, populated when scope includes CLIPBOARD
```

```text
ObservationScope (Enum)
├── WINDOW_LIST     — Only active window + open windows list. Fast.
├── UI_TREE         — Full UI element tree of active window. Medium cost.
├── SCREENSHOT      — Pixel-level screenshot. Use when UI tree is insufficient.
├── CLIPBOARD       — Clipboard state only.
└── FULL            — All of the above. Use rarely.
```

#### `ActionRecord`

```text
ActionRecord
├── record_id: str
├── milestone_id: str                # Which milestone was active
├── observation: Observation         # State before the action
├── llm_intent: str                  # LLM's stated reasoning / intent
├── tool_call: ToolCall
├── tool_result: ToolResult
└── timestamp: timestamp
```

#### `DesktopAgentState`

```text
DesktopAgentState
├── task: DesktopTask
├── status: AgentStatus
├── trajectory: LocalTrajectory
├── current_milestone_id: str
├── current_observation: Observation
├── action_history: list[ActionRecord]
├── errors: list[ExecutionError]
├── consecutive_failures: int
├── total_actions: int
├── total_replans: int
├── start_time: timestamp
└── human_intervention: HumanInterventionState (optional)
```

```text
AgentStatus (Enum)
├── INITIALIZING
├── PLANNING
├── EXECUTING
├── EVALUATING_MILESTONE
├── RECOVERING
├── REPLANNING
├── WAITING_FOR_HUMAN
├── VERIFYING
├── COMPLETED
├── FAILED
└── CANCELLED
```

#### `DesktopTaskResult` (unchanged, output contract is correct)

```text
DesktopTaskResult
├── task_id: str
├── status: TaskStatus               # COMPLETED | FAILED | BLOCKED | WAITING_FOR_HUMAN | CANCELLED
├── summary: str
├── outcome: OutcomeEvaluation
│   ├── objective_achieved: bool
│   ├── evidence: list[str]
│   └── unmet_conditions: list[str]
├── artifacts: list[Artifact]
│   └── Artifact: {type, path, description}
├── errors: list[ExecutionError]
└── execution_metadata: ExecutionMetadata
    ├── total_actions: int
    ├── total_time_seconds: float
    ├── replans: int
    └── human_interventions: int
```

---

### Component Map

```text
DesktopAgent
│
├── TaskManager            — Entry point. Lifecycle, budget, cancellation, result.
│
├── LocalPlanner           — Trajectory creation and replanning. Does NOT own execution.
│
├── ExecutionController    — The core reactive loop. Coordinates everything.
│   │
│   ├── ObservationManager — Scoped, freshness-aware observation acquisition.
│   │
│   ├── MilestoneEvaluator — Determines if current milestone condition is satisfied.
│   │
│   ├── ContextManager     — Builds the per-iteration LLM prompt.
│   │
│   ├── LLMEngine          — Single LLM call interface. Returns typed LLMResponse.
│   │
│   ├── ToolExecutor       — Validates, policy-checks, and executes tool calls.
│   │
│   ├── LoopGuard          — Detects repetition and oscillation in action history.
│   │
│   └── RecoveryManager    — Decides which recovery level to apply.
│
├── VerificationManager    — Final objective-level verification before result.
│
└── ResultManager          — Constructs DesktopTaskResult from final state.
```

---

### TaskManager

**Responsibilities**: Single entry point. Validates input. Initializes state. Owns lifecycle. Enforces budget. Handles cancellation. Returns result.

```text
CLASS TaskManager:

    FUNCTION run(task: DesktopTask) -> DesktopTaskResult:
        validate task
            if task.objective is empty: raise ValidationError

        state = initialize DesktopAgentState(task)
        state.status = INITIALIZING

        log(task_received, task_id, objective)

        # --- Planning Phase ---
        state.status = PLANNING
        trajectory = LocalPlanner.create_trajectory(task)
        state.trajectory = trajectory

        log(trajectory_created, milestones=[m.description for m in trajectory.milestones])

        # --- Initial Environment Scan ---
        # The environment may already be ahead of the plan.
        initial_obs = ObservationManager.acquire(scope=UI_TREE)
        state.current_observation = initial_obs

        MilestoneEvaluator.scan_and_skip_satisfied_milestones(state)

        # --- Execution ---
        state.status = EXECUTING
        ExecutionController.run(state)

        # --- Result ---
        return ResultManager.build(state)

    FUNCTION cancel(state: DesktopAgentState):
        # External control signal from Main Agent.
        # Not an LLM tool.
        safely_interrupt_current_operation()
        state.status = CANCELLED
        log(cancelled)
        return ResultManager.build(state)

    FUNCTION check_budget(state: DesktopAgentState) -> BudgetStatus:
        if state.total_actions >= state.task.budget.max_actions:
            return BudgetStatus.ACTION_LIMIT
        if elapsed(state.start_time) >= state.task.budget.max_time_seconds:
            return BudgetStatus.TIME_LIMIT
        return BudgetStatus.OK
```

---

### LocalPlanner

**Responsibilities**: Creates the trajectory of milestones from the task. Handles replanning. Does NOT drive or track execution. Does NOT advance milestones (that is the ExecutionController's job).

```text
CLASS LocalPlanner:

    FUNCTION create_trajectory(task: DesktopTask) -> LocalTrajectory:
        # Call LLM once with a planning-mode prompt.
        # LLM produces a list of milestone descriptions — observable conditions.

        planning_prompt = """
        You are planning a desktop task.

        Task: {task.objective}
        Constraints: {task.constraints}
        Hints: {task.instructions}

        Produce a list of 3–7 milestones.
        Each milestone must be an OBSERVABLE CONDITION, not an action.
        Each must describe a state the desktop should be in.

        Example:
        - "A Notepad window is open and the text area is empty and ready."
        - "The text 'Hello World' is present in the Notepad text area."
        - "A file 'hello.txt' exists on the Desktop with content 'Hello World'."

        Do NOT produce action-level steps like "click the save button."
        """

        response = LLMEngine.call(planning_prompt)
        milestones = parse_milestones(response)

        return LocalTrajectory(
            milestones=milestones,
            objective=task.objective,
            version=1
        )

    FUNCTION replan(state: DesktopAgentState, reason: str) -> LocalTrajectory:
        state.total_replans += 1

        if state.total_replans > state.task.budget.max_replans:
            # Replanning budget exhausted. Fail.
            state.status = FAILED
            return None

        replan_prompt = """
        The previous execution trajectory has become invalid.

        Task: {task.objective}
        Reason for replanning: {reason}
        Completed milestones: {already_satisfied_milestones}
        Current desktop state: {current_observation}

        Produce a revised list of milestones to complete the remaining objective.
        Only include milestones not yet satisfied.
        """

        response = LLMEngine.call(replan_prompt)
        new_milestones = parse_milestones(response)

        # Preserve already-satisfied milestones, append new ones
        trajectory = LocalTrajectory(
            milestones = [satisfied milestones] + new_milestones,
            objective = task.objective,
            version = state.trajectory.version + 1
        )

        log(replanned, version=trajectory.version, reason=reason)
        state.status = EXECUTING
        return trajectory

    FUNCTION get_current_milestone(state: DesktopAgentState) -> Milestone | None:
        for milestone in state.trajectory.milestones:
            if milestone.status == ACTIVE:
                return milestone
            if milestone.status == PENDING:
                milestone.status = ACTIVE  # Activate on first access
                return milestone
        return None  # All milestones exhausted

    FUNCTION advance_milestone(state: DesktopAgentState, evidence: str):
        current = get_current_milestone(state)
        current.status = SATISFIED
        current.satisfaction_evidence = evidence
        log(milestone_satisfied, milestone_id=current.milestone_id, evidence=evidence)
```

---

### MilestoneEvaluator

**Responsibilities**: Determines whether the condition described by a milestone is currently satisfied by the actual desktop state. This is separate from execution — it answers "are we there yet?" rather than "what should we do next?"

```text
CLASS MilestoneEvaluator:

    FUNCTION is_satisfied(milestone: Milestone, observation: Observation) -> (bool, str):
        # Ask LLM to evaluate the condition against the observation.
        # This is a lightweight focused call — not a full decision cycle.

        eval_prompt = """
        Milestone condition: {milestone.completion_condition}

        Current desktop state:
        Active window: {observation.active_window}
        UI elements: {observation.ui_tree (compacted)}

        Is the milestone condition satisfied?
        Answer YES or NO with one sentence of evidence.
        """

        response = LLMEngine.call(eval_prompt)
        satisfied = parse_yes_no(response)
        evidence = parse_evidence(response)
        return (satisfied, evidence)

    FUNCTION scan_and_skip_satisfied_milestones(state: DesktopAgentState):
        # Called once at startup after initial observation.
        # If the environment is already ahead of the plan (e.g. app already open),
        # mark those milestones SKIPPED rather than executing them.

        for milestone in state.trajectory.milestones:
            if milestone.status == PENDING:
                (satisfied, evidence) = is_satisfied(milestone, state.current_observation)
                if satisfied:
                    milestone.status = SKIPPED
                    milestone.satisfaction_evidence = evidence
                    log(milestone_skipped, reason="Already satisfied at startup")
                else:
                    break  # Stop at first unsatisfied milestone — don't skip ahead arbitrarily
```

---

### ObservationManager

**Responsibilities**: Acquires observations scoped to actual need. Tracks freshness. Prevents redundant observation overhead. The LLM may also explicitly request observations via tool calls (e.g. `get_screenshot`), which is allowed.

```text
CLASS ObservationManager:

    STATE:
        current_observation: Observation = None
        is_stale: bool = True

    FUNCTION acquire(scope: ObservationScope = UI_TREE) -> Observation:
        # Acquire a fresh observation of the requested scope.

        if scope == WINDOW_LIST:
            windows = DesktopTools.list_all_windows()
            active = DesktopTools.get_active_window_info()
            return Observation(scope=WINDOW_LIST, active_window=active, windows=windows)

        elif scope == UI_TREE:
            active = DesktopTools.get_active_window_info()
            tree = DesktopTools.get_ui_tree()
            return Observation(scope=UI_TREE, active_window=active, ui_tree=tree)

        elif scope == SCREENSHOT:
            active = DesktopTools.get_active_window_info()
            path = DesktopTools.get_screenshot()
            tree = DesktopTools.get_ui_tree()
            return Observation(scope=SCREENSHOT, active_window=active, ui_tree=tree, screenshot_path=path)

        elif scope == FULL:
            # All fields populated. Expensive. Use sparingly.
            ...

    FUNCTION refresh_if_stale(state: DesktopAgentState, scope: ObservationScope = UI_TREE):
        if is_stale:
            obs = acquire(scope)
            state.current_observation = obs
            is_stale = False
            log(observation_acquired, scope=scope)

    FUNCTION mark_stale():
        is_stale = True

    FUNCTION determine_required_scope(state: DesktopAgentState) -> ObservationScope:
        # Choose the minimum sufficient observation scope for the current milestone.

        current_milestone = LocalPlanner.get_current_milestone(state)

        if "window" in current_milestone.description.lower():
            return WINDOW_LIST
        if "screenshot" in recent errors or "visual" in current_milestone.description.lower():
            return SCREENSHOT
        return UI_TREE  # Default
```

---

### ContextManager

**Responsibilities**: Assembles the per-iteration LLM decision prompt. Task-focused, compact, no global context.

```text
CLASS ContextManager:

    FUNCTION build(state: DesktopAgentState) -> str:
        current_milestone = LocalPlanner.get_current_milestone(state)

        return format_prompt(
            task_objective = state.task.objective,
            expected_outcome = state.task.expected_outcome,
            constraints = state.task.constraints,

            trajectory = format_trajectory(state.trajectory),
            # e.g.:
            # [SKIPPED]   1. Target application is open.
            # [ACTIVE]  → 2. Document content is correct.
            # [PENDING]   3. File is saved to destination.
            # [PENDING]   4. Objective verified.

            current_milestone = current_milestone.description,
            milestone_condition = current_milestone.completion_condition,

            current_state = format_observation(state.current_observation),

            recent_actions = format_last_N_actions(state.action_history, N=5),
            recent_errors = format_last_N_errors(state.errors, N=3),

            warnings = LoopGuard.current_warning(state),
            budget_remaining = state.task.budget.max_actions - state.total_actions
        )

    # Compact rules:
    # - Never dump the entire action history.
    # - Omit invisible/disabled/irrelevant UI elements from the tree.
    # - Include trajectory overview (milestone status) on every iteration.
    # - The current milestone and its condition are always prominently shown.
    # - Global project context from the Main Agent is NOT included here.
```

---

### LLMEngine

**Responsibilities**: Makes LLM calls and parses responses into typed `LLMResponse` objects. Handles raw call errors. Does not own any agent state.

```text
CLASS LLMEngine:

    FUNCTION decide(context: str) -> LLMResponse:
        raw = call_llm(context)

        if response contains structured tool call:
            return LLMResponse(
                type = TOOL_CALL,
                tool_call = parse_tool_call(raw),
                intent = parse_intent_sentence(raw)  # LLM's stated reasoning
            )

        elif response signals milestone satisfied:
            return LLMResponse(
                type = MILESTONE_SATISFIED,
                evidence = parse_evidence(raw)
            )

        elif response signals needs human:
            return LLMResponse(
                type = NEEDS_HUMAN,
                reason = parse_reason(raw)
            )

        else:
            # Parsing ambiguity — treat as tool call best-effort or request retry
            log(parse_ambiguity, raw=raw)
            return LLMResponse(type=PARSE_ERROR, raw=raw)

    FUNCTION call(prompt: str) -> str:
        try:
            return raw_llm_call(prompt, timeout=30)
        except LLMCallError as e:
            raise ExecutionError(type=LLM_ERROR, message=str(e))
```

**LLM Responsibilities (explicit boundary)**:

- Understand the current milestone
- Reason about the current desktop state
- Propose one concrete tool call
- State brief intent/reasoning
- Signal when a milestone appears satisfied (with evidence)
- Signal when human input is required

**Runtime Responsibilities (NOT LLM)**:

- All state transitions
- Trajectory advancement
- Budget enforcement
- Loop detection
- Policy checks
- Tool execution
- Failure counting
- Recovery decisions
- Final objective verification
- Result construction

---

### ToolExecutor

**Responsibilities**: Validates arguments, applies policy, executes the tool, records the result. Wraps the Tool Registry.

```text
CLASS ToolExecutor:

    FUNCTION execute(tool_call: ToolCall, state: DesktopAgentState) -> ToolResult:
        # 1. Schema validation
        validation = ToolRegistry.validate(tool_call)
        if not validation.ok:
            return ToolResult(success=False, error=ValidationError(validation.message))

        # 2. Policy check
        policy = PolicyLayer.check(tool_call)
        if policy.denied:
            return ToolResult(success=False, error=PolicyDenialError(policy.reason))

        # 3. Execute
        try:
            result = ToolRegistry.execute(tool_call)
        except OSError as e:
            result = ToolResult(success=False, error=SystemError(str(e)))

        # 4. Record
        record = ActionRecord(
            milestone_id = current milestone id,
            observation = state.current_observation,
            llm_intent = tool_call.intent,
            tool_call = tool_call,
            tool_result = result
        )
        state.action_history.append(record)
        state.total_actions += 1

        return result
```

---

### ExecutionController

**Responsibilities**: The core reactive loop. Orchestrates all components. Owns the per-iteration decision cycle.

```text
CLASS ExecutionController:

    FUNCTION run(state: DesktopAgentState):

        while True:

            # ── 1. Budget ──────────────────────────────────────────────
            budget = TaskManager.check_budget(state)
            if budget != OK:
                RecoveryManager.handle(BUDGET_EXCEEDED, state)
                break

            # ── 2. Milestone Selection ─────────────────────────────────
            current_milestone = LocalPlanner.get_current_milestone(state)

            if current_milestone is None:
                # All milestones exhausted. Proceed to final verification.
                state.status = VERIFYING
                break

            # ── 3. Observation (scoped) ────────────────────────────────
            scope = ObservationManager.determine_required_scope(state)
            ObservationManager.refresh_if_stale(state, scope)

            # ── 4. Milestone Evaluation ────────────────────────────────
            # Check if current milestone is already satisfied before asking LLM to act.
            state.status = EVALUATING_MILESTONE
            (satisfied, evidence) = MilestoneEvaluator.is_satisfied(
                current_milestone,
                state.current_observation
            )

            if satisfied:
                LocalPlanner.advance_milestone(state, evidence)
                state.consecutive_failures = 0
                continue  # Go back to top, select next milestone

            # ── 5. Build Context ───────────────────────────────────────
            state.status = EXECUTING
            context = ContextManager.build(state)

            # ── 6. LLM Decision ────────────────────────────────────────
            llm_response = LLMEngine.decide(context)

            # ── 7. Handle LLM Response ─────────────────────────────────

            if llm_response.type == MILESTONE_SATISFIED:
                # LLM is saying it believes the milestone is now satisfied.
                # Verify this claim independently before advancing.
                ObservationManager.mark_stale()
                ObservationManager.refresh_if_stale(state)
                (verified, evidence) = MilestoneEvaluator.is_satisfied(
                    current_milestone,
                    state.current_observation
                )
                if verified:
                    LocalPlanner.advance_milestone(state, evidence)
                    state.consecutive_failures = 0
                else:
                    # LLM was premature. Continue execution.
                    log(premature_milestone_signal, milestone_id=current_milestone.milestone_id)

            elif llm_response.type == TOOL_CALL:
                result = ToolExecutor.execute(llm_response.tool_call, state)
                ObservationManager.mark_stale()

                if result.success:
                    state.consecutive_failures = 0
                else:
                    state.consecutive_failures += 1
                    state.errors.append(result.error)

                # ── 8. Loop Guard ──────────────────────────────────────
                loop_result = LoopGuard.check(state.action_history)
                if loop_result.detected:
                    RecoveryManager.handle(LOOP_DETECTED, state, loop_result)
                    continue

                # ── 9. Failure Threshold ───────────────────────────────
                if state.consecutive_failures >= state.task.budget.max_consecutive_failures:
                    RecoveryManager.handle(REPEATED_FAILURE, state)
                    continue

            elif llm_response.type == NEEDS_HUMAN:
                HumanInterventionManager.trigger(state, llm_response.reason)
                # Execution suspends here until human responds.

            elif llm_response.type == PARSE_ERROR:
                state.consecutive_failures += 1
                log(parse_error, raw=llm_response.raw)

        # ── Loop exited ────────────────────────────────────────────────
        if state.status == VERIFYING:
            VerificationManager.verify_objective(state)
```

---

### LoopGuard

**Responsibilities**: Detects repetition, oscillation, and failure patterns. Does NOT choose recovery actions.

```text
CLASS LoopGuard:

    FUNCTION check(history: list[ActionRecord]) -> LoopCheckResult:
        if len(history) < 3:
            return LoopCheckResult(detected=False)

        tail = last 4 records

        # Rule 1: Exact repetition (same tool + same args, 3 times)
        if tail[-1].tool_call == tail[-2].tool_call == tail[-3].tool_call:
            return LoopCheckResult(detected=True, pattern="exact_repeat", detail=tail[-1].tool_call.name)

        # Rule 2: Oscillation (A → B → A → B)
        if (tail[-1].tool_call == tail[-3].tool_call and
            tail[-2].tool_call == tail[-4].tool_call):
            return LoopCheckResult(detected=True, pattern="oscillation")

        # Rule 3: Repeated failure on same tool
        if (tail[-1].tool_result.failed and
            tail[-2].tool_result.failed and
            tail[-3].tool_result.failed and
            same error type across all three):
            return LoopCheckResult(detected=True, pattern="repeated_failure")

        return LoopCheckResult(detected=False)

    FUNCTION current_warning(state) -> str | None:
        result = check(state.action_history)
        if result.detected:
            return f"WARNING: Loop detected ({result.pattern}). You MUST change your approach."
        return None
```

---

### RecoveryManager

**Responsibilities**: Decides which recovery level to apply. Does not decide _what action_ to take — the LLM does that on the next iteration after recovery context is set.

The critical distinction:

- **Recovery**: The current trajectory is still valid. Something went wrong in execution.
- **Replanning**: The trajectory itself has become invalid. The milestones no longer represent a viable path.

```text
Recovery Levels:

LEVEL 1 — RETRY (automatic)
  Trigger: Single tool failure, is_retriable=true, consecutive_failures < 2
  Action: Mark observation stale, continue loop.
          LLM will see the failure in recent_actions and decide what to try next.
  Note: No explicit retry mechanism. The LLM naturally decides to retry or try something else.

LEVEL 2 — RE-OBSERVE
  Trigger: ElementResolutionError, or observation is stale for 2+ iterations
  Action: Force FULL scope observation refresh.
          Inject note into context: "State may have changed. A fresh observation was taken."

LEVEL 3 — ALTERNATE APPROACH
  Trigger: consecutive_failures >= 2 for same milestone, or loop detected (oscillation/exact repeat)
  Action: Inject explicit recovery note into context:
          "Your current approach is not working. Observe the current state carefully
          and choose a fundamentally different method to achieve the milestone."
          Do NOT replan.

LEVEL 4 — LOCAL STATE RECOVERY
  Trigger: Wrong window is active, unexpected dialog detected, application in bad state
  Action: Inject context: "The application is in an unexpected state.
          First return the environment to a recoverable state before attempting the milestone again."
          This may involve closing dialogs, switching windows, etc.

LEVEL 5 — REPLAN
  Trigger: Loop detected (repeated_failure pattern), current milestone marked BLOCKED,
           consecutive_failures >= max_consecutive_failures
  Action: LocalPlanner.replan(state, reason)
          If replanning budget is exhausted → Level 7.

LEVEL 6 — HUMAN INTERVENTION
  Trigger: Authentication, CAPTCHA, irreversible action needing confirmation,
           no viable recovery after Level 4
  Action: HumanInterventionManager.trigger(state, reason)

LEVEL 7 — FAIL
  Trigger: Replan budget exhausted, human refused/unavailable, task impossible
  Action: state.status = FAILED
          ResultManager will construct FAILED result.

CLASS RecoveryManager:

    FUNCTION handle(trigger: RecoveryTrigger, state: DesktopAgentState, detail=None):
        log(recovery_triggered, trigger=trigger)
        state.status = RECOVERING

        if trigger == BUDGET_EXCEEDED:
            state.status = FAILED
            state.errors.append("Budget exceeded")
            return

        if trigger == LOOP_DETECTED:
            pattern = detail.pattern
            if pattern == "repeated_failure":
                apply_level(5, state, reason="Repeated failure loop")
            else:
                apply_level(3, state, reason=f"Loop pattern: {pattern}")
            return

        if trigger == REPEATED_FAILURE:
            if is_human_needed(state):
                apply_level(6, state)
            else:
                apply_level(5, state, reason="Max consecutive failures reached")
            return

    FUNCTION is_human_needed(state) -> bool:
        recent_errors = last 3 errors
        return any(error.type in [AuthenticationRequired, CAPTCHADetected, PermissionDenied]
                   for error in recent_errors)
```

---

### VerificationManager

**Responsibilities**: Final objective-level verification. Called after all milestones are exhausted. This is distinct from milestone evaluation.

```text
CLASS VerificationManager:

    FUNCTION verify_objective(state: DesktopAgentState):
        # Acquire fresh, full observation for final check.
        obs = ObservationManager.acquire(scope=FULL)
        state.current_observation = obs

        verification_prompt = """
        Task objective: {state.task.objective}
        Expected outcome: {state.task.expected_outcome}
        Constraints: {state.task.constraints}

        Current desktop state: {obs}
        Actions taken summary: {summarize_trajectory(state)}

        Has the task objective been fully and correctly achieved?
        Answer YES or NO with specific evidence from the current state.
        List any unmet conditions if the answer is NO.
        """

        response = LLMEngine.call(verification_prompt)
        achieved = parse_yes_no(response)
        evidence = parse_evidence(response)
        unmet = parse_unmet_conditions(response)

        state.outcome = OutcomeEvaluation(
            objective_achieved=achieved,
            evidence=evidence,
            unmet_conditions=unmet
        )

        if achieved:
            state.status = COMPLETED
            log(objective_verified, achieved=True)
        else:
            log(objective_not_met, unmet=unmet)
            # One final recovery opportunity before failing.
            if state.total_replans < state.task.budget.max_replans:
                RecoveryManager.handle(LOOP_DETECTED, state, reason="Objective not met after all milestones")
                # Re-enter execution loop via caller
            else:
                state.status = FAILED
```

---

### HumanInterventionManager

**Responsibilities**: State machine for pausing the agent. Not an LLM tool.

```text
CLASS HumanInterventionManager:

    FUNCTION trigger(state: DesktopAgentState, reason: str):
        state.status = WAITING_FOR_HUMAN

        request = HumanInterventionRequest(
            reason = reason,
            prompt = build_human_prompt(reason, state.current_observation),
            context = {
                milestone: current_milestone.description,
                observation: state.current_observation
            }
        )

        log(human_intervention_triggered, reason=reason)
        notify_parent_or_user(request)

        # Execution suspends here.
        # The response arrives asynchronously.

    FUNCTION resume(state: DesktopAgentState, human_response: str):
        # Store human response in state context for LLM.
        state.task.context["human_response"] = human_response
        state.status = EXECUTING
        ObservationManager.mark_stale()
        log(human_intervention_resolved, response_length=len(human_response))
        # ExecutionController.run() resumes from the point it suspended.
```

---

### ResultManager

```text
CLASS ResultManager:

    FUNCTION build(state: DesktopAgentState) -> DesktopTaskResult:
        return DesktopTaskResult(
            task_id = state.task.task_id,
            status = map_agent_status_to_task_status(state.status),
            summary = build_summary(state),
            outcome = state.outcome or OutcomeEvaluation(objective_achieved=False),
            artifacts = extract_artifacts(state.action_history),
            errors = state.errors,
            execution_metadata = ExecutionMetadata(
                total_actions = state.total_actions,
                total_time_seconds = elapsed(state.start_time),
                replans = state.total_replans,
                human_interventions = count_human_interventions(state)
            )
        )
```

---

## End-to-End Example — Notepad (Milestone-Based)

```text
MAIN AGENT sends:
DesktopTask(
    task_id = "task_001",
    objective = "Create a file on the Desktop containing 'Hello World'.",
    expected_outcome = "C:/Users/User/Desktop/hello.txt contains 'Hello World'.",
    constraints = ["Do not overwrite existing files."]
)

═══ INITIALIZING ═══
TaskManager validates task. OK.

═══ PLANNING ═══
LocalPlanner calls LLM (planning mode):
Trajectory created:
  M1 [PENDING] "A Notepad window is open with an empty text area ready for input."
  M2 [PENDING] "The text 'Hello World' is present in the Notepad text area."
  M3 [PENDING] "A Save As dialog is open OR the file has been saved."
  M4 [PENDING] "The file 'hello.txt' exists on the Desktop containing 'Hello World'."

═══ INITIAL SCAN ═══
ObservationManager acquires UI_TREE.
MilestoneEvaluator scans all milestones:
  M1: Is Notepad open? → NO. Keep PENDING.
  Stop scan.

Current milestone: M1

═══ LOOP 1 — M1: Notepad not open ═══
Observation: Desktop, no Notepad. Fresh.
MilestoneEvaluator.is_satisfied(M1) → NO.
LLM context: Task, M1 description, current state.
LLM response: tool_call → launch_application("notepad.exe")
ToolExecutor: Policy OK. Execute. PID=1234. success=true.
consecutive_failures=0. Stale=true.
LoopGuard: OK (only 1 record).

═══ LOOP 2 — M1: Waiting for Notepad ═══
Observation (stale): refresh → Notepad window loading.
MilestoneEvaluator.is_satisfied(M1) → NO (not ready yet).
LLM: tool_call → wait_until("window_appears", {process_name:"notepad"}, timeout=10)
ToolExecutor: OK. Polls. Window appears. success=true.
Stale=true.

═══ LOOP 3 — M1: Evaluate ═══
Observation (stale): refresh → "Untitled - Notepad" active, empty Edit control.
MilestoneEvaluator.is_satisfied(M1):
  "A Notepad window is open with empty text area ready." → YES. Evidence: "Untitled - Notepad window active."
LocalPlanner.advance_milestone(M1, evidence)
M1 → SATISFIED. M2 → ACTIVE.

═══ LOOP 4 — M2: Type content ═══
Observation: Fresh (carried from Loop 3).
MilestoneEvaluator.is_satisfied(M2) → NO (text area is empty).
LLM: tool_call → type_in_element("Hello World", {control_type:"Edit"})
ToolExecutor: ValuePattern not supported. Falls back to physical typing. success=true.
Stale=true.

═══ LOOP 5 — M2: Evaluate ═══
Observation (stale): refresh → Edit control contains "Hello World".
MilestoneEvaluator.is_satisfied(M2) → YES. Evidence: "Edit element value is 'Hello World'."
LocalPlanner.advance_milestone(M2, evidence)
M2 → SATISFIED. M3 → ACTIVE.

═══ LOOP 6 — M3: Save ═══
Observation: Fresh.
MilestoneEvaluator.is_satisfied(M3) → NO (no save dialog, no file yet).
LLM: tool_call → keyboard_shortcut(["CTRL", "S"])
ToolExecutor: OK. success=true.
Stale=true.

═══ LOOP 7 — M3: Fill dialog ═══
Observation (stale): refresh → Save As dialog open.
MilestoneEvaluator.is_satisfied(M3) → YES (dialog is open). Evidence: "Save As dialog visible."
LocalPlanner.advance_milestone(M3, evidence)
M3 → SATISFIED. M4 → ACTIVE.

═══ LOOP 8 — M4: Complete the save ═══
Observation: Fresh — Save As dialog open.
MilestoneEvaluator.is_satisfied(M4) → NO (file doesn't exist yet).
LLM: The dialog is open. I need to fill in the filename and save.
LLM: tool_call → type_in_element(
    "C:\\Users\\User\\Desktop\\hello.txt",
    {name:"File name:", control_type:"Edit"}
)
ToolExecutor: success=true.
LLM: tool_call → click_element({name:"Save", control_type:"Button"})
ToolExecutor: UIA Invoke. success=true.
Stale=true.

═══ LOOP 9 — M4: Evaluate ═══
Observation (stale): refresh → Dialog gone. Notepad title: "hello.txt - Notepad".
MilestoneEvaluator.is_satisfied(M4):
  LLM checks → can we verify file? Run powershell.
LLM: tool_call → run_powershell('Test-Path "C:\\Users\\User\\Desktop\\hello.txt"')
Result: stdout="True"
LLM: tool_call → run_powershell('Get-Content "C:\\Users\\User\\Desktop\\hello.txt"')
Result: stdout="Hello World"
LLM signals: MILESTONE_SATISFIED with evidence.
ExecutionController: verify independently → confirmed.
M4 → SATISFIED.

═══ ALL MILESTONES SATISFIED — VERIFYING ═══
VerificationManager.verify_objective():
  Full observation acquired.
  LLM verdict: YES. Evidence: ["hello.txt exists", "Content is 'Hello World'", "No overwrite occurred"].
  state.status = COMPLETED.

═══ RESULT ═══
DesktopTaskResult(
    task_id = "task_001",
    status = COMPLETED,
    summary = "Created hello.txt on the Desktop containing 'Hello World' via Notepad.",
    outcome = OutcomeEvaluation(
        objective_achieved = True,
        evidence = ["hello.txt exists on Desktop", "Content matches 'Hello World'"]
    ),
    artifacts = [{"type": "file", "path": "C:/Users/User/Desktop/hello.txt"}],
    execution_metadata = {
        total_actions: 10,
        total_time_seconds: 18.3,
        replans: 0,
        human_interventions: 0
    }
)
```

---

## Observability — Execution Trace Events

```text
task_received          {task_id, objective}
trajectory_created     {milestones: list[description], version}
milestone_skipped      {milestone_id, reason}
observation_acquired   {scope, active_window, timestamp}
milestone_evaluation   {milestone_id, result: yes/no, evidence}
milestone_satisfied    {milestone_id, evidence}
llm_decision           {type, intent, tool_name}
tool_call              {tool_name, args}
tool_result            {success, method, error_type}
loop_detected          {pattern}
recovery_triggered     {level, reason}
replanned              {version, reason, new_milestones}
human_intervention     {reason, prompt}
human_response         {response_length}
objective_verified     {achieved, evidence, unmet}
task_complete          {status, total_actions, total_time}
```

---

## Repository File Structure

```text
desktop_agent/
├── models.py                 # DesktopTask, DesktopTaskResult, TaskBudget
│                             # LocalTrajectory, Milestone, MilestoneStatus
│                             # Observation, ObservationScope
│                             # ActionRecord, DesktopAgentState, AgentStatus
│                             # OutcomeEvaluation, ExecutionMetadata, HumanInterventionRequest
│
├── agent.py                  # DesktopAgent: public entry point.
│                             # receive_task(task) -> DesktopTaskResult
│                             # cancel()
│
├── task_manager.py           # TaskManager: lifecycle, budget, cancellation.
│
├── local_planner.py          # LocalPlanner: trajectory creation, milestone tracking, replan.
│
├── execution_controller.py   # ExecutionController: the reactive loop.
│
├── observation_manager.py    # ObservationManager: scoped, freshness-aware observation.
│
├── milestone_evaluator.py    # MilestoneEvaluator: condition evaluation against desktop state.
│
├── context_manager.py        # ContextManager: LLM prompt assembly.
│
├── llm_engine.py             # LLMEngine: LLM call + typed response parsing.
│
├── tool_executor.py          # ToolExecutor: validation + policy + execution wrapper.
│
├── loop_guard.py             # LoopGuard: repetition and oscillation detection.
│
├── recovery_manager.py       # RecoveryManager: recovery level selection.
│
├── verification_manager.py   # VerificationManager: final objective verification.
│
├── human_intervention.py     # HumanInterventionManager: pause/resume state machine.
│
└── result_manager.py         # ResultManager: DesktopTaskResult construction.
```
