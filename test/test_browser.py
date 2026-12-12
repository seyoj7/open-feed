import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from playwright.async_api import Browser, Error as BrowserError

from config import HEADLESS, REQUEST_INTERVAL, WINDOW_SIZE
from services.browser import BrowserService


class BrowserServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.sessions = MagicMock()
        self.service = BrowserService(self.sessions)

    def _mock_camoufox(self, browser_obj=None):
        context = MagicMock()
        context.close = AsyncMock()
        context.storage_state = AsyncMock(return_value={"cookies": [{"name": "sessionid"}]})

        if browser_obj is None:
            browser_obj = MagicMock(spec=Browser)
            browser_obj.new_context = AsyncMock(return_value=context)

        camoufox = MagicMock()
        camoufox.__aenter__ = AsyncMock(return_value=browser_obj)
        camoufox.__aexit__ = AsyncMock(return_value=None)
        return camoufox, browser_obj, context

    async def test_open_launches_browser_and_closes_context(self) -> None:
        camoufox, browser, context = self._mock_camoufox()
        state = {"cookies": []}

        with patch("services.browser.AsyncCamoufox", return_value=camoufox) as camoufox_cls:
            async with self.service.open(state=state, manual=False) as ctx:
                self.assertIs(ctx, context)

        camoufox_cls.assert_called_once_with(
            headless=HEADLESS,
            persistent_context=False,
            window=WINDOW_SIZE,
        )
        browser.new_context.assert_awaited_once_with(
            storage_state=state,
            locale="en-US",
            accept_downloads=False,
            no_viewport=True,
        )
        context.close.assert_awaited_once()

    async def test_open_manual_forces_headed_and_rejects_non_browser(self) -> None:
        camoufox, _, _ = self._mock_camoufox(browser_obj=object())

        with patch("services.browser.AsyncCamoufox", return_value=camoufox) as camoufox_cls:
            with self.assertRaises(RuntimeError):
                async with self.service.open(manual=True):
                    pass

        camoufox_cls.assert_called_once_with(
            headless=False,
            persistent_context=False,
            window=WINDOW_SIZE,
        )
        camoufox.__aexit__.assert_awaited_once()

    async def test_authenticated_loads_throttles_and_saves_only_on_success(self) -> None:
        loaded_state = {"cookies": [{"name": "sessionid", "value": "tok"}]}
        self.sessions.load.return_value = loaded_state
        camoufox, browser, context = self._mock_camoufox()

        with (
            patch("services.browser.AsyncCamoufox", return_value=camoufox),
            patch("services.browser.asyncio.sleep", new_callable=AsyncMock) as sleep_mock,
            patch("services.browser.time.monotonic", side_effect=[10.0, 12.0]),
        ):
            self.service._last_request = 8.0
            async with self.service.authenticated() as ctx:
                self.assertIs(ctx, context)

        self.sessions.load.assert_called_once()
        sleep_mock.assert_awaited_once_with(max(0, REQUEST_INTERVAL - 2.0))
        browser.new_context.assert_awaited_once()
        self.sessions.save.assert_called_once_with({"cookies": [{"name": "sessionid"}]})

        # Errors inside the session must not save state.
        self.sessions.save.reset_mock()
        with (
            patch("services.browser.AsyncCamoufox", return_value=camoufox),
            patch("services.browser.asyncio.sleep", new_callable=AsyncMock),
        ):
            with self.assertRaises(ValueError):
                async with self.service.authenticated():
                    raise ValueError("boom")

        self.sessions.save.assert_not_called()

    async def test_manual_login_waits_for_valid_session_and_non_verification_page(self) -> None:
        tab = MagicMock()
        tab.is_closed.return_value = False
        tab.url = "https://www.instagram.com/accounts/login/"
        tab.goto = AsyncMock()

        challenge_tab = MagicMock()
        challenge_tab.is_closed.return_value = False
        challenge_tab.url = "https://www.instagram.com/challenge/"

        context = MagicMock()
        context.new_page = AsyncMock(return_value=tab)
        context.pages = [tab]

        valid_state = {
            "cookies": [
                {
                    "name": "sessionid",
                    "value": "tok",
                    "domain": ".instagram.com",
                    "expires": -1,
                }
            ]
        }
        states = [{"cookies": []}, valid_state, valid_state, valid_state]
        index = {"value": 0}

        async def fake_storage_state():
            current = index["value"]
            index["value"] += 1
            if current == 2:
                tab.url = "https://www.instagram.com/"
                context.pages = [tab, challenge_tab]
            elif current == 3:
                context.pages = [tab]
            return states[current]

        context.storage_state = fake_storage_state

        @asynccontextmanager
        async def fake_open(manual=False):
            self.assertTrue(manual)
            yield context

        with (
            patch.object(self.service, "open", fake_open),
            patch("services.browser.asyncio.sleep", new_callable=AsyncMock),
        ):
            await self.service.manual_login()

        tab.goto.assert_awaited_once_with(
            "https://www.instagram.com/accounts/login/",
            wait_until="domcontentloaded",
            timeout=45000,
        )
        self.sessions.save.assert_called_once_with(valid_state)

    async def test_manual_login_cancellation_and_browser_error(self) -> None:
        tab = MagicMock()
        tab.is_closed.return_value = True
        tab.goto = AsyncMock()

        context = MagicMock()
        context.new_page = AsyncMock(return_value=tab)
        context.pages = [tab]

        @asynccontextmanager
        async def fake_open(manual=False):
            yield context

        with patch.object(self.service, "open", fake_open):
            with self.assertRaises(RuntimeError):
                await self.service.manual_login()

        # BrowserError with an open tab re-raises BrowserError.
        tab.is_closed.return_value = False
        context.storage_state = AsyncMock(side_effect=BrowserError("target crashed"))
        with patch.object(self.service, "open", fake_open):
            with self.assertRaises(BrowserError):
                await self.service.manual_login()

        # BrowserError after all tabs close raises RuntimeError.
        async def close_during_storage_state():
            tab.is_closed.return_value = True
            raise BrowserError("closed")

        context.storage_state = close_during_storage_state
        with patch.object(self.service, "open", fake_open):
            with self.assertRaises(RuntimeError):
                await self.service.manual_login()


if __name__ == "__main__":
    unittest.main()
