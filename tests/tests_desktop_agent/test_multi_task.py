import os
import sys
import unittest
from pathlib import Path

from dotenv import load_dotenv

# Support both `python -m tests.tests_desktop_agent.test_multi_task` and direct execution.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))
load_dotenv(PROJECT_ROOT / ".env")

from desktop_agent.agent import DesktopAgent
from desktop_agent.models import TaskBudget, TaskStatus


class TestDesktopAgentMultiTask(unittest.TestCase):
    """Live integration test asking the desktop agent to complete multiple tasks in one go."""

    def test_system_controls_in_one_go(self):
        self.assertTrue(
            os.environ.get("API_KEY"),
            "API_KEY is missing. Add API_KEY and BASE_URL to .env or environment.",
        )

        result = DesktopAgent.execute_task(
            objective=(
                r"I want you to create a frontend or backend kind of thing, very easy, maybe streamlined, with minimal code. What I actually want is: in my frontend, I want a prompt thing, and when I hit Enter, that prompt should go to `DesktopAgent.execute_task`, and it should execute the task by `DesktopAgent`. In the frontend, just revert back the terminal things. Whatever the output terminals give, that is it. Just a very quick and very easy frontend. No complexities in code as well as in frontend. Project folder = C:\d\Codes\Atlas"
                ""
            ),
            expected_outcome=(""),
            # Shared efficiency, preservation and evidence rules apply automatically.
            # Add only requirements specific to this task here.
            instructions=[],
            constraints=[],
            budget=TaskBudget(max_actions=45, max_time_seconds=300),
        )

        print(f"Task ID: {result.task_id}")
        print(f"Status: {result.status.value}")
        print(f"Summary: {result.summary}")
        print(f"Answer: {result.answer}")
        print(f"Objective achieved: {result.outcome.objective_achieved}")
        print(f"Evidence: {result.outcome.evidence}")
        print(f"Unmet conditions: {result.outcome.unmet_conditions}")
        print(f"Total actions: {result.execution_metadata.total_actions}")
        print(f"LLM calls: {result.execution_metadata.llm_calls}")
        print(f"Total time (s): {result.execution_metadata.total_time_seconds:.2f}")
        print(f"Replans: {result.execution_metadata.replans}")
        print(f"Trace path: {result.execution_metadata.trace_path}")
        if result.execution_metadata.trace_html_path:
            print(f"Trace HTML path: {result.execution_metadata.trace_html_path}")
        if result.errors:
            print(f"Errors: {result.errors}")

        self.assertEqual(result.status, TaskStatus.COMPLETED)
        self.assertTrue(result.outcome.objective_achieved)


if __name__ == "__main__":
    unittest.main()
