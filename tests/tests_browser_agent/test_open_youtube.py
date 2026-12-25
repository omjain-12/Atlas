import os
import sys
from dotenv import load_dotenv

load_dotenv()

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))
from browser_agent.agent import BrowserAgent
from browser_agent.models import BrowserTask
from browser_agent.session import (
    ATLAS_PROFILE_DIR,
    CHROME_EXECUTABLE_PATH,
    BrowserSessionManager,
)


def main():
    session = BrowserSessionManager(
        headless=False,
        user_data_dir=str(ATLAS_PROFILE_DIR),
        profile_name="Default",
        executable_path=CHROME_EXECUTABLE_PATH,
    )
    task = BrowserTask(
        objective=r"I want you to extract some information about deep learning, some basic information - What is deep learning? - Introduction to deep learning - What are the topics in deep learning? Very basic and simple information through Wikipedia. You need to open the Wikipedia page, search for deep learning, and extract the important content. Then create a doc.new (google new doc) and just paste the extracted notes into there. Leave it open",
        expected_outcome="extracted deeplearning notes",
    )

    result = BrowserAgent.run(task, session_manager=session)
    print(f"Status: {result.status.value}")
    print(f"Summary: {result.summary}")


if __name__ == "__main__":
    main()
