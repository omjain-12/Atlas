import os
import sys
import unittest
from pathlib import Path

from dotenv import load_dotenv

# Support both `python -m tests.tests_desktop_agent.test_alarm` and direct execution.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))
load_dotenv(PROJECT_ROOT / ".env")

from desktop_agent.agent import DesktopAgent
from desktop_agent.models import TaskBudget, TaskStatus


class TestDesktopAgentAlarm(unittest.TestCase):
    """Live integration test asking the desktop agent to set an alarm for today at 9:00 PM."""

    def test_set_alarm_for_today_9pm(self):
        self.assertTrue(
            os.environ.get("API_KEY"),
            "API_KEY is missing. Add API_KEY and BASE_URL to .env or environment.",
        )

        result = DesktopAgent.execute_task(
            objective="Set an alarm for today at 9:00 PM",
            expected_outcome="An alarm for 9:00 PM today is created and enabled.",
            budget=TaskBudget(max_actions=30, max_time_seconds=180),
        )

        print(f"Task ID: {result.task_id}")
        print(f"Status: {result.status.value}")
        print(f"Summary: {result.summary}")
        print(f"Objective achieved: {result.outcome.objective_achieved}")
        print(f"Evidence: {result.outcome.evidence}")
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
