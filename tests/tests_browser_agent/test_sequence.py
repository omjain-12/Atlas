import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from browser_agent.session import BrowserSessionManager
from browser_agent.tools.registry import BrowserToolRegistry
from browser_agent.models import ToolCall

def execute_tool(registry, tool_name, args):
    """Helper to execute a tool and print the result."""
    print(f"\n>> Executing Tool: {tool_name} {args}")
    result = registry.execute(ToolCall(tool_name=tool_name, arguments=args))
    if result.success:
        print(f"   Success! Output: {result.output}")
    else:
        print(f"   Failed! Error: {result.error.message}")
    return result

def main():
    print("Starting BrowserSessionManager with your persistent Chrome profile...")
    
    CHROME_USER_DATA = r"C:\Users\omjai\AppData\Local\Google\Chrome\User Data"
    PROFILE_NAME = "Default"

    # Start the session
    session = BrowserSessionManager(
        headless=False, 
        user_data_dir=CHROME_USER_DATA, 
        profile_name=PROFILE_NAME
    )
    registry = BrowserToolRegistry(session)

    try:
        # Step 1: Open YouTube in a new tab
        execute_tool(registry, "navigate", {"url": "https://www.youtube.com", "new_tab": True})
        time.sleep(3)

        # Step 2: Play some song by searching for it
        print("\n>> Automating YouTube Search...")
        page = session.get_active_page()
        
        # Wait for search box to appear and type the song
        search_box = page.get_by_placeholder("Search").first
        search_box.wait_for(state="visible", timeout=15000)
        search_box.fill("lofi hip hop radio beats to relax/study to")
        time.sleep(1)
        page.keyboard.press("Enter")
        
        time.sleep(4)
        
        # Click the first video in the search results
        print("\n>> Clicking the first video...")
        first_video = page.locator('a#video-title').first
        first_video.wait_for(state="visible", timeout=15000)
        first_video.click()
        
        # Listen for 8 seconds
        print("\n>> Playing song for 8 seconds...")
        time.sleep(8)
        
        # Step 3: Skip that song to the next song
        print("\n>> Skipping to the next song...")
        # Hover over the player to reveal controls, then click Next
        player = page.locator('#movie_player')
        player.hover()
        time.sleep(1)
        
        next_button = page.locator('.ytp-next-button')
        next_button.click()
        
        # Listen to next song for 5 seconds
        print("\n>> Playing next song for 5 seconds...")
        time.sleep(5)
        
        # Step 4: Close YouTube tab
        execute_tool(registry, "close_tab", {})
        time.sleep(2)
        
        # Step 5: Open LinkedIn in a new tab
        execute_tool(registry, "navigate", {"url": "https://www.linkedin.com", "new_tab": True})
        time.sleep(4)
        
        # Step 6: Close LinkedIn
        execute_tool(registry, "close_tab", {})
        time.sleep(2)
        
    except Exception as e:
        print(f"\nAn error occurred during the sequence:")
        traceback.print_exc()

    print("\n=======================================================")
    print("Task Sequence Complete!")
    print("The browser is left open intentionally.")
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
