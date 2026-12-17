"""Speech-to-text factory: offline Faster-Whisper (`models/`), `off`, or `fake:<text>`."""

from __future__ import annotations

import io
import re
import time
import wave
from typing import Protocol

from ..config import Config, split_spec
from .faster_whisper_stt import FasterWhisperSTT

LANGUAGES = {
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "pt": "Portuguese",
    "ar": "Arabic",
    "hi": "Hindi",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "ru": "Russian",
    "it": "Italian",
    "nl": "Dutch",
    "pl": "Polish",
    "tr": "Turkish",
    "uk": "Ukrainian",
}
_CODE = re.compile(r"^[a-z]{2,3}$")


def normalize_language(code: str | None) -> str:
    raw = (code or "").strip().lower().replace("_", "-")
    if raw in {"", "auto", "detect"}:
        return ""
    base = raw.split("-", 1)[0]
    if not _CODE.match(base):
        raise ValueError(f"unknown language {code!r}: use an ISO 639-1 code such as es, fr or pt-BR, or auto")
    return base


def language_name(code: str | None) -> str:
    base = normalize_language(code)
    return LANGUAGES.get(base, base)


class SpeechOff(RuntimeError):
    """Push-to-talk is turned off."""


class STT(Protocol):
    name: str

    async def transcribe(self, pcm: bytes, rate: int) -> str: ...


def pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


class FakeSTT:
    def __init__(self, text: str = "click the search button", delay_s: float = 0.0):
        self.text = text
        self.delay_s = delay_s
        self.name = "fake"
        self.key_missing = False
        self.last_ms = 0.0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        t0 = time.perf_counter()
        if self.delay_s:
            import asyncio

            await asyncio.sleep(self.delay_s)
        self.last_ms = (time.perf_counter() - t0) * 1000
        return self.text


class OffSTT:
    name = "off"
    key_missing = False

    def __init__(self, reason: str = "Voice transcription is turned off (stt = 'off')."):
        self.reason = reason

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        raise SpeechOff(self.reason)


def missing_key(stt: object) -> bool:
    return getattr(stt, "key_missing", False) is True


def voice_stays_local(config: Config) -> bool:
    spec = (config.stt or "faster-whisper").strip().lower()
    return spec != "off"


def make_stt(config: Config, spec: str | None = None) -> STT:
    raw = (spec if spec is not None else config.stt or "faster-whisper").strip()
    vendor, rest = split_spec(raw)
    key = vendor or raw.lower()
    if key == "off":
        return OffSTT()
    if key == "fake":
        return FakeSTT(rest or "open notepad")
    if key in ("faster-whisper", "faster_whisper", "whisper", "local"):
        lang = normalize_language(config.stt_language)
        model_name = rest or config.whisper_model or "auto"
        return FasterWhisperSTT(
            models_dir=config.resolved_models_dir(),
            model_name=model_name,
            device=config.whisper_device,
            compute_type=config.whisper_compute_type,
            cpu_threads=config.whisper_threads,
            beam_size=config.whisper_beam_size,
            language=lang,
        )
    raise ValueError(f"Unknown STT backend {raw!r}; use 'faster-whisper', 'off', or 'fake:<text>'")
