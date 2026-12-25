from browser_agent.models import BrowserTask

"""
Evaluation Tasks for Autonomous Browser Agent

These 10 tasks are ordered by increasing difficulty to test the LLM's ability 
to plan, interact with the DOM, wait for dynamic content, reason across multiple steps, 
and handle edge cases (like popups or logic-based conditions).
"""

EVALUATION_TASKS = {
    1: BrowserTask(
        objective="Go to example.com and extract the exact text of the main heading (h1).",
        expected_outcome="The agent should successfully navigate to example.com and return 'Example Domain'."
    ),
    
    2: BrowserTask(
        objective="Go to Wikipedia.org, search for 'Artificial Intelligence', click on the correct article, and extract the first sentence of the main text.",
        expected_outcome="The agent should demonstrate basic search box interaction, clicking a search result, and reading paragraph text."
    ),
    
    3: BrowserTask(
        objective="Go to https://demo.playwright.dev/todomvc/. Add exactly 3 items to the to-do list: 'Buy milk', 'Call mom', and 'Read a book'. Then, mark 'Buy milk' as completed.",
        expected_outcome="The agent should be able to type into inputs, hit Enter or submit, and interact with dynamic checkboxes."
    ),
    
    4: BrowserTask(
        objective="Go to Hacker News (news.ycombinator.com). Find the titles and URLs of the top 3 articles currently on the front page.",
        expected_outcome="The agent should demonstrate the ability to parse lists/tables and correlate titles with their respective links."
    ),
    
    5: BrowserTask(
        objective="Open YouTube, search for 'Lofi girl', click on the live stream. Wait for any ads to finish completely, then set the video quality to 1080p.",
        expected_outcome="The agent must show patience (waiting for ads), interaction with media player controls, and navigating nested settings menus."
    ),
    
    6: BrowserTask(
        objective="Search Google for the current CEO of Microsoft. Then, go to Wikipedia, find their article, and find out what year they were born. Output the CEO's name and their birth year.",
        expected_outcome="The agent must perform cross-referencing research, carrying context (the CEO's name) from one site to another."
    ),
    
    7: BrowserTask(
        objective="Go to ebay.com, search for 'Wireless Mouse', filter the results to only show 'New' condition, click on the second product in the search results, and extract its exact price.",
        expected_outcome="The agent must handle complex UI elements like filters, dropdowns, and target specific items in a grid layout."
    ),
    
    8: BrowserTask(
        objective="Go to a popular flight or hotel booking site (like expedia.com). Search for a hotel in 'Tokyo' for next weekend for 2 adults. Dismiss any popups or cookie banners that appear. Extract the name of the top recommended hotel.",
        expected_outcome="Tests the agent's ability to handle highly dynamic date-pickers, autocomplete dropdowns, and unpredictable modal popups."
    ),
    
    9: BrowserTask(
        objective="Go to CoinMarketCap.com. Extract the current price, 24h change percentage, and market cap of Bitcoin, Ethereum, and Solana. Return the data as a clean JSON object.",
        expected_outcome="Tests the agent's ability to scrape, aggregate, and strictly format structured data from a dense data dashboard."
    ),
    
    10: BrowserTask(
        objective="Look up the current weather in New York on weather.com. Based on the temperature, go to an online clothing store like hm.com and search for appropriate clothing (e.g., a winter coat if below 50F, or a t-shirt if above 70F). Add the first item you find to the shopping cart.",
        expected_outcome="Tests deep reasoning, conditional logic based on real-time external data, and a complex multi-step e-commerce checkout flow."
    )
}

if __name__ == "__main__":
    print("Available Evaluation Tasks:")
    for level, task in EVALUATION_TASKS.items():
        print(f"\n[Level {level}]")
        print(f"Objective: {task.objective}")
        print(f"Expected : {task.expected_outcome}")

