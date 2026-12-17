"""Pure stdlib Win32 click-through screen/window border highlighter (import-safe on POSIX)."""

from __future__ import annotations

import ctypes
import sys
import threading
import uuid
from typing import Callable

from .._win32 import ensure_dpi_aware
from ..types import DisplayGeometry

PREVIEW_COLOR: tuple[int, int, int] = (0, 215, 0)
LIVE_COLOR: tuple[int, int, int] = (235, 64, 52)
DRY_RUN_COLOR: tuple[int, int, int] = (255, 165, 0)
GUIDE_COLOR: tuple[int, int, int] = (0, 195, 255)

WS_POPUP = 0x80000000
WS_VISIBLE = 0x10000000

WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

LWA_ALPHA = 0x00000002
WDA_EXCLUDEFROMCAPTURE = 0x00000011

WM_DESTROY = 0x0002
WM_PAINT = 0x000F
WM_QUIT = 0x0012
WM_MOUSEACTIVATE = 0x0021
WM_NCHITTEST = 0x0084

HTTRANSPARENT = -1
MA_NOACTIVATE = 3

TRANSPARENT_BK = 1
DT_CENTER = 0x00000001
DT_VCENTER = 0x00000004
DT_SINGLELINE = 0x00000020
DT_NOPREFIX = 0x00000800
NULL_BRUSH = 5


def rgb_to_colorref(rgb: tuple[int, int, int]) -> int:
    """Convert an (R, G, B) tuple (0..255) to a Win32 COLORREF (0x00BBGGRR)."""
    r, g, b = (max(0, min(255, int(c))) for c in rgb)
    return (b << 16) | (g << 8) | r


def _contrasting_text_colorref(rgb: tuple[int, int, int]) -> int:
    r, g, b = rgb
    luminance = 0.299 * r + 0.587 * g + 0.114 * b
    return 0x000000 if luminance >= 145 else 0xFFFFFF


class ScreenHighlightHandle:
    """Handle controlling an active on-screen border highlight."""

    def __init__(
        self,
        rect: tuple[int, int, int, int],
        *,
        label: str = "",
        color_rgb: tuple[int, int, int] = PREVIEW_COLOR,
        stop_fn: Callable[[], None] | None = None,
    ) -> None:
        self.rect = rect
        self.label = label
        self.color_rgb = color_rgb
        self._stop_fn = stop_fn
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._active = True

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def _attach_timer(self, duration_s: float) -> None:
        delay = max(0.05, float(duration_s))
        timer = threading.Timer(delay, self.stop)
        timer.daemon = True
        with self._lock:
            if not self._active:
                return
            self._timer = timer
        timer.start()

    def stop(self) -> None:
        with self._lock:
            if not self._active:
                return
            self._active = False
            timer = self._timer
            self._timer = None
            fn = self._stop_fn
            self._stop_fn = None
        if timer is not None:
            timer.cancel()
        if fn is not None:
            try:
                fn()
            except Exception:
                pass

    def __enter__(self) -> "ScreenHighlightHandle":
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.stop()


def _start_gdi_border_windows(
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    label: str,
    color_rgb: tuple[int, int, int],
    border_px: int,
) -> Callable[[], None]:
    """Fallback Win32 GDI border drawing loop (`GetDC(0)` + `Rectangle` + `InvalidateRect`)."""
    from ctypes import wintypes

    ensure_dpi_aware()
    stop_event = threading.Event()
    colorref = rgb_to_colorref(color_rgb)
    text_color = _contrasting_text_colorref(color_rgb)
    pen_width = max(2, int(border_px))

    def draw_loop() -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

        user32.GetDC.argtypes = [wintypes.HWND]
        user32.GetDC.restype = wintypes.HDC
        user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        user32.ReleaseDC.restype = ctypes.c_int
        user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT), wintypes.BOOL]
        user32.InvalidateRect.restype = wintypes.BOOL

        gdi32.GetStockObject.argtypes = [ctypes.c_int]
        gdi32.GetStockObject.restype = wintypes.HGDIOBJ
        gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.COLORREF]
        gdi32.CreatePen.restype = wintypes.HGDIOBJ
        gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
        gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
        gdi32.CreateFontW.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPCWSTR,
        ]
        gdi32.CreateFontW.restype = wintypes.HFONT
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.Rectangle.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        gdi32.Rectangle.restype = wintypes.BOOL
        gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
        gdi32.SetBkMode.restype = ctypes.c_int
        gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
        gdi32.SetTextColor.restype = wintypes.COLORREF
        gdi32.TextOutW.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.LPCWSTR, ctypes.c_int]
        gdi32.TextOutW.restype = wintypes.BOOL

        h_null_brush = gdi32.GetStockObject(NULL_BRUSH)
        hfont = gdi32.CreateFontW(18, 0, 0, 0, 700, 0, 0, 0, 0, 0, 0, 0, 0, "Segoe UI")
        hpen = gdi32.CreatePen(0, pen_width, colorref)
        badge_brush = gdi32.CreateSolidBrush(colorref)
        try:
            inset = max(2, pen_width // 2 + 1)
            while not stop_event.is_set():
                hdc = user32.GetDC(None)
                if hdc:
                    old_brush = gdi32.SelectObject(hdc, h_null_brush)
                    old_font = gdi32.SelectObject(hdc, hfont)
                    old_pen = gdi32.SelectObject(hdc, hpen)
                    gdi32.Rectangle(hdc, x + inset, y + inset, x + w - inset, y + h - inset)
                    if label:
                        badge_w = min(max(160, len(label) * 9 + 24), max(160, w - 32))
                        badge_h = 28
                        bx = x + pen_width + 12
                        by = y + pen_width + 12
                        gdi32.SelectObject(hdc, badge_brush)
                        gdi32.Rectangle(hdc, bx, by, bx + badge_w, by + badge_h)
                        gdi32.SetBkMode(hdc, TRANSPARENT_BK)
                        gdi32.SetTextColor(hdc, text_color)
                        gdi32.TextOutW(hdc, bx + 10, by + 5, label, len(label))
                    gdi32.SelectObject(hdc, old_pen)
                    gdi32.SelectObject(hdc, old_font)
                    gdi32.SelectObject(hdc, old_brush)
                    user32.ReleaseDC(None, hdc)
                stop_event.wait(0.05)
        finally:
            gdi32.DeleteObject(hpen)
            gdi32.DeleteObject(badge_brush)
            gdi32.DeleteObject(hfont)
            user32.InvalidateRect(None, None, True)

    t = threading.Thread(target=draw_loop, name="freefall-gdi-highlight", daemon=True)
    t.start()

    def stop() -> None:
        stop_event.set()
        t.join(timeout=1.0)
        try:
            ctypes.WinDLL("user32", use_last_error=True).InvalidateRect(None, None, True)
        except Exception:
            pass

    return stop


def _start_layered_border_windows(
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    label: str,
    color_rgb: tuple[int, int, int],
    border_px: int,
    alpha: int,
    exclude_from_capture: bool,
) -> Callable[[], None]:
    """Primary Win32 layered click-through border windows with WDA_EXCLUDEFROMCAPTURE."""
    from ctypes import wintypes

    ensure_dpi_aware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class _PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ("hdc", wintypes.HDC),
            ("fErase", wintypes.BOOL),
            ("rcPaint", wintypes.RECT),
            ("fRestore", wintypes.BOOL),
            ("fIncUpdate", wintypes.BOOL),
            ("rgbReserved", ctypes.c_byte * 32),
        ]

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostThreadMessageW.restype = wintypes.BOOL
    user32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.COLORREF, ctypes.c_ubyte, wintypes.DWORD]
    user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
    user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
    user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(_PAINTSTRUCT)]
    user32.BeginPaint.restype = wintypes.HDC
    user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(_PAINTSTRUCT)]
    user32.EndPaint.restype = wintypes.BOOL
    user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
    user32.FillRect.restype = ctypes.c_int
    user32.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
    user32.DrawTextW.restype = ctypes.c_int

    gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
    gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
    gdi32.CreateFontW.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPCWSTR,
    ]
    gdi32.CreateFontW.restype = wintypes.HFONT
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
    gdi32.SetBkMode.restype = ctypes.c_int
    gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
    gdi32.SetTextColor.restype = wintypes.COLORREF

    stop_event = threading.Event()
    ready = threading.Event()
    state: dict[str, object] = {"thread_id": 0, "error": None}

    colorref = rgb_to_colorref(color_rgb)
    text_color = _contrasting_text_colorref(color_rgb)
    b = max(2, int(border_px))
    alpha_byte = max(32, min(255, int(alpha)))

    def run_loop() -> None:
        hinst = kernel32.GetModuleHandleW(None)
        cls_name = f"FreefallBorder_{uuid.uuid4().hex[:10]}"
        hbrush = gdi32.CreateSolidBrush(colorref)
        hfont = gdi32.CreateFontW(18, 0, 0, 0, 700, 0, 0, 0, 0, 0, 0, 0, 0, "Segoe UI")
        badge_hwnd: list[int] = [0]
        hwnds: list[int] = []
        registered = False

        def wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_NCHITTEST:
                return HTTRANSPARENT
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == WM_PAINT:
                ps = _PAINTSTRUCT()
                hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
                if hdc:
                    user32.FillRect(hdc, ctypes.byref(ps.rcPaint), hbrush)
                    if label and int(hwnd) == badge_hwnd[0]:
                        old_font = gdi32.SelectObject(hdc, hfont)
                        gdi32.SetBkMode(hdc, TRANSPARENT_BK)
                        gdi32.SetTextColor(hdc, text_color)
                        rc = wintypes.RECT(ps.rcPaint.left, ps.rcPaint.top, ps.rcPaint.right, ps.rcPaint.bottom)
                        user32.DrawTextW(hdc, label, len(label), ctypes.byref(rc), DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
                        gdi32.SelectObject(hdc, old_font)
                    user32.EndPaint(hwnd, ctypes.byref(ps))
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        proc_ref = WNDPROC(wndproc)
        try:
            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.style = 0
            wc.lpfnWndProc = proc_ref
            wc.cbClsExtra = 0
            wc.cbWndExtra = 0
            wc.hInstance = hinst
            wc.hIcon = None
            wc.hCursor = None
            wc.hbrBackground = hbrush
            wc.lpszMenuName = None
            wc.lpszClassName = cls_name
            wc.hIconSm = None

            if not user32.RegisterClassExW(ctypes.byref(wc)):
                raise OSError(ctypes.get_last_error(), "RegisterClassExW failed")
            registered = True

            ex_style = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_LAYERED
            style = WS_POPUP | WS_VISIBLE

            side_h = max(1, h - 2 * b)
            strips: list[tuple[int, int, int, int, bool]] = [
                (x, y, w, b, False),  # top
                (x, y + max(0, h - b), w, b, False),  # bottom
                (x, y + b, b, side_h, False),  # left
                (x + max(0, w - b), y + b, b, side_h, False),  # right
            ]
            if label:
                badge_w = min(max(160, len(label) * 9 + 24), max(160, w - 32))
                strips.append((x + b + 12, y + b + 12, badge_w, 28, True))

            for sx, sy, sw, sh, is_badge in strips:
                hwnd = user32.CreateWindowExW(
                    ex_style,
                    cls_name,
                    label if is_badge else "",
                    style,
                    int(sx),
                    int(sy),
                    max(1, int(sw)),
                    max(1, int(sh)),
                    None,
                    None,
                    hinst,
                    None,
                )
                if not hwnd:
                    raise OSError(ctypes.get_last_error(), "CreateWindowExW failed")
                hwnds.append(int(hwnd))
                if is_badge:
                    badge_hwnd[0] = int(hwnd)
                user32.SetLayeredWindowAttributes(hwnd, 0, alpha_byte, LWA_ALPHA)
                if exclude_from_capture:
                    try:
                        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
                    except Exception:
                        pass

            state["thread_id"] = int(kernel32.GetCurrentThreadId())
            ready.set()
            if stop_event.is_set():
                return

            msg = wintypes.MSG()
            while not stop_event.is_set():
                res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            state["error"] = exc
            ready.set()
        finally:
            for hwnd in hwnds:
                try:
                    user32.DestroyWindow(wintypes.HWND(hwnd))
                except Exception:
                    pass
            if registered:
                try:
                    user32.UnregisterClassW(cls_name, hinst)
                except Exception:
                    pass
            gdi32.DeleteObject(hbrush)
            gdi32.DeleteObject(hfont)
            _ = proc_ref

    t = threading.Thread(target=run_loop, name="freefall-layered-highlight", daemon=True)
    t.start()
    ready.wait(timeout=2.0)

    if state["error"] is not None:
        stop_event.set()
        t.join(timeout=1.0)
        raise RuntimeError(f"Layered border highlight failed: {state['error']}") from state["error"]  # type: ignore[arg-type]

    def stop() -> None:
        stop_event.set()
        tid = int(state.get("thread_id") or 0)
        if tid:
            try:
                user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        t.join(timeout=1.5)

    return stop


def start_rect_highlight(
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    label: str = "",
    color_rgb: tuple[int, int, int] = PREVIEW_COLOR,
    border_px: int = 6,
    alpha: int = 230,
    duration_s: float | None = None,
    exclude_from_capture: bool = True,
    on_log: Callable[[str], None] | None = None,
) -> ScreenHighlightHandle:
    """Start an on-screen click-through border highlight around `(x, y, w, h)`."""
    rx, ry, rw, rh = int(x), int(y), max(1, int(w)), max(1, int(h))
    stop_fn: Callable[[], None] | None = None

    if sys.platform == "win32":
        try:
            stop_fn = _start_layered_border_windows(
                rx,
                ry,
                rw,
                rh,
                label=label,
                color_rgb=color_rgb,
                border_px=border_px,
                alpha=alpha,
                exclude_from_capture=exclude_from_capture,
            )
        except Exception:
            stop_fn = _start_gdi_border_windows(
                rx,
                ry,
                rw,
                rh,
                label=label,
                color_rgb=color_rgb,
                border_px=border_px,
            )

    if on_log is not None:
        on_log(f"[highlight] {label or 'Screen'} ({rx},{ry} {rw}x{rh})")

    handle = ScreenHighlightHandle((rx, ry, rw, rh), label=label, color_rgb=color_rgb, stop_fn=stop_fn)
    if duration_s is not None:
        handle._attach_timer(duration_s)
    return handle


def start_display_highlight(
    display: DisplayGeometry,
    *,
    label: str = "",
    color_rgb: tuple[int, int, int] = PREVIEW_COLOR,
    border_px: int = 6,
    alpha: int = 230,
    duration_s: float | None = None,
    exclude_from_capture: bool = True,
    on_log: Callable[[str], None] | None = None,
) -> ScreenHighlightHandle:
    """Highlight an entire `DisplayGeometry` monitor frame."""
    text = label or display.short_label()
    return start_rect_highlight(
        int(display.x),
        int(display.y),
        int(display.width_pt),
        int(display.height_pt),
        label=text,
        color_rgb=color_rgb,
        border_px=border_px,
        alpha=alpha,
        duration_s=duration_s,
        exclude_from_capture=exclude_from_capture,
        on_log=on_log,
    )


def highlight_display_once(
    display: DisplayGeometry,
    *,
    duration_s: float = 2.5,
    label: str = "",
    color_rgb: tuple[int, int, int] = PREVIEW_COLOR,
    on_log: Callable[[str], None] | None = None,
) -> ScreenHighlightHandle:
    """Flash a non-blocking border highlight on `display` that stops itself after `duration_s`."""
    return start_display_highlight(
        display,
        label=label,
        color_rgb=color_rgb,
        duration_s=duration_s,
        exclude_from_capture=True,
        on_log=on_log,
    )
