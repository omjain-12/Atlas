import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from browser_agent import BrowserSessionManager, BrowserTask
from browser_agent.session import ATLAS_PROFILE_DIR, CHROME_EXECUTABLE_PATH
from browser_agent.observation import BrowserObservationManager
from browser_agent.models import BrowserAgentState, ToolCall
from browser_agent.tools.registry import BrowserToolRegistry
from browser_agent.context import ContextManager
from browser_agent.message_manager import MessageManager
from browser_agent.tools.content import read_content


session = BrowserSessionManager(
    user_data_dir=str(ATLAS_PROFILE_DIR), executable_path=CHROME_EXECUTABLE_PATH
)
existing = session.get_pages()
document = next(
    (p for p in existing if p.title() == "Atlas - Deep Learning Notes - Google Docs"),
    None,
)
page = session.get_active_page().context.new_page()
session.switch_tab(session.get_pages().index(page))
registry = BrowserToolRegistry(session)


def call(name, **arguments):
    result = registry.execute(ToolCall(tool_name=name, arguments=arguments))
    assert result.success, result.error
    return result.output


try:
    page.set_content(
        '<main><h1>Tool contract test</h1><input aria-label="Notes"><p>First paragraph</p></main>'
    )
    observation = BrowserObservationManager(session).observe()
    registry.bind(observation)
    target = next(
        e.element_ref for e in observation.dom_elements if e.tag_name == "input"
    )
    result = call(
        "input",
        element_ref=target,
        observation_id=observation.observation_id,
        text='Quotes: "hello"',
    )
    assert result["verified"]
    assert call("insert_text", text=" and more")["verified"]
    assert page.locator("input").input_value() == 'Quotes: "hello" and more'
    assert call("find_elements", selector=".missing")["matched_count"] == 0
    text = call("read_page_content")["text"]
    assert "First paragraph" in text
    shot = call("screenshot")
    state = BrowserAgentState(
        task=BrowserTask(objective="Inspect"), current_observation=observation
    )
    messages = ContextManager.build_messages(
        state, registry, MessageManager(state.task)
    )
    assert messages[-1]["content"][1]["image_url"]["url"].startswith(
        "data:image/png;base64,"
    )
    assert (
        call("evaluate", code="document.title = 'Smoke test'; document.title")
        == "Smoke test"
    )
    tabs = call("list_tabs")["tabs"]
    stable = next(t["tab_id"] for t in tabs if t["title"] == "Smoke test")
    extra = page.context.new_page()
    extra.close()
    assert stable in {t["tab_id"] for t in call("list_tabs")["tabs"]}
    print(
        "PASS: input, insertion, empty search, content, screenshot image delivery, evaluate, stable tab IDs"
    )
    if document:
        body = read_content(document)["text"]
        assert "What is Deep Learning?" in body and "Introduction" in body
        assert "https://en.wikipedia.org/wiki/Deep_learning" in body
        print(
            json.dumps(
                {
                    "document": document.url,
                    "title": document.title(),
                    "persisted_body_chars": len(body),
                    "verified_after_reconnect": True,
                }
            )
        )
finally:
    page.close()
    if document:
        session.switch_tab(session.get_pages().index(document))
    session.stop()
