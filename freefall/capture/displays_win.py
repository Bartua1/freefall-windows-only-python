"""Display enumeration and cursor position via Win32 ctypes (import-safe on POSIX)."""

from __future__ import annotations

import ctypes
import re
import sys

from .._win32 import ensure_dpi_aware
from ..types import DisplayGeometry

MONITORINFOF_PRIMARY = 1


def _display_number(device: str, fallback: int) -> int:
    """'\\\\.\\DISPLAY2' -> 2 (stable per monitor), else the enumeration index."""
    match = re.search(r"(\d+)$", device or "")
    return int(match.group(1)) if match else fallback


def _require_windows() -> None:
    if sys.platform != "win32":
        raise RuntimeError("Win32 display enumeration is only available on Windows")


def list_displays() -> list[DisplayGeometry]:
    """Enumerate all active Windows monitors in physical virtual-screen coordinates."""
    _require_windows()
    from ctypes import wintypes

    ensure_dpi_aware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    class _MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    _MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        wintypes.LPARAM,
    )

    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFOEXW)]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), _MONITORENUMPROC, wintypes.LPARAM]
    user32.EnumDisplayMonitors.restype = wintypes.BOOL

    found: list[DisplayGeometry] = []

    def collect(hmonitor, _hdc, _rect, _lparam):
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            return True
        rect = info.rcMonitor
        found.append(
            DisplayGeometry(
                display_id=_display_number(info.szDevice, len(found) + 1),
                x=float(rect.left),
                y=float(rect.top),
                width_pt=float(rect.right - rect.left),
                height_pt=float(rect.bottom - rect.top),
                scale=1.0,
                is_main=bool(info.dwFlags & MONITORINFOF_PRIMARY),
            )
        )
        return True

    callback = _MONITORENUMPROC(collect)
    if not user32.EnumDisplayMonitors(None, None, callback, 0):
        raise OSError(ctypes.get_last_error(), "EnumDisplayMonitors failed")
    found.sort(key=lambda d: (not d.is_main, d.x, d.y))
    return found


def cursor_position() -> tuple[float, float]:
    """Return physical virtual-screen cursor coordinates (x, y) on Windows."""
    _require_windows()
    from ctypes import wintypes

    ensure_dpi_aware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    point = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(point)):
        raise OSError(ctypes.get_last_error(), "GetCursorPos failed")
    return float(point.x), float(point.y)


def pick_display(display_id: int = 0) -> DisplayGeometry:
    """Pick the requested display (1-based ID, or 0 for the display under the cursor)."""
    displays = list_displays()
    if not displays:
        raise RuntimeError("No displays detected")
    if display_id > 0:
        for d in displays:
            if d.display_id == display_id:
                return d
        if 1 <= display_id <= len(displays):
            return displays[display_id - 1]
        raise RuntimeError(f"Display {display_id} not found")
    try:
        cx, cy = cursor_position()
        for d in displays:
            if d.x <= cx < d.x + d.width_pt and d.y <= cy < d.y + d.height_pt:
                return d
    except Exception:
        pass
    return displays[0]
