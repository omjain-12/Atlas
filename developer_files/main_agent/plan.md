> **The Main Agent is the task-level orchestrator. It understands the user's objective, maintains the task state for the current chat, creates and adapts the plan, delegates work to specialized agents, evaluates their results, handles failures, and verifies completion.**

## 1. Overall architecture

```text
                         USER
                           │
                           ▼
                  ┌─────────────────┐
                  │   MAIN AGENT    │
                  │                 │
                  │ Understand      │
                  │ Plan            │
                  │ Delegate        │
                  │ Evaluate        │
                  │ Recover         │
                  │ Replan          │
                  │ Verify          │
                  └────────┬────────┘
                           │
                  ┌────────┴────────┐
                  ▼                 ▼
           BROWSER AGENT       DESKTOP AGENT
                  │                 │
            Browser Tools      Desktop Tools
                  │                 │
                  ▼                 ▼
           Browser State       Desktop State
```

The **main agent does not replace either specialized agent**.

Its abstraction level is:

```text
Main Agent      → What / Why / When
Browser Agent   → How inside browser
Desktop Agent   → How inside desktop
```

---

# 2. Chat is the task boundary

For this version, we deliberately do **not** introduce long-term user memory.

Each chat has its own task context.

```text
Chat A
 └── Task state A

Chat B
 └── Task state B
```

A new chat starts fresh.

Within the same chat, however, the main agent can use previous task information.

So if:

> "Find three laptops."

is followed by:

> "Compare the second and third."

the main agent can continue the existing task.

But a new chat containing:

> "Compare the second and third."

has no previous task context.

---

# 3. Task understanding and continuity

Every new user message first goes through task interpretation.

The main agent determines:

```text
Is this:
    ├── continuation of current task?
    ├── modification of current task?
    ├── a new task?
    └── a request about previous task progress?
```

This is important because the user's messages won't always explicitly say:

> "Continue task #1."

The main agent must understand the relationship from the conversation and task state.

---

# 4. Task representation

The main agent maintains a high-level representation of the current task.

Conceptually:

```text
Task
├── Objective
├── Requirements
├── Constraints
├── Plan
├── Milestones
├── Dependencies
├── Current progress
├── Completed work
├── Pending work
├── Failed/blocked work
├── Important observations
├── Resource Locks (e.g., GUI focus)
├── Artifact Registry (Absolute paths & data)
├── Retry/Replan counters (Circuit breakers)
└── Artifacts/results
```

This becomes the **working memory of the task**.

The important distinction is:

```text
Conversation history
        ≠
Task state
        ≠
Browser state
        ≠
Desktop state
```

Each has a different purpose.

---

# 5. Planning

The main agent creates a high-level plan from the user's objective.

The plan should support:

### Sequential execution

```text
A → B → C
```

### Parallel execution

```text
      ┌→ B ─┐
A ────┤     ├→ D
      └→ C ─┘
```

### Conditional execution

```text
A
├── success → B
└── failure → C
```

The main agent should therefore reason about **dependencies**, not simply generate a numbered list.

However, the initial plan does not need to contain every low-level action.

It should describe meaningful work at the level that can be delegated.

---

# 6. Dynamic planning rather than one giant plan

The initial plan should establish the overall direction.

The main agent should then refine it as execution reveals information.

```text
Initial plan
     ↓
Execute
     ↓
Observe
     ↓
Update state
     ↓
Is remaining plan still valid?
     ├── Yes → continue
     └── No  → replan affected portion
```

This gives us a **hybrid planned/reactive system**.

It isn't:

```text
Plan everything once → blindly execute
```

and it isn't:

```text
Think from scratch after every action
```

Instead:

> **Plan at a useful level, execute, observe, and adapt when necessary.**

---

# 7. Delegation

For each executable task, the main agent determines which capability is required.

```text
Task
 │
 ├── Browser capability → Browser Agent
 │
 ├── Desktop capability → Desktop Agent
 │
 ├── Multiple capabilities → coordinated tasks
 │
 └── Reasoning only → Main Agent
```

The main agent should not dictate low-level execution.

For example:

```text
Main:
    "Download the application form."

Browser Agent:
    decides how to navigate, locate and download it.
```

Or:

```text
Main:
    "Modify the downloaded spreadsheet."

Desktop Agent:
    decides how to open and modify it.
```

---

# 8. Parallel execution

The main agent examines task dependencies.

Independent work can execute concurrently:

```text
Search A ──┐
Search B ──┼──→ Analyze
Search C ──┘
```

Dependent work remains sequential:

```text
Download
   ↓
Open
   ↓
Modify
   ↓
Upload
```

So parallelism isn't a separate mode that the user has to request.

### Resource Contention and Mutex

Parallel execution on a single physical machine can cause resource contention (e.g., both agents competing for the mouse, keyboard, or clipboard).

The Main Agent must implement a **Resource Lock / Mutex** system. If a task requires `gui_focus`, only one agent can run at a time. The Browser agent can only run in parallel with the Desktop agent if it operates in the background (headless/API-based) without stealing OS focus.

It emerges from the task's dependency structure.

---

# 9. Execution results

Every delegated operation returns a meaningful result to the main agent.

The main agent needs enough information to understand:

```text
What happened?
Did the operation succeed?
What changed?
What was discovered?
What was produced?
Is anything blocking further work?
```

The specialized agent can retain its detailed execution history.

The main agent should primarily receive **task-relevant results**, rather than every low-level action.

This is important for context and token efficiency.

### Memory Compression (Context Window Bloat)

Even with task-relevant results, a long task with many steps will accumulate a massive "Completed Tasks" log, bloating the LLM's context window.

The Main Agent must implement a **State Rollup/Compression** phase. When a certain number of steps are completed, the Main Agent summarizes the history.

```text
Raw: "Step 1: Opened Amazon. Step 2: Searched. Step 3: Clicked item. Step 4: Got price $50."
Compressed: "Completed: Found Amazon shoes for $50."
```

---

# 10. Result evaluation

The main agent must not blindly trust an executor's "success."

There are two different concepts:

```text
Execution success
        vs.
Task success
```

For example:

```text
Browser:
    "Found three jobs."

Main Agent:
    Do those jobs satisfy the user's requirements?
```

Therefore:

```text
Agent Result
     ↓
Main Agent evaluates
     ↓
Does it satisfy the intended subtask?
```

Possible outcomes:

```text
SUCCESS
PARTIAL
FAILURE
BLOCKED
UNEXPECTED RESULT
```

This is one of the main responsibilities that distinguishes the main agent from the browser/desktop agents.

---

# 11. Failure handling

The main agent determines what to do when execution doesn't produce the desired result.

Broadly:

```text
Failure
 │
 ├── Temporary → Retry
 │
 ├── Approach problem → Alternative approach
 │
 ├── Plan problem → Replan
 │
 ├── Missing information → Ask user
 │
 └── Impossible/unavailable → Change objective/stop appropriately
```

The key principle is:

> **Don't blindly retry. Diagnose the type of failure first.**

For example, retrying a website timeout might make sense.

Retrying a task that requires information the user hasn't provided does not.

### The "Infinite Replanning" Trap (Circuit Breakers)

AI agents are prone to getting stuck in loops (Replan → Execute → Fail → Replan...).

The Main Agent must implement a **Circuit Breaker**. The Task State tracks `replan_count` and `retry_count` per task node. If a task fails a certain number of times, or the plan is altered too many times, the Main Agent must hard-stop and transition to asking the user for intervention, preventing infinite token burn.

---

# 12. Replanning policy

Replanning should happen when the current plan is materially affected.

Typical triggers:

- an important task fails;
- an expected condition isn't present;
- new information changes the remaining work;
- a dependency becomes unavailable;
- the user changes requirements;
- an alternative approach becomes necessary;
- a milestone produces an unexpected result.

Otherwise, the main agent should continue with the existing plan.

Conceptually:

```text
                Current plan
                     │
                  Execute
                     │
                 Observe
                     │
             ┌───────┴───────┐
             │               │
       Still valid       Materially changed
             │               │
             ▼               ▼
          Continue         Replan
```

This prevents both excessive replanning and rigid execution.

---

# 13. Task progress

The main agent continuously maintains:

```text
Completed
Pending
Active
Blocked
Failed
```

This allows it to know what is currently executable.

For example:

```text
Research A     ✓
Research B     ✓
Research C     blocked
Comparison     waiting
Report         waiting
```

If Research C fails, the main agent doesn't need to restart A and B.

It works from the current state.

---

# 14. User intervention

Some tasks will require the user.

For example:

```text
Task
 ↓
Missing required information
 ↓
Main Agent
 ↓
Ask user
 ↓
User responds
 ↓
Update task state
 ↓
Resume
```

The task should remain alive rather than being restarted.

This is another reason task state must persist throughout the chat.

### Non-Blocking State

When waiting for user input, the state machine must not block the main execution thread in a while-loop. It transitions to a dedicated `WAITING_ON_USER` state, saves its state, and yields. When the user replies, the system wakes the Main Agent up, injects the response as an event, and resumes execution.

---

# 15. Artifacts

Files and other meaningful outputs should be associated with the task.

For example:

```text
Task
│
├── research results
├── downloaded file
├── modified file
└── final report
```

This is particularly important for browser ↔ desktop workflows.

For example:

```text
Browser
   ↓
download file
   ↓
Task artifact
   ↓
Desktop
   ↓
modify file
   ↓
Task artifact updated
   ↓
Browser
   ↓
upload
```

The main agent tracks the logical artifact, but to bridge the gap between agents, it must maintain an **Artifact Registry**.

When a sub-agent produces a file, it returns structured data (e.g., `{"alias": "downloaded_report", "path": "C:/Downloads/report_v2.pdf"}`). The Main Agent stores this. When delegating a follow-up task to the Desktop agent, the Main Agent injects the absolute physical path from the registry so the executor knows exactly where the physical file is.

---

# 16. Completion verification

The task isn't complete merely because every planned operation executed successfully.

The main agent performs a final semantic check:

```text
Were all necessary objectives achieved?
        │
    ┌───┴───┐
    Yes     No
     │       │
     ▼       ▼
  Finish   Replan/
           continue
```

For example:

```text
Create report ✓
Upload report ✓

But uploaded wrong version ✗
```

The task is therefore not complete.

---

# 17. The complete main-agent loop

Putting everything together:

```text
                     USER MESSAGE
                           │
                           ▼
                ┌────────────────────┐
                │ Understand Request │
                └─────────┬──────────┘
                          ▼
                ┌────────────────────┐
                │ Existing Task?     │
                └─────────┬──────────┘
                          ▼
                ┌────────────────────┐
                │ Update/Create Task │
                └─────────┬──────────┘
                          ▼
                ┌────────────────────┐
                │ Create/Update Plan │
                └─────────┬──────────┘
                          ▼
                ┌────────────────────┐
                │ Find Ready Work    │
                │ Check GUI Locks    │
                └─────────┬──────────┘
                          ▼
                ┌────────────────────┐
                │ Delegate           │
                │ Browser/Desktop/...│
                └─────────┬──────────┘
                          ▼
                     Execute
                          │
                          ▼
                ┌────────────────────┐
                │ Evaluate Result    │
                └─────────┬──────────┘
                          │
              ┌───────────┼───────────┐
              ▼           ▼           ▼
           Success      Partial     Failure/
              │           │          Blocked
              │           │           │
              │           │           ▼
              │           │        Recover
              │           │           │
              └─────┬─────┴───────────┘
                    ▼
             Update Task State
              (Compress State) 
                    │
                    ▼
            Plan still valid?
               /          \
             Yes           No
              │             │
              │          Replan
              │             │
              └──────┬──────┘
                     ▼
               More work?
                /       \
              Yes        No
               │          │
               │          ▼
               │     Verify Goal
               │          │
               │       Complete
               │
               └──────────→
```

---

# 18. The major responsibilities are now clear

I would summarize the final responsibility of the main agent into **six major capabilities**:

| Responsibility         | Purpose                                                                                   |
| ---------------------- | ----------------------------------------------------------------------------------------- |
| **Task Understanding** | Understand the user's actual objective and whether the request continues the current task |
| **Planning**           | Determine milestones, dependencies, sequential/parallel work                              |
| **Delegation**         | Select browser, desktop, or another capability                                            |
| **Evaluation**         | Determine whether execution actually advanced the user's objective                        |
| **Adaptation**         | Recover from failures and replan when necessary                                           |
| **Completion**         | Verify that the overall objective has actually been achieved                              |

Everything else—exact state structures, prompts, result schemas, retry counts, planner implementation, storage mechanism, classes, files, etc.—is implementation detail beneath these responsibilities.

## Final conceptual model

```text
                 ┌──────────────────────┐
                 │      MAIN AGENT      │
                 │                      │
 User ──────────→│  Understand          │
                 │  Plan                │
                 │  Delegate            │
                 │  Evaluate            │
                 │  Adapt / Replan      │
                 │  Verify              │
                 └──────────┬───────────┘
                            │
               ┌────────────┼────────────┐
               ▼            ▼            ▼
          Browser Agent  Desktop Agent  Future
               │            │
               ▼            ▼
          Browser Tools  Desktop Tools
```

And the **task state stays above the specialized agents**, while their detailed environmental state stays inside them.

I would consider this sufficient as the **final conceptual plan**. From here, the next step should be to give the implementation engineer this architecture and have it turn the six responsibilities into a detailed design/pseudocode, while preserving these boundaries rather than us prematurely specifying the implementation.
