
import io
import json
import tempfile
import unittest
from email.message import Message
from fractions import Fraction
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import av

from helpers import create_settings
from server import ensure_storage
from platforms.instagram import build_content, extract_reel
from server import OpenFeed
from services.media import MediaService

VIDEO = "https://s.cdninstagram.com/reel.mp4?signature=private"
AUDIO = "https://s.cdninstagram.com/audio.mp4?signature=private"
MANIFEST = f'''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT1S">
<Period><AdaptationSet mimeType="video/mp4"><Representation width="320" height="240">
<BaseURL>{VIDEO}</BaseURL><SegmentBase indexRange="0-100"/></Representation></AdaptationSet>
<AdaptationSet mimeType="audio/mp4"><Representation bandwidth="64000">
<BaseURL>{AUDIO}</BaseURL><SegmentBase indexRange="0-100"/></Representation></AdaptationSet></Period></MPD>'''


def document(**fields):
    record = {"code": "TARGET", "caption": {"text": "Requested caption"},
              "user": {"username": "fixture"}, "video_dash_manifest": MANIFEST, **fields}
    return json.dumps({"preloaded": [
        {"code": "OTHER", "video_versions": [{"url": "https://s.cdninstagram.com/wrong.mp4"}]}, record
    ]})


class MediaResponse(io.BytesIO):
    def __init__(self, payload: bytes):
        super().__init__(payload)
        self.headers = Message()


def make_track(kind: str) -> bytes:
    target = io.BytesIO()
    with av.open(target, "w", format="mp4") as output:
        if kind == "video":
            stream = output.add_stream("mpeg4", rate=10)
            assert isinstance(stream, av.VideoStream)
            stream.width, stream.height, stream.pix_fmt = 32, 32, "yuv420p"
            for index in range(10):
                frame = av.VideoFrame(32, 32, "yuv420p")
                for plane in frame.planes:
                    plane.update(bytes(plane.buffer_size))
                frame.pts, frame.time_base = index, Fraction(1, 10)
                for packet in stream.encode(frame):
                    output.mux(packet)
        else:
            stream = output.add_stream("aac", rate=16000)
            assert isinstance(stream, av.AudioStream)
            stream.layout = "mono"
            for index in range(10):
                frame = av.AudioFrame(format="fltp", layout="mono", samples=1600)
                frame.sample_rate, frame.pts, frame.time_base = 16000, index * 1600, Fraction(1, 16000)
                for plane in frame.planes:
                    plane.update(bytes(plane.buffer_size))
                for packet in stream.encode(frame):
                    output.mux(packet)
        for packet in stream.encode():
            output.mux(packet)
    return target.getvalue()


class ReelMetadataTests(unittest.TestCase):
    def test_exact_shortcode_and_progressive_quality(self):
        versions = [{"url": VIDEO, "width": 720, "height": 1280},
                    {"url": "https://s.cdninstagram.com/large.mp4", "width": 1080, "height": 1920}]
        details = extract_reel([document(video_versions=versions)], "TARGET")
        assert details is not None
        self.assertEqual(details["caption"], "Requested caption")
        self.assertEqual(details["media"][0]["url"], VIDEO)
        self.assertEqual(details["media"][0]["audio_url"], AUDIO)
        self.assertEqual(details["media"][0]["duration"], 1)
        self.assertIsNone(extract_reel([document(video_versions=versions)], "MISSING"))

    def test_dash_complete_tracks_and_normalization(self):
        details = extract_reel([document()], "TARGET")
        assert details is not None
        result = build_content(details, "https://www.instagram.com/reel/TARGET/", "TARGET", "reel")
        self.assertEqual(result["media"][0]["audio_url"], AUDIO)
        self.assertEqual(result["media"][0]["source"], "page_data")

    def test_protected_manifest_is_refused_even_with_progressive_url(self):
        protected = MANIFEST.replace("<Period>", "<Period><ContentProtection/>")
        with self.assertRaisesRegex(ValueError, "Protected"):
            extract_reel([document(video_dash_manifest=protected, video_versions=[{"url": VIDEO}])], "TARGET")

    def test_segment_lists_external_hosts_and_bad_json_are_not_used(self):
        segmented = MANIFEST.replace('<SegmentBase indexRange="0-100"/>', '<SegmentTemplate media="chunk-$Number$.m4s"/>')
        self.assertIsNone(extract_reel([document(video_dash_manifest=segmented)], "TARGET"))
        self.assertIsNone(extract_reel([document(video_dash_manifest="", video_versions=[{"url": "https://evil.example/video.mp4"}])], "TARGET"))
        self.assertIsNone(extract_reel(['{"TARGET": broken', '[]'], "TARGET"))
        with self.assertRaisesRegex(ValueError, "declarations"):
            extract_reel([document(video_dash_manifest='<!DOCTYPE MPD><MPD/>')], "TARGET")


class ReelDownloadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.settings = create_settings(storage=Path(temporary.name))
        ensure_storage(self.settings)
        self.media = MediaService(self.settings)

    def download(self, video: bytes, audio: bytes):
        def response(request, timeout):
            source = MediaResponse(audio if request.full_url == AUDIO else video)
            # Instagram also serves audio-only MP4 with this MIME type.
            source.headers["Content-Type"] = "video/mp4"
            source.headers["Content-Length"] = str(len(source.getvalue()))
            return source
        opener = Mock()
        opener.open.side_effect = response
        with patch("services.media.validate_remote_url"), patch("services.media.build_opener", return_value=opener):
            result = self.media.download({"kind": "video", "url": VIDEO, "audio_url": AUDIO,
                                          "source": "page_data", "duration": 1.0})
        return result

    def test_real_separate_tracks_are_combined_and_intermediates_removed(self):
        result = self.download(make_track("video"), make_track("audio"))
        self.assertTrue(result["has_audio"])
        self.assertAlmostEqual(result["duration"], 1.0, places=2)
        with av.open(result["path"]) as combined:
            self.assertEqual(len(list(combined.decode(video=0))), 10)
        with av.open(result["path"]) as combined:
            self.assertGreater(len(list(combined.decode(audio=0))), 0)
        self.assertEqual([file.name for file in self.settings['downloads'].iterdir()], [Path(result["path"]).name])

    def test_failure_removes_source_tracks(self):
        with self.assertRaisesRegex(ValueError, "audio track"):
            self.download(make_track("video"), make_track("video"))
        self.assertEqual(list(self.settings['downloads'].iterdir()), [])

    def test_combined_input_budget(self):
        video, audio = make_track("video"), make_track("audio")
        self.media = MediaService(create_settings(storage=self.settings['storage'], max_download_bytes=len(video) + len(audio) - 1))
        with self.assertRaisesRegex(ValueError, "limit"):
            self.download(video, audio)
        self.assertEqual(list(self.settings['downloads'].iterdir()), [])

    def test_duration_mismatch_is_refused(self):
        path = self.settings['downloads'] / "clip.mp4"
        path.write_bytes(make_track("video"))
        with self.assertRaisesRegex(ValueError, "duration does not match"):
            self.media._video_info(path, 120)

    def test_partial_cdn_response_is_refused(self):
        response = MediaResponse(b"partial")
        response.headers["Content-Type"] = "video/mp4"
        response.headers["Content-Range"] = "bytes 0-6/1000"
        opener = Mock()
        opener.open.return_value = response
        with patch("services.media.validate_remote_url"), patch("services.media.build_opener", return_value=opener):
            with self.assertRaisesRegex(ValueError, "part of the media"):
                self.media.download({"kind": "video", "url": VIDEO})
        self.assertEqual(list(self.settings['downloads'].iterdir()), [])


class ReelToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_refreshes_metadata_and_downloads_the_reel(self):
        with tempfile.TemporaryDirectory() as directory:
            app = OpenFeed(create_settings(storage=Path(directory)))
            content = {"id": "instagram:TARGET", "caption": "Caption", "media": [{"kind": "video", "url": VIDEO}]}
            with patch.object(app, "get_instagram_content", new=AsyncMock(return_value=content)) as fetch, \
                    patch.object(app, "download_media", return_value={"path": "local.mp4", "has_audio": True}) as download:
                result = await app.download_instagram_reel("https://instagram.com/reel/TARGET/?tracking=1")
            fetch.assert_awaited_once_with("https://www.instagram.com/reel/TARGET/", True)
            download.assert_called_once_with("instagram:TARGET", 0, reuse=False)
            self.assertEqual(result["path"], "local.mp4")

    async def test_missing_or_ambiguous_video_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            app = OpenFeed(create_settings(storage=Path(directory)))
            for media in ([], [{"kind": "video"}, {"kind": "video"}]):
                content = {"media": media}
                with patch.object(app, "get_instagram_content", new=AsyncMock(return_value=content)), \
                        patch.object(app, "download_media") as download:
                    with self.assertRaises(RuntimeError):
                        await app.download_instagram_reel("https://instagram.com/reel/TARGET/")
                    download.assert_not_called()
