import sys
import os
import time
from pathlib import Path
from dotenv import load_dotenv

# Load variables from .env file
load_dotenv()

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from browser_agent.agent import BrowserAgent
from browser_agent.models import BrowserTask


def main():
    print("=======================================================")
    print("    AUTONOMOUS BROWSER AGENT TEST")
    print("=======================================================\n")

    if not os.environ.get("API_KEY"):
        print("ERROR: No API_KEY found.")
        print("Please make sure you have added your API_KEY to the .env file!")
        return

    # Setup file logging to capture all LLM thoughts and actions
    from loguru import logger
    os.makedirs("logs", exist_ok=True)
    log_file = os.path.join("logs", "browser_run_{time:YYYY-MM-DD_HH-mm-ss}.log")
    logger.add(log_file, level="DEBUG", format="{time:YYYY-MM-DD HH:mm:ss} | {level} | {message}")
    print(f"Logging all agent reasoning and actions to: {log_file}")

    print("Initializing Autonomous Browser Agent...")

    # Path to your actual Chrome User Data
    CHROME_USER_DATA = r"C:\Users\omjai\AppData\Local\Google\Chrome\User Data"

    # Start the browser session manager
    from browser_agent.session import BrowserSessionManager
    from tests.tests_browser_agent.evaluation_tasks import EVALUATION_TASKS

    session = BrowserSessionManager(
        headless=False, user_data_dir=CHROME_USER_DATA, profile_name="Nobody"
    )

    print("\nAvailable Evaluation Tasks:")
    for level, t in EVALUATION_TASKS.items():
        print(f"  [{level}] {t.objective[:80]}...")

    try:
        choice = int(input("\nEnter the level of the task you want to run (1-10): "))
        if choice not in EVALUATION_TASKS:
            print("Invalid choice. Exiting.")
            return
        task = EVALUATION_TASKS[choice]
    except ValueError:
        print("Invalid input. Exiting.")
        return

    print(f"\n>> GIVING TASK TO LLM:\n   {task.objective}\n")

    # Execute the autonomous loop!
    # The agent will observe the screen, ask the LLM, call tools, and repeat until done.
    result = BrowserAgent.run(task, session_manager=session)

    print("\n=======================================================")
    print("Task Complete!")
    print(f"Status: {result.status.value}")
    print(f"Summary: {result.summary}")
    if result.outcome.evidence:
        print(f"Evidence: {result.outcome.evidence}")
    if result.errors:
        print(f"Errors: {result.errors}")

    print("\nKeeping the browser open. Press Ctrl+C to close.")
    print("=======================================================\n")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nClosing script...")


if __name__ == "__main__":
    main()
