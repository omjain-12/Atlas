# Main Agent: Rough Implementation Details (Pseudocode)

This document breaks down the conceptual `plan.md` into actionable, layman's pseudocode. It bridges the gap between the high-level architecture and the actual Python code you will write for the Main Agent.

---

## 1. Core State Structures

First, we need to upgrade `agent_state.py` to handle dependencies (for parallel execution), resource locks, and the artifact registry.

```python
class TaskStep:
    id: str
    description: str
    agent_type: str            # "BROWSER", "DESKTOP", or "MAIN" (for logic)
    dependencies: List[str]    # IDs of tasks that must finish before this one starts
    status: str                # "PENDING", "RUNNING", "COMPLETED", "FAILED"
    requires_gui: bool         # True if this task needs the physical mouse/keyboard

    # Populated after execution
    result_summary: str = ""
    produced_artifacts: List[Dict] = []

class MainAgentState:
    chat_history: List[Message]
    plan: List[TaskStep]

    # Resource Mutex
    gui_is_locked: bool = False

    # Artifact Registry (Shared between agents)
    artifact_registry: Dict[str, str]  # e.g., {"downloaded_pdf": "C:/Downloads/report.pdf"}

    # Context compression
    completed_steps_log: List[str]
```

---

## 2. The Main Orchestrator Loop

This is the core state machine. It runs continuously until the task is complete or it needs human input.

```python
async def run_orchestrator(user_input, state):

    state.chat_history.append(user_input)

    while True:
        if state.status == "IDLE":
            state.status = "PLANNING"

        elif state.status == "PLANNING":
            # 1. Look at chat history and current state
            # 2. Ask LLM to generate or update the `state.plan` (the DAG of tasks)
            update_plan(state)
            state.status = "DELEGATING"

        elif state.status == "DELEGATING":
            # Find tasks that are ready and dispatch them.
            # This handles parallel execution!
            active_tasks = dispatch_ready_tasks(state)

            if not active_tasks and all_tasks_completed(state.plan):
                state.status = "VERIFYING"
            elif not active_tasks:
                # We are blocked or waiting on something
                state.status = "ERROR_RECOVERY"
            else:
                state.status = "WAITING_FOR_WORKERS"

        elif state.status == "WAITING_FOR_WORKERS":
            # Wait for the dispatched tasks to return their results
            results = await wait_for_running_tasks()

            # Move to evaluation
            state.status = "EVALUATING"

        elif state.status == "EVALUATING":
            evaluate_results(state, results)
            # Decide next step: continue delegating, or replan?
            if needs_replanning(results):
                state.status = "PLANNING"
            else:
                state.status = "DELEGATING"

        elif state.status == "WAITING_FOR_HUMAN":
            # Yield execution back to the user interface.
            # The loop pauses here until the user replies.
            return wait_for_user_reply()
```

---

## 3. How Parallel Execution & Mutex Works (The Delegator)

This is how we safely run Desktop and Browser agents at the same time _without_ them fighting over the mouse.

```python
def dispatch_ready_tasks(state):
    running_tasks = []

    # 1. Find all tasks where status is PENDING and all dependencies are COMPLETED
    ready_tasks = get_tasks_with_no_pending_dependencies(state.plan)

    for task in ready_tasks:
        # 2. Resource Lock (Mutex) Check
        if task.requires_gui:
            if state.gui_is_locked:
                # Another task is already using the mouse/keyboard.
                # Skip this task for now; it will stay PENDING.
                continue
            else:
                # Claim the lock!
                state.gui_is_locked = True

        # 3. Inject Artifact Paths
        # If the task needs a file from a previous step, replace its alias with the real path
        task.description = inject_artifacts(task.description, state.artifact_registry)

        # 4. Mark as running and dispatch
        task.status = "RUNNING"

        if task.agent_type == "BROWSER":
            # Note: We pass the task to the existing BrowserAgent.execute_task
            job = asyncio.create_task(BrowserAgent.execute_task(task.description))
        elif task.agent_type == "DESKTOP":
            job = asyncio.create_task(DesktopAgent.execute_task(task.description))

        running_tasks.append(job)

    return running_tasks
```

---

## 4. Evaluation, Registry, & Compression

When the sub-agents finish, we process their results, save any files they produced, and compress the memory to save tokens.

```python
def evaluate_results(state, results):
    for result in results:
        task = get_task_by_id(state, result.task_id)

        # 1. Release the Mutex if this task was using it
        if task.requires_gui:
            state.gui_is_locked = False

        # 2. Check Circuit Breaker for failures
        if result.status == "FAILED":
            task.retry_count += 1
            if task.retry_count > 3:
                state.status = "WAITING_FOR_HUMAN"
                return
            task.status = "PENDING" # Send it back to queue for retry
            continue

        # 3. Success! Update Registry
        task.status = "COMPLETED"
        for artifact in result.artifacts:
            # Save absolute paths so the other agent can use them later
            state.artifact_registry[artifact.alias] = artifact.path

        # 4. Log the compressed summary
        state.completed_steps_log.append(f"Task {task.id}: {result.summary}")

    # 5. Memory Compression (State Rollup)
    if len(state.completed_steps_log) > 5:
        # Ask a lightweight LLM to summarize the last 5 steps into 1 sentence
        compressed_summary = LLM.summarize(state.completed_steps_log)

        # Replace the long list with the short summary
        state.completed_steps_log = [compressed_summary]
```

---

## 5. The "Brain" (LLM Planning Prompt Logic)

When the state is `PLANNING`, we don't just blindly pass the user prompt. We pass a highly structured prompt to the LLM so it generates the DAG (Directed Acyclic Graph).

**System Prompt Pseudocode:**

```text
You are the Main Orchestrator.
Your goal is: {state.current_user_goal}

Here is what we have done so far:
{state.completed_steps_log}

Here are the files we currently have access to:
{state.artifact_registry.keys()}

Create a plan of execution. Break it down into sub-tasks.
For each task, specify:
- description: detailed instruction
- agent: BROWSER or DESKTOP
- dependencies: Which task IDs must finish before this one?
- requires_gui: True/False

Output as JSON.
```
