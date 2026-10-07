# Architectural Reasoning and Initial Project Structure

Let me reason through this carefully before touching a single folder name.

---

## 1. Architectural Reasoning

### What major responsibilities will this system need?

Thinking about the system end-to-end, I can identify these distinct areas of responsibility:

**A. Agent Orchestration (The Main Agent)**
The system needs a high-level manager that understands the overarching goal, breaks it into a multi-step plan, and delegates tasks. This is the _Main Agent_. It maintains the global plan, passes shared context between domains via a shared workspace, and evaluates overall success. Crucially, it does NOT execute low-level actions directly to avoid context bloat.

**B. Autonomous Capability Agents (The Workers)**
The system has multiple distinct execution domains: browser automation, Windows UI automation, etc. Crucially, these are **not** dumb tools. They are specialized sub-agents (e.g., Browser Agent, Desktop Agent) equipped with their own LLM reasoning capabilities. They receive a delegated high-level task from the Main Agent, break it down dynamically into local plans, handle local errors, interact with their specific domain states, and return a semantic result.

**C. LLM / AI Provider Interface**
The system reasons using an LLM API. We might use OpenAI, Anthropic, Gemini, a local model, or switch between them. The agent loop should not be aware of _which_ provider is used — it should speak to an abstraction. This is a separate concern from orchestration.

**D. Tools / Actions**
The agent will invoke discrete actions ("click element", "type text", "open application", "search web"). These are the vocabulary of things the agent can do. The catalog of available tools needs to be discoverable, composable, and extensible without touching the agent loop. Tools are different from executors — a tool is the _declared interface_ (name, parameters, description for the LLM); an executor is the _implementation_ that carries it out.

**E. Observation and State**
The system needs to observe the current environment: what is on screen, what browser page is open, what the current UI tree looks like. Observations feed back into the agent's reasoning. This is a read-only, sensing concern — the inverse of execution. It may grow to include screenshots, accessibility trees, DOM snapshots, etc.

**F. Memory and Context**
The system will eventually need to remember things across sessions: user preferences, past interactions, frequently used applications, task history. This is fundamentally different from session state (what the agent is doing _right now_). Long-term memory has its own storage, retrieval, and update logic. It should not be mixed with agent state.

**G. Configuration**
API keys, model selection, browser preferences, capability toggles, user settings. These need to be centralized, not scattered throughout execution code.

**H. Testing and Evaluation**
Agent systems are notoriously hard to test. We will need both unit tests (does the browser executor click correctly?) and agent-level evaluation (did the agent complete the task?). These deserve a clear home.

**I. Documentation**
A long-term project needs documentation that lives alongside code.

---

### Which parts will evolve independently?

| Area             | Why independent                                                  |
| ---------------- | ---------------------------------------------------------------- |
| Browser executor | Underlying library (Playwright/Selenium/CDP) may change          |
| Windows executor | UI Automation API vs. pywinauto vs. Win32 — competing approaches |
| LLM provider     | OpenAI → Anthropic → local — fully replaceable                   |
| Memory           | Storage backend (SQLite → vector DB → cloud) will likely change  |
| Agent loop       | Planning sophistication will grow dramatically                   |
| Tools catalog    | New tools added constantly without touching other systems        |

---

### Which parts have multiple implementations in the future?

- **Executors**: browser (multiple browser targets), Windows (multiple backends), web scraping
- **LLM providers**: multiple simultaneously (routing, fallback)
- **Memory stores**: short-term session memory vs. long-term persistent memory
- **Observation strategies**: screenshot vs. accessibility tree vs. DOM

These all argue for interface-first design within their respective areas.

---

## 2. Proposed Initial Directory Structure

```
Atlas/
│
├── agent/                          # The agent loop: observe, reason, plan, act
│   ├── loop/                       # Core execution cycle logic
│   └── planning/                   # Task decomposition, multi-step planning (starts minimal)
│
├── capabilities/                   # What the agent can physically do in the world
│   ├── browser/                    # Browser automation (Playwright, etc.)
│   │   ├── actions/                # Click, type, scroll, navigate, extract — browser-specific
│   │   └── observation/            # DOM snapshots, page state, element detection
│   ├── desktop/                    # Windows UI automation, application control
│   │   ├── actions/                # Open app, click UI element, keyboard input
│   │   └── observation/            # Accessibility tree, window state, screen capture
│   └── input/                      # Low-level keyboard and mouse (shared across browser/desktop)
│
├── tools/                          # Tool definitions: the vocabulary exposed to the LLM
│   │                               # Each tool: name, description, parameters, which executor handles it
│   ├── browser_tools/
│   └── desktop_tools/
│
├── providers/                      # LLM API integrations (OpenAI, Anthropic, local models)
│   │                               # The agent loop calls a provider interface, not a specific SDK
│   └── ...
│
├── memory/                         # Persistent knowledge about the user and past interactions
│   ├── session/                    # Short-lived working memory for the current task
│   └── longterm/                   # Cross-session memory: preferences, history, facts
│
├── config/                         # All configuration: models, API keys, capability settings
│
├── evaluation/                     # Agent-level testing: task benchmarks, success metrics
│   └── tasks/                      # Evaluation task definitions and expected outcomes
│
├── tests/                          # Unit and integration tests (mirrors the main structure)
│   ├── agent/
│   ├── capabilities/
│   ├── providers/
│   └── memory/
│
└── docs/                           # Architecture decisions, guides, design notes
```

---

### Top-level folder responsibilities

| Folder          | Responsibility                                                                                                       |
| --------------- | -------------------------------------------------------------------------------------------------------------------- |
| `agent/`        | The reasoning loop: drives the observe→decide→act cycle, manages task state, coordinates between tools and providers |
| `capabilities/` | Everything the system can _do_ in the physical world — browser and desktop automation, input simulation              |
| `tools/`        | Tool _definitions_ (the schema/interface seen by the LLM) — separate from the implementations in capabilities        |
| `providers/`    | LLM provider integrations — the agent talks to an abstraction, these are the concrete implementations                |
| `memory/`       | Persistent and session-level knowledge about the user, past tasks, and learned context                               |
| `config/`       | Centralized configuration — keys, model choices, feature flags, capability toggles                                   |
| `evaluation/`   | Task-level evaluation harnesses for measuring agent capability objectively                                           |
| `tests/`        | Standard automated tests (unit, integration)                                                                         |
| `docs/`         | Architecture decisions, component guides, design rationale                                                           |

---

### Important nested folders and why they exist

**`capabilities/browser/` vs `capabilities/desktop/`**
These are entirely different execution domains. Browser automation talks to a browser process via a protocol. Desktop automation talks to the Windows accessibility API or Win32. They share no code, have different dependencies, and may have multiple backends. Separating them at the folder level makes clear that adding a new browser executor does not touch desktop code.

**`capabilities/browser/actions/` vs `capabilities/browser/observation/`**
Within each capability domain, _doing_ (writing actions) and _sensing_ (reading state) are different responsibilities. Observation code is read-only and will grow in sophistication (screenshots, accessibility trees, DOM parsing). Keeping it separate prevents it from being entangled with action implementation.

**`capabilities/input/`**
Raw keyboard and mouse simulation is shared between browser and desktop contexts. A desktop action and a browser fallback action might both need to simulate a keystroke. This is a low-level primitive, not a browser concern or a desktop concern — it belongs at the capabilities level, not nested inside either.

**`tools/` separate from `capabilities/`**
This separation is important. `tools/` defines _what the LLM is told it can do_ — names, descriptions, parameter schemas. `capabilities/` is _how those actions are implemented_. The LLM's tool schema might say "click_element(selector)" — but whether that's fulfilled by Playwright, Win32, or a screenshot-based approach is a capabilities concern. Mixing these would couple the LLM's API surface to implementation choices.

**`memory/session/` vs `memory/longterm/`**
Session memory is throwaway — task context, intermediate results, current page state. Long-term memory is a different problem entirely: it requires persistence, retrieval, potential vector search, and update strategies. These will use different storage backends. Separating them early prevents conflating "what am I doing right now" with "what do I know about the user."

**`agent/planning/`**
Starts minimal (maybe empty or just a README). But planning is where the most sophisticated growth will happen — multi-step decomposition, task graphs, retry logic, verification steps. Creating the folder signals this will become substantial and prevents planning logic from getting buried inside the main loop.

**`evaluation/`**
Separate from `tests/`. Tests verify that code works correctly. Evaluation measures whether the _agent_ achieves goals — these are fundamentally different activities with different tooling. Mixing them would make it unclear what "passing tests" means for an agent system.

---

## 3. Naming Review

| Name                                | Review                                                                                                                                                                                                                                                                                                                                                                    |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `agent/`                            | ✅ Clear. The reasoning, decision-making entity. Could it be confused with "any Python module"? Slightly, but it's the established term in the domain. Acceptable.                                                                                                                                                                                                        |
| `agent/loop/`                       | ✅ Communicates the observe-decide-act cycle without being overly prescriptive. Not tied to a specific framework.                                                                                                                                                                                                                                                         |
| `agent/planning/`                   | ✅ Clear responsibility. "Planning" is unambiguous in the agent context.                                                                                                                                                                                                                                                                                                  |
| `capabilities/`                     | ✅ Strong choice. Communicates "things the system can do" without implying a specific implementation. Better than `executors/` (implementation detail), `actions/` (too vague — tools are also actions), or `plugins/` (implies a plugin system).                                                                                                                         |
| `capabilities/browser/`             | ✅ Clear. Not `playwright/` (implementation-specific) or `web/` (too broad — web includes scraping, APIs, etc.).                                                                                                                                                                                                                                                          |
| `capabilities/desktop/`             | ✅ Clear. Not `windows/` (OS-specific, may mislead if support expands) or `ui_automation/` (implementation-specific).                                                                                                                                                                                                                                                     |
| `capabilities/input/`               | ✅ Acceptable. Low-level input simulation. Could also be `input_simulation/` but that's verbose for a folder name.                                                                                                                                                                                                                                                        |
| `capabilities/browser/actions/`     | ✅ Clear in context.                                                                                                                                                                                                                                                                                                                                                      |
| `capabilities/browser/observation/` | ✅ Clear. "Observation" is the right agent-vocabulary term for sensing the environment. Better than `state/`, `reading/`, or `sensing/`.                                                                                                                                                                                                                                  |
| `tools/`                            | ⚠️ Slightly overloaded — could mean "CLI tools" or "utility scripts" in another context. But in this domain (LLM agent systems), "tools" has a specific meaning: the function schemas exposed to the model. We keep it, but should document this clearly. Alternative: `tool_definitions/` — more explicit but verbose. I recommend keeping `tools/` with a clear README. |
| `tools/browser_tools/`              | ✅ Clear.                                                                                                                                                                                                                                                                                                                                                                 |
| `tools/desktop_tools/`              | ✅ Clear.                                                                                                                                                                                                                                                                                                                                                                 |
| `providers/`                        | ✅ Clear. Established term for LLM API wrappers. Not `llm/` (too narrow — may eventually include embedding providers, vision providers) or `models/` (ambiguous with ML model files).                                                                                                                                                                                     |
| `memory/`                           | ✅ Clear. Well-established term in the agent domain.                                                                                                                                                                                                                                                                                                                      |
| `memory/session/`                   | ✅ Clear. Working memory for the current task.                                                                                                                                                                                                                                                                                                                            |
| `memory/longterm/`                  | ✅ Clear. Consider `memory/persistent/` as alternative — equally good. `longterm/` is more evocative of the intended purpose.                                                                                                                                                                                                                                             |
| `config/`                           | ✅ Unambiguous.                                                                                                                                                                                                                                                                                                                                                           |
| `evaluation/`                       | ✅ Clear distinction from `tests/`. Not `benchmarks/` (too narrow) or `qa/` (ambiguous).                                                                                                                                                                                                                                                                                  |
| `evaluation/tasks/`                 | ✅ Evaluation task definitions. Clear.                                                                                                                                                                                                                                                                                                                                    |
| `tests/`                            | ✅ Standard.                                                                                                                                                                                                                                                                                                                                                              |
| `docs/`                             | ✅ Standard.                                                                                                                                                                                                                                                                                                                                                              |

**One rename**: `capabilities/desktop/` — keep this name, but note internally that "desktop" means "Windows application and UI automation." If the project ever targets macOS or Linux, this name will still work because "desktop" is OS-agnostic.

---

## 4. Future Scalability

### Which concerns get structural separation _now_ vs. _later_?

| Concern                      | Now                                    | Later                                    | Reasoning                                                                                                         |
| ---------------------------- | -------------------------------------- | ---------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| Windows automation           | `capabilities/desktop/`                | Multiple backends within                 | One folder is enough; multiple backends (pywinauto, UI Automation) live inside as implementations                 |
| Browser automation           | `capabilities/browser/`                | Multiple browser targets                 | Playwright can target Chrome/Firefox/Edge; no new top-level folder needed                                         |
| Multiple automation backends | Within `capabilities/` subfolders      | Backend-specific subfolders              | Add `capabilities/browser/playwright/`, `capabilities/browser/cdp/` when second backend appears                   |
| LLM providers                | `providers/`                           | One module per provider                  | Add `providers/openai.py`, `providers/anthropic.py` etc.                                                          |
| Agent planning               | `agent/planning/`                      | Grows substantially                      | Starts minimal; becomes the most complex area over time                                                           |
| Tools/actions                | `tools/`                               | Grows with capabilities                  | New tool definition files added as capabilities expand                                                            |
| State and observations       | `capabilities/*/observation/`          | May centralize                           | If observation becomes cross-domain (e.g., unified screen understanding), a top-level `observation/` could emerge |
| Memory and personalization   | `memory/longterm/`                     | Backend choices                          | Could add `memory/longterm/sqlite/`, `memory/longterm/vector/` when backends multiply                             |
| External integrations        | Not yet                                | `integrations/`                          | Premature now; add when the first external service integration (calendar, email, etc.) is needed                  |
| Future automation            | `capabilities/` is the extension point | New sibling to `browser/` and `desktop/` | Adding `capabilities/filesystem/`, `capabilities/network/` follows the established pattern                        |
| Testing                      | `tests/`                               | Mirrors source structure                 | Already structured to grow alongside source                                                                       |
| Evaluation                   | `evaluation/`                          | Grows with task complexity               | Separated from tests intentionally                                                                                |
| Logging/monitoring           | Not yet                                | `observability/`                         | Add when structured logging, tracing, or metrics are needed — a single log config in `config/` is enough for now  |
| Security/permissions         | Not yet                                | Capability-level guards                  | Add a `permissions/` or capability-level access control when the system runs untrusted tasks; premature now       |

---

## 5. Final Recommendation

```
local-agent/
│
├── agent/
│   ├── loop/
│   └── planning/
│
├── capabilities/
│   ├── browser/
│   │   ├── actions/
│   │   └── observation/
│   ├── desktop/
│   │   ├── actions/
│   │   └── observation/
│   └── input/
│
├── tools/
│   ├── browser_tools/
│   └── desktop_tools/
│
├── providers/
│
├── memory/
│   ├── session/
│   └── longterm/
│
├── config/
│
├── evaluation/
│   └── tasks/
│
├── tests/
│   ├── agent/
│   ├── capabilities/
│   ├── providers/
│   └── memory/
│
└── docs/
```

**13 top-level items** (including `tests/` and `docs/`). **7 true architectural areas**. No premature folders. No vague names. Every folder has one answerable question: _"what belongs here?"_

### Key architectural principles embedded in this structure

1. **The Main Agent delegates to Sub-Agents, not dumb tools** — The main loop delegates high-level objectives to the Browser and Desktop agents. Those capability agents have their own reasoning loops to determine how to execute the delegated task. This keeps the Main Agent's context clean and decoupled from low-level execution details like HTML DOMs or UIA trees.
2. **`capabilities/` is the primary extension point** — adding a new automation type means adding a sibling folder, not touching any existing code.
3. **`providers/` is the only place that knows about specific LLM SDKs** — swapping models requires changes in exactly one place.
4. **`memory/session/` and `memory/longterm/` may eventually use entirely different storage technologies** — the separation makes that safe.
5. **`tools/` definitions are stable API contracts** — they change only when the agent's vocabulary changes, not when implementations change.

This structure will comfortably absorb the next 6–12 months of development without reorganization.
