import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import av
import httpx

from database import Database
from services.media import MediaService

GROQ_MODEL = "whisper-large-v3-turbo"
GROQ_ENDPOINT = "https://api.groq.com/openai/v1/audio/transcriptions"
MAX_UPLOAD_BYTES = 25_000_000
MAX_RETRIES = 2
MAX_RETRY_WAIT = 30


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    value = response.headers.get("retry-after")
    if value:
        try:
            delay = float(value)
        except ValueError:
            try:
                delay = (
                    parsedate_to_datetime(value) - datetime.now(timezone.utc)
                ).total_seconds()
            except (ValueError, TypeError, OverflowError):
                delay = 2**attempt
        if math.isfinite(delay):
            return max(0, delay)
    return 2**attempt


def _extract_audio(path: Path, output) -> None:
    """Keep the full audio timeline; upload no video, filenames, or metadata."""
    try:
        with av.open(str(path)) as source, av.open(
            output, mode="w", format="flac"
        ) as target:
            stream = target.add_stream("flac", rate=16000)
            stream.layout = "mono"
            resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
            samples = 0
            for frame in source.decode(audio=0):
                for audio in resampler.resample(frame):
                    audio.pts = samples
                    samples += audio.samples
                    for packet in stream.encode(audio):
                        target.mux(packet)
            for audio in resampler.resample(None):
                audio.pts = samples
                samples += audio.samples
                for packet in stream.encode(audio):
                    target.mux(packet)
            for packet in stream.encode(None):
                target.mux(packet)
    except Exception:
        raise RuntimeError("Cannot extract audio for Groq transcription.") from None


def _normalize_groq_transcript(payload: dict) -> dict:
    try:
        text = payload["text"].strip()
        language = payload["language"]
        duration = float(payload["duration"])
        if (
            not isinstance(language, str)
            or not language
            or not math.isfinite(duration)
            or duration <= 0
        ):
            raise ValueError
        parts = []
        for segment in payload["segments"]:
            start, end = float(segment["start"]), float(segment["end"])
            if not (math.isfinite(start) and math.isfinite(end) and 0 <= start <= end):
                raise ValueError
            parts.append(
                {
                    "start": round(start, 3),
                    "end": round(end, 3),
                    "text": segment["text"].strip(),
                }
            )
        if text and not parts:
            raise ValueError
        return {
            "text": text,
            "language": language,
            "duration": duration,
            "segments": parts,
        }
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise RuntimeError(
            "Groq returned an invalid timestamped transcript. Try again later."
        ) from None


def _transcribe_groq(path: Path, language: str | None) -> dict:
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key or not key.isascii() or any(character.isspace() for character in key):
        raise RuntimeError(
            "Set a valid GROQ_API_KEY in the server environment or private .env file."
        )
    # TemporaryFile is removed on success and on every error, including retry exhaustion.
    with tempfile.TemporaryFile() as audio:
        _extract_audio(path, audio)
        size = audio.seek(0, 2)
        if size > MAX_UPLOAD_BYTES:
            raise ValueError(
                "Extracted audio exceeds Groq's 25 MB upload limit. Use local transcription or a shorter file."
            )
        data = {
            "model": GROQ_MODEL,
            "response_format": "verbose_json",
            "timestamp_granularities[]": "segment",
            "temperature": "0",
        }
        if language:
            data["language"] = language
        with httpx.Client(
            timeout=httpx.Timeout(120, connect=10), follow_redirects=False
        ) as client:
            for attempt in range(MAX_RETRIES + 1):
                audio.seek(0)
                try:
                    response = client.post(
                        GROQ_ENDPOINT,
                        headers={"Authorization": f"Bearer {key}"},
                        data=data,
                        files={"file": ("audio.flac", audio, "audio/flac")},
                    )
                except httpx.RequestError:
                    if attempt < MAX_RETRIES:
                        time.sleep(2**attempt)
                        continue
                    raise RuntimeError(
                        "Cannot reach Groq or the request timed out. Try again later."
                    ) from None
                status = response.status_code
                if status == 200:
                    try:
                        payload = response.json()
                    except ValueError:
                        raise RuntimeError(
                            "Groq returned an invalid JSON transcript. Try again later."
                        ) from None
                    return _normalize_groq_transcript(payload)
                if status in (401, 403):
                    raise RuntimeError(
                        "Groq authentication or access failed. Check GROQ_API_KEY and model permissions."
                    )
                if status == 429 or 500 <= status < 600:
                    delay = _retry_delay(response, attempt)
                    if attempt < MAX_RETRIES and delay <= MAX_RETRY_WAIT:
                        time.sleep(delay)
                        continue
                    if status == 429:
                        raise RuntimeError(
                            "Groq rate limit reached. Wait before retrying; check your Groq account limits."
                        )
                    raise RuntimeError(
                        "Groq is temporarily unavailable. Try again later."
                    )
                if status == 413:
                    raise RuntimeError(
                        "Groq rejected the audio size. Use local transcription or a shorter file."
                    )
                raise RuntimeError(
                    f"Groq transcription failed (HTTP {status}). Check the audio and requested language."
                )

    raise RuntimeError("Groq transcription retry attempts exhausted. Try again later.")


# Include recognition settings in cache keys so old decoding results are not reused.
DECODING_OPTIONS = {
    "beam_size": 1,
    "condition_on_previous_text": False,
    "repetition_penalty": 1.1,
    "vad_filter": True,
}


def check_transcript(text: str) -> None:
    if re.search(r"\b(\w+)(?:\s+\1){5,}\b", text.casefold()):
        raise RuntimeError(
            "Speech recognition produced repetitive, unreliable text. "
            "Do not use it as evidence. Try transcribe_video with the known spoken language "
            "or switch transcription backend/model. For local recognition, prepare a larger "
            'model by setting MODEL = "small" in config.py.'
        )


class TranscriptionService:
    def __init__(self, settings: dict, database: Database, media: MediaService):
        self.settings = settings
        self.database = database
        self.media = media
        self.backend = settings.get("transcription_backend", "local").strip().lower()
        if self.backend not in {"local", "groq"}:
            raise ValueError(
                "TRANSCRIPTION_BACKEND in config.py must be local or groq."
            )
        self._model = None
        self._lock = threading.Lock()

    def prepare_model(self) -> None:
        try:
            from faster_whisper.utils import download_model

            # Fail before starting a network download when the cache is unwritable.
            with tempfile.TemporaryFile(dir=self.settings["models"]) as probe:
                probe.write(b"OpenFeed model cache write check")
            download_model(
                self.settings["model"], cache_dir=str(self.settings["models"])
            )
        except PermissionError:
            raise RuntimeError(
                f"Cannot write model files in {self.settings['models']}. "
                "Check that your OS user has write access to this folder."
            ) from None
        except Exception as error:
            # Do not echo HTTP exceptions that could contain signed URLs or tokens.
            raise RuntimeError(
                f"Model download failed ({type(error).__name__}). "
                "Check internet access to Hugging Face and available disk space. "
                "Run 'python server.py prepare-model' again to resume the download."
            ) from None

    def _load_model(self):
        if self._model is None:
            from faster_whisper import WhisperModel

            try:
                self._model = WhisperModel(
                    self.settings["model"],
                    device="cpu",
                    compute_type="int8",
                    download_root=str(self.settings["models"]),
                    local_files_only=True,
                )
            except Exception:
                raise RuntimeError(
                    "Cannot load the local model. Run 'python server.py prepare-model' "
                    "with internet access first."
                ) from None
        return self._model

    def transcribe(self, path: str, language: str | None = None) -> dict:
        file = self.media.local_video(path)
        if language is not None and (
            not language.isalpha() or len(language) not in (2, 3)
        ):
            raise ValueError(
                "Use a Whisper language code such as en or hi, or omit language to detect it."
            )
        language = language.lower() if language else None
        backend = self.backend
        with self._lock:
            with file.open("rb") as source:
                digest = hashlib.file_digest(source, "sha256").hexdigest()
            key = hashlib.sha256(
                json.dumps(
                    (
                        [digest, self.settings["model"], language, DECODING_OPTIONS]
                        if backend == "local"
                        else [
                            digest,
                            "groq",
                            GROQ_MODEL,
                            language,
                            {
                                "response_format": "verbose_json",
                                "audio": "flac-16000-mono-v1",
                            },
                        ]
                    ),
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            cached = self.database.get_transcript(key)
            if cached:
                return {**cached, "path": str(file), "cached": True}
            self._check_duration(file)
            if backend == "groq":
                transcript = _transcribe_groq(file, language)
                check_transcript(transcript["text"])
                result = {
                    "path": str(file),
                    "sha256": digest,
                    "backend": "groq",
                    "model": GROQ_MODEL,
                    **transcript,
                }
                self.database.save_transcript(key, result)
                return {**result, "cached": False}
            model = self._load_model()
            try:
                segments, info = model.transcribe(
                    str(file), language=language, **DECODING_OPTIONS
                )
                parts = [
                    {
                        "start": round(segment.start, 3),
                        "end": round(segment.end, 3),
                        "text": segment.text.strip(),
                    }
                    for segment in segments
                ]
            except Exception:
                raise RuntimeError(
                    "Local transcription failed. Check that the file has a supported audio track "
                    "and that the requested language is supported by Whisper."
                ) from None
            text = " ".join(part["text"] for part in parts)
            check_transcript(text)
            result = {
                "path": str(file),
                "sha256": digest,
                "model": self.settings["model"],
                "language": info.language,
                "duration": info.duration,
                "text": text,
                "segments": parts,
            }
            self.database.save_transcript(key, result)
            return {**result, "cached": False}

    def _check_duration(self, path: Path) -> None:
        try:
            with av.open(str(path)) as container:
                if not container.streams.audio or container.duration is None:
                    raise ValueError(
                        "Media must have an audio track and a known duration."
                    )
                duration = container.duration / av.time_base
                if (
                    duration <= 0
                    or duration > self.settings["max_transcription_seconds"]
                ):
                    raise ValueError(
                        "Media exceeds the configured transcription duration limit."
                    )
        except ValueError:
            raise
        except Exception:
            raise ValueError("Cannot decode this local media file.") from None
