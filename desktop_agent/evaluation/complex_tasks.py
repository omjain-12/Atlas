"""Higher-complexity desktop-agent evaluation scenarios.

These tasks are intentionally phrased as short user requests.  The expected
outcomes and constraints provide the oracle without prescribing every click.
They are kept separate from the built-in smoke suite so they can be run as a
harder follow-up benchmark.
"""

from .tasks import EvaluationTask

COMPLEX_EVALUATION_TASKS = (
    EvaluationTask(
        task_id="calculator-discount-total",
        category="multi-step-ui",
        objective=(
            "Open Windows Calculator and compute the final price of an 840 item "
            "after a 15 percent discount. Leave the complete calculation visible "
            "and report the result."
        ),
        expected_outcome=(
            "Calculator is active, the visible calculation represents "
            "840 - (840 × 15 ÷ 100), and the result is 714."
        ),
        constraints=("Do not use PowerShell or an external calculator.",),
        max_actions=32,
        max_time_seconds=180,
        max_replans=2,
    ),
    EvaluationTask(
        task_id="notepad-save-reopen-structured-note",
        category="multi-step-file-workflow",
        objective=(
            "Create a new Notepad document containing exactly these three lines:\n"
            "Atlas desktop review\n"
            "Status: ready\n"
            "Next step: verify\n"
            "Save it as C:\\Users\\Public\\Documents\\atlas_agent_review.txt, "
            "close it, reopen the saved file, and leave the reopened document visible."
        ),
        expected_outcome=(
            "The saved file exists at the requested path, the reopened Notepad "
            "document shows the exact three lines, and it is the active window."
        ),
        constraints=(
            "Use Notepad for editing; do not use PowerShell or direct file-writing tools.",
            "Do not modify any file other than the requested output file.",
        ),
        max_actions=48,
        max_time_seconds=240,
        max_replans=2,
    ),
    EvaluationTask(
        task_id="clock-timer-configure-without-starting",
        category="multi-step-ui",
        objective=(
            "Open Windows Clock, switch to Timers, configure a timer for 12 minutes "
            "and 30 seconds, and leave it ready without starting it."
        ),
        expected_outcome=(
            "Clock is active on the Timers view with a 12:30 timer visible and "
            "the timer is not running."
        ),
        constraints=("Do not start, save, or delete the timer.",),
        max_actions=40,
        max_time_seconds=240,
        max_replans=2,
    ),
    EvaluationTask(
        task_id="cross-document-copy-paste",
        category="cross-window-coordination",
        objective=(
            "Open Notepad and Calculator. In Notepad create the single line "
            "Atlas-314159-Desktop, copy it, create a second Notepad document, "
            "paste the line, append ' / verified', and leave the second document "
            "visible with the original document still available."
        ),
        expected_outcome=(
            "The active Notepad document contains exactly "
            "Atlas-314159-Desktop / verified; the original document still contains "
            "only Atlas-314159-Desktop, and Calculator remains open."
        ),
        constraints=(
            "Do not save either Notepad document.",
            "Do not replace the original line with the final text.",
        ),
        max_actions=44,
        max_time_seconds=240,
        max_replans=2,
    ),
    EvaluationTask(
        task_id="file-explorer-create-and-open-checklist",
        category="multi-application-workflow",
        objective=(
            "Using the desktop UI, create a folder named Atlas Agent Review in "
            "C:\\Users\\Public\\Documents, create checklist.txt inside it with "
            "one, two, and three on separate lines, then open the file from File "
            "Explorer and leave it visible in Notepad."
        ),
        expected_outcome=(
            "The requested folder and checklist.txt exist, the file contains exactly "
            "the three requested lines, and Notepad is active showing the file."
        ),
        constraints=(
            "Use File Explorer and Notepad for the workflow; do not use PowerShell "
            "or direct file-writing tools.",
            "Do not modify existing files outside the new folder.",
        ),
        max_actions=60,
        max_time_seconds=300,
        max_replans=2,
    ),
)


COMPLEX_TASKS_BY_ID = {task.task_id: task for task in COMPLEX_EVALUATION_TASKS}


__all__ = ["COMPLEX_EVALUATION_TASKS", "COMPLEX_TASKS_BY_ID"]
