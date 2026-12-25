import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT_DIR))

from browser_agent import BrowserAgent, BrowserSessionManager, BrowserTask, TaskBudget
from browser_agent.session import ATLAS_PROFILE_DIR, CHROME_EXECUTABLE_PATH


def main():
    load_dotenv(ROOT_DIR / ".env")

    session = BrowserSessionManager(
        headless=False,
        user_data_dir=str(ATLAS_PROFILE_DIR),
        profile_name="Default",
        executable_path=CHROME_EXECUTABLE_PATH,
    )

    task = BrowserTask(
        objective=(
            "Use web searches and Wikipedia to research and gather the full chronological "
            "timeline of AI development from the 1950s (very basic machine learning and early AI "
            "foundations) all the way through symbolic AI, expert systems, neural networks and "
            "backpropagation, statistical ML, deep learning, transformers, and large language models "
            "up to the most modern agentic AI systems (tool-using, reasoning, coding, computer-use, "
            "and multi-agent systems). For each milestone, gather the date/year and a clear "
            "description of what happened. Then create one new Google Sheet using https://sheets.new, "
            "title it 'Atlas - AI Development Timeline (1950-Present)', set row 1 column headers to "
            "'date/year' (Column A) and 'happened' (Column B), enter the chronological timeline "
            "entries into the sheet, verify the content is saved in the sheet, and leave it open."
        ),
        instructions=[
            "Research using Wikipedia (e.g., Timeline of artificial intelligence, History of artificial intelligence, Machine learning) and web search for recent agentic AI milestones.",
            "Include major eras chronologically from 1950 (e.g., Turing Test, early checkers/learning programs, Perceptron, Dartmouth Workshop) through modern agentic AI systems (2023-2026).",
            "Open https://sheets.new to create a single new Google Sheet.",
            "Use column A header 'date/year' and column B header 'happened', with one milestone per row.",
            "Leave the Google Sheet tab open after verifying its saved contents.",
        ],
        constraints=[
            "Create only one new Google Sheet. Do not modify any other existing spreadsheets.",
            "Ensure all entries are ordered chronologically from 1950 to modern agentic AI systems.",
        ],
        expected_outcome=(
            "A newly created Google Sheet left open with columns 'date/year' and 'happened' "
            "containing a verified, chronological timeline of AI development from 1950 basic ML "
            "to modern agentic AI systems gathered from Wikipedia and web searches."
        ),
        budget=TaskBudget(
            max_actions=150,
            max_time_seconds=1200,
            max_consecutive_failures=6,
            max_replans=3,
        ),
    )

    try:
        result = BrowserAgent.run(task, session_manager=session)
        logs_dir = ROOT_DIR / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        output_path = logs_dir / "ai_timeline_sheet_result.json"
        output_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")

        print(f"Status: {result.status.value}")
        print(f"Summary: {result.summary}")
        print(f"Result saved to: {output_path}")
    finally:
        session.stop()


if __name__ == "__main__":
    main()
