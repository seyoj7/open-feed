import hashlib
import json
import re
import tempfile
import threading
from pathlib import Path


from database import Database
from services.media import MediaService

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
            "or prepare a larger local model using OPENFEED_MODEL=small."
        )


class TranscriptionService:
    def __init__(self, settings: dict, database: Database, media: MediaService):
        self.settings = settings
        self.database = database
        self.media = media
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
        with self._lock:
            with file.open("rb") as source:
                digest = hashlib.file_digest(source, "sha256").hexdigest()
            key = hashlib.sha256(
                json.dumps(
                    [digest, self.settings["model"], language, DECODING_OPTIONS],
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            cached = self.database.get_transcript(key)
            if cached:
                return {**cached, "path": str(file), "cached": True}
            self._check_duration(file)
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
        import av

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
                        "Local transcription is limited to 30 minutes per file."
                    )
        except ValueError:
            raise
        except Exception:
            raise ValueError("Cannot decode this local media file.") from None
