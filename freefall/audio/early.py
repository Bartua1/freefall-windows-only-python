"""Early transcription: start local Faster-Whisper during the end-of-speech pause."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .stt import STT, voice_stays_local
from .utterance import SILENCE_DBFS
from .vad import rms_dbfs

MODES = ("auto", "on", "off")
WINDOW_MS = 30


def check_mode(value) -> str:
    mode = str(value or "auto").strip().lower()
    if mode not in MODES:
        raise ValueError(f"stt_early must be one of {', '.join(MODES)} (got {value!r})")
    return mode


def early_enabled(config) -> bool:
    mode = check_mode(getattr(config, "stt_early", "auto"))
    if mode == "off":
        return False
    if mode == "on":
        return True
    try:
        return voice_stays_local(config)
    except Exception:
        return False


@dataclass
class EarlyStats:
    started: int = 0
    used: int = 0
    discarded: int = 0
    wait_ms: float = 0.0


@dataclass
class EarlyTranscriber:
    stt: STT
    rate: int
    pause_ms: int = 250
    margin_db: float = 12.0
    min_db: float = -45.0
    after_margin_db: float = 6.0
    after_min_db: float = SILENCE_DBFS + 3.0
    noise_db: float = -60.0
    stats: EarlyStats = field(default_factory=EarlyStats)
    _heard: bool = False
    _silent: int = 0
    _snap_len: int | None = None
    _valid: bool = False
    _task: asyncio.Task | None = None
    _rest: bytes = b""

    @property
    def _window_bytes(self) -> int:
        return max(2, int(self.rate * WINDOW_MS / 1000) * 2)

    def _level(self, window: bytes) -> str:
        db = rms_dbfs(window)
        if db > max(self.min_db, self.noise_db + self.margin_db):
            return "voice"
        sound = db > max(self.after_min_db, self.noise_db + self.after_margin_db)
        if not self._heard or not sound:
            self.noise_db = 0.95 * self.noise_db + 0.05 * db
        return "sound" if sound else "quiet"

    def feed(self, chunk: bytes, audio: bytes | bytearray | Callable[[], bytes]) -> None:
        data = self._rest + chunk
        step = self._window_bytes
        whole = len(data) - len(data) % step
        self._rest = data[whole:]
        for i in range(0, whole, step):
            level = self._level(data[i : i + step])
            if level == "quiet" or (level == "sound" and not self._heard):
                self._silent += step // 2
                continue
            if level == "voice":
                self._heard = True
            self._silent = 0
            if self._snap_len is not None and self._valid:
                self._valid = False
                self.stats.discarded += 1
        if (
            self._heard
            and self._silent * 1000 >= self.pause_ms * self.rate
            and not self._valid
            and (self._task is None or self._task.done())
        ):
            self._start(audio() if callable(audio) else bytes(audio))

    def _start(self, pcm: bytes) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._snap_len = len(pcm)
        self._valid = True
        self.stats.started += 1
        self._task = loop.create_task(self.stt.transcribe(pcm, self.rate))

    async def take(self) -> str | None:
        task, valid = self._task, self._valid
        self._task, self._valid, self._snap_len = None, False, None
        if task is None:
            return None
        if not valid:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return None
        t0 = time.perf_counter()
        try:
            text = await task
        except asyncio.CancelledError:
            raise
        except Exception:
            return None
        if not (text or "").strip():
            return None
        self.stats.used += 1
        self.stats.wait_ms = (time.perf_counter() - t0) * 1000
        return text

    def cancel(self) -> None:
        task = self._task
        if task is not None:
            if task.done():
                if not task.cancelled():
                    task.exception()
            else:
                task.cancel()
        self._task, self._valid, self._snap_len = None, False, None
