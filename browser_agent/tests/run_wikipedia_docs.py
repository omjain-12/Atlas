import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from dotenv import load_dotenv
from browser_agent import BrowserAgent, BrowserTask, TaskBudget, BrowserSessionManager
from browser_agent.session import ATLAS_PROFILE_DIR, CHROME_EXECUTABLE_PATH


def main():
    load_dotenv()
    session = BrowserSessionManager(
        user_data_dir=str(ATLAS_PROFILE_DIR), executable_path=CHROME_EXECUTABLE_PATH
    )
    session.navigate("https://en.wikipedia.org/wiki/Main_Page", new_tab=True)
    task = BrowserTask(
        objective=(
            "Search Wikipedia for deep learning and read its article. Extract basic, simple notes "
            "covering what deep learning is, an introduction, and the main topics. "
            "Create one new Google Doc using https://doc.new and paste the notes into its body. "
            "Include the Wikipedia source URL. Title it Atlas - Deep Learning Notes. Leave it open."
        ),
        constraints=[
            "Create only one document. Do not change other existing documents."
        ],
        expected_outcome="A Google Doc containing verified deep-learning notes and its source, left open.",
        budget=TaskBudget(max_actions=35, max_time_seconds=600),
    )
    try:
        result = BrowserAgent.run(task, session_manager=session)
        output = Path("logs") / "wikipedia_docs_result.json"
        output.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        print(result.model_dump_json(indent=2))
    finally:
        session.stop()


if __name__ == "__main__":
    main()
