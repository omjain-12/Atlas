from typing import Literal
from urllib.parse import quote_plus, urlparse

from ..models import InteractionMethod, VerificationLevel
from .base import action


class CoreTools:
    def __init__(self, runtime):
        self.runtime = runtime

    @action(
        ends_batch=True,
        timeout_ms=20000,
        interaction_method=InteractionMethod.NAVIGATION,
    )
    def navigate(self, url: str, new_tab: bool = False):
        """Open an HTTP(S) URL. This ends the action batch; inspect the new page next."""
        if urlparse(url).scheme not in {"http", "https"}:
            raise ValueError("Navigation requires an HTTP(S) URL.")
        page = self.runtime.session.navigate(url, new_tab)
        evidence = self.runtime.remember_evidence(
            "navigation",
            {"url": page.url, "title": page.title()},
            verification_level=VerificationLevel.OBSERVED,
        )
        return {
            "url": page.url,
            "title": page.title(),
            "evidence_id": evidence,
            "verification_level": VerificationLevel.OBSERVED.value,
        }

    @action(
        ends_batch=True,
        timeout_ms=20000,
        interaction_method=InteractionMethod.NAVIGATION,
    )
    def search(
        self, query: str, engine: Literal["google", "bing", "duckduckgo"] = "google"
    ):
        """Search the web using the selected engine."""
        urls = {
            "google": "https://www.google.com/search?q=",
            "bing": "https://www.bing.com/search?q=",
            "duckduckgo": "https://duckduckgo.com/?q=",
        }
        return self.navigate(urls[engine] + quote_plus(query))

    @action(ends_batch=True, interaction_method=InteractionMethod.NAVIGATION)
    def go_back(self):
        """Go back in browser history."""
        page = self.runtime.session.get_active_page()
        page.go_back(wait_until="domcontentloaded", timeout=10000)
        return {"url": page.url}

    @action(ends_batch=True, interaction_method=InteractionMethod.NAVIGATION)
    def go_forward(self):
        """Go forward in browser history."""
        page = self.runtime.session.get_active_page()
        page.go_forward(wait_until="domcontentloaded", timeout=10000)
        return {"url": page.url}

    @action(ends_batch=True, interaction_method=InteractionMethod.NAVIGATION)
    def reload(self):
        """Reload the current page."""
        page = self.runtime.session.get_active_page()
        page.reload(wait_until="domcontentloaded", timeout=10000)
        return {"url": page.url}

    @action(
        ends_batch=True,
        mutating=False,
        interaction_method=InteractionMethod.INSPECTION,
    )
    def wait_for(
        self,
        condition: Literal[
            "text", "selector", "url", "ready", "network_idle", "editor_ready"
        ],
        value: str = "",
        timeout_ms: int = 10000,
    ):
        """Wait for text, selector, URL, document readiness, network idle, or editor stability."""
        timeout_ms = min(max(timeout_ms, 100), 15000)
        page = self.runtime.session.get_active_page()
        if condition == "selector":
            page.locator(value).first.wait_for(state="visible", timeout=timeout_ms)
        elif condition == "text":
            page.get_by_text(value, exact=False).first.wait_for(
                state="visible", timeout=timeout_ms
            )
        elif condition == "url":
            page.wait_for_url(lambda url: value in url, timeout=timeout_ms)
        elif condition == "network_idle":
            try:
                page.wait_for_load_state("networkidle", timeout=timeout_ms)
            except Exception as exc:
                if "timeout" not in str(exc).lower():
                    raise
                try:
                    ready_state = page.evaluate("() => document.readyState")
                except Exception:
                    ready_state = "unknown"
                if ready_state in {"interactive", "complete"}:
                    return {
                        "condition_met": False,
                        "condition": condition,
                        "page_loaded": True,
                        "ready_state": ready_state,
                        "url": page.url,
                        "warning": (
                            f"Page already reached readyState='{ready_state}', "
                            f"but background network requests did not settle within {timeout_ms}ms. "
                            "Proceed to observe/interact instead of retrying network_idle."
                        ),
                        "verification_level": VerificationLevel.OBSERVED.value,
                    }
                raise TimeoutError(
                    f"Timed out after {timeout_ms}ms waiting for network_idle; "
                    f"page readyState is still '{ready_state}'."
                ) from exc
        elif condition == "editor_ready":
            page.wait_for_function(
                """() => Boolean(
                    document.querySelector('[contenteditable="true"], textarea, .ace_editor, .monaco-editor, .cm-editor, .CodeMirror, iframe.docs-texteventtarget-iframe')
                )""",
                timeout=timeout_ms,
            )
        else:
            page.wait_for_function(
                "document.readyState !== 'loading'", timeout=timeout_ms
            )
        return {
            "condition_met": True,
            "condition": condition,
            "url": page.url,
            "verification_level": VerificationLevel.OBSERVED.value,
        }
