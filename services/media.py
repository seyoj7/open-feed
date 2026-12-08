import ipaddress
import heapq
import math
import os
import re
import socket
import tempfile
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from http.client import HTTPException
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


from platforms.instagram import media_url_allowed


def validate_remote_url(url: str) -> None:
    if not media_url_allowed(url):
        raise ValueError("Only HTTPS Instagram media CDN URLs are supported.")
    addresses = socket.getaddrinfo(urlsplit(url).hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(
        not ipaddress.ip_address(item[4][0]).is_global for item in addresses
    ):
        raise ValueError(
            "Media host resolved to a non-public address. Download refused."
        )


class SafeRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_remote_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class MediaService:
    def __init__(self, settings: dict):
        self.settings = settings

    def download(self, media: dict) -> dict:
        if media.get("source") != "page_data" or media.get("kind") != "video":
            return self._download_file(media)
        files = []
        keep = None
        try:
            video = self._download_file(media)
            files.append(Path(video["path"]))
            info = self._video_info(files[0], media.get("duration"))
            result = video
            if not info["has_audio"] and media.get("audio_url"):
                remaining = self.settings["max_download_bytes"] - video["bytes"]
                audio = self._download_file(
                    {"kind": "audio", "url": media["audio_url"]}, remaining
                )
                files.append(Path(audio["path"]))
                combined = self.settings["downloads"] / (uuid.uuid4().hex + ".mp4")
                files.append(combined)
                self._combine_tracks(files[0], files[1], combined)
                info = self._video_info(combined, media.get("duration"))
                if not info["has_audio"]:
                    raise ValueError("The retrieved reel has no usable audio track.")
                result = {
                    "path": str(combined),
                    "bytes": combined.stat().st_size,
                    "content_type": "video/mp4",
                }
            if result["bytes"] > self.settings["max_download_bytes"]:
                raise ValueError("Media exceeds the 100 MiB download limit.")
            keep = Path(result["path"])
            return {**result, **info}
        finally:
            for file in files:
                if file != keep:
                    file.unlink(missing_ok=True)

    def _video_info(self, path: Path, expected_duration: float | None = None) -> dict:
        import av

        try:
            with av.open(str(path)) as container:
                if not container.streams.video:
                    raise ValueError(
                        "The retrieved file does not contain a video track."
                    )
                stream = container.streams.video[0]
                duration = (
                    float(stream.duration * stream.time_base)
                    if stream.duration is not None and stream.time_base is not None
                    else (container.duration or 0) / av.time_base
                )
                if not math.isfinite(duration) or duration <= 0:
                    raise ValueError("The retrieved video has no known duration.")
                if duration > self.settings["max_transcription_seconds"]:
                    raise ValueError(
                        "Reel retrieval is limited to 30 minutes per file."
                    )
                if expected_duration and abs(duration - expected_duration) > max(
                    0.5, expected_duration * 0.02
                ):
                    raise ValueError(
                        "The retrieved video duration does not match the reel; partial playback was refused."
                    )
                if next(container.decode(video=0), None) is None:
                    raise ValueError(
                        "The retrieved video contains no decodable frames."
                    )
                return {
                    "duration": round(duration, 3),
                    "has_audio": bool(container.streams.audio),
                }
        except ValueError:
            raise
        except Exception:
            raise ValueError(
                "Cannot decode the retrieved reel. Protected or incomplete playback is unsupported."
            ) from None

    def _combine_tracks(self, video: Path, audio: Path, destination: Path) -> None:
        import av

        try:
            with av.open(str(video)) as video_input, av.open(
                str(audio)
            ) as audio_input, av.open(str(destination), "w", format="mp4") as output:
                if not audio_input.streams.audio:
                    raise ValueError(
                        "The retrieved audio file contains no audio track."
                    )
                video_stream = video_input.streams.video[0]
                audio_stream = audio_input.streams.audio[0]
                video_output = output.add_stream_from_template(video_stream)
                audio_output = output.add_stream_from_template(audio_stream)

                def video_packets():
                    for packet in video_input.demux(video_stream):
                        if packet.dts is not None:
                            packet.stream = video_output
                            yield packet

                def audio_packets():
                    for packet in audio_input.demux(audio_stream):
                        if packet.dts is not None:
                            packet.stream = audio_output
                            yield packet

                for packet in heapq.merge(
                    video_packets(),
                    audio_packets(),
                    key=lambda packet: (packet.dts or 0) * (packet.time_base or 0),
                ):
                    output.mux(packet)
            if os.name != "nt":
                destination.chmod(0o600)
        except ValueError:
            raise
        except Exception:
            raise ValueError(
                "Could not combine the reel's video and audio tracks locally."
            ) from None

    def _download_file(self, media: dict, byte_limit: int | None = None) -> dict:
        limit = (
            self.settings["max_download_bytes"] if byte_limit is None else byte_limit
        )
        if limit <= 0:
            raise ValueError("Media exceeds the 100 MiB download limit.")
        url = media["url"]
        temporary = None
        try:
            validate_remote_url(url)
            # No browser cookies, proxy credentials, or Authorization headers leave this service.
            opener = build_opener(ProxyHandler({}), SafeRedirects())
            request = Request(
                url,
                headers={
                    "User-Agent": "OpenFeed-MCP/0.1",
                    "Accept-Encoding": "identity",
                },
            )
            with opener.open(request, timeout=30) as response:
                content_type = response.headers.get_content_type()
                extensions = {
                    "image/jpeg": ".jpg",
                    "image/png": ".png",
                    "image/webp": ".webp",
                    "image/avif": ".avif",
                    "video/mp4": ".mp4",
                    "video/webm": ".webm",
                    "audio/mp4": ".m4a",
                    "audio/webm": ".webm",
                }
                extension = extensions.get(content_type)
                # Some Instagram audio-only MP4 files use the video/mp4 MIME type.
                audio_mp4 = media["kind"] == "audio" and content_type == "video/mp4"
                if extension is None or not (
                    content_type.startswith(media["kind"] + "/") or audio_mp4
                ):
                    raise ValueError(
                        "The CDN did not return a supported image/video type."
                    )
                content_range = response.headers.get("Content-Range")
                if content_range:
                    match = re.fullmatch(r"bytes 0-(\d+)/(\d+)", content_range)
                    if not match or int(match[1]) + 1 != int(match[2]):
                        raise ValueError(
                            "CDN returned only part of the media file; partial playback was refused."
                        )
                elif getattr(response, "status", 200) == 206:
                    raise ValueError("CDN returned an unverifiable partial media file.")
                length = response.headers.get("Content-Length")
                if limit <= 0 or (length and int(length) > limit):
                    raise ValueError("Media exceeds the 100 MiB download limit.")
                self.settings["downloads"].mkdir(
                    parents=True,
                    exist_ok=True,
                    mode=0o777 if os.name == "nt" else 0o700,
                )
                descriptor, temporary = tempfile.mkstemp(
                    dir=self.settings["downloads"], suffix=".part"
                )
                total = 0
                with os.fdopen(descriptor, "wb") as output:
                    while chunk := response.read(64 * 1024):
                        total += len(chunk)
                        if total > limit:
                            raise ValueError(
                                "Media exceeds the 100 MiB download limit."
                            )
                        output.write(chunk)
                if not total:
                    raise ValueError("CDN returned an empty media file.")
                if length and total != int(length):
                    raise ValueError("CDN returned an incomplete media file.")
                if content_range and total != int(content_range.rsplit("/", 1)[1]):
                    raise ValueError("CDN returned an incomplete media file.")
                destination = self.settings["downloads"] / (
                    uuid.uuid4().hex + extension
                )
                if os.name != "nt":
                    Path(temporary).chmod(0o600)
                os.replace(temporary, destination)
                return {
                    "path": str(destination),
                    "bytes": total,
                    "content_type": content_type,
                }
        except (HTTPError, URLError, TimeoutError, OSError, HTTPException) as error:
            if isinstance(error, HTTPError):
                error.close()
            # Signed CDN URLs must not appear in error messages sent to clients/logs.
            raise RuntimeError(
                "Media download failed. Access may be denied or its URL expired. "
                "Fetch the original post with refresh=true before trying again."
            ) from None
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)

    def local_video(self, path: str) -> Path:
        root = self.settings["downloads"].resolve()
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        candidate = candidate.resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise ValueError(
                "Choose an existing file inside storage/downloads (symlink escapes are refused)."
            )
        if candidate.suffix.lower() not in {
            ".mp4",
            ".webm",
            ".mov",
            ".mkv",
            ".m4a",
            ".mp3",
            ".wav",
        }:
            raise ValueError("Choose an MP4, WebM, MOV, MKV, M4A, MP3, or WAV file.")
        if not 0 < candidate.stat().st_size <= self.settings["max_download_bytes"]:
            raise ValueError("The media file must be nonempty and at most 100 MiB.")
        return candidate
