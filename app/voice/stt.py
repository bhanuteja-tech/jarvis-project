"""Local free Speech-to-Text engine using ``faster-whisper`` (CTranslate2 CPU int8).

Optimized for low-RAM (8 GB) Windows/Linux/macOS machines:
- Default model: ``base.en`` (~145 MB on disk, ~160 MB RAM over Kokoro).
  Set ``WHISPER_MODEL=tiny.en`` for minimum RAM on tight machines.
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

DEFAULT_WHISPER_INITIAL_PROMPT = (
    "Hi Jarvis. Open YouTube, Chrome, Edge, VS Code, WhatsApp, GitHub, "
    "Notepad, Downloads, Desktop, Music. Search, scroll down, volume, "
    "system status, send message, stop, bye Jarvis."
)

# Phrases Whisper frequently hallucinates on silence / fan noise when confidence is low.
_SILENCE_HALLUCINATIONS = frozenset(
    {
        "you",
        "thank you",
        "thanks for watching",
        "thank you for watching",
        "please subscribe",
        "subscribe",
        "bye",
        "bye-bye",
        "subtitles by the amara.org community",
        "transcribed by https://otter.ai",
        "...",
    }
)


def _filter_whisper_segments(segments: Any) -> str:
    """Join trustworthy Whisper segments while dropping silence/noise hallucinations.

    Mock/test segments without ``no_speech_prob`` or ``avg_logprob`` attributes
    default to ``0.0`` and are always preserved.
    """
    kept: list[str] = []
    for seg in segments:
        raw_text = str(getattr(seg, "text", "") or "").strip()
        if not raw_text:
            continue
        no_speech_prob = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
        avg_logprob = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
        normalized = raw_text.lower().strip(" .,!?;:-")

        # Hard drop obvious non-speech / garble.
        if no_speech_prob > 0.75:
            logger.debug(
                "Whisper dropped high no_speech_prob=%.2f text=%r",
                no_speech_prob,
                raw_text,
            )
            continue
        if no_speech_prob > 0.60 and avg_logprob < -0.95:
            logger.debug(
                "Whisper dropped low-confidence silence segment nsp=%.2f lp=%.2f text=%r",
                no_speech_prob,
                avg_logprob,
                raw_text,
            )
            continue
        if avg_logprob < -1.35:
            logger.debug(
                "Whisper dropped garbled segment lp=%.2f text=%r",
                avg_logprob,
                raw_text,
            )
            continue
        if normalized in _SILENCE_HALLUCINATIONS and (
            no_speech_prob > 0.40 or avg_logprob < -0.80
        ):
            logger.debug(
                "Whisper dropped silence hallucination nsp=%.2f lp=%.2f text=%r",
                no_speech_prob,
                avg_logprob,
                raw_text,
            )
            continue
        kept.append(raw_text)
    return " ".join(kept).strip()


class LocalSttError(RuntimeError):
    """Typed failure raised when local faster-whisper initialization or transcription fails."""

    def __init__(self, message: str, *, code: str = "whisper_failed") -> None:
        super().__init__(message)
        self.code = code


def _register_local_cuda_dlls() -> None:
    """On Windows, expose bundled CUDA 12 DLLs (e.g. Ollama's) for CTranslate2 GPU STT."""
    if os.name != "nt":
        return
    local_app = Path(os.environ.get("LOCALAPPDATA", ""))
    candidates = [local_app / "Programs" / "Ollama" / "lib" / "ollama" / "cuda_v12"]
    for cand in candidates:
        if cand.is_dir() and (cand / "cublas64_12.dll").is_file():
            s = str(cand)
            if s not in os.environ.get("PATH", ""):
                os.environ["PATH"] = s + os.pathsep + os.environ.get("PATH", "")
            add_dll_dir = getattr(os, "add_dll_directory", None)
            if add_dll_dir is not None:
                try:
                    add_dll_dir(s)
                except OSError:
                    pass
            return


def _try_whisper_load(
    whisper_cls: Any,
    model_name: str,
    *,
    device: str,
    compute_type: str,
    cpu_threads: int,
) -> Any:
    kwargs: dict[str, Any] = {
        "device": device,
        "compute_type": compute_type,
        "num_workers": 1,
    }
    if device == "cpu":
        kwargs["cpu_threads"] = cpu_threads
    try:
        # Prefer local cache first to avoid slow HuggingFace HEAD round-trips on startup.
        return whisper_cls(model_name, local_files_only=True, **kwargs)
    except Exception:  # noqa: BLE001
        return whisper_cls(model_name, local_files_only=False, **kwargs)


def _default_whisper_factory(model_name: str, device: str, compute_type: str) -> Any:
    try:
        import ctranslate2  # type: ignore[import-not-found]
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]
    except ImportError as exc:
        raise LocalSttError(
            "faster-whisper is not installed. Run: pip install faster-whisper",
            code="whisper_not_installed",
        ) from exc

    cpu_threads = min(4, max(2, (os.cpu_count() or 4) // 2))
    req_dev = (device or "auto").strip().lower()
    req_ct = (compute_type or "int8").strip().lower()

    # Build ordered attempt list: GPU (when available & requested/auto) -> CPU int8 fallback.
    attempts: list[tuple[str, str]] = []
    if req_dev in {"auto", "cuda"}:
        _register_local_cuda_dlls()
        has_cuda = False
        try:
            has_cuda = int(ctranslate2.get_cuda_device_count()) > 0
        except Exception:  # noqa: BLE001
            has_cuda = False
        if has_cuda:
            if req_dev == "cuda" and req_ct not in {"auto", ""}:
                attempts.append(("cuda", req_ct))
            attempts.extend([("cuda", "int8_float16"), ("cuda", "float16")])
    attempts.append(("cpu", req_ct if req_dev == "cpu" and req_ct else "int8"))

    # Deduplicate while preserving priority order.
    seen_pairs: set[tuple[str, str]] = set()
    ordered: list[tuple[str, str]] = []
    for pair in attempts:
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            ordered.append(pair)

    last_exc: Exception | None = None
    for dev, ct in ordered:
        try:
            model = _try_whisper_load(
                WhisperModel,
                model_name,
                device=dev,
                compute_type=ct,
                cpu_threads=cpu_threads,
            )
            logger.info(
                "WhisperModel loaded model=%s device=%s compute_type=%s",
                model_name,
                dev,
                ct,
            )
            return model
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            logger.warning(
                "WhisperModel load attempt failed model=%s device=%s compute_type=%s err=%s",
                model_name,
                dev,
                ct,
                exc,
            )

    raise LocalSttError(
        f"Failed to initialize faster-whisper ({model_name}): {last_exc}",
        code="whisper_init_failed",
    ) from last_exc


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
            (settings.whisper_model or "base.en").strip(),
            (settings.whisper_device or "auto").strip(),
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
                    beam_size=2,
                    best_of=1,
                    temperature=0.0,
                    condition_on_previous_text=False,
                    without_timestamps=True,
                    no_speech_threshold=0.6,
                    initial_prompt=DEFAULT_WHISPER_INITIAL_PROMPT,
                    vad_filter=True,
                    vad_parameters={
                        "min_silence_duration_ms": 400,
                        "speech_pad_ms": 250,
                    },
                    language=lang_arg,
                )
                text = _filter_whisper_segments(segments)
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
