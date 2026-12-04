"""Manual Salesforce login, memory-only session validation and observed Setup navigation.

No login submission, MFA bypass, persistent cookies, or automated Setup writes.
The single browser worker preserves Playwright sync API thread affinity.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

from config import get_settings, safe_error, validate_instance_url

SALESFORCE_LOGIN_URL = "https://login.salesforce.com"


class BrowserManager:
    """
    Manages a single Playwright Chromium browser instance.

    Usage::

        manager = BrowserManager()
        manager.launch()
        manager.open_salesforce_login()
        # User logs in manually …
        is_authenticated = manager.is_authenticated()
        manager.close()

    Or use it as a context manager::

        with BrowserManager() as bm:
            bm.open_salesforce_login()
    """

    def __init__(self, headless: bool | None = None) -> None:
        if headless:
            raise ValueError("Hidden Chromium is disabled. Browser windows must stay visible.")
        self._headless = False
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def launch(self) -> None:
        """Start Playwright and open Chromium."""
        if self.is_open():
            self.show()
            return
        if self._playwright is not None:
            self.close()
        self._playwright = sync_playwright().start()
        try:
            self._browser = self._playwright.chromium.launch(
                headless=False, args=["--start-maximized"]
            )
            self._context = self._browser.new_context(no_viewport=True)
            self._page = self._context.new_page()
            self._page.set_default_timeout(10_000)
            self._page.set_default_navigation_timeout(30_000)
            self._page.bring_to_front()
        except Exception:
            self.close()
            raise

    def is_open(self) -> bool:
        try:
            return bool(
                self._browser
                and self._browser.is_connected()
                and self._page
                and not self._page.is_closed()
            )
        except Exception:
            return False

    def show(self) -> None:
        """Activate the existing browser tab without navigating or resetting login."""
        if not self.is_open():
            raise RuntimeError("Chromium was closed. Click Open manual login to open it again.")
        self.page.bring_to_front()

    def close(self) -> None:
        """Close the browser and release Playwright resources."""
        try:
            for resource, method in [
                (self._page, "close"),
                (self._context, "close"),
                (self._browser, "close"),
                (self._playwright, "stop"),
            ]:
                if resource:
                    try:
                        getattr(resource, method)()
                    except Exception:
                        # Continue closing the remaining resources after a crashed page.
                        continue
        finally:
            self._page = None
            self._context = None
            self._browser = None
            self._playwright = None

    def __enter__(self) -> BrowserManager:
        self.launch()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ── Navigation ────────────────────────────────────────────────────────────

    def open_salesforce_login(self) -> None:
        """Navigate to the Salesforce login page."""
        self._require_page()
        assert self._page is not None
        url = (
            "https://test.salesforce.com"
            if get_settings().salesforce_domain == "test"
            else SALESFORCE_LOGIN_URL
        )
        self._page.goto(url, wait_until="domcontentloaded")
        self._page.bring_to_front()

    def navigate_to(self, url: str) -> None:
        """Navigate to any URL (for future Astra use)."""
        self._require_page()
        assert self._page is not None
        from urllib.parse import urlsplit

        parsed = urlsplit(url)
        validate_instance_url(f"{parsed.scheme}://{parsed.netloc}")
        self._page.goto(url, wait_until="domcontentloaded")

    # ── Session detection ─────────────────────────────────────────────────────

    def is_authenticated(self, timeout_ms: int = 3_000) -> bool:
        """
        Return True if the current page shows an active Salesforce session.

        Confirms a browser session by reading Organization through Salesforce API.
        Does NOT perform any login action.
        """
        self._require_page()
        assert self._page is not None
        try:
            self.session_adapter()
            return True
        except Exception:
            return False

    def session_adapter(self):
        """Use only this manually authenticated browser's session, in memory.

        Some Lightning sessions are not API-enabled. The Organization query is
        authoritative; rejection never triggers retries or login-form automation.
        """
        from urllib.parse import urlsplit

        from salesforce_tools import RealSalesforceAdapter

        self._require_page()
        parsed = urlsplit(self.page.url)
        origin = validate_instance_url(f"{parsed.scheme}://{parsed.netloc}")
        if parsed.hostname in {"login.salesforce.com", "test.salesforce.com"}:
            raise ValueError("Complete the manual login and MFA first")
        cookies = self._context.cookies([origin])
        session = next((c["value"] for c in cookies if c["name"] == "sid"), None)
        if not session:
            raise ValueError("No authenticated Salesforce session found; complete manual login")
        settings = get_settings().model_copy(
            update={"salesforce_session_id": session, "salesforce_instance_url": origin}
        )
        adapter = RealSalesforceAdapter(settings=settings)
        adapter.connect()
        return adapter

    def open_setup(self):
        """Follow an observed Setup link; never guess a Setup control or URL."""
        self.show()
        self.session_adapter()
        links = self.page.get_by_role("link").all()
        candidates = [
            link
            for link in links
            if "/lightning/setup/" in (link.get_attribute("href") or "") and link.is_visible()
        ]
        if not candidates:
            raise RuntimeError("No visible Setup link found on this page. Open Setup manually.")
        candidates[0].click()
        self.page.wait_for_load_state("domcontentloaded")
        errors = self.page.get_by_role("alert").all_text_contents()
        if any(text.strip() for text in errors):
            raise RuntimeError("Salesforce displayed an alert: " + " ".join(errors)[:500])
        if "/lightning/setup/" not in self.page.url:
            raise RuntimeError("Setup navigation could not be confirmed; check the browser")
        return "Salesforce Setup navigation confirmed."

    def current_url(self) -> str:
        """Return the current page URL."""
        self._require_page()
        assert self._page is not None
        return self._page.url

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _require_page(self) -> None:
        if self._page is None:
            raise RuntimeError("BrowserManager is not launched. Call .launch() first.")

    @property
    def page(self) -> Page:
        """Direct access to the Playwright Page (for future Astra use)."""
        self._require_page()
        assert self._page is not None
        return self._page


# ── Chromium availability check ───────────────────────────────────────────────


def chromium_available() -> bool:
    """
    Check that Chromium is installed without opening a hidden browser.
    This only checks the executable; actual launch failures are reported separately.
    """
    try:
        from pathlib import Path

        with sync_playwright() as playwright:
            return Path(playwright.chromium.executable_path).is_file()
    except Exception:
        return False


# Playwright's sync objects must always run on the thread that created them.

_browser_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="salesforce-browser")
_manual_browser = None


def _browser_action(action):
    global _manual_browser
    from salesforce_tools import set_session_adapter

    if action == "launch":
        if _manual_browser is not None and _manual_browser.is_open():
            _manual_browser.show()
            return "Existing Chromium window shown. Your current page and login are preserved."
        if _manual_browser is None:
            _manual_browser = BrowserManager(headless=False)
        try:
            _manual_browser.launch()
            _manual_browser.open_salesforce_login()
        except Exception:
            _manual_browser.close()
            _manual_browser = None
            raise
        return (
            "Browser opened. Complete login and MFA manually, then click Connect browser session."
        )
    if _manual_browser is None:
        raise ValueError("Open the login browser first")
    if action == "show":
        _manual_browser.show()
        return "Chromium tab brought forward. Your current page and login are preserved."
    if action == "connect":
        adapter = _manual_browser.session_adapter()
        set_session_adapter(adapter)
        return "Connected and API-verified: " + adapter.get_org_info()["org_name"]
    if action == "setup":
        return _manual_browser.open_setup()
    if action == "close":
        _manual_browser.close()
        _manual_browser = None
        set_session_adapter(None)
        return "Browser closed; manual API session removed."
    raise ValueError("Unknown browser action")


def browser_action(action):
    if get_settings().mock_mode:
        return "Manual Salesforce login is available in live mode only."
    try:
        return _browser_worker.submit(_browser_action, action).result(timeout=100)
    except Exception as exc:
        return "Browser action failed: " + safe_error(exc)
