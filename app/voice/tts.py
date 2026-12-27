"""Local Kokoro ONNX Text-to-Speech engine (Windows/Linux/macOS CPU-safe).

Uses ``kokoro-onnx`` + ``onnxruntime`` (CPUExecutionProvider) with NO PyTorch
or MLX dependency. Singleton lazy initialization with thread-safe synthesis,
long-text chunking, and standard 16-bit mono PCM WAV output for browsers.
"""

from __future__ import annotations

import io
import logging
import math
import re
import struct
import threading
import time
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.config.settings import Settings, get_settings

logger = logging.getLogger(__name__)

DEFAULT_KOKORO_MODEL_DIR = Path("models") / "kokoro"
DEFAULT_KOKORO_INT8_MODEL_FILE = "kokoro-v1.0.int8.onnx"
DEFAULT_KOKORO_MODEL_FILE = "kokoro-v1.0.onnx"
DEFAULT_KOKORO_VOICES_FILE = "voices-v1.0.bin"
DEFAULT_CHUNK_MAX_CHARS = 280
DEFAULT_MAX_TOTAL_CHARS = 4000
DEFAULT_INTER_CHUNK_PAUSE_MS = 120
_INIT_FAILURE_COOLDOWN_SECONDS = 30.0
_KOKORO_VOICE_RE = re.compile(r"^[a-z]{2}_[a-z0-9_]{1,40}$")

_LANG_PREFIX_MAP: dict[str, str] = {
    "af": "en-us",
    "am": "en-us",
    "bf": "en-gb",
    "bm": "en-gb",
    "ef": "es",
    "em": "es",
    "ff": "fr-fr",
    "hf": "hi",
    "hm": "hi",
    "if": "it",
    "im": "it",
    "jf": "ja",
    "jm": "ja",
    "pf": "pt-br",
    "pm": "pt-br",
    "zf": "cmn",
    "zm": "cmn",
}


class KokoroTtsError(RuntimeError):
    """Typed failure raised when local Kokoro initialization or synthesis fails."""

    def __init__(self, message: str, *, code: str = "kokoro_synthesis_failed") -> None:
        super().__init__(message)
        self.code = code


def clean_text_for_tts(text: str, *, max_chars: int = DEFAULT_MAX_TOTAL_CHARS) -> str:
    """Strip markdown/code artifacts while preserving full speakable sentences."""
    if not text:
        return ""
    clean = re.sub(r"```[\s\S]*?```", " ", text)
    clean = re.sub(r"`([^`]+)`", r"\1", clean)
    clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", clean)
    clean = re.sub(r"https?://\S+", " ", clean)
    clean = re.sub(r"[#*_\-]", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:max_chars].strip()


def resolve_kokoro_lang(voice: str) -> str:
    """Map Kokoro voice prefix (e.g. ``af_heart``) to phonemizer language code."""
    prefix = (voice or "").strip().lower()[:2]
    return _LANG_PREFIX_MAP.get(prefix, "en-us")


def chunk_text_for_tts(text: str, *, max_chars: int = DEFAULT_CHUNK_MAX_CHARS) -> list[str]:
    """Split long text into natural sentence/clause chunks bounded by ``max_chars``."""
    clean = (text or "").strip()
    if not clean:
        return []
    limit = max(40, int(max_chars))
    if len(clean) <= limit:
        return [clean]

    sentences = re.split(r"(?<=[.!?])\s+", clean)
    chunks: list[str] = []
    current = ""

    def _flush() -> None:
        nonlocal current
        if current.strip():
            chunks.append(current.strip())
            current = ""

    for sent in sentences:
        part = sent.strip()
        if not part:
            continue
        if len(part) <= limit:
            candidate = f"{current} {part}".strip() if current else part
            if len(candidate) <= limit:
                current = candidate
            else:
                _flush()
                current = part
            continue

        # Oversized single sentence: split on commas/semicolons, then words.
        _flush()
        clauses = re.split(r"(?<=[,;:])\s+", part)
        for clause in clauses:
            c = clause.strip()
            if not c:
                continue
            if len(c) <= limit:
                candidate = f"{current} {c}".strip() if current else c
                if len(candidate) <= limit:
                    current = candidate
                else:
                    _flush()
                    current = c
                continue
            _flush()
            words = c.split()
            for word in words:
                candidate = f"{current} {word}".strip() if current else word
                if len(candidate) <= limit:
                    current = candidate
                else:
                    _flush()
                    current = word
        _flush()

    _flush()
    return chunks


def _samples_to_int16_bytes(samples: Any) -> bytes:
    """Convert float32/float64/int16 sequence (numpy array or list) to PCM int16 bytes."""
    if hasattr(samples, "tolist"):
        try:
            # Fast numpy path when available
            import numpy as np

            arr = np.asarray(samples, dtype=np.float32).reshape(-1)
            clipped = np.clip(arr, -1.0, 1.0)
            return (clipped * 32767.0).astype(np.int16).tobytes()
        except Exception:  # noqa: BLE001
            samples = samples.tolist()

    out = bytearray()
    for val in samples:
        try:
            f = float(val)
            if not math.isfinite(f):
                f = 0.0
        except (TypeError, ValueError):
            f = 0.0
        if f > 1.0:
            f = 1.0
        elif f < -1.0:
            f = -1.0
        out.extend(struct.pack("<h", int(f * 32767.0)))
    return bytes(out)


def encode_pcm_wav(
    pcm_chunks: list[tuple[Any, int]],
    *,
    pause_ms: int = DEFAULT_INTER_CHUNK_PAUSE_MS,
) -> tuple[bytes, int]:
    """Concatenate synthesized chunks into a browser-compatible mono 16-bit WAV."""
    if not pcm_chunks:
        raise KokoroTtsError("No audio samples were generated", code="kokoro_synthesis_failed")

    sample_rate = int(pcm_chunks[0][1] or 24000)
    if sample_rate <= 0:
        sample_rate = 24000

    pause_frames = max(0, int(sample_rate * max(0, pause_ms) / 1000.0))
    silence = b"\x00\x00" * pause_frames

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        for idx, (samples, _sr) in enumerate(pcm_chunks):
            pcm_bytes = _samples_to_int16_bytes(samples)
            if not pcm_bytes:
                continue
            if idx > 0 and silence:
                wf.writeframes(silence)
            wf.writeframes(pcm_bytes)

    wav_bytes = buf.getvalue()
    if len(wav_bytes) <= 44:
        raise KokoroTtsError("Generated WAV output was empty", code="kokoro_synthesis_failed")
    return wav_bytes, sample_rate


def _default_kokoro_factory(model_path: str, voices_path: str) -> Any:
    """Import and initialize ``kokoro_onnx.Kokoro`` using CPUExecutionProvider."""
    try:
        from kokoro_onnx import Kokoro  # type: ignore[import-not-found]
    except ImportError as exc:
        raise KokoroTtsError(
            "kokoro-onnx is not installed. Run: pip install kokoro-onnx soundfile",
            code="kokoro_not_installed",
        ) from exc

    m_path = Path(model_path)
    v_path = Path(voices_path)
    if not m_path.is_file() or not v_path.is_file():
        raise KokoroTtsError(
            f"Kokoro model files not found ({m_path}, {v_path}). "
            "Download kokoro-v1.0.onnx and voices-v1.0.bin into models/kokoro/.",
            code="kokoro_model_missing",
        )

    try:
        return Kokoro(str(m_path), str(v_path))
    except Exception as exc:  # noqa: BLE001
        raise KokoroTtsError(
            f"Failed to initialize Kokoro ONNX model: {exc}",
            code="kokoro_init_failed",
        ) from exc


class KokoroTtsEngine:
    """Thread-safe lazy singleton wrapper around ``kokoro-onnx``."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        factory: Callable[[str, str], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._factory = factory or _default_kokoro_factory
        self._clock = clock
        self._init_lock = threading.Lock()
        self._synth_lock = threading.Lock()
        self._model: Any | None = None
        self._init_failed_at: float | None = None
        self._init_error: KokoroTtsError | None = None
        self.init_count = 0

    def _resolve_paths(self, settings: Settings) -> tuple[str, str]:
        configured_model = (settings.kokoro_model_path or "").strip()
        if configured_model:
            m_path = configured_model
        else:
            # Prefer quantized int8 model (88 MB, ~3x lower RAM) on constrained systems
            # when present; fall back to full FP32 kokoro-v1.0.onnx otherwise.
            int8_path = DEFAULT_KOKORO_MODEL_DIR / DEFAULT_KOKORO_INT8_MODEL_FILE
            fp32_path = DEFAULT_KOKORO_MODEL_DIR / DEFAULT_KOKORO_MODEL_FILE
            m_path = str(int8_path if int8_path.is_file() or not fp32_path.is_file() else fp32_path)
        v_path = (settings.kokoro_voices_path or "").strip() or str(
            DEFAULT_KOKORO_MODEL_DIR / DEFAULT_KOKORO_VOICES_FILE
        )
        return m_path, v_path

    def status(self, settings: Settings | None = None) -> dict[str, Any]:
        """Fast non-blocking availability metadata (never downloads or loads model)."""
        cfg = settings or self._settings or get_settings()
        m_path, v_path = self._resolve_paths(cfg)
        try:
            import importlib.util

            pkg_installed = importlib.util.find_spec("kokoro_onnx") is not None
        except Exception:  # noqa: BLE001
            pkg_installed = False
        files_present = Path(m_path).is_file() and Path(v_path).is_file()
        loaded = self._model is not None
        return {
            "installed": pkg_installed,
            "model_files_present": files_present,
            "loaded": loaded,
            "available": loaded or (pkg_installed and files_present),
            "voice": cfg.kokoro_voice,
            "speed": cfg.kokoro_speed,
        }

    def _ensure_loaded(self, settings: Settings) -> Any:
        if self._model is not None:
            return self._model
        with self._init_lock:
            if self._model is not None:
                return self._model
            if (
                self._init_error is not None
                and self._init_failed_at is not None
                and (self._clock() - self._init_failed_at) < _INIT_FAILURE_COOLDOWN_SECONDS
            ):
                raise self._init_error
            m_path, v_path = self._resolve_paths(settings)
            try:
                model = self._factory(m_path, v_path)
            except KokoroTtsError as exc:
                self._init_error = exc
                self._init_failed_at = self._clock()
                logger.warning("Kokoro TTS unavailable code=%s msg=%s", exc.code, exc)
                raise
            except Exception as exc:  # noqa: BLE001
                err = KokoroTtsError(
                    f"Kokoro initialization error: {exc}",
                    code="kokoro_init_failed",
                )
                self._init_error = err
                self._init_failed_at = self._clock()
                logger.warning("Kokoro TTS init failed: %s", exc)
                raise err from exc

            self._model = model
            self._init_error = None
            self._init_failed_at = None
            self.init_count += 1
            logger.info("Kokoro TTS model initialized (init_count=%d)", self.init_count)
            return model

    def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        speed: float | None = None,
        settings: Settings | None = None,
    ) -> tuple[bytes, str, int]:
        """Synthesize ``text`` to WAV bytes. Returns ``(wav_bytes, voice, sample_rate)``."""
        cfg = settings or self._settings or get_settings()
        clean = clean_text_for_tts(text)
        if not clean:
            raise KokoroTtsError("No speakable text provided", code="empty_text")

        chosen_voice = (voice or cfg.kokoro_voice or "af_heart").strip().lower()
        if not _KOKORO_VOICE_RE.fullmatch(chosen_voice):
            chosen_voice = (cfg.kokoro_voice or "af_heart").strip().lower()
        chosen_speed = max(0.5, min(2.0, float(cfg.kokoro_speed if speed is None else speed)))
        lang = resolve_kokoro_lang(chosen_voice)
        chunks = chunk_text_for_tts(clean)

        model = self._ensure_loaded(cfg)
        pcm_chunks: list[tuple[Any, int]] = []
        with self._synth_lock:
            for chunk in chunks:
                try:
                    samples, sample_rate = model.create(
                        chunk,
                        voice=chosen_voice,
                        speed=chosen_speed,
                        lang=lang,
                    )
                except KokoroTtsError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise KokoroTtsError(
                        f"Kokoro synthesis failed: {exc}",
                        code="kokoro_synthesis_failed",
                    ) from exc
                pcm_chunks.append((samples, int(sample_rate or 24000)))

        wav_bytes, sr = encode_pcm_wav(pcm_chunks)
        return wav_bytes, chosen_voice, sr


default_kokoro_engine = KokoroTtsEngine()

__all__ = [
    "DEFAULT_CHUNK_MAX_CHARS",
    "DEFAULT_KOKORO_MODEL_DIR",
    "DEFAULT_KOKORO_MODEL_FILE",
    "DEFAULT_KOKORO_VOICES_FILE",
    "KokoroTtsEngine",
    "KokoroTtsError",
    "chunk_text_for_tts",
    "clean_text_for_tts",
    "default_kokoro_engine",
    "encode_pcm_wav",
    "resolve_kokoro_lang",
]
