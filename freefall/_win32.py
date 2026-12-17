"""Small Win32 helpers shared by the Windows backends.

Uses pure stdlib ctypes only and is strictly import-safe on non-Windows OSes
(no WinDLL or WINFUNCTYPE calls at module import time).
"""

from __future__ import annotations

import ctypes
import sys

# Marks our own injected events in dwExtraInfo so the input hook can tell
# agent input from real user input.
OUR_TAG = 0x05C7D1FE

_DPI_AWARE = False
_DPI_MODE: str | None = None


def dpi_awareness_mode() -> str:
    """Return the detected/active DPI awareness mode without mutating process state."""
    if _DPI_MODE is not None:
        return _DPI_MODE
    return "non_windows" if sys.platform != "win32" else "unknown"


def _apply_strict(mode: str, strict: bool) -> str:
    if strict and mode not in ("per_monitor_v2", "per_monitor"):
        raise RuntimeError(
            f"Per-monitor DPI awareness unavailable (current mode: {mode}). Run Freefall in a fresh Python process."
        )
    return mode


def ensure_dpi_aware(*, strict: bool = False) -> str:
    """Put the process in per-monitor DPI-aware mode (once on Windows).

    Display rects, cursor positions, GDI capture, and mouse injection then all
    share the same physical virtual-screen pixel space. Must be called before
    creating any Win32 window (including tkinter.Tk()).
    """
    global _DPI_AWARE, _DPI_MODE
    if sys.platform != "win32":
        return "non_windows"
    if _DPI_MODE is not None:
        return _apply_strict(_DPI_MODE, strict)

    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    set_context = getattr(user32, "SetProcessDpiAwarenessContext", None)
    if set_context is not None:
        set_context.argtypes = [ctypes.c_void_p]
        set_context.restype = wintypes.BOOL
        if set_context(ctypes.c_void_p(-4)):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
            _DPI_AWARE = True
            _DPI_MODE = "per_monitor_v2"
            return _DPI_MODE
        if set_context(ctypes.c_void_p(-3)):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE
            _DPI_AWARE = True
            _DPI_MODE = "per_monitor"
            return _DPI_MODE

    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        shcore.GetProcessDpiAwareness.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_int)]
        shcore.GetProcessDpiAwareness.restype = ctypes.c_long

        per_monitor = 2
        if shcore.SetProcessDpiAwareness(per_monitor) == 0:
            _DPI_AWARE = True
            _DPI_MODE = "per_monitor"
            return _DPI_MODE

        current = ctypes.c_int(-1)
        if shcore.GetProcessDpiAwareness(None, ctypes.byref(current)) == 0:
            if current.value == 2:
                _DPI_AWARE = True
                _DPI_MODE = "per_monitor"
                return _DPI_MODE
            if current.value == 1:
                _DPI_AWARE = True
                _DPI_MODE = "system"
                return _apply_strict(_DPI_MODE, strict)
            # current.value == 0 falls through to SetProcessDPIAware()
    except OSError:
        pass

    set_legacy = getattr(user32, "SetProcessDPIAware", None)
    if set_legacy is not None:
        set_legacy.argtypes = []
        set_legacy.restype = wintypes.BOOL
        if set_legacy():
            _DPI_AWARE = True
            _DPI_MODE = "system"
            return _apply_strict(_DPI_MODE, strict)

    _DPI_MODE = "unaware"
    return _apply_strict(_DPI_MODE, strict)
