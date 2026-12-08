
import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from fastmcp import Client

from helpers import create_settings
from server import OpenFeed, create_server

URL = "https://www.instagram.com/reel/SPEECH/"


class ReelTranscriptionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app = OpenFeed(create_settings(storage=Path(temporary.name)))
        self.content = self.app.database.save_content({
            "id": "instagram:SPEECH", "platform": "instagram", "url": URL, "type": "reel",
            "caption": "CAPTION ONLY", "media": [{"kind": "video", "url": "https://s.cdninstagram.com/a.mp4"}],
        })
        self.file = self.app.settings['downloads'] / "speech.mp4"
        self.file.write_bytes(b"fixture video; decoder is mocked")
        self.download = {"path": str(self.file), "bytes": self.file.stat().st_size,
                         "content_type": "video/mp4", "has_audio": True}
        self.transcript = {"text": "ACTUAL SPOKEN AUDIO", "language": "en", "segments": [{"start": 0, "end": 1, "text": "ACTUAL SPOKEN AUDIO"}]}

    async def test_mcp_fetch_automatically_includes_spoken_transcript(self):
        with patch("server.OpenFeed", return_value=self.app), \
                patch.object(self.app.media, "download", return_value=self.download) as download, \
                patch.object(self.app.transcription, "transcribe", return_value=self.transcript):
            async with Client(create_server()) as client:
                result = await client.call_tool("get_instagram_content", {"url": URL})
        self.assertEqual(result.data["transcription"]["status"], "complete")
        self.assertEqual(result.data["transcription"]["text"], "ACTUAL SPOKEN AUDIO")
        self.assertEqual(result.data["caption"], "CAPTION ONLY")
        download.assert_called_once()

    async def test_metadata_only_opt_out_never_downloads_or_transcribes(self):
        with patch("server.OpenFeed", return_value=self.app), \
                patch.object(self.app.media, "download") as download, \
                patch.object(self.app.transcription, "transcribe") as transcribe:
            async with Client(create_server()) as client:
                result = await client.call_tool("get_instagram_content", {"url": URL, "transcribe_reels": False, "include_frames": False})
        self.assertNotIn("transcription", result.data)
        download.assert_not_called()
        transcribe.assert_not_called()

    async def test_download_refusal_is_not_retried_for_frames_and_speech(self):
        with patch("server.OpenFeed", return_value=self.app), \
                patch.object(self.app.media, "download", side_effect=RuntimeError("Access denied")) as download, \
                patch.object(self.app.transcription, "transcribe") as transcribe:
            async with Client(create_server()) as client:
                result = await client.call_tool("get_instagram_content", {"url": URL})
        self.assertEqual(result.data["visuals"]["status"], "unavailable")
        self.assertEqual(result.data["transcription"]["status"], "unavailable")
        download.assert_called_once()
        transcribe.assert_not_called()

    async def test_mcp_returns_real_timestamped_jpeg_blocks(self):
        import av
        import base64
        import io
        from test_reels import make_track

        self.file.write_bytes(make_track("video"))
        download_result = {**self.download, "bytes": self.file.stat().st_size, "has_audio": False}
        with patch("server.OpenFeed", return_value=self.app), \
                patch.object(self.app.media, "download", return_value=download_result):
            async with Client(create_server()) as client:
                result = await client.call_tool("get_instagram_content", {"url": URL})
                frames_result = await client.call_tool("get_video_frames", {"content_id": self.content["id"]})
        images = [block for block in result.content if block.type == "image"]
        self.assertEqual(len(images), 6)
        self.assertEqual(len([block for block in frames_result.content if block.type == "image"]), 6)
        self.assertIsNone(frames_result.structured_content)
        self.assertEqual(result.data["transcription"]["status"], "no_audio")
        timestamps = result.data["visuals"]["timestamps"]
        self.assertEqual(timestamps, sorted(set(timestamps)))
        self.assertGreater(timestamps[-1], 0.8)
        for image in images:
            self.assertEqual(image.mimeType, "image/jpeg")
            with av.open(io.BytesIO(base64.b64decode(image.data))) as jpeg:
                frame = next(jpeg.decode(video=0))
                self.assertLessEqual(max(frame.width, frame.height), 640)

    async def test_frames_tool_never_downloads_a_missing_video(self):
        with patch("server.OpenFeed", return_value=self.app), \
                patch.object(self.app.media, "download") as download:
            async with Client(create_server()) as client:
                result = await client.call_tool("get_video_frames", {"content_id": self.content["id"]},
                                                raise_on_error=False)
        self.assertTrue(result.is_error)
        download.assert_not_called()

    async def test_request_waits_for_completion_within_its_budget(self):
        import time
        def recognize(path):
            time.sleep(0.05)
            return self.transcript
        with patch("server.REEL_TRANSCRIPT_WAIT_SECONDS", 0.2), \
                patch.object(self.app.media, "download", return_value=self.download), \
                patch.object(self.app.transcription, "transcribe", side_effect=recognize):
            result = await self.app.transcription_status(self.content, deadline=asyncio.get_running_loop().time() + 1)
        self.assertEqual(result["status"], "complete")

    async def test_exhausted_request_budget_keeps_background_job(self):
        release = threading.Event()
        def recognize(path):
            release.wait(timeout=5)
            return self.transcript
        try:
            with patch.object(self.app.media, "download", return_value=self.download), \
                    patch.object(self.app.transcription, "transcribe", side_effect=recognize):
                result = await self.app.transcription_status(self.content, deadline=asyncio.get_running_loop().time())
                self.assertEqual(result["status"], "processing")
                release.set()
                result = await self.app.transcription_status(self.content)
                self.assertEqual(result["status"], "complete")
        finally:
            release.set()

    async def test_reel_download_tool_also_includes_speech_without_second_download(self):
        with patch("server.OpenFeed", return_value=self.app), \
                patch.object(self.app.media, "download", return_value=self.download) as download, \
                patch.object(self.app.transcription, "transcribe", return_value=self.transcript) as transcribe:
            async with Client(create_server()) as client:
                result = await client.call_tool("download_instagram_reel", {"url": URL, "refresh": False})
        self.assertEqual(result.data["transcription"]["status"], "complete")
        self.assertEqual(result.data["transcription"]["text"], "ACTUAL SPOKEN AUDIO")
        download.assert_called_once()
        transcribe.assert_called_once()

    async def test_slow_transcription_continues_and_polling_does_not_redownload(self):
        release = threading.Event()
        def recognize(path):
            if not release.wait(timeout=5):
                raise RuntimeError("Test worker was not released")
            return self.transcript
        try:
            with patch("server.REEL_TRANSCRIPT_WAIT_SECONDS", 0.01), \
                    patch.object(self.app.media, "download", return_value=self.download) as download, \
                    patch.object(self.app.transcription, "transcribe", side_effect=recognize) as transcribe:
                result = await self.app.assistant_content(URL)
                self.assertEqual(result["transcription"]["status"], "processing")
                self.assertEqual(len(self.app._reel_jobs), 1)
                release.set()
                await asyncio.wait_for(asyncio.shield(next(iter(self.app._reel_jobs.values()))), timeout=5)
                result = await self.app.assistant_content(URL)
                self.assertEqual(result["transcription"]["status"], "complete")
                # A subsequent request reuses the downloaded file too.
                result = await self.app.assistant_content(URL)
                self.assertEqual(result["transcription"]["status"], "complete")
                download.assert_called_once()
                self.assertEqual(transcribe.call_count, 2)  # Second call reads the service's persistent transcript cache.
        finally:
            release.set()

    async def test_parallel_requests_share_one_download_and_transcription(self):
        with patch.object(self.app.media, "download", return_value=self.download) as download, \
                patch.object(self.app.transcription, "transcribe", return_value=self.transcript) as transcribe:
            first, second = await asyncio.gather(self.app.assistant_content(URL), self.app.assistant_content(URL))
        self.assertEqual(first["transcription"]["status"], "complete")
        self.assertEqual(second["transcription"]["status"], "complete")
        download.assert_called_once()
        transcribe.assert_called_once()

    async def test_recognition_failure_is_explicit_and_preserves_caption(self):
        with patch.object(self.app.media, "download", return_value=self.download), \
                patch.object(self.app.transcription, "transcribe", side_effect=RuntimeError("Prepare the local model")):
            result = await self.app.assistant_content(URL)
        self.assertEqual(result["transcription"]["status"], "unavailable")
        self.assertIn("Prepare", result["transcription"]["message"])
        self.assertEqual(result["caption"], "CAPTION ONLY")
        self.assertEqual(self.app._reel_jobs, {})

    async def test_silent_video_does_not_attempt_recognition(self):
        with patch.object(self.app.media, "download", return_value={**self.download, "has_audio": False}), \
                patch.object(self.app.transcription, "transcribe") as transcribe:
            result = await self.app.assistant_content(URL)
        self.assertEqual(result["transcription"]["status"], "no_audio")
        transcribe.assert_not_called()

    async def test_deleted_and_changed_source_files_are_not_reused(self):
        with patch.object(self.app.media, "download", return_value=self.download) as download:
            first = self.app.download_media(self.content["id"])
            second = self.app.download_media(self.content["id"])
            self.assertFalse(first["cached"])
            self.assertTrue(second["cached"])
            changed = {**self.content, "media": [{"kind": "video", "url": "https://s.cdninstagram.com/different.mp4"}]}
            self.app.database.save_content(changed)
            self.app.download_media(self.content["id"])
            self.assertEqual(download.call_count, 2)
            self.file.unlink()
            def replace_file(media):
                self.file.write_bytes(b"fixture video; decoder is mocked")
                return self.download
            download.side_effect = replace_file
            self.app.download_media(self.content["id"])
            self.assertEqual(download.call_count, 3)

    async def test_cached_download_outside_storage_is_never_reused(self):
        from server import media_key
        outside = self.app.settings['storage'] / "outside.mp4"
        outside.write_bytes(b"unrelated private file")
        self.app.database.save_download(self.content["id"], 0, media_key(self.content["media"][0]),
                                       {**self.download, "path": str(outside), "bytes": outside.stat().st_size,
                                        "mtime_ns": outside.stat().st_mtime_ns})
        with patch.object(self.app.media, "download", return_value=self.download) as download:
            result = self.app.download_media(self.content["id"])
        download.assert_called_once()
        self.assertEqual(result["path"], str(self.file))
