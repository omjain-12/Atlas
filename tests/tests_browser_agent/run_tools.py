import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from browser_agent.session import BrowserSessionManager
from browser_agent.tools.registry import BrowserToolRegistry
from browser_agent.models import ToolCall
import time


def main():
    print("Starting BrowserSessionManager with your persistent Chrome profile...")

    # Path to your actual Chrome User Data
    CHROME_USER_DATA = r"C:\Users\omjai\AppData\Local\Google\Chrome\User Data"

    # Change "Profile 1" to whichever profile you want to use (e.g. "Default", "Profile 1", "Profile 2")
    PROFILE_NAME = "Default"

    session = BrowserSessionManager(
        headless=False, user_data_dir=CHROME_USER_DATA, profile_name=PROFILE_NAME
    )
    registry = BrowserToolRegistry(session)

    print("Browser session and registry initialized!")
    print("Navigating to example.com...")
    session.navigate("https://example.com")
    print(f"Page title: {session.get_active_page().title()}")
    time.sleep(10)
    session.stop()
    print("Done.")


if __name__ == "__main__":
    main()
