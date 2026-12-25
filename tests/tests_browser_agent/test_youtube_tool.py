import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from browser_agent.session import BrowserSessionManager
from browser_agent.tools.registry import BrowserToolRegistry
from browser_agent.models import ToolCall

def main():
    print("Starting BrowserSessionManager with your persistent Chrome profile...")
    
    # Path to your actual Chrome User Data
    CHROME_USER_DATA = r"C:\Users\omjai\AppData\Local\Google\Chrome\User Data"
    PROFILE_NAME = "Default"

    # Start the session
    session = BrowserSessionManager(
        headless=False, 
        user_data_dir=CHROME_USER_DATA, 
        profile_name=PROFILE_NAME
    )
    registry = BrowserToolRegistry(session)

    print("Browser session initialized!")
    print("Executing tool call to open YouTube in a new tab...")
    
    # Create the ToolCall exactly as the LLM would generate it
    youtube_tool_call = ToolCall(
        tool_name="navigate",
        arguments={
            "url": "https://www.youtube.com",
            "new_tab": True
        }
    )
    
    # Execute the tool via the registry
    result = registry.execute(youtube_tool_call)
    
    print(f"Tool execution success: {result.success}")
    if result.output:
        print(f"Output: {result.output}")
    if result.error:
        print(f"Error: {result.error.message}")

    print("\n=======================================================")
    print("Done! The browser is left open intentionally.")
    print("Playwright will auto-close the browser if this script ends.")
    print("Press Ctrl+C in your terminal to stop the script and close Chrome.")
    print("=======================================================\n")
    
    # Keep the python process alive so Chrome stays open
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nClosing script...")

if __name__ == "__main__":
    main()
