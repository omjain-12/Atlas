import time
from typing import Literal
from urllib.parse import quote_plus, urlparse

from capabilities.runtime_flags import flag_enabled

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
        self.runtime.record_observed_url(page.url, source="navigation")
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
            "text",
            "selector",
            "url",
            "ready",
            "network_idle",
            "editor_ready",
            "record_present",
            "download_completed",
            "saved_state",
        ],
        value: str = "",
        timeout_ms: int = 10000,
    ):
        """Wait for visible text, selector, URL, readiness, record, download, or saved state."""
        timeout_ms = min(max(timeout_ms, 100), 15000)
        page = self.runtime.session.get_active_page()
        visible_first = flag_enabled("ATLAS_SCOPED_LOCATORS_ENABLED", True)
        if condition == "selector":
            loc = page.locator(value)
            target = loc.locator("visible=true").first if (visible_first and hasattr(loc, "locator")) else loc.first
            target.wait_for(state="visible", timeout=timeout_ms)
        elif condition == "text":
            loc = page.get_by_text(value, exact=False)
            target = loc.locator("visible=true").first if (visible_first and hasattr(loc, "locator")) else loc.first
            target.wait_for(state="visible", timeout=timeout_ms)
        elif condition == "record_present":
            if not value.strip():
                raise ValueError("wait_for(condition='record_present') requires a text or selector value.")
            loc = page.get_by_text(value, exact=False)
            target = loc.locator("visible=true").first if hasattr(loc, "locator") else loc.first
            target.wait_for(state="visible", timeout=timeout_ms)
        elif condition == "download_completed":
            deadline = time.monotonic() + (timeout_ms / 1000.0)
            while True:
                get_records = getattr(self.runtime.session, "get_download_records", None)
                records = get_records() if callable(get_records) else []
                done = [
                    r for r in (records or [])
                    if isinstance(r, dict)
                    and r.get("completed") is not False
                    and (not value or value in str(r.get("suggested_filename") or r.get("path") or ""))
                ]
                if done:
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out after {timeout_ms}ms waiting for download completion.")
                time.sleep(0.15)
        elif condition == "saved_state":
            if value.strip():
                loc = page.get_by_text(value, exact=False)
                target = loc.locator("visible=true").first if hasattr(loc, "locator") else loc.first
                target.wait_for(state="visible", timeout=timeout_ms)
            else:
                page.wait_for_function(
                    """() => /\\b(saved|all changes saved|draft saved|updated)\\b/i.test(document.body?.innerText || '')""",
                    timeout=timeout_ms,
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
