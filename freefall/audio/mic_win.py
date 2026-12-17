"""Pure-Win32 winmm.dll microphone capture (16 kHz mono PCM16, zero sounddevice).

Uses CALLBACK_EVENT + WAVEHDR ring buffers on a background thread and feeds an
asyncio.Queue. Strictly import-safe on macOS/Linux.
"""

from __future__ import annotations

import asyncio
import ctypes
import sys
import threading
from typing import AsyncIterator

WAVE_MAPPER = 0xFFFFFFFF
WAVE_FORMAT_PCM = 1
WAVE_FORMAT_QUERY = 0x0001
CALLBACK_EVENT = 0x00050000
MMSYSERR_NOERROR = 0
WHDR_DONE = 0x00000001
WAIT_OBJECT_0 = 0x00000000


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", ctypes.c_uint16),
        ("nChannels", ctypes.c_uint16),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_uint16),
        ("wBitsPerSample", ctypes.c_uint16),
        ("cbSize", ctypes.c_uint16),
    ]


def build_pcm16_format(rate: int = 16000, channels: int = 1) -> WAVEFORMATEX:
    bits = 16
    block_align = channels * (bits // 8)
    fmt = WAVEFORMATEX()
    fmt.wFormatTag = WAVE_FORMAT_PCM
    fmt.nChannels = channels
    fmt.nSamplesPerSec = rate
    fmt.nAvgBytesPerSec = rate * block_align
    fmt.nBlockAlign = block_align
    fmt.wBitsPerSample = bits
    fmt.cbSize = 0
    return fmt


def list_input_devices() -> list[dict[str, int | str]]:
    """List Windows waveIn capture devices via winmm.dll."""
    if sys.platform != "win32":
        return []
    from ctypes import wintypes

    winmm = ctypes.WinDLL("winmm", use_last_error=True)

    class WAVEINCAPSW(ctypes.Structure):
        _fields_ = [
            ("wMid", wintypes.WORD),
            ("wPid", wintypes.WORD),
            ("vDriverVersion", wintypes.UINT),
            ("szPname", wintypes.WCHAR * 32),
            ("dwFormats", wintypes.DWORD),
            ("wChannels", wintypes.WORD),
            ("wReserved1", wintypes.WORD),
        ]

    winmm.waveInGetNumDevs.restype = wintypes.UINT
    winmm.waveInGetDevCapsW.argtypes = [ctypes.c_size_t, ctypes.POINTER(WAVEINCAPSW), wintypes.UINT]
    winmm.waveInGetDevCapsW.restype = wintypes.UINT

    count = int(winmm.waveInGetNumDevs())
    devices: list[dict[str, int | str]] = []
    for idx in range(count):
        caps = WAVEINCAPSW()
        if winmm.waveInGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps)) == MMSYSERR_NOERROR:
            devices.append({"id": idx, "name": caps.szPname.strip(), "channels": int(caps.wChannels)})
    return devices


def probe_default_mic(rate: int = 16000) -> tuple[bool, str]:
    """Query whether Windows default microphone supports `rate` Hz mono PCM16."""
    if sys.platform != "win32":
        return False, "WinMM microphone capture requires Windows"
    from ctypes import wintypes

    winmm = ctypes.WinDLL("winmm", use_last_error=True)
    if winmm.waveInGetNumDevs() == 0:
        return False, "no Windows audio input devices found"
    fmt = build_pcm16_format(rate=rate, channels=1)
    winmm.waveInOpen.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.UINT,
        ctypes.POINTER(WAVEFORMATEX),
        ctypes.c_size_t,
        ctypes.c_size_t,
        wintypes.DWORD,
    ]
    winmm.waveInOpen.restype = wintypes.UINT
    res = winmm.waveInOpen(None, WAVE_MAPPER, ctypes.byref(fmt), 0, 0, WAVE_FORMAT_QUERY)
    if res != MMSYSERR_NOERROR:
        return False, f"default microphone rejected {rate} Hz mono PCM16 (winmm error {res})"
    return True, f"default input supports {rate} Hz mono PCM16"


class WinMicStream:
    """Blocking/threaded WinMM waveIn PCM16 capture stream."""

    def __init__(self, rate: int = 16000, chunk_ms: int = 30, num_buffers: int = 6):
        if sys.platform != "win32":
            raise RuntimeError("WinMicStream requires Windows")
        self.rate = rate
        self.chunk_ms = chunk_ms
        self.num_buffers = num_buffers
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, on_pcm) -> None:
        from ctypes import wintypes

        winmm = ctypes.WinDLL("winmm", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class WAVEHDR(ctypes.Structure):
            pass

        WAVEHDR._fields_ = [
            ("lpData", ctypes.c_char_p),
            ("dwBufferLength", wintypes.DWORD),
            ("dwBytesRecorded", wintypes.DWORD),
            ("dwUser", ctypes.c_size_t),
            ("dwFlags", wintypes.DWORD),
            ("dwLoops", wintypes.DWORD),
            ("lpNext", ctypes.POINTER(WAVEHDR)),
            ("reserved", ctypes.c_size_t),
        ]

        kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateEventW.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.SetEvent.argtypes = [wintypes.HANDLE]
        kernel32.SetEvent.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        winmm.waveInOpen.argtypes = [
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.UINT,
            ctypes.POINTER(WAVEFORMATEX),
            ctypes.c_size_t,
            ctypes.c_size_t,
            wintypes.DWORD,
        ]
        winmm.waveInOpen.restype = wintypes.UINT
        winmm.waveInPrepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(WAVEHDR), wintypes.UINT]
        winmm.waveInUnprepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(WAVEHDR), wintypes.UINT]
        winmm.waveInAddBuffer.argtypes = [wintypes.HANDLE, ctypes.POINTER(WAVEHDR), wintypes.UINT]
        winmm.waveInStart.argtypes = [wintypes.HANDLE]
        winmm.waveInStop.argtypes = [wintypes.HANDLE]
        winmm.waveInReset.argtypes = [wintypes.HANDLE]
        winmm.waveInClose.argtypes = [wintypes.HANDLE]

        fmt = build_pcm16_format(rate=self.rate, channels=1)
        event = kernel32.CreateEventW(None, False, False, None)
        if not event:
            raise OSError(ctypes.get_last_error(), "CreateEventW failed")

        h_wave = wintypes.HANDLE()
        err = winmm.waveInOpen(
            ctypes.byref(h_wave),
            WAVE_MAPPER,
            ctypes.byref(fmt),
            int(event),
            0,
            CALLBACK_EVENT,
        )
        if err != MMSYSERR_NOERROR:
            kernel32.CloseHandle(event)
            raise RuntimeError(f"waveInOpen failed (error {err})")

        buf_bytes = self.rate * self.chunk_ms // 1000 * 2
        raw_bufs = [ctypes.create_string_buffer(buf_bytes) for _ in range(self.num_buffers)]
        hdrs = []
        for raw in raw_bufs:
            hdr = WAVEHDR()
            hdr.lpData = ctypes.cast(raw, ctypes.c_char_p)
            hdr.dwBufferLength = buf_bytes
            winmm.waveInPrepareHeader(h_wave, ctypes.byref(hdr), ctypes.sizeof(hdr))
            winmm.waveInAddBuffer(h_wave, ctypes.byref(hdr), ctypes.sizeof(hdr))
            hdrs.append(hdr)

        winmm.waveInStart(h_wave)
        self._event = event
        self._kernel32 = kernel32

        def pump() -> None:
            try:
                while not self._stop.is_set():
                    kernel32.WaitForSingleObject(event, 100)
                    for i, hdr in enumerate(hdrs):
                        if hdr.dwFlags & WHDR_DONE:
                            recorded = int(hdr.dwBytesRecorded)
                            if recorded > 0 and not self._stop.is_set():
                                on_pcm(raw_bufs[i].raw[:recorded])
                            hdr.dwBytesRecorded = 0
                            if not self._stop.is_set():
                                winmm.waveInAddBuffer(h_wave, ctypes.byref(hdr), ctypes.sizeof(hdr))
            finally:
                try:
                    winmm.waveInStop(h_wave)
                    winmm.waveInReset(h_wave)
                    for hdr in hdrs:
                        winmm.waveInUnprepareHeader(h_wave, ctypes.byref(hdr), ctypes.sizeof(hdr))
                    winmm.waveInClose(h_wave)
                finally:
                    kernel32.CloseHandle(event)

        self._thread = threading.Thread(target=pump, name="freefall-winmm-mic", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if hasattr(self, "_kernel32") and hasattr(self, "_event"):
            try:
                self._kernel32.SetEvent(self._event)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)


async def win_mic_chunks(rate: int = 16000, chunk_ms: int = 30) -> AsyncIterator[tuple[bytes, int]]:
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes] = asyncio.Queue()

    def on_pcm(data: bytes) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, data)
        except RuntimeError:
            pass

    stream = WinMicStream(rate=rate, chunk_ms=chunk_ms)
    stream.start(on_pcm)
    try:
        while True:
            yield await queue.get(), rate
    finally:
        stream.stop()
