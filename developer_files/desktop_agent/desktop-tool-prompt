I think the desktop tools architecture is solid, but the Desktop Agent layer is not fully specified yet.
The current document is actually a good foundation: it defines the tools, registry, state, reactive loop, planning, recovery, context, and telemetry. desktop_agent_architecture_spec
The missing part is that it still jumps somewhat directly from "Plan + AgentState" → LLM → tools. We now need to properly define the Desktop Agent as a product-level wrapper around those tools.

1. The biggest missing piece: Desktop Agent input contract
   Currently the document assumes:
   user_goal
   ↓
   create initial Plan
   ↓
   desktop agent
   But that's no longer exactly our architecture.
   Our larger system is:
   Main Agent
   ↓
   High-level plan / Desktop task
   ↓
   Desktop Agent
   ↓
   Desktop Tools
   The Desktop Agent therefore needs a clearly defined input contract.
   Something like:
   DesktopTask
   ├── task_id
   ├── objective
   ├── instructions
   ├── expected_outcome
   ├── constraints
   ├── context
   ├── priority
   └── completion_requirements
   For example:
   objective:
   "Create a text file on the desktop containing Hello World."

expected_outcome:
"Desktop/hello.txt exists and contains Hello World."

constraints:
"Do not overwrite an existing file."
This is probably the single biggest addition needed. 2. Define exactly what the Desktop Agent returns
The current specification focuses heavily on:
LLM → Tool → ToolResult
but doesn't properly define:
Desktop Agent → Main Agent
We need a DesktopTaskResult.
For example:
DesktopTaskResult
├── status
├── summary
├── task_id
├── outcome
├── evidence
├── errors
├── artifacts
└── execution_metadata
Possible statuses:
COMPLETED
FAILED
BLOCKED
WAITING_FOR_HUMAN
CANCELLED
This is extremely important because the parent agent needs to know:
"Did the Desktop Agent actually accomplish the assigned task?"

rather than merely:
"Did the last tool call succeed?"

3. Separate global planning from Desktop execution planning
   This is where I would modify the current document significantly.
   Currently it says:
   "LLM creates initial Plan based on User Goal." desktop_agent_architecture_spec

For our architecture, I'd change the concept to:
Main Agent
↓
Global plan
↓
Desktop task
↓
Desktop Agent
↓
Local execution strategy
↓
Reactive tool loop
The Desktop Agent should not recreate the global plan.
For example:
Main Agent

1. Research companies
2. Open browser
3. Download files
4. Use desktop application to process files
5. Produce final report
   Desktop Agent receives:
   Task:
   "Process the downloaded files using the desktop application and save the resulting report."
   Then the Desktop Agent can internally reason:
   Local objective:
   Process files

Possible local execution:

1. Open application
2. Load files
3. Perform processing
4. Save report
5. Verify report
   This is a local execution plan, not the global plan.
   That distinction should be explicit.
6. The Desktop Agent needs its own lifecycle
   Currently the runtime has states like WAITING_FOR_HUMAN, but the whole agent lifecycle isn't clearly modeled.
   I'd define:
   Desktop Agent
   │
   ├── INITIALIZING
   ├── READY
   ├── EXECUTING
   ├── WAITING
   ├── RECOVERING
   ├── REPLANNING
   ├── WAITING_FOR_HUMAN
   ├── COMPLETED
   ├── FAILED
   └── CANCELLED
   This makes the wrapper much easier to reason about.
7. We need an explicit Desktop Agent controller
   This is probably the central missing component.
   Something conceptually like:
   DesktopAgent
   │
   ├── Task Manager
   ├── Local Planner
   ├── Context Manager
   ├── Decision Engine
   ├── Tool Executor
   ├── Observation Manager
   ├── Verification Manager
   ├── Recovery Manager
   └── Result Manager
   The important thing is that the Desktop Agent is not just the LLM loop.
   It is the orchestration layer surrounding the LLM.
8. The LLM itself needs a clearer role
   The current document sometimes makes the LLM responsible for too many things.
   I'd explicitly define:
   LLM responsibilities

---

Understand task
Reason about current state
Choose next action
Interpret tool results
Determine whether local objective is achieved
Suggest recovery
Suggest replanning
Runtime responsibilities:
Runtime responsibilities

---

Maintain state
Validate tool calls
Execute tools
Apply policy
Track trajectory
Detect loops
Manage context
Control retries
Manage lifecycle
Verify objective
Produce final result
This separation is critical. 7. Observation strategy needs clarification
The current document says:
"The LLM calls these explicitly, but the Agent Runtime also invokes them internally..." desktop_agent_architecture_spec

This is good, but we need to decide when each happens.
Otherwise we may end up with:
LLM → get_ui_tree
LLM → screenshot
Runtime → get_ui_tree
Runtime → active window
LLM → get_ui_tree
and waste enormous amounts of time/tokens.
I'd define an Observation Manager.
Conceptually:
Need observation?
↓
What information is already available?
↓
Is it stale?
↓
What observation is required?
↓
UI tree / screenshot / window / clipboard
↓
Update current state
Then the LLM can request additional observations when necessary, while the runtime automatically performs the minimum observations required for control/verification. 8. We need a proper decision cycle
The current loop is good, but I'd make the Desktop Agent's fundamental cycle explicit:

1. Understand current task
2. Observe environment
3. Build decision context
4. Ask LLM for decision
5. Validate decision
6. Execute tool
7. Record result
8. Determine whether observation is needed
9. Evaluate outcome
10. Update task state
11. Recover/replan if necessary
12. Continue or finish
    This should become the core Desktop Agent architecture.
13. "Tool succeeded" ≠ "task succeeded"
    The current verification section is moving in the right direction. desktop_agent_architecture_spec
    But we should make this distinction explicit:
    Tool success
    ↓
    Action executed

Action success
↓
Expected state change happened

Task success
↓
Desktop objective is satisfied
These are three different things.
Example:
click Save
↓
Tool succeeded

File dialog disappeared
↓
Action probably succeeded

File exists with correct content
↓
Task succeeded
This should be central to the Desktop Agent. 10. Recovery needs to operate at multiple levels
Currently recovery is mostly:
failure → retry
loop → replan
We can make it more systematic:
Level 1 — Retry
Same action again

Level 2 — Re-observe
Maybe state changed unexpectedly

Level 3 — Alternate action
Use another tool/path

Level 4 — Local recovery
Restore expected application state

Level 5 — Local replan
Change execution strategy

Level 6 — Human intervention
Ask user

Level 7 — Fail task
Return failure to parent
This gives the Desktop Agent a proper recovery hierarchy. 11. Cancellation is missing
This will become important immediately once the Desktop Agent is controlled by another agent.
We need:
cancel_task()
But not necessarily as an LLM tool.
It should be a runtime control signal:
Main Agent
↓
Cancel Desktop Task
↓
Desktop Runtime
↓
stop current operation safely
↓
cleanup
↓
CANCELLED 12. Timeout/budget management needs to be first-class
You currently have MAX_STEPS, which is good. desktop_agent_architecture_spec
But a Desktop Task should probably have:
Task budget
├── max actions
├── max execution time
├── max consecutive failures
└── possibly max replans
Otherwise one difficult application could consume unlimited resources. 13. Context should be task-focused
The current context structure is reasonable. desktop_agent_architecture_spec
But once the Desktop Agent receives a task from another agent, the context should prioritize:
Task Objective
Expected Outcome
Constraints
Current Local Plan
Current Step
Current UI State
Recent Actions
Recent Errors
Runtime Warnings
Not the entire global project context.
This makes the Desktop Agent independent and reusable. 14. The Desktop Agent should have a clear boundary
I would make this the fundamental architecture:
DESKTOP AGENT
┌──────────────────────────────────────────┐
│ │
│ Input: DesktopTask │
│ ↓ │
│ Task Manager │
│ ↓ │
│ Local Planner │
│ ↓ │
│ Execution Controller │
│ │ │
│ ├── Observation Manager │
│ │ │
│ ├── Context Manager │
│ │ │
│ ├── LLM Decision Engine │
│ │ │
│ ├── Tool Registry │
│ │ ↓ │
│ │ Desktop Tools │
│ │ │
│ ├── Verification │
│ │ │
│ └── Recovery / Replanning │
│ │
│ ↓ │
│ DesktopTaskResult │
│ │
└──────────────────────────────────────────┘
That is the layer we haven't properly designed yet. 15. What I would remove from the current document
Not remove from the project—just move out of this Desktop Agent specification.
The current document contains:
"Agent/"
loop.py
state.py
context.py
and then says:
"agent/: Unaware of desktop-specifics. Could run a Browser Agent." desktop_agent_architecture_spec

For our current purpose, this is unnecessarily broad.
We should now design:
DesktopAgent
↓
Desktop-specific runtime
↓
Desktop capabilities
The future Browser Agent can eventually have its own equivalent architecture.
The common abstractions can be extracted later, after we have one solid agent. 16. Proposed Desktop Agent architecture
I would now make the architecture approximately:
DesktopAgent
│
├── Input
│ └── DesktopTask
│
├── Task Manager
│ ├── task lifecycle
│ ├── cancellation
│ └── budgets
│
├── Local Planner
│ ├── execution plan
│ ├── step tracking
│ └── replanning
│
├── Execution Controller
│ │
│ ├── Observation Manager
│ │
│ ├── Context Manager
│ │
│ ├── LLM Decision Engine
│ │
│ ├── Tool Registry
│ │
│ ├── Policy Layer
│ │
│ ├── Verification
│ │
│ ├── Loop Guard
│ │
│ └── Recovery Manager
│
├── State
│ ├── task state
│ ├── plan state
│ ├── environment state
│ ├── trajectory
│ └── runtime state
│
├── Output
│ └── DesktopTaskResult
│
└── Observability
└── execution trace
And underneath:
DesktopAgent
↓
Tool Registry
↓
Desktop Capabilities
↓
Windows / UIA / OS
The key change from our previous design
Previously we were designing:
"What tools should the Desktop system have?"

That is now sufficiently defined.
We should not implement yet.
The next design question is:
"How does a Desktop Agent take one assigned desktop task, understand it, create/maintain a local execution strategy, repeatedly observe the Windows environment, ask the LLM for the next action, execute tools, verify outcomes, recover from failures, and finally return a trustworthy result?"

That is the Desktop Agent architecture.
I would now ask Anti-Gravity to produce a new Desktop Agent–specific pseudocode specification, using the existing desktop-tools specification as its dependency, but removing the broader/main-agent architecture. The main agent should only appear in a small interface/context section explaining where DesktopTask comes from and where DesktopTaskResult goes.
That will give us a much cleaner separation:
MAIN AGENT
│
DesktopTask
↓
┌─────────────────┐
│ DESKTOP AGENT │ ← design this now
└────────┬────────┘
│
Tool Calls
↓
┌─────────────────┐
│ DESKTOP TOOLS │ ← already architected
└────────┬────────┘
↓
WINDOWS
This is the right point to pause implementation and architect the wrapper properly.
