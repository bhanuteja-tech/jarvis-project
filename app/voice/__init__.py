"""Voice synthesis (TTS) package for Jarvis."""

from app.voice.tts import (
    KokoroTtsEngine,
    KokoroTtsError,
    chunk_text_for_tts,
    clean_text_for_tts,
    default_kokoro_engine,
    encode_pcm_wav,
    resolve_kokoro_lang,
)

__all__ = [
    "KokoroTtsEngine",
    "KokoroTtsError",
    "chunk_text_for_tts",
    "clean_text_for_tts",
    "default_kokoro_engine",
    "encode_pcm_wav",
    "resolve_kokoro_lang",
]
