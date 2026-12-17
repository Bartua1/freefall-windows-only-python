"""Offline Faster-Whisper STT loading strictly from `<project>/models/`.

Sets HF_HUB_OFFLINE=1, HF_HUB_DISABLE_TELEMETRY=1, DO_NOT_TRACK=1 before
importing faster_whisper, and always passes local_files_only=True so zero
downloads or outbound requests ever occur.
"""

from __future__ import annotations

import asyncio
import io
import os
import threading
import time
import wave
from pathlib import Path
from typing import Any

RATE = 16_000


class LocalSpeechError(RuntimeError):
    """Local Faster-Whisper model cannot load or run."""

    def __init__(self, message: str, detail: str | None = None):
        super().__init__(message)
        self.detail = detail or message


def disable_hub_telemetry() -> None:
    """Enforce offline mode and disable HuggingFace / CTranslate2 telemetry."""
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    os.environ["DO_NOT_TRACK"] = "1"
    os.environ["CT2_VERBOSE"] = "0"


def is_valid_model_dir(path: Path) -> bool:
    """A CTranslate2 Faster-Whisper model folder must contain `model.bin`."""
    return path.is_dir() and (path / "model.bin").is_file()


def discover_local_models(models_dir: str | Path) -> list[dict[str, str]]:
    """Return local Faster-Whisper model directories found under `models_dir`."""
    root = Path(models_dir).expanduser().resolve()
    if not root.exists():
        return []
    found: list[dict[str, str]] = []
    if is_valid_model_dir(root):
        found.append({"name": root.name, "path": str(root)})
    for entry in sorted(root.iterdir()):
        if is_valid_model_dir(entry):
            found.append({"name": entry.name, "path": str(entry)})
    return found


def resolve_model_path(models_dir: str | Path, model_name: str = "auto") -> Path:
    """Resolve `model_name` strictly to a local directory containing `model.bin`."""
    root = Path(models_dir).expanduser().resolve()
    requested = (model_name or "auto").strip()
    if requested.lower() == "auto":
        models = discover_local_models(root)
        if not models:
            raise LocalSpeechError(
                f"No Faster-Whisper model found in {root}.",
                f"Place a CTranslate2 Faster-Whisper model folder (containing model.bin) inside {root}. "
                "See models/README.md.",
            )
        return Path(models[0]["path"])

    candidate = root / requested
    if is_valid_model_dir(candidate):
        return candidate

    explicit = Path(requested).expanduser()
    if explicit.is_absolute() and is_valid_model_dir(explicit):
        return explicit.resolve()

    raise LocalSpeechError(
        f"Local model {requested!r} not found in {root}.",
        f"Expected {candidate / 'model.bin'}. Offline mode refuses remote downloads; place the model folder in {root}.",
    )


def _pcm16_to_input(pcm: bytes) -> Any:
    """Convert mono 16 kHz PCM16 bytes to float32 numpy array if available, else WAV BytesIO."""
    try:
        import numpy as np

        arr = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16)
        return arr.astype(np.float32) / 32768.0
    except ImportError:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm)
        buf.seek(0)
        return buf


class FasterWhisperSTT:
    """Offline Faster-Whisper transcription bound to `<project>/models/`."""

    def __init__(
        self,
        *,
        models_dir: str | Path,
        model_name: str = "auto",
        device: str = "cpu",
        compute_type: str = "int8",
        cpu_threads: int = 4,
        beam_size: int = 1,
        language: str = "",
    ):
        self.models_dir = Path(models_dir).expanduser().resolve()
        self.model_name = model_name
        self.name = f"faster-whisper:{model_name}"
        self.device = device
        self.compute_type = compute_type
        self.cpu_threads = cpu_threads
        self.beam_size = beam_size
        self.language = language
        self.key_missing = False
        self.last_ms = 0.0
        self._lock = threading.Lock()
        self._model: Any = None
        self._resolved_path: Path | None = None

    def _load(self) -> Any:
        if self._model is not None:
            return self._model
        disable_hub_telemetry()
        path = resolve_model_path(self.models_dir, self.model_name)
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise LocalSpeechError(
                "faster-whisper is not installed.",
                "Install it with: pip install faster-whisper",
            ) from exc
        self._resolved_path = path
        self._model = WhisperModel(
            str(path),
            device=self.device,
            compute_type=self.compute_type,
            cpu_threads=self.cpu_threads,
            local_files_only=True,
        )
        return self._model

    def _transcribe_sync(self, pcm: bytes, rate: int) -> str:
        from .sources import resample

        audio_pcm = resample(pcm, rate, RATE) if rate != RATE else pcm
        if not audio_pcm:
            return ""
        audio_input = _pcm16_to_input(audio_pcm)
        with self._lock:
            model = self._load()
            segments, _info = model.transcribe(
                audio_input,
                language=self.language or None,
                beam_size=self.beam_size,
                condition_on_previous_text=False,
                vad_filter=False,
            )
            return " ".join(seg.text.strip() for seg in segments if getattr(seg, "text", "").strip()).strip()

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        t0 = time.perf_counter()
        text = await asyncio.to_thread(self._transcribe_sync, pcm, rate)
        self.last_ms = (time.perf_counter() - t0) * 1000
        return text
