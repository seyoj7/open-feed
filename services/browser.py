import asyncio
import contextlib
import sys
import time
import warnings
from types import TracebackType
from urllib.parse import urlsplit

from camoufox.async_api import AsyncCamoufox
from playwright.async_api import (
    Browser,
    BrowserContext,
    Error as BrowserError,
    StorageState,
)


from services.auth import SessionStore, has_session_cookie

VERIFICATION_PATHS = (
    "/auth_platform/",
    "/challenge",
    "/checkpoint",
    "/accounts/two_factor_authentication",
)
LOGIN_BLOCKED_PATHS = VERIFICATION_PATHS + (
    "/accounts/login",
    "/accounts/suspended",
    "/accounts/disabled",
)


# Hide only Camoufox's canvas readback notice; keep other runtime warnings visible.
warnings.filterwarnings(
    "ignore",
    message=r"^Canvas and WebGL readback return random data",
    category=RuntimeWarning,
)


class BrowserSession:
    def __init__(self, service, state=None, manual=False, authenticated=False):
        self.service = service
        self.state = state
        self.manual = manual
        self.authenticated = authenticated
        self.stack = contextlib.AsyncExitStack()

    async def __aenter__(self) -> BrowserContext:
        service = self.service
        try:
            if self.authenticated:
                await self.stack.enter_async_context(service._lock)
                state = await asyncio.to_thread(service.sessions.load)
                await asyncio.sleep(
                    max(
                        0,
                        service.settings["request_interval"]
                        - (time.monotonic() - service._last_request),
                    )
                )
                service._last_request = time.monotonic()
                self.context = await self.stack.enter_async_context(
                    service.open(state=state)
                )
            else:
                # Keep browser launcher output off MCP's stdout protocol stream.
                self.stack.enter_context(contextlib.redirect_stdout(sys.stderr))
                browser = await self.stack.enter_async_context(
                    AsyncCamoufox(
                        headless=False if self.manual else service.settings["headless"],
                        persistent_context=False,
                        window=service.settings["window_size"],
                    )
                )
                if not isinstance(browser, Browser):
                    raise RuntimeError(
                        "Camoufox must return a Browser for a nonpersistent session."
                    )
                self.context = await browser.new_context(
                    storage_state=self.state,
                    locale="en-US",
                    accept_downloads=False,
                    no_viewport=True,
                )
                self.stack.push_async_callback(self.context.close)
            return self.context
        except BaseException:
            await self.stack.aclose()
            raise

    async def __aexit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            if self.authenticated and error_type is None:
                state = await self.context.storage_state()
                await asyncio.to_thread(self.service.sessions.save, state)
        finally:
            await self.stack.__aexit__(error_type, error, traceback)


class BrowserService:
    def __init__(self, settings: dict, sessions: SessionStore):
        self.settings = settings
        self.sessions = sessions
        self._lock = asyncio.Lock()
        self._last_request = 0.0

    def open(
        self, state: StorageState | None = None, manual: bool = False
    ) -> BrowserSession:
        return BrowserSession(self, state=state, manual=manual)

    def authenticated(self) -> BrowserSession:
        return BrowserSession(self, authenticated=True)

    async def manual_login(self) -> None:
        async with self.open(manual=True) as context:
            page = await context.new_page()
            await page.goto(
                "https://www.instagram.com/accounts/login/",
                wait_until="domcontentloaded",
                timeout=45000,
            )
            print(
                "Log in inside the browser and complete any 2FA yourself. "
                "Do not enter your password in this terminal.\n"
                "Waiting for login; no need to press Enter. "
                "Close the browser or press Ctrl+C here to cancel.",
                file=sys.stderr,
            )
            while True:
                pages = [tab for tab in context.pages if not tab.is_closed()]
                if not pages:
                    raise RuntimeError(
                        "Login cancelled: browser closed before a session was saved."
                    )
                try:
                    state = await context.storage_state()
                except BrowserError:
                    if not any(not tab.is_closed() for tab in context.pages):
                        raise RuntimeError(
                            "Login cancelled: browser closed before a session was saved."
                        ) from None
                    raise
                logged_in_page = any(
                    urlsplit(tab.url).scheme == "https"
                    and urlsplit(tab.url).hostname
                    in {"www.instagram.com", "instagram.com"}
                    and not any(
                        part in urlsplit(tab.url).path for part in LOGIN_BLOCKED_PATHS
                    )
                    for tab in pages
                )
                verification_pending = any(
                    urlsplit(tab.url).hostname in {"www.instagram.com", "instagram.com"}
                    and any(
                        part in urlsplit(tab.url).path for part in VERIFICATION_PATHS
                    )
                    for tab in pages
                )
                if (
                    has_session_cookie(state)
                    and logged_in_page
                    and not verification_pending
                ):
                    await asyncio.to_thread(self.sessions.save, state)
                    print("Encrypted Instagram session saved locally.", file=sys.stderr)
                    return
                await asyncio.sleep(1)
