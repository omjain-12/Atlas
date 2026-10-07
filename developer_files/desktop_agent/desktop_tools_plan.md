# Windows Desktop Automation Architecture & Implementation Plan

Based on architectural review, this plan separates **Desktop Capabilities** (tools exposed to the LLM) from the **Agent Runtime** (internal autonomy and state management). This distinction ensures the LLM is only given functional, safe primitives while the runtime handles memory, verification, loops, and state transitions.

## High-Level Architecture

```text
                 MAIN AGENT
                     ↓
              WINDOWS AGENT
                     ↓
        ┌────────────┴────────────┐
        │                         │
   Agent Runtime             LLM Tools
        │                         │
 Plan / State /             Observation
 Context / Loop             Interaction
 Recovery / Memory          Application
 Verification              System
        │                    Synchronization
        └──────────┬──────────────┘
                   ↓
             Windows OS
```

---

## 1. LLM Tools (Desktop Capabilities Layer)

These tools are explicitly exposed to the LLM. We prioritize semantic interactions (e.g., UI element references) over brittle coordinate-based or ID-based actions.

### Observation Tools

_Purpose: Perceive the screen and OS state._

**File: `observation_tools.py`**

```python
class ObservationTools:
    def get_screenshot(self, target: str = "full") -> str: pass
    def get_ui_tree(self) -> dict: pass
    def get_active_window_info(self) -> dict: pass
    def list_all_windows(self) -> list: pass
    def get_cursor_position(self) -> tuple: pass
    def get_clipboard_content(self) -> str: pass
```

_(Note: `get_cursor_shape` is marked as low-priority/future)._

### Interaction Tools

_Purpose: Actively drive the UI through semantic and physical methods._

**File: `interaction_tools.py`**

```python
from typing import Optional, Dict

class InteractionTools:
    # --- Semantic Actions (Preferred) ---
    def click_element(self, element_ref: Dict): pass
    def type_in_element(self, text: str, element_ref: Dict): pass
    def focus_element(self, element_ref: Dict): pass
    def select_element(self, element_ref: Dict): pass

    # --- Physical Actions (Fallback) ---
    def mouse_click(self, x: int, y: int, button: str = "left", clicks: int = 1): pass
    def mouse_drag(self, start_x: int, start_y: int, end_x: int, end_y: int): pass
    def mouse_scroll(self, amount: int, direction: str = "down"): pass
    def keyboard_type(self, text: str): pass
    def keyboard_shortcut(self, keys: list[str]): pass
```

### Application Tools

_Purpose: Macro-level window and app lifecycle management._

**File: `application_tools.py`**

```python
class ApplicationTools:
    def launch_application(self, path_or_uri: str): pass
    def focus_window(self, window_ref: dict): pass
    def close_window(self, window_ref: dict): pass
    def resize_window(self, window_ref: dict, width: int, height: int): pass
    def move_window(self, window_ref: dict, x: int, y: int): pass
```

### System Tools

_Purpose: OS-level work (Wrapped in Policy/Permission Layer)._

**File: `system_tools.py`**

```python
class SystemTools:
    # These must pass through a security/policy layer before execution
    def run_powershell(self, command: str) -> str: pass
    def read_file(self, path: str) -> str: pass
    def write_file(self, path: str, content: str): pass
    def list_processes(self) -> list: pass
```

### Synchronization Tools

_Purpose: Manage wait states and transitions._

**File: `sync_tools.py`**

```python
class SyncTools:
    def wait_for_time(self, milliseconds: int): pass
    def wait_until(self, condition_type: str, target: dict, timeout: int = 10):
        # condition_type: "element_appears", "element_disappears", "window_appears", etc.
        pass
```

---

## 2. Agent Runtime (Internal / Not Exposed to LLM)

These capabilities manage the agent's autonomy. The LLM does not call these as tools; rather, the runtime orchestrates them before, during, or after LLM actions.

**Internal Modules:**

- **Plan & Task Manager:** Tracks progress internally without needing explicit LLM updates.
- **State & Context Manager:** Automatically records actions (e.g., `click()`) and memory context.
- **Loop Guard:** Analyzes action history to detect if the LLM is stuck in an endless loop (`[click search, wait, click search, wait]`).
- **Verification/Outcome Evaluation:** Instead of rigid assertion tools, the runtime enforces an `Observe -> Act -> Observe -> LLM compare` loop.
- **Human Intervention:** A state transition (from `RUNNING` to `WAITING_FOR_HUMAN`), not an LLM tool.

---

## 3. Future & Advanced Capabilities (Not Implemented)

These are documented for architectural awareness but **will not have stubs or be exposed to the LLM** to prevent hallucinations about unsupported capabilities.

**Future Observation / Sync:**

- `wait_until_stable`: Screen stability detection (SSIM/UI tree fingerprinting).
- `detect_ui_elements_vision`: VLM-based UI detection for non-native apps.

**Advanced System Actions (Do Not Expose Initially):**

- `force_terminate(process_ref)`
- `manage_service(name, action)`
- `read_registry_key()` / `write_registry_key()`
- `intercept_network_traffic()`
- `low_level_keyboard_hooks` (e.g., raw key down/up events)
