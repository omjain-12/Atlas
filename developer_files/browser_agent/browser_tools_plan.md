# Browser Agent Tools Plan

Based on the multi-agent architecture (Main, Browser, Desktop) and an analysis of the `browser-use` implementation, here is the finalized decision matrix and structured plan for the tools the Browser Agent will have.

## Tool Decisions

| Tool                      | Decision                           |
| :------------------------ | :--------------------------------- |
| `observe()`               | **ADD** — fundamental              |
| `get_page_info()`         | **ADD** — useful cheap observation |
| `navigate()`              | **KEEP**                           |
| `search()`                | **KEEP**, convenience              |
| `go_back()`               | **KEEP**                           |
| `go_forward()`            | **KEEP**                           |
| `refresh()`               | **KEEP**                           |
| `wait()`                  | **KEEP**                           |
| `click()`                 | **KEEP**                           |
| `input()`                 | **KEEP**                           |
| `send_keys()`             | **KEEP**                           |
| `scroll()`                | **KEEP**                           |
| `hover()`                 | **KEEP**, lower priority           |
| `select_dropdown()`       | **KEEP**                           |
| `upload_file()`           | **KEEP**                           |
| `search_page()`           | **KEEP**                           |
| `find_elements()`         | **KEEP**, advanced inspection      |
| `get_dropdown_options()`  | **KEEP**                           |
| `extract_data()`          | **KEEP**, LLM-backed               |
| `evaluate_javascript()`   | **KEEP**, escape hatch             |
| `list_tabs()`             | **ADD**                            |
| `switch_tab()`            | **KEEP**                           |
| `close_tab()`             | **KEEP**                           |
| `write/read/replace_file` | **REMOVE**                         |
| `save_as_pdf()`           | **OMIT** initially                 |
| `raw CDP`                 | **Internal only** initially        |
| Tool                      | Decision                           |
| :---                      | :---                               |
| `observe()`               | **ADD** — fundamental              |
| `get_page_info()`         | **ADD** — useful cheap observation |
| `navigate()`              | **KEEP**                           |
| `search()`                | **KEEP**, convenience              |
| `go_back()`               | **KEEP**                           |
| `go_forward()`            | **KEEP**                           |
| `refresh()`               | **KEEP**                           |
| `wait()`                  | **KEEP**                           |
| `click()`                 | **KEEP**                           |
| `input()`                 | **KEEP**                           |
| `send_keys()`             | **KEEP**                           |
| `scroll()`                | **KEEP**                           |
| `hover()`                 | **KEEP**, lower priority           |
| `select_dropdown()`       | **KEEP**                           |
| `upload_file()`           | **KEEP**                           |
| `search_page()`           | **KEEP**                           |
| `find_elements()`         | **KEEP**, advanced inspection      |
| `get_dropdown_options()`  | **KEEP**                           |
| `extract_data()`          | **KEEP**, LLM-backed               |
| `evaluate_javascript()`   | **KEEP**, escape hatch             |
| `list_tabs()`             | **ADD**                            |
| `switch_tab()`            | **KEEP**                           |
| `close_tab()`             | **KEEP**                           |
| `write/read/replace_file` | **REMOVE**                         |
| `save_as_pdf()`           | **OMIT** initially                 |
| `raw CDP`                 | **Internal only** initially        |

---

## Planned API Signatures

## Browser Context Management

To ensure the Browser Agent has the correct context of the current running tab and other major tabs, the system will maintain a `BrowserSession` (wrapper over Playwright/CDP).

### How Context is Maintained:

1.  **State Snapshotting (`observe`)**: After every action, the agent automatically receives a state snapshot of the active tab. This snapshot includes:
    - `url`: The current active URL.
    - `title`: The current page title.
    - `dom_elements`: A filtered accessibility tree containing only interactive or visible text elements. Each element is assigned a unique `element_ref` (an integer index like `[1]`, `[2]`).
    - This ensures the agent can safely interact with elements using `click(element_ref)` without dealing with raw CSS selectors that might be brittle.
2.  **Tab Tracking**: The underlying session tracks all open pages (`context.pages()` in Playwright).
    - We maintain an internal map of `tab_id` to actual CDP `target_id` or Playwright `Page` objects.
    - When the agent calls `list_tabs()`, it receives a high-level summary of all tabs (IDs, URLs, Titles) without downloading the DOM for inactive tabs.
3.  **Active Tab Pointer**: The agent's actions (clicks, evaluations, observations) always apply to the currently _focused_ tab pointer. Calling `switch_tab(tab_id)` simply updates this pointer and brings that page to the front, instantly changing the context returned by the next `observe()` call.

---

## Specifications & Pseudocode

### Core

- `observe()`
- `navigate(url, new_tab?)`
- `go_back()`
- `go_forward()`
- `refresh()`
- `wait(...)`
  **`observe()`**

* **Spec**: Returns the full state of the active browser tab, including a mapped DOM representation.
* **Pseudocode**:
  ```python
  def observe(self):
      page = get_active_page()
      title, url = page.title(), page.url()
      dom_tree = extract_interactive_dom(page) # JS script that extracts buttons, inputs, links, text
      element_map = build_indexed_map(dom_tree) # Assigns [1], [2], [3] to elements
      self.current_element_map = element_map
      return format_observation(title, url, dom_tree)
  ```

**`get_page_info()`**

- **Spec**: Returns lightweight metadata about the page without pulling the full DOM (good for checking if a navigation finished).
- **Pseudocode**:
  ```python
  def get_page_info(self):
      page = get_active_page()
      return {"url": page.url(), "title": page.title(), "ready_state": page.evaluate("document.readyState")}
  ```

**`navigate(url, new_tab=False)`**

- **Spec**: Navigates the browser to a URL. Optionally opens it in a new tab.
- **Pseudocode**:
  ```python
  def navigate(self, url, new_tab=False):
      if new_tab:
          page = browser_context.new_page()
          self.set_active_page(page)
      else:
          page = get_active_page()

      page.goto(url, wait_until="domcontentloaded")
      return {"status": "success", "url": url}
  ```

**`go_back()` / `go_forward()` / `refresh()`**

- **Spec**: Standard browser history controls.
- **Pseudocode**:
  ```python
  def go_back(self):
      get_active_page().go_back()
  ```

**`wait(seconds)`**

- **Spec**: Pauses the agent to wait for animations or network requests to settle.
- **Pseudocode**:
  ```python
  async def wait(self, seconds):
      await asyncio.sleep(min(seconds, 30)) # Cap at 30s for safety
  ```

### Interaction

- `click(element_ref)`
- `input(element_ref, text, clear?)`
- `send_keys(keys)`
- `scroll(direction, amount, element_ref?)`
- `hover(element_ref)`
- `select_dropdown(element_ref, option)`
- `upload_file(element_ref, path)`
  **`click(element_ref)`**

* **Spec**: Clicks an interactive element identified by its reference index.
* **Pseudocode**:
  ```python
  def click(self, element_ref):
      element = self.current_element_map.get(element_ref)
      if not element: raise Error("Invalid element reference")

      # Prefer CDP coordinate click or Playwright bounding box click
      x, y = element.center_x, element.center_y
      get_active_page().mouse.click(x, y)

      # Check if click opened a new tab implicitly
      handle_implicit_new_tabs()
  ```

**`input(element_ref, text, clear=True)`**

- **Spec**: Types text into a specific input field.
- **Pseudocode**:
  ```python
  def input(self, element_ref, text, clear=True):
      element = self.current_element_map.get(element_ref)
      node = get_playwright_locator(element)

      if clear:
          node.fill("") # Clears existing text
      node.type(text, delay=50) # Human-like typing delay

      if element.is_combobox:
          await asyncio.sleep(0.5) # Wait for autocomplete JS dropdowns to appear
  ```

**`send_keys(keys)`**

- **Spec**: Dispatches a raw keyboard event (e.g. `Enter`, `Escape`, `Tab`, or `Control+A`).
- **Pseudocode**:
  ```python
  def send_keys(self, keys):
      get_active_page().keyboard.press(keys)
  ```

**`scroll(direction, amount, element_ref=None)`**

- **Spec**: Scrolls the window, or a specific scrollable element, up or down.
- **Pseudocode**:
  ```python
  def scroll(self, direction, amount, element_ref=None):
      pixels = calculate_pixels(amount) # Convert '1 page' to 1000px
      if direction == "up": pixels = -pixels

      if element_ref:
          element = self.current_element_map.get(element_ref)
          get_active_page().evaluate(f"el => el.scrollBy(0, {pixels})", element)
      else:
          get_active_page().evaluate(f"window.scrollBy(0, {pixels})")
  ```

**`hover(element_ref)`**

- **Spec**: Moves the mouse cursor over an element to trigger CSS hovers or JS tooltips.
- **Pseudocode**:
  ```python
  def hover(self, element_ref):
      element = self.current_element_map.get(element_ref)
      get_active_page().mouse.move(element.center_x, element.center_y)
  ```

**`select_dropdown(element_ref, option_text)`**

- **Spec**: Selects a specific string option from a native HTML `<select>` element.
- **Pseudocode**:
  ```python
  def select_dropdown(self, element_ref, option_text):
      element = self.current_element_map.get(element_ref)
      locator = get_playwright_locator(element)
      locator.select_option(label=option_text)
  ```

**`upload_file(element_ref, path)`**

- **Spec**: Attaches a local file to an `<input type="file">`.
- **Pseudocode**:
  ```python
  def upload_file(self, element_ref, path):
      verify_path_is_safe(path)
      element = self.current_element_map.get(element_ref)
      locator = get_playwright_locator(element)
      locator.set_input_files(path)
  ```

### Tabs

- `list_tabs()`
- `switch_tab(tab_id)`
- `close_tab(tab_id)`
  **`list_tabs()`**

* **Spec**: Returns a summary of all open tabs.
* **Pseudocode**:
  ```python
  def list_tabs(self):
      tabs = []
      for index, page in enumerate(browser_context.pages()):
          tabs.append({"tab_id": index, "title": page.title(), "url": page.url()})
      return tabs
  ```

**`switch_tab(tab_id)`**

- **Spec**: Brings a specific tab to the foreground.
- **Pseudocode**:
  ```python
  def switch_tab(self, tab_id):
      target_page = browser_context.pages()[tab_id]
      target_page.bring_to_front()
      self.set_active_page(target_page)
  ```

**`close_tab(tab_id)`**

- **Spec**: Closes a specific tab.
- **Pseudocode**:
  ```python
  def close_tab(self, tab_id):
      target_page = browser_context.pages()[tab_id]
      target_page.close()
      # If we closed the active tab, fallback to the last active tab
      if target_page == get_active_page():
          self.set_active_page(browser_context.pages()[-1])
  ```

### Inspection / Extraction

- `search_page(pattern)`
- `find_elements(selector, attributes?)`
- `get_dropdown_options(element_ref)`
- `extract_data(query, schema)`
  **`search_page(pattern)`**

* **Spec**: Fast text search on the page returning matches and surrounding text. Zero LLM cost.
* **Pseudocode**:
  ```python
  def search_page(self, pattern):
      js_script = build_tree_walker_search_script(pattern)
      matches = get_active_page().evaluate(js_script)
      return format_matches_with_context(matches)
  ```

**`find_elements(selector, attributes=["href", "src"])`**

- **Spec**: Evaluates a CSS selector and returns data about matching elements.
- **Pseudocode**:
  ```python
  def find_elements(self, selector, attributes):
      js_script = build_query_selector_script(selector, attributes)
      elements = get_active_page().evaluate(js_script)
      return format_element_data(elements)
  ```

**`get_dropdown_options(element_ref)`**

- **Spec**: Returns all `<option>` values for a select element.
- **Pseudocode**:
  ```python
  def get_dropdown_options(self, element_ref):
      element = self.current_element_map.get(element_ref)
      return get_active_page().evaluate("el => Array.from(el.options).map(o => o.text)", element)
  ```

**`extract_data(query, schema)`**

- **Spec**: Uses an LLM to extract structured data from the page markdown based on a JSON schema.
- **Pseudocode**:
  ```python
  async def extract_data(self, query, schema):
      markdown_content = extract_clean_markdown(get_active_page())
      chunks = chunk_markdown(markdown_content)

      # Call secondary LLM with schema
      result = await secondary_llm.invoke(
          prompt=f"Extract data matching {schema} for query '{query}' from: {chunks[0]}",
          response_format="json"
      )
      return result
  ```

### Advanced Escape Hatches

- `evaluate_javascript(code)`
  **`evaluate_javascript(code)`**

* **Spec**: Executes arbitrary JS in the browser context.
* **Pseudocode**:
  ```python
  def evaluate_javascript(self, code):
      # Sanitize code (fix quotes, wrap in IIFE)
      safe_code = f"(function() {{ try {{ {sanitize_quotes(code)} }} catch(e) {{ return 'Error: ' + e.message; }} }})();"
      result = get_active_page().evaluate(safe_code)

      # Serialize result safely, truncating if it's too large
      return truncate(json.dumps(result), max_length=10000)
  ```
