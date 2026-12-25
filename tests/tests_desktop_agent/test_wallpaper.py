import os
import sys
import unittest
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))
load_dotenv(PROJECT_ROOT / ".env")

from desktop_agent.agent import DesktopAgent
from desktop_agent.models import TaskBudget, TaskStatus


class TestDesktopAgentWallpaper(unittest.TestCase):
    """Live integration test that changes the Windows desktop wallpaper."""

    def test_change_desktop_wallpaper(self):
        self.assertTrue(
            os.environ.get("API_KEY"),
            "API_KEY is missing. Add API_KEY and BASE_URL to .env or environment.",
        )

        result = DesktopAgent.execute_task(
            objective=(
                "Find my existing wallpaper folder, which may be on the Downloads, "
                "choose a suitable image from it that differs from my current wallpaper, "
                "and set it as the Windows desktop background. Verify the change and "
                "report the selected image's full path."
            ),
            expected_outcome=(
                "Windows uses the selected local image as the desktop wallpaper, "
                "the change is verified, and the final answer identifies the source "
                "folder and image path."
            ),
            instructions=[],
            constraints=[
                "Use existing local images. Do not download images or install software.",
                "Preserve source files and unsaved documents. Do not change the lock "
                "screen, theme or unrelated personalization settings.",
            ],
            budget=TaskBudget(max_actions=20, max_time_seconds=120),
        )

        print(f"Task ID: {result.task_id}")
        print(f"Status: {result.status.value}")
        print(f"Summary: {result.summary}")
        print(f"Objective achieved: {result.outcome.objective_achieved}")
        print(f"Evidence: {result.outcome.evidence}")
        print(f"Unmet conditions: {result.outcome.unmet_conditions}")
        print(f"Total actions: {result.execution_metadata.total_actions}")
        print(f"Total time (s): {result.execution_metadata.total_time_seconds:.2f}")
        print(f"Replans: {result.execution_metadata.replans}")
        print(f"Trace path: {result.execution_metadata.trace_path}")
        if result.errors:
            print(f"Errors: {result.errors}")

        self.assertEqual(result.status, TaskStatus.COMPLETED)
        self.assertTrue(result.outcome.objective_achieved)


if __name__ == "__main__":
    unittest.main()
