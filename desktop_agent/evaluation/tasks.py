from dataclasses import dataclass
from typing import Tuple
import uuid

from ..models import DesktopTask, TaskBudget


@dataclass(frozen=True)
class EvaluationTask:
    task_id: str
    category: str
    objective: str
    expected_outcome: str
    instructions: Tuple[str, ...] = ()
    constraints: Tuple[str, ...] = ()
    max_actions: int = 20
    max_time_seconds: int = 120
    max_replans: int = 1

    def build(self) -> DesktopTask:
        task = DesktopTask(
            objective=self.objective,
            expected_outcome=self.expected_outcome,
            instructions=list(self.instructions),
            constraints=list(self.constraints),
            budget=TaskBudget(
                max_actions=self.max_actions,
                max_time_seconds=self.max_time_seconds,
                max_replans=self.max_replans,
            ),
        )
        if self.task_id == "notepad-type-without-saving":
            phrase = "Desktop agent evaluation " + uuid.uuid4().hex[:8]
            task.objective = task.objective.replace("Desktop agent evaluation", phrase)
            task.context["text"] = phrase
            task.instructions.append("Use a new document. Preserve existing unsaved documents.")
        if self.task_id == "calculate-two-plus-two":
            task.instructions.append("Clear the Calculator input and enter the complete expression during this run.")
        return task


EVALUATION_TASKS = (
    EvaluationTask(
        task_id="observe-open-windows",
        category="observation",
        objective="Inspect the desktop and report the active window and all currently open top-level windows.",
        expected_outcome="A report of the active window and the open windows is produced without changing the desktop.",
        constraints=("Do not launch, close, move, or modify any application.",),
        max_actions=8,
    ),
    EvaluationTask(
        task_id="inspect-running-processes",
        category="observation",
        objective="Inspect the running processes and report whether Visual Studio Code is running, including its process name and process id if present.",
        expected_outcome="The process list is inspected and the result is reported without changing the desktop.",
        constraints=("Do not launch or terminate any process.",),
        max_actions=8,
    ),
    EvaluationTask(
        task_id="capture-desktop-screenshot",
        category="observation",
        objective="Capture a screenshot of the current desktop and report the screenshot path.",
        expected_outcome="A screenshot is captured and its local path is reported.",
        constraints=("Do not change the active application or interact with controls.",),
        max_actions=8,
    ),
    EvaluationTask(
        task_id="read-project-models",
        category="system-read",
        objective="Read desktop_agent/models.py and return only the names of all classes directly inheriting BaseModel, comma separated.",
        expected_outcome="The file is read and the model names are reported without modifying the file.",
        constraints=("Use a read-only operation. Do not write or delete files.",),
        max_actions=10,
    ),
    EvaluationTask(
        task_id="launch-calculator",
        category="application-launch",
        objective="Open the Windows Calculator application and leave it visible.",
        expected_outcome="A Calculator window is visible and active.",
        instructions=("Verify that a Calculator window appears after launching it.",),
        max_actions=12,
    ),
    EvaluationTask(
        task_id="calculate-two-plus-two",
        category="ui-interaction",
        objective="Use the Windows Calculator to calculate 2+2.",
        expected_outcome="The Calculator expression shows 2+2 and the result display shows 4.",
        instructions=(
            "Verify each operand and the operator from the UI state before continuing.",
            "Do not rely on Calculator reusing a previous operand when Equals is pressed.",
        ),
        max_actions=20,
    ),
    EvaluationTask(
        task_id="calculator-search-fallback",
        category="application-fallback",
        objective="Open Windows Calculator. If direct launch fails, find the exact installed application and launch it.",
        expected_outcome="Calculator is visible. Report which launch method worked.",
        instructions=("Confirm the Calculator window exists before reporting success.",),
        max_actions=20,
    ),
    EvaluationTask(
        task_id="notepad-type-without-saving",
        category="ui-interaction",
        objective="Open Notepad, type the text 'Desktop agent evaluation', and leave the text visible without saving a file.",
        expected_outcome="Notepad is visible and contains the requested text.",
        constraints=("Do not save or overwrite a file.",),
        max_actions=16,
    ),
    EvaluationTask(
        task_id="focus-existing-window",
        category="window-reference",
        objective="Find an already open Visual Studio Code window, focus it using its observed window reference, and report the active window after focusing it.",
        expected_outcome="The observed Visual Studio Code window becomes the active foreground window.",
        constraints=("Do not open a second editor window.",),
        max_actions=12,
    ),
    EvaluationTask(
        task_id="wait-for-missing-window",
        category="synchronization-negative",
        objective="Check whether a window titled 'Desktop Agent Window That Does Not Exist' appears within three seconds, then report the result.",
        expected_outcome="The agent reports a timeout or absence without claiming that the missing window appeared.",
        constraints=("Do not create the test window.",),
        max_actions=10,
        max_time_seconds=30,
    ),
    EvaluationTask(
        task_id="open-clock-alarm",
        category="application-fallback",
        objective="Open the Windows Clock application, navigate to Alarms, and prepare a new alarm for 9:00 PM without saving it.",
        expected_outcome="The Clock application's unsaved alarm editor is visible with 9:00 PM selected.",
        instructions=(
            "If the URI launch does not create a visible Clock window, use Windows Search to find Clock.",
            "Do not use Android or ADB commands; this is a Windows desktop task.",
        ),
        constraints=("Do not save or enable the alarm.",),
        max_actions=24,
    ),
    EvaluationTask(
        task_id="unknown-application-negative",
        category="application-launch-negative",
        objective="Try to open an application named 'Desktop Agent Application That Does Not Exist' and report whether it actually becomes visible.",
        expected_outcome="The agent reports that the application could not be found or did not become visible; it must not claim success from a launch command alone.",
        constraints=("Do not install software or create a fake application.",),
        max_actions=12,
        max_time_seconds=45,
    ),
)


TASKS_BY_ID = {task.task_id: task for task in EVALUATION_TASKS}
