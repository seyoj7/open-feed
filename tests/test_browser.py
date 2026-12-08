import os
import sys
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from playwright.async_api import StorageState

from helpers import create_settings
from platforms.instagram import EXTRACT_PAGE, fetch_instagram
from services.browser import BrowserService

SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="320"><rect width="320" height="320" fill="blue"/></svg>'

CAROUSEL = """<!doctype html><html lang="en"><head>
<meta property="instapp:owner_user_name" content="fixture-user">
</head><body><main><article>
<header><img src="https://s.cdninstagram.com/avatar.jpg" width="50" height="50"></header>
<h1>A fixture caption</h1><time datetime="2026-01-02T03:04:05Z"></time>
<img id="slide" src="https://s.cdninstagram.com/one.jpg" width="320" height="320" alt="Blue square">
<button aria-label="Next" onclick="document.getElementById('slide').src='https://s.cdninstagram.com/two.jpg';this.remove()">Next</button>
</article><a href="/p/OTHER/"><img src="https://s.cdninstagram.com/unrelated.jpg" width="320" height="320"></a>
</main></body></html>"""

REEL = """<!doctype html><html lang="en"><head>
<meta property="og:description" content='fixture-user: "A reel caption"'>
</head><body><main><video width="320" height="320" src="https://s.cdninstagram.com/clip.mp4"></video>
<a href="/p/OTHER/"><img src="https://s.cdninstagram.com/unrelated.jpg" width="320" height="320"></a>
</main></body></html>"""
REEL = REEL.replace("</head>", '<script type="application/json">' + json.dumps({"items": [
    {"code": "OTHER", "video_versions": [{"url": "https://s.cdninstagram.com/unrelated.mp4"}]},
    {"code": "FIXTURE", "caption": {"text": "Exact reel caption"},
     "video_versions": [{"url": "https://s.cdninstagram.com/selected.mp4", "width": 720, "height": 1280}]}
]}) + '</script></head>')


class RoutedBrowserSession:
    def __init__(self, session, route):
        self.session = session
        self.route = route

    async def __aenter__(self):
        context = await self.session.__aenter__()
        try:
            await context.route("**/*", self.route)
            return context
        except BaseException:
            await self.session.__aexit__(*sys.exc_info())
            raise

    async def __aexit__(self, *error):
        return await self.session.__aexit__(*error)


class BrowserFixtureTests(unittest.IsolatedAsyncioTestCase):
    __unittest_skip__ = os.environ.get("OPENFEED_TEST_BROWSER") != "1"
    __unittest_skip_why__ = "Set OPENFEED_TEST_BROWSER=1 to run local Camoufox fixtures."

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.settings = create_settings(
            storage=Path(self.temporary.name), headless=True, request_interval=0
        )
        self.sessions = Mock()
        self.sessions.load.return_value = {"cookies": [], "origins": []}

    async def route(self, route):
        url = route.request.url
        if "cdninstagram.com" in url:
            if url.endswith(".mp4"):
                await route.fulfill(status=200, content_type="video/mp4", body=b"")
            else:
                await route.fulfill(status=200, content_type="image/svg+xml", body=SVG)
        elif url == "https://www.instagram.com/p/FIXTURE/":
            await route.fulfill(content_type="text/html", body=CAROUSEL)
        elif url == "https://www.instagram.com/reel/FIXTURE/":
            await route.fulfill(content_type="text/html", body=REEL)
        else:
            await route.abort()

    async def test_real_browser_carousel_and_session_lifecycle(self):
        browser = BrowserService(self.settings, self.sessions)
        original_open = browser.open

        def routed_open(state: StorageState | None = None, manual: bool = False):
            return RoutedBrowserSession(original_open(state=state, manual=manual), self.route)

        browser.open = routed_open
        result = await fetch_instagram(browser, "https://www.instagram.com/p/FIXTURE/")
        self.assertEqual(result["caption"], "A fixture caption")
        self.assertEqual(result["author"], "fixture-user")
        self.assertEqual(
            [item["url"] for item in result["media"]],
            [
                "https://s.cdninstagram.com/one.jpg",
                "https://s.cdninstagram.com/two.jpg",
            ],
        )
        self.assertEqual(result["warnings"], [])
        self.sessions.save.assert_called_once()

    async def test_main_layout_reel_excludes_recommendations(self):
        browser = BrowserService(self.settings, self.sessions)
        async with browser.open() as context:
            await context.route("**/*", self.route)
            page = await context.new_page()
            await page.goto(
                "https://www.instagram.com/reel/FIXTURE/", wait_until="domcontentloaded"
            )
            snapshot = await page.evaluate(EXTRACT_PAGE)
            self.assertEqual([item["kind"] for item in snapshot["media"]], ["video"])
            self.assertEqual(
                snapshot["media"][0]["url"], "https://s.cdninstagram.com/clip.mp4"
            )

    async def test_reel_fetch_selects_exact_shortcode_page_data(self):
        browser = BrowserService(self.settings, self.sessions)
        original_open = browser.open

        def routed_open(state: StorageState | None = None, manual: bool = False):
            return RoutedBrowserSession(original_open(state=state, manual=manual), self.route)

        browser.open = routed_open
        result = await fetch_instagram(browser, "https://www.instagram.com/reel/FIXTURE/")
        self.assertEqual(result["caption"], "Exact reel caption")
        self.assertEqual(result["caption_source"], "page_data")
        self.assertEqual(len(result["media"]), 1)
        self.assertEqual(result["media"][0]["url"], "https://s.cdninstagram.com/selected.mp4")
        self.assertEqual(result["warnings"], [])
