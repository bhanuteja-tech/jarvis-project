"""Local free Speech-to-Text engine using ``faster-whisper`` (CTranslate2 CPU int8).

Optimized for low-RAM (8 GB) Windows/Linux/macOS machines:
- Default model: ``tiny.en`` (~75 MB on disk, ~150-250 MB RAM, fast CPU inference).
- Lazy singleton initialization protected by ``threading.Lock``.
- Thread-safe transcription serialized behind ``_transcribe_lock``.
- 30s init-failure cooldown so missing packages/models fail fast to fallback.
- Accepts browser-recorded audio bytes (webm/ogg/wav/mp4/m4a) via temporary file.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.config.settings import Settings, get_settings

logger = logging.getLogger(__name__)

_INIT_FAILURE_COOLDOWN_SECONDS = 30.0


class LocalSttError(RuntimeError):
    """Typed failure raised when local faster-whisper initialization or transcription fails."""

    def __init__(self, message: str, *, code: str = "whisper_failed") -> None:
        super().__init__(message)
        self.code = code


def _default_whisper_factory(model_name: str, device: str, compute_type: str) -> Any:
    try:
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]
    except ImportError as exc:
        raise LocalSttError(
            "faster-whisper is not installed. Run: pip install faster-whisper",
            code="whisper_not_installed",
        ) from exc

    try:
        # Keep cpu_threads conservative on 8 GB / laptop CPUs to avoid starving Ollama/browser.
        return WhisperModel(
            model_name,
            device=device or "cpu",
            compute_type=compute_type or "int8",
            cpu_threads=2,
        )
    except Exception as exc:  # noqa: BLE001
        raise LocalSttError(
            f"Failed to initialize faster-whisper ({model_name}): {exc}",
            code="whisper_init_failed",
        ) from exc


def _decode_to_16k_mono_float32(file_path: str) -> Any:
    """Decode WAV/WebM/OGG/MP4/MP3/M4A to 16 kHz mono float32 numpy array.

    Bypasses ``faster_whisper.audio.decode_audio`` which breaks on PyAV 19+
    (``metadata_errors="ignore"`` removed from ``av.open``).
    """
    import av  # type: ignore[import-not-found]
    import numpy as np

    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
    chunks: list[Any] = []
    with av.open(file_path, mode="r") as container:
        audio_streams = [s for s in container.streams if s.type == "audio"]
        if not audio_streams:
            raise LocalSttError("Uploaded file contained no audio track", code="empty_audio")
        for frame in container.decode(audio_streams[0]):
            for resampled in resampler.resample(frame):
                chunks.append(resampled.to_ndarray().reshape(-1))
        for resampled in resampler.resample(None):
            chunks.append(resampled.to_ndarray().reshape(-1))

    if not chunks:
        raise LocalSttError("No decodable audio samples found", code="empty_audio")
    pcm = np.concatenate(chunks).astype(np.float32) / 32768.0
    return pcm


class LocalWhisperSttEngine:
    """Thread-safe lazy singleton wrapper around ``faster-whisper``."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        factory: Callable[[str, str, str], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._factory = factory or _default_whisper_factory
        self._clock = clock
        self._init_lock = threading.Lock()
        self._transcribe_lock = threading.Lock()
        self._model: Any | None = None
        self._loaded_key: tuple[str, str, str] | None = None
        self._init_failed_at: float | None = None
        self._init_error: LocalSttError | None = None
        self.init_count = 0

    def status(self, settings: Settings | None = None) -> dict[str, Any]:
        cfg = settings or self._settings or get_settings()
        try:
            import importlib.util

            installed = importlib.util.find_spec("faster_whisper") is not None
        except Exception:  # noqa: BLE001
            installed = False
        return {
            "installed": installed,
            "loaded": self._model is not None,
            "available": self._model is not None or installed,
            "model": cfg.whisper_model,
            "device": cfg.whisper_device,
            "compute_type": cfg.whisper_compute_type,
        }

    def _ensure_loaded(self, settings: Settings) -> Any:
        key = (
            (settings.whisper_model or "tiny.en").strip(),
            (settings.whisper_device or "cpu").strip(),
            (settings.whisper_compute_type or "int8").strip(),
        )
        if self._model is not None and self._loaded_key == key:
            return self._model
        with self._init_lock:
            if self._model is not None and self._loaded_key == key:
                return self._model
            if (
                self._init_error is not None
                and self._init_failed_at is not None
                and (self._clock() - self._init_failed_at) < _INIT_FAILURE_COOLDOWN_SECONDS
            ):
                raise self._init_error
            try:
                model = self._factory(*key)
            except LocalSttError as exc:
                self._init_error = exc
                self._init_failed_at = self._clock()
                logger.warning("Local Whisper STT unavailable code=%s msg=%s", exc.code, exc)
                raise
            except Exception as exc:  # noqa: BLE001
                err = LocalSttError(f"Whisper init error: {exc}", code="whisper_init_failed")
                self._init_error = err
                self._init_failed_at = self._clock()
                logger.warning("Local Whisper STT init failed: %s", exc)
                raise err from exc

            self._model = model
            self._loaded_key = key
            self._init_error = None
            self._init_failed_at = None
            self.init_count += 1
            logger.info(
                "Local Whisper STT initialized model=%s init_count=%d",
                key[0],
                self.init_count,
            )
            return model

    def transcribe(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "utterance.webm",
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        """Transcribe audio bytes into ``{text, language_code, audio_duration_secs}``."""
        if not audio_bytes:
            raise LocalSttError("Audio upload was empty", code="empty_audio")
        cfg = settings or self._settings or get_settings()
        model = self._ensure_loaded(cfg)

        suffix = Path(filename or "utterance.webm").suffix.lower()
        if suffix not in {".wav", ".webm", ".ogg", ".mp4", ".m4a", ".mp3", ".flac"}:
            suffix = ".webm"

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
                tf.write(audio_bytes)
                tmp_path = tf.name

            audio_input: Any = tmp_path
            try:
                audio_input = _decode_to_16k_mono_float32(tmp_path)
            except LocalSttError:
                raise
            except Exception:  # noqa: BLE001 - fall back to faster-whisper path in mocks/tests
                audio_input = tmp_path

            with self._transcribe_lock:
                lang_arg = "en" if str(cfg.whisper_model or "").endswith(".en") else None
                segments, info = model.transcribe(
                    audio_input,
                    beam_size=1,
                    vad_filter=True,
                    language=lang_arg,
                )
                text = " ".join(str(seg.text or "").strip() for seg in segments).strip()
            return {
                "text": text,
                "language_code": str(getattr(info, "language", None) or "en"),
                "audio_duration_secs": float(getattr(info, "duration", None) or 0.0),
                "provider": "faster_whisper",
            }
        except LocalSttError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise LocalSttError(
                f"Local Whisper transcription failed: {exc}",
                code="whisper_failed",
            ) from exc
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


default_whisper_engine = LocalWhisperSttEngine()

__all__ = [
    "LocalSttError",
    "LocalWhisperSttEngine",
    "default_whisper_engine",
]
