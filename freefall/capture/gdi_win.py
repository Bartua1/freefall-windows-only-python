"""Pure Win32 GDI screen capture (zero mss) + Private-mode window capture + FakeCaptureBackend."""

from __future__ import annotations

import ctypes
import sys
from typing import Any

from PIL import Image, ImageDraw

from .._win32 import ensure_dpi_aware
from ..types import DisplayGeometry
from .gate import downscale

SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
DIB_RGB_COLORS = 0
BI_RGB = 0
PW_RENDERFULLCONTENT = 2


class CaptureError(RuntimeError):
    """Raised when screen or window capture fails."""


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


def _gdi_grab_rect(x: int, y: int, w: int, h: int) -> Image.Image:
    """Grab a virtual-screen rectangle via Win32 GDI BitBlt + GetDIBits."""
    if sys.platform != "win32":
        raise CaptureError("WinGDIBackend requires Windows")
    if w <= 0 or h <= 0:
        raise CaptureError(f"invalid capture size {w}x{h}")
    ensure_dpi_aware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    hdc_screen = user32.GetDC(None)
    if not hdc_screen:
        raise CaptureError(f"GetDC failed (error {ctypes.get_last_error()})")
    hdc_mem = None
    hbmp = None
    old_obj = None
    try:
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            raise CaptureError(f"CreateCompatibleDC failed (error {ctypes.get_last_error()})")
        hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
        if not hbmp:
            raise CaptureError(f"CreateCompatibleBitmap failed (error {ctypes.get_last_error()})")
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        if not gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, x, y, SRCCOPY | CAPTUREBLT):
            raise CaptureError(f"BitBlt failed (error {ctypes.get_last_error()})")

        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # negative = top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = BI_RGB

        buf = ctypes.create_string_buffer(w * h * 4)
        lines = gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
        if lines == 0:
            raise CaptureError(f"GetDIBits failed (error {ctypes.get_last_error()})")
        return Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()
    finally:
        if hdc_mem and old_obj:
            gdi32.SelectObject(hdc_mem, old_obj)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(None, hdc_screen)


def _capture_hwnd(hwnd: int, w: int, h: int) -> Image.Image | None:
    """Capture a single window's pixels via PrintWindow (PW_RENDERFULLCONTENT)."""
    if sys.platform != "win32" or w <= 0 or h <= 0:
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    hdc_win = user32.GetWindowDC(hwnd)
    if not hdc_win:
        return None
    hdc_mem = None
    hbmp = None
    old_obj = None
    try:
        hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
        hbmp = gdi32.CreateCompatibleBitmap(hdc_win, w, h)
        if not hdc_mem or not hbmp:
            return None
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        ok = bool(user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT))
        if not ok:
            ok = bool(gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_win, 0, 0, SRCCOPY))
        if not ok:
            return None

        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = BI_RGB
        buf = ctypes.create_string_buffer(w * h * 4)
        if gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS) == 0:
            return None
        return Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()
    finally:
        if hdc_mem and old_obj:
            gdi32.SelectObject(hdc_mem, old_obj)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(hwnd, hdc_win)


class WinGDIBackend:
    """Full-monitor screen capture using pure Win32 GDI."""

    name = "win32_gdi"

    def grab_full(self, display: DisplayGeometry) -> Image.Image:
        """Capture the unscaled virtual-screen rectangle of `display`."""
        return _gdi_grab_rect(int(display.x), int(display.y), int(display.width_pt), int(display.height_pt))

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        return downscale(self.grab_full(display), max_edge)


class WinWindowCaptureBackend:
    """Private-mode capture: renders ONLY the target app's visible windows on a black canvas."""

    name = "win32_window"

    def __init__(self, target_app: str):
        self.target_app = target_app

    def grab_full(self, display: DisplayGeometry) -> Image.Image:
        """Capture only `target_app`'s visible windows at native resolution."""
        if sys.platform != "win32":
            raise CaptureError("WinWindowCaptureBackend requires Windows")
        ensure_dpi_aware()
        from ..act.focus import find_windows_for_app

        wins = find_windows_for_app(self.target_app)
        if not wins:
            raise CaptureError(f"target app {self.target_app!r} has no visible window (refusing full-screen fallback)")
        dw, dh = int(display.width_pt), int(display.height_pt)
        dx, dy = int(display.x), int(display.y)
        canvas = Image.new("RGB", (dw, dh), (0, 0, 0))
        captured_any = False
        # Paint bottom-to-top (reverse z-order)
        for win in reversed(wins):
            wx, wy, ww, wh = win["rect"]
            if ww <= 0 or wh <= 0:
                continue
            shot = _capture_hwnd(win["hwnd"], ww, wh)
            if shot is None:
                continue
            canvas.paste(shot, (wx - dx, wy - dy))
            captured_any = True
        if not captured_any:
            raise CaptureError(f"could not capture any window for {self.target_app!r}")
        return canvas

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        return downscale(self.grab_full(display), max_edge)


class FakeCaptureBackend:
    """Offline synthetic screen backend for `--fake` dry-run demos and automated tests."""

    name = "fake"

    def __init__(self, width: int = 1280, height: int = 720):
        self.width = width
        self.height = height
        self._tick = 0

    def grab_full(self, display: DisplayGeometry) -> Image.Image:
        self._tick += 1
        img = Image.new("RGB", (self.width, self.height), (24, 28, 36))
        draw = ImageDraw.Draw(img)
        draw.rectangle((40, 40, self.width - 40, self.height - 40), outline=(80, 120, 180), width=2)
        draw.rectangle((80, 90, 520, 140), fill=(42, 48, 60), outline=(110, 160, 220))
        draw.text((96, 108), f"Freefall Offline Screen #{self._tick}", fill=(230, 235, 245))
        return img

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        return downscale(self.grab_full(display), max_edge)


def make_backend(*, target_app: str | None = None, fake: bool = False) -> Any:
    if fake:
        return FakeCaptureBackend()
    if target_app:
        return WinWindowCaptureBackend(target_app)
    return WinGDIBackend()
