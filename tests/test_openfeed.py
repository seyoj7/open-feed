import io
import json
import socket
import sys
import tempfile
import time
import unittest
import wave
from email.message import Message
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.error import HTTPError
from urllib.request import Request

from fastmcp import Client
from fastmcp.client.transports import PythonStdioTransport
from playwright.async_api import Browser, BrowserContext, Error as BrowserError, Page, StorageState

from helpers import create_settings, stdio_script
from server import ensure_storage
from database import Database
from platforms.instagram import fetch_instagram, build_content, media_url_allowed, normalize_url
from server import OpenFeed, create_server
from services.auth import SessionStore, has_session_cookie
from services.browser import BrowserService
from services.media import MediaService, SafeRedirects, validate_remote_url
from services.transcription import TranscriptionService


def fake_context(context):
    manager = MagicMock()
    manager.__aenter__.return_value = context
    manager.__aexit__.return_value = False
    return manager


def snapshot():
    return {"caption": "A sample caption", "author": "example", "published_at": None,
            "media": [{"kind": "image", "url": "https://s.cdninstagram.com/photo.jpg?token=secret"}]}


def content():
    return build_content(snapshot(), "https://www.instagram.com/p/ABC/", "ABC", "p")


def state() -> StorageState:
    return {"cookies": [{"name": "sessionid", "value": "secret-cookie", "domain": ".instagram.com",
                         "path": "/", "expires": time.time() + 86400}], "origins": []}


class FakeResponse(io.BytesIO):

    def __init__(self, payload: bytes):
        super().__init__(payload)
        self.headers = Message()


class StorageCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.settings = create_settings(storage=Path(self.temporary.name), request_interval=0)
        ensure_storage(self.settings)
        self.database = Database(self.settings['database'])
        self.database.initialize()


class DatabaseTests(StorageCase):
    def test_content_upsert_and_pagination(self):
        self.database.save_content(content())
        self.database.save_content({**content(), "caption": "Updated"})
        saved = self.database.get_content("instagram:ABC")
        assert saved is not None
        self.assertEqual(saved["caption"], "Updated")
        self.assertEqual(len(self.database.list_content()), 1)
        self.assertEqual(self.database.list_content(offset=1), [])
        self.assertIsNone(self.database.get_content("' OR 1=1 --"))
        for limit, offset in ((0, 0), (101, 0), (1, -1)):
            with self.assertRaises(ValueError):
                self.database.list_content(limit, offset)

    def test_transcript_roundtrip(self):
        self.database.save_transcript("hash", {"text": "हेलो"})
        self.assertEqual(self.database.get_transcript("hash"), {"text": "हेलो"})
        self.assertIsNone(self.database.get_transcript("absent"))


class URLTests(unittest.TestCase):
    def test_canonical_post_and_reel_urls(self):
        self.assertEqual(normalize_url("https://instagram.com/p/Ab_C-1/?igsh=x#section"),
                         ("https://www.instagram.com/p/Ab_C-1/", "Ab_C-1", "p"))
        self.assertEqual(normalize_url("https://www.instagram.com/reels/ABC/")[2], "reel")

    def test_invalid_urls(self):
        for url in ("http://instagram.com/p/A/", "https://instagram.com.evil.org/p/A/",
                    "https://evil.org/p/A/", "https://user:pass@instagram.com/p/A/",
                    "https://instagram.com:444/p/A/", "https://instagram.com/accounts/login/",
                    "https://instagram.com/p/../", "file:///etc/passwd", "https://instagram.com/p/A/extra"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                normalize_url(url)

    def test_media_hosts(self):
        self.assertTrue(media_url_allowed("https://s.cdninstagram.com/a.jpg"))
        self.assertTrue(media_url_allowed("https://instagram.xx.fbcdn.net/a.mp4"))
        for url in ("https://cdninstagram.com.evil.org/a", "https://evilcdninstagram.com/a",
                    "https://localhost/a", "http://s.cdninstagram.com/a", "blob:https://instagram.com/id",
                    "https://x@y.cdninstagram.com/a", "https://s.cdninstagram.com:123/a"):
            self.assertFalse(media_url_allowed(url), url)

    def test_caption_media_and_deduplication(self):
        raw = snapshot()
        raw["caption"] = ""
        raw["description"] = '10 likes, 1 comment - example on May 2: "A caption\nwith lines"'
        raw["media"].append({"kind": "image", "url": "https://s.cdninstagram.com/photo.jpg?other=1"})
        raw["media"].append({"kind": "video", "url": "blob:https://instagram.com/123"})
        result = build_content(raw, "https://www.instagram.com/reel/ABC/", "ABC", "reel")
        self.assertEqual(result["caption"], "A caption\nwith lines")
        self.assertEqual(result["caption_source"], "metadata")
        self.assertEqual(len(result["media"]), 1)
        self.assertTrue(result["warnings"])
        self.assertEqual(result["type"], "reel")

    def test_empty_content_fails(self):
        with self.assertRaises(RuntimeError):
            build_content({}, "https://www.instagram.com/p/ABC/", "ABC", "p")


class AuthTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.store = SessionStore(self.settings)
        self.backend = Mock()
        self.secrets = {}
        self.backend.get_password.side_effect = lambda service, account: self.secrets.get((service, account))
        self.backend.set_password.side_effect = lambda service, account, key: self.secrets.update({(service, account): key})
        self.backend.delete_password.side_effect = lambda service, account: self.secrets.pop((service, account))
        self.backend_patch = patch.object(self.store, "_backend", return_value=self.backend)
        self.backend_patch.start()
        self.addCleanup(self.backend_patch.stop)

    def test_encryption_roundtrip_filters_other_domains(self):
        saved = state()
        assert "cookies" in saved
        saved["cookies"].append({"name": "other", "value": "secret", "domain": ".example.com"})
        saved["origins"] = [{"origin": "https://example.com", "localStorage": []}]
        self.store.save(saved)
        self.assertNotIn(b"secret-cookie", self.store.path.read_bytes())
        result = self.store.load()
        assert "cookies" in result
        assert "origins" in result
        self.assertEqual(len(result["cookies"]), 1)
        self.assertEqual(result["origins"], [])
        self.store.save(result)
        self.assertEqual(self.backend.set_password.call_count, 1)

    def test_missing_tampered_expired_or_missing_key(self):
        with self.assertRaisesRegex(RuntimeError, "No saved session"):
            self.store.load()
        self.store.save(state())
        self.store.path.write_bytes(b"tampered")
        with self.assertRaisesRegex(RuntimeError, "expired or unreadable"):
            self.store.load()
        expired = state()
        assert "cookies" in expired
        expired["cookies"][0]["expires"] = 1
        self.assertFalse(has_session_cookie(expired))
        with self.assertRaises(ValueError):
            self.store.save(expired)
        self.store.save(state())
        self.secrets.clear()
        with self.assertRaisesRegex(RuntimeError, "Cannot unlock"):
            self.store.load()

    def test_logout_removes_both_artifacts(self):
        self.store.save(state())
        self.store.forget()
        self.assertFalse(self.store.path.exists())
        self.assertFalse(self.secrets)

    def test_insecure_backend_is_refused(self):
        other_store = SessionStore(self.settings)
        with patch("services.auth.keyring.get_keyring", return_value=SimpleNamespace()):
            with self.assertRaisesRegex(RuntimeError, "OS credential store"):
                other_store.save(state())
        self.assertFalse(other_store.path.exists())


class MediaTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.media = MediaService(self.settings)

    def response(self, payload=b"image-bytes", content_type="image/jpeg", length=None):
        response = FakeResponse(payload)
        response.headers["Content-Type"] = content_type
        if length is not None:
            response.headers["Content-Length"] = str(length)
        return response

    def test_streaming_download(self):
        opener = Mock()
        opener.open.return_value = self.response()
        with patch("services.media.validate_remote_url"), patch("services.media.build_opener", return_value=opener):
            result = self.media.download(snapshot()["media"][0])
        self.assertEqual(Path(result["path"]).read_bytes(), b"image-bytes")
        self.assertEqual(Path(result["path"]).suffix, ".jpg")
        request = opener.open.call_args.args[0]
        self.assertFalse(request.has_header("Cookie"))
        self.assertFalse(request.has_header("Authorization"))

    def test_bad_responses_leave_no_partial_files(self):
        for response in (self.response(content_type="text/html"), self.response(payload=b""),
                         self.response(length=101 * 1024 * 1024)):
            opener = Mock()
            opener.open.return_value = response
            with patch("services.media.validate_remote_url"), patch("services.media.build_opener", return_value=opener):
                with self.assertRaises(ValueError):
                    self.media.download(snapshot()["media"][0])
            self.assertEqual(list(self.settings['downloads'].iterdir()), [])

    def test_stream_limit_without_content_length(self):
        media = MediaService(create_settings(storage=self.settings['storage'], max_download_bytes=3))
        opener = Mock()
        opener.open.return_value = self.response(payload=b"too large")
        with patch("services.media.validate_remote_url"), patch("services.media.build_opener", return_value=opener):
            with self.assertRaises(ValueError):
                media.download(snapshot()["media"][0])
        self.assertEqual(list(self.settings['downloads'].iterdir()), [])

    def test_signed_urls_are_redacted_on_failure(self):
        url = snapshot()["media"][0]["url"]
        opener = Mock()
        opener.open.side_effect = HTTPError(url, 403, "Forbidden", Message(), None)
        with patch("services.media.validate_remote_url"), patch("services.media.build_opener", return_value=opener):
            with self.assertRaises(RuntimeError) as caught:
                self.media.download(snapshot()["media"][0])
        self.assertNotIn("secret", str(caught.exception))

    def test_private_dns_and_redirects_are_refused(self):
        local = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with patch("services.media.socket.getaddrinfo", return_value=local):
            with self.assertRaises(ValueError):
                validate_remote_url("https://s.cdninstagram.com/a")
        with io.BytesIO() as response, self.assertRaises(ValueError):
            SafeRedirects().redirect_request(
                Request("https://s.cdninstagram.com/a"), response, 302, "Found",
                HTTPMessage(), "https://localhost/a",
            )

    def test_local_paths_and_types(self):
        video = self.settings['downloads'] / "clip.mp4"
        video.write_bytes(b"video")
        self.assertEqual(self.media.local_video("clip.mp4"), video.resolve())
        outside = self.settings['storage'] / "private.mp4"
        outside.write_bytes(b"secret")
        for path in (str(outside), "../private.mp4", "missing.mp4"):
            with self.assertRaises(ValueError):
                self.media.local_video(path)
        image = self.settings['downloads'] / "photo.jpg"
        image.write_bytes(b"image")
        with self.assertRaises(ValueError):
            self.media.local_video(str(image))


class TranscriptionTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.media = MediaService(self.settings)
        self.transcription = TranscriptionService(self.settings, self.database, self.media)
        self.audio = self.settings['downloads'] / "sample.wav"
        with wave.open(str(self.audio), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(b"\x00\x00" * 1600)

    def model(self):
        model = Mock()
        model.transcribe.side_effect = lambda *args, **kwargs: (
            iter([SimpleNamespace(start=0, end=0.1, text=" hello ")]),
            SimpleNamespace(language="en", duration=0.1),
        )
        return model

    def test_prepare_model_downloads_and_removes_write_probe(self):
        with patch("faster_whisper.utils.download_model") as download:
            self.transcription.prepare_model()
        download.assert_called_once_with(self.settings['model'], cache_dir=str(self.settings['models']))
        self.assertEqual(list(self.settings['models'].iterdir()), [])

    def test_prepare_model_reports_unwritable_cache_before_downloading(self):
        with patch("services.transcription.tempfile.TemporaryFile", side_effect=PermissionError), \
                patch("faster_whisper.utils.download_model") as download:
            with self.assertRaisesRegex(RuntimeError, "Cannot write model files") as caught:
                self.transcription.prepare_model()
        self.assertIn(str(self.settings['models']), str(caught.exception))
        download.assert_not_called()

    def test_prepare_model_redacts_download_failures(self):
        with patch("faster_whisper.utils.download_model", side_effect=OSError("https://example.com/?token=secret")):
            with self.assertRaisesRegex(RuntimeError, "Model download failed") as caught:
                self.transcription.prepare_model()
        self.assertNotIn("secret", str(caught.exception))
        self.assertIn("resume", str(caught.exception))
        self.assertEqual(list(self.settings['models'].iterdir()), [])

    def test_duration_validation_uses_real_decoder(self):
        self.transcription._check_duration(self.audio)
        limited = TranscriptionService(create_settings(storage=self.settings['storage'], max_transcription_seconds=0),
                                       self.database, self.media)
        with self.assertRaises(ValueError):
            limited._check_duration(self.audio)
        self.audio.write_bytes(b"broken media")
        with self.assertRaises(ValueError):
            self.transcription._check_duration(self.audio)

    def test_whisper_audio_decoder_reads_local_audio(self):
        from faster_whisper.audio import decode_audio

        audio = decode_audio(str(self.audio), sampling_rate=16000)
        self.assertEqual(len(audio), 1600)

    def test_transcription_timestamp_and_cache(self):
        model = self.model()
        with patch.object(self.transcription, "_load_model", return_value=model):
            first = self.transcription.transcribe(str(self.audio), "EN")
            second = self.transcription.transcribe(str(self.audio), "en")
            third = self.transcription.transcribe(str(self.audio), "hi")
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertFalse(third["cached"])
        self.assertEqual(first["text"], "hello")
        self.assertEqual(first["segments"], [{"start": 0, "end": 0.1, "text": "hello"}])
        self.assertEqual(model.transcribe.call_count, 2)

    def test_changed_file_invalidates_cache(self):
        model = self.model()
        with patch.object(self.transcription, "_load_model", return_value=model):
            self.transcription.transcribe(str(self.audio))
            with wave.open(str(self.audio), "wb") as output:
                output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                output.writeframes(b"\x01\x00" * 1600)
            result = self.transcription.transcribe(str(self.audio))
        self.assertFalse(result["cached"])
        self.assertEqual(model.transcribe.call_count, 2)

    def test_repetitive_recognition_is_refused_and_not_cached(self):
        model = self.model()
        model.transcribe.side_effect = lambda *args, **kwargs: (
            iter([SimpleNamespace(start=0, end=0.1, text="word " * 20)]),
            SimpleNamespace(language="en", duration=0.1),
        )
        with patch.object(self.transcription, "_load_model", return_value=model):
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "unreliable"):
                    self.transcription.transcribe(str(self.audio))
        self.assertEqual(model.transcribe.call_count, 2)

    def test_new_decoding_settings_ignore_legacy_cache(self):
        import hashlib
        import json
        digest = hashlib.sha256(self.audio.read_bytes()).hexdigest()
        legacy_key = hashlib.sha256(json.dumps([digest, self.settings['model'], None]).encode()).hexdigest()
        self.database.save_transcript(legacy_key, {"text": "old unreliable text"})
        model = self.model()
        with patch.object(self.transcription, "_load_model", return_value=model):
            result = self.transcription.transcribe(str(self.audio))
        self.assertFalse(result["cached"])
        self.assertEqual(result["text"], "hello")
        self.assertFalse(model.transcribe.call_args.kwargs["condition_on_previous_text"])
        self.assertTrue(model.transcribe.call_args.kwargs["vad_filter"])

    def test_model_load_is_offline_cpu_only(self):
        with patch("faster_whisper.WhisperModel", return_value=self.model()) as factory:
            self.transcription._load_model()
        self.assertTrue(factory.call_args.kwargs["local_files_only"])
        self.assertEqual(factory.call_args.kwargs["device"], "cpu")

    def test_missing_model_and_invalid_language(self):
        with patch("faster_whisper.WhisperModel", side_effect=OSError("not installed")):
            with self.assertRaisesRegex(RuntimeError, "prepare-model"):
                self.transcription._load_model()
        with self.assertRaises(ValueError):
            self.transcription.transcribe(str(self.audio), "../../bad")


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.settings = create_settings(storage=Path(self.temporary.name), request_interval=0)

    async def test_manual_login_waits_through_login_and_challenge(self):
        sessions = Mock(spec=SessionStore)
        browser = BrowserService(self.settings, sessions)
        page = Mock(spec=Page)
        page.is_closed.return_value = False
        page.goto = AsyncMock()
        context = Mock(spec=BrowserContext)
        context.pages = [page]
        context.new_page = AsyncMock(return_value=page)
        completed = state()
        steps = iter([
            ("/accounts/login/", {"cookies": [], "origins": []}),
            ("/challenge/123/", completed),
            ("/auth_platform/codeentry/", completed),
            ("/accounts/two_factor_authentication/", completed),
            ("/", completed),
        ])

        async def read_state():
            path, current_state = next(steps)
            page.url = "https://www.instagram.com" + path
            return current_state

        context.storage_state = AsyncMock(side_effect=read_state)

        def fake_open(
            state: StorageState | None = None, manual: bool = False
        ):
            self.assertTrue(manual)
            return fake_context(context)

        async def wait_for_login(seconds):
            sessions.save.assert_not_called()

        with patch.object(browser, "open", fake_open), \
                patch("services.browser.asyncio.sleep", new=AsyncMock(side_effect=wait_for_login)) as sleep, \
                patch("builtins.input") as terminal_input:
            await browser.manual_login()

        self.assertEqual(sleep.await_count, 4)
        terminal_input.assert_not_called()
        sessions.save.assert_called_once_with(completed)
        sessions.load.assert_not_called()
        self.assertEqual(page.goto.await_count, 1)

    async def test_manual_login_waits_for_cookie_and_allows_cancellation(self):
        sessions = Mock(spec=SessionStore)
        browser = BrowserService(self.settings, sessions)
        page = Mock(spec=Page)
        page.url = "https://www.instagram.com/"
        page.is_closed.return_value = False
        page.goto = AsyncMock()
        context = Mock(spec=BrowserContext)
        context.pages = [page]
        context.new_page = AsyncMock(return_value=page)
        context.storage_state = AsyncMock(return_value={"cookies": [], "origins": []})

        def fake_open(**kwargs):
            return fake_context(context)

        async def close_browser(seconds):
            sessions.save.assert_not_called()
            context.pages = []

        with patch.object(browser, "open", fake_open), \
                patch("services.browser.asyncio.sleep", new=AsyncMock(side_effect=close_browser)), \
                self.assertRaisesRegex(RuntimeError, "Login cancelled"):
            await browser.manual_login()
        sessions.save.assert_not_called()

    async def test_manual_login_accepts_login_completed_in_another_tab(self):
        sessions = Mock(spec=SessionStore)
        browser = BrowserService(self.settings, sessions)
        pages = [Mock(spec=Page), Mock(spec=Page)]
        pages[0].url = "https://www.instagram.com/accounts/login/"
        pages[1].url = "https://www.instagram.com/"
        for page in pages:
            page.is_closed.return_value = False
        pages[0].goto = AsyncMock()
        context = Mock(spec=BrowserContext)
        context.pages = pages
        context.new_page = AsyncMock(return_value=pages[0])
        completed = state()
        context.storage_state = AsyncMock(return_value=completed)

        def fake_open(**kwargs):
            return fake_context(context)

        with patch.object(browser, "open", fake_open):
            await browser.manual_login()
        sessions.save.assert_called_once_with(completed)

    async def test_manual_login_does_not_save_while_another_tab_needs_verification(self):
        sessions = Mock(spec=SessionStore)
        browser = BrowserService(self.settings, sessions)
        home = Mock(spec=Page)
        home.url = "https://www.instagram.com/"
        home.is_closed.return_value = False
        home.goto = AsyncMock()
        verification = Mock(spec=Page)
        verification.url = "https://www.instagram.com/auth_platform/codeentry/"
        verification.is_closed.return_value = False
        context = Mock(spec=BrowserContext)
        context.pages = [home, verification]
        context.new_page = AsyncMock(return_value=home)
        completed = state()
        context.storage_state = AsyncMock(return_value=completed)

        async def finish_verification(seconds):
            sessions.save.assert_not_called()
            verification.url = "https://www.instagram.com/"

        with patch.object(browser, "open", return_value=fake_context(context)), \
                patch("services.browser.asyncio.sleep", new=AsyncMock(side_effect=finish_verification)) as sleep:
            await browser.manual_login()
        self.assertEqual(sleep.await_count, 1)
        sessions.save.assert_called_once_with(completed)

    async def test_manual_login_handles_browser_closed_during_session_check(self):
        sessions = Mock(spec=SessionStore)
        browser = BrowserService(self.settings, sessions)
        page = Mock(spec=Page)
        page.is_closed.return_value = False
        page.goto = AsyncMock()
        context = Mock(spec=BrowserContext)
        context.pages = [page]
        context.new_page = AsyncMock(return_value=page)

        async def close_during_check():
            context.pages = []
            raise BrowserError("Browser has been closed")

        context.storage_state = AsyncMock(side_effect=close_during_check)

        def fake_open(**kwargs):
            return fake_context(context)

        with patch.object(browser, "open", fake_open), self.assertRaisesRegex(RuntimeError, "Login cancelled"):
            await browser.manual_login()
        sessions.save.assert_not_called()

    async def test_cache_and_refresh(self):
        app = OpenFeed(self.settings)
        with patch("server.fetch_instagram", new=AsyncMock(return_value=content())) as fetch:
            first = await app.get_instagram_content("https://instagram.com/p/ABC/?tracking=x")
            second = await app.get_instagram_content("https://instagram.com/p/ABC/")
            refreshed = await app.get_instagram_content("https://instagram.com/p/ABC/", refresh=True)
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertFalse(refreshed["cached"])
        self.assertEqual(fetch.await_count, 2)
        with self.assertRaises(ValueError):
            app.download_media("instagram:ABC", -1)

    async def test_access_denial_is_never_retried(self):
        page = SimpleNamespace(goto=AsyncMock(return_value=SimpleNamespace(status=403)))
        context = SimpleNamespace(new_page=AsyncMock(return_value=page))

        def authenticated():
            return fake_context(context)

        browser = BrowserService(self.settings, Mock(spec=SessionStore))
        with patch.object(browser, "authenticated", authenticated), self.assertRaisesRegex(RuntimeError, "No retry"):
            await fetch_instagram(browser, "https://instagram.com/p/ABC/")
        self.assertEqual(page.goto.await_count, 1)

    async def test_browser_rotates_cookies_only_after_success(self):
        sessions = Mock()
        sessions.load.return_value = state()
        context = SimpleNamespace(storage_state=AsyncMock(return_value=state()))
        browser = BrowserService(self.settings, sessions)

        def fake_open(**kwargs):
            self.assertEqual(kwargs["state"], state_for_comparison)
            return fake_context(context)

        state_for_comparison = sessions.load.return_value
        with patch.object(browser, "open", fake_open):
            async with browser.authenticated():
                pass
            with self.assertRaises(ValueError):
                async with browser.authenticated():
                    raise ValueError("Access blocked")
        self.assertEqual(sessions.save.call_count, 1)

    async def test_real_mcp_discovery_and_offline_tools(self):
        async with Client(create_server(self.settings)) as client:
            tools = await client.list_tools()
            self.assertEqual({tool.name for tool in tools}, {
                "session_status", "get_instagram_content", "list_saved_content",
                "get_saved_content", "download_media", "transcribe_video",
                "download_instagram_reel", "get_video_frames",
            })
            result = await client.call_tool("session_status")
            self.assertFalse(result.data["ready"])
            result = await client.call_tool("list_saved_content")
            self.assertEqual(result.data, [])
            result = await client.call_tool("get_instagram_content", {"url": "https://evil.org"},
                                            raise_on_error=False)
            self.assertTrue(result.is_error)
            result = await client.call_tool("list_saved_content", {"limit": 101}, raise_on_error=False)
            self.assertTrue(result.is_error)

    async def test_browser_context_closes_when_the_read_fails(self):
        context = Mock(spec=BrowserContext)
        engine = Mock(spec=Browser)
        engine.new_context = AsyncMock(return_value=context)
        launcher = fake_context(engine)
        browser = BrowserService(self.settings, Mock(spec=SessionStore))
        with patch("services.browser.AsyncCamoufox", return_value=launcher):
            with self.assertRaisesRegex(ValueError, "read failed"):
                async with browser.open() as opened:
                    self.assertIs(opened, context)
                    raise ValueError("read failed")
        context.close.assert_awaited_once()
        launcher.__aexit__.assert_awaited_once()

    async def test_session_save_failure_closes_context_and_releases_lock(self):
        sessions = Mock(spec=SessionStore)
        sessions.load.return_value = state()
        sessions.save.side_effect = RuntimeError("keyring locked")
        context = Mock(spec=BrowserContext)
        context.storage_state = AsyncMock(return_value=state())
        manager = fake_context(context)
        browser = BrowserService(self.settings, sessions)
        with patch.object(browser, "open", return_value=manager):
            with self.assertRaisesRegex(RuntimeError, "keyring locked"):
                async with browser.authenticated():
                    pass
        manager.__aexit__.assert_awaited_once()
        self.assertFalse(browser._lock.locked())

    async def test_real_stdio_handshake(self):
        transport = PythonStdioTransport(
            script_path=stdio_script(self.settings),
            python_cmd=sys.executable,
        )
        async with Client(transport, timeout=30) as client:
            self.assertEqual(len(await client.list_tools()), 8)
            result = await client.call_tool("session_status")
            self.assertEqual(result.data["saved"], False)

    async def test_modern_discovery_probe_can_fall_back_to_legacy_stdio(self):
        import asyncio
        import json
        import os

        process = await asyncio.create_subprocess_exec(
            sys.executable, str(stdio_script(self.settings)), "serve",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None

        async def send(message):
            process.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
            await process.stdin.drain()

        async def receive():
            return json.loads(await asyncio.wait_for(process.stdout.readline(), 30))

        try:
            await send({"id": 1, "method": "server/discover", "params": {"_meta": {}}})
            self.assertIn("error", await receive())
            await send({"id": 2, "method": "initialize", "params": {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "fallback-test", "version": "1"}}})
            self.assertIn("result", await receive())
            await send({"method": "notifications/initialized"})
            await send({"id": 3, "method": "tools/list"})
            result = await receive()
            tool = next(t for t in result["result"]["tools"] if t["name"] == "get_instagram_content")
            self.assertIn("include_frames", tool["inputSchema"]["properties"])
            self.assertIn("transcribe_reels", tool["inputSchema"]["properties"])
            process.stdin.close()
            await asyncio.wait_for(process.wait(), 10)
            logs = (await process.stderr.read()).decode(errors="replace")
            self.assertIn("must fall back", logs)
            self.assertNotIn("31 validation errors", logs)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    def test_discovery_log_filter_preserves_other_errors(self):
        import logging
        from server import DiscoveryProbeLogFilter

        message = "Failed to validate request: ClientRequest input_value='tools/call'"
        record = logging.LogRecord("root", logging.WARNING, "", 0, message, (), None)
        self.assertTrue(DiscoveryProbeLogFilter().filter(record))
        self.assertEqual(record.getMessage(), message)


if __name__ == "__main__":
    unittest.main()
