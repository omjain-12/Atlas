from __future__ import annotations

import os
from pathlib import Path
from typing import List, Optional
from weakref import WeakKeyDictionary

from loguru import logger
from playwright.sync_api import Browser, BrowserContext, Download, Page, sync_playwright

from .chrome import ChromeProcessManager


def _default_downloads_dir() -> Path:
    override = os.environ.get("ATLAS_DOWNLOADS_DIR", "").strip()
    if override:
        return Path(override)
    preferred = Path(r"C:\Users\omjai\Downloads")
    if os.name == "nt" and preferred.parent.exists():
        return preferred
    return Path.home() / "Downloads"


ATLAS_PROFILE_DIR = Path(__file__).resolve().parents[1] / "data" / "atlas-chrome-profile"
CHROME_EXECUTABLE_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
DEFAULT_DOWNLOADS_DIR = _default_downloads_dir()


class BrowserSessionManager:
    """Manages the Playwright CDP connection, browser context, and tabs."""

    def __init__(
        self,
        headless: bool = False,
        user_data_dir: Optional[str] = None,
        profile_name: str = "Default",
        executable_path: Optional[str] = None,
        downloads_dir: Optional[str | Path] = None,
    ):
        self.headless = headless
        self.user_data_dir = user_data_dir
        self.profile_name = profile_name
        self.executable_path = executable_path
        self.downloads_dir = Path(downloads_dir) if downloads_dir else DEFAULT_DOWNLOADS_DIR
        self._playwright = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._active_page: Optional[Page] = None
        self._chrome: Optional[ChromeProcessManager] = None
        self._owns_browser = False
        self._page_errors: WeakKeyDictionary[Page, List[str]] = WeakKeyDictionary()
        self._attached_pages: WeakKeyDictionary[Page, bool] = WeakKeyDictionary()
        self._downloaded_files: List[Path] = []
        logger.info(
            f"Initializing BrowserSessionManager (headless={headless}, user_data_dir={user_data_dir}, downloads_dir={self.downloads_dir})"
        )
        self.start()

    def start(self):
        if self._playwright is None:
            logger.debug("Starting sync_playwright...")
            self._playwright = sync_playwright().start()

            if self.user_data_dir:
                if not self.executable_path:
                    raise ValueError(
                        "executable_path is required when using a persistent Chrome profile."
                    )

                self._chrome = ChromeProcessManager(
                    executable_path=self.executable_path,
                    user_data_dir=self.user_data_dir,
                    profile_name=self.profile_name,
                    downloads_dir=self.downloads_dir,
                )
                endpoint = self._chrome.start_or_connect()
                logger.info(f"Connecting to Atlas Chrome through CDP at {endpoint}")
                self._browser = self._playwright.chromium.connect_over_cdp(endpoint)
                contexts = self._browser.contexts
                if not contexts:
                    raise RuntimeError("Atlas Chrome exposed no browser context over CDP.")
                self._context = contexts[0]
                self._context.on("page", self._attach_page_listeners)
                pages = self._context.pages
                self._active_page = pages[-1] if pages else self._context.new_page()
                for page in self._context.pages:
                    self._attach_page_listeners(page)
                logger.debug(
                    f"Connected to Atlas Chrome. Active pages count: {len(self._context.pages)}"
                )
            else:
                logger.info("Launching isolated chromium instance...")
                self._browser = self._playwright.chromium.launch(headless=self.headless)
                self._context = self._browser.new_context(accept_downloads=True)
                self._context.on("page", self._attach_page_listeners)
                self._active_page = self._context.new_page()
                self._owns_browser = True
                self._attach_page_listeners(self._active_page)
                logger.debug("Isolated chromium instance launched.")

    def _unique_download_path(self, suggested_filename: str) -> Path:
        raw_name = Path(suggested_filename or "download").name or "download"
        candidate = self.downloads_dir / raw_name
        if not candidate.exists():
            return candidate
        stem = candidate.stem
        suffix = candidate.suffix
        index = 1
        while True:
            numbered = self.downloads_dir / f"{stem} ({index}){suffix}"
            if not numbered.exists():
                return numbered
            index += 1

    def get_downloads(self) -> List[str]:
        return [str(p) for p in self._downloaded_files]

    def _attach_page_listeners(self, page: Page) -> None:
        if page is None or page in self._attached_pages:
            return
        self._attached_pages[page] = True
        errors = self._page_errors.setdefault(page, [])

        def on_console(message):
            if getattr(message, "type", None) == "error":
                errors.append(f"console.error: {str(message.text)[:300]}")
                if len(errors) > 20:
                    del errors[:-20]

        def on_pageerror(error):
            errors.append(f"pageerror: {str(error)[:300]}")
            if len(errors) > 20:
                del errors[:-20]

        def on_download(download: Download):
            try:
                self.downloads_dir.mkdir(parents=True, exist_ok=True)
                target = self._unique_download_path(download.suggested_filename)
                download.save_as(str(target))
                self._downloaded_files.append(target)
                logger.info(f"Saved browser download to {target}")
            except Exception as exc:
                logger.warning(f"Failed to save browser download {download.suggested_filename}: {exc}")

        try:
            page.on("console", on_console)
            page.on("pageerror", on_pageerror)
            page.on("download", on_download)
        except Exception:
            pass

    def get_page_errors(self, page: Optional[Page] = None) -> List[str]:
        target = page or self._active_page
        if target is None:
            return []
        return list(self._page_errors.get(target, []))

    def stop(self):
        logger.info("Stopping BrowserSessionManager...")
        if self._owns_browser:
            if self._context:
                self._context.close()
            if self._browser:
                self._browser.close()
        if self._playwright:
            self._playwright.stop()
        self._active_page = None
        self._context = None
        self._browser = None
        self._playwright = None
        self._owns_browser = False
        logger.debug("BrowserSessionManager stopped.")

    def shutdown_browser(self):
        chrome = self._chrome
        self.stop()
        if chrome:
            chrome.shutdown()
        self._chrome = None

    def get_active_page(self) -> Page:
        if not self._active_page or self._active_page.is_closed():
            pages = self.get_pages()
            if pages:
                self._active_page = pages[-1]
            else:
                self._active_page = self._context.new_page()
        self._attach_page_listeners(self._active_page)
        return self._active_page

    def get_pages(self) -> List[Page]:
        if not self._context:
            return []
        pages = self._context.pages
        for page in pages:
            self._attach_page_listeners(page)
        return pages

    def new_tab(self, url: str = "about:blank") -> Page:
        if not self._context:
            raise RuntimeError("Browser session context is not initialized.")
        page = self._context.new_page()
        self._active_page = page
        self._attach_page_listeners(page)
        if url and url != "about:blank":
            page.goto(url, wait_until="domcontentloaded")
        return page

    def navigate(self, url: str, new_tab: bool = False) -> Page:
        if new_tab:
            page = self._context.new_page()
            self._active_page = page
        else:
            page = self.get_active_page()
        self._attach_page_listeners(page)
        page.goto(url, wait_until="domcontentloaded")
        return page

    def close_tab(self, tab_id: int):
        pages = self.get_pages()
        if 0 <= tab_id < len(pages):
            page_to_close = pages[tab_id]
            is_active = page_to_close == self._active_page
            page_to_close.close()

            if is_active:
                remaining = self.get_pages()
                self._active_page = (
                    remaining[-1] if remaining else self._context.new_page()
                )

    def switch_tab(self, tab_id: int):
        pages = self.get_pages()
        if 0 <= tab_id < len(pages):
            self._active_page = pages[tab_id]
            self._attach_page_listeners(self._active_page)
            self._active_page.bring_to_front()
