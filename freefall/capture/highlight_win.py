"""Pure stdlib Win32 click-through screen/window border highlighter (import-safe on POSIX)."""

from __future__ import annotations

import ctypes
import sys
import threading
import uuid
from typing import Any, Awaitable, Callable

from .._win32 import ensure_dpi_aware
from ..types import DisplayGeometry

PREVIEW_COLOR: tuple[int, int, int] = (0, 215, 0)
LIVE_COLOR: tuple[int, int, int] = (235, 64, 52)
DRY_RUN_COLOR: tuple[int, int, int] = (255, 165, 0)
GUIDE_COLOR: tuple[int, int, int] = (0, 195, 255)
CONFIRM_TARGET_COLOR: tuple[int, int, int] = (255, 45, 45)

WS_POPUP = 0x80000000
WS_VISIBLE = 0x10000000

WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

LWA_COLORKEY = 0x00000001
LWA_ALPHA = 0x00000002
WDA_EXCLUDEFROMCAPTURE = 0x00000011
PS_SOLID = 0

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


def resolve_command_target(cmd: Any, frame: Any) -> dict[str, Any] | None:
    """Resolve global virtual-screen click/pointer coordinates (and optional box) for a command."""
    if frame is None or cmd is None:
        return None
    from ..act.mapping import Mapping

    mapping = Mapping.for_frame(frame)
    verb = getattr(cmd, "verb", "")
    args = getattr(cmd, "args", {}) or {}
    raw = getattr(cmd, "raw", "")

    if verb in ("click", "double", "move", "scroll") and "x" in args and "y" in args:
        gx, gy = mapping.to_global(float(args["x"]), float(args["y"]))
        return {
            "kind": "point",
            "x": int(round(gx)),
            "y": int(round(gy)),
            "shot_x": int(args["x"]),
            "shot_y": int(args["y"]),
            "label": raw,
        }

    if verb == "drag" and all(k in args for k in ("x1", "y1", "x2", "y2")):
        gx1, gy1 = mapping.to_global(float(args["x1"]), float(args["y1"]))
        gx2, gy2 = mapping.to_global(float(args["x2"]), float(args["y2"]))
        return {
            "kind": "drag",
            "x": int(round(gx1)),
            "y": int(round(gy1)),
            "x2": int(round(gx2)),
            "y2": int(round(gy2)),
            "shot_x": int(args["x1"]),
            "shot_y": int(args["y1"]),
            "label": raw,
        }

    if verb in ("el_press", "el_double", "el_type", "el_focus") and isinstance(args.get("element"), dict):
        el = args["element"]
        try:
            ex = float(el["x"])
            ey = float(el["y"])
            ew = float(el["w"])
            eh = float(el["h"])
        except (KeyError, TypeError, ValueError):
            return None
        cx = ex + ew / 2.0
        cy = ey + eh / 2.0
        gx, gy = mapping.to_global(cx, cy)
        gx1, gy1 = mapping.to_global(ex, ey)
        gx2, gy2 = mapping.to_global(ex + ew, ey + eh)
        bx = int(round(min(gx1, gx2)))
        by = int(round(min(gy1, gy2)))
        bw = max(4, int(round(abs(gx2 - gx1))))
        bh = max(4, int(round(abs(gy2 - gy1))))
        return {
            "kind": "element",
            "x": int(round(gx)),
            "y": int(round(gy)),
            "box": (bx, by, bw, bh),
            "shot_x": int(round(cx)),
            "shot_y": int(round(cy)),
            "label": raw,
        }

    return None


def _target_window_layout(
    x: int,
    y: int,
    *,
    radius: int,
    label: str,
    box: tuple[int, int, int, int] | None,
) -> tuple[int, int, int, int, tuple[int, int, int, int] | None]:
    ring_pad = max(12, int(radius) + 16)
    x0, y0 = x - ring_pad, y - ring_pad
    x1, y1 = x + ring_pad, y + ring_pad
    if box is not None:
        bx, by, bw, bh = (int(v) for v in box)
        x0 = min(x0, bx - 8)
        y0 = min(y0, by - 8)
        x1 = max(x1, bx + max(4, bw) + 8)
        y1 = max(y1, by + max(4, bh) + 8)
    pill: tuple[int, int, int, int] | None = None
    if label:
        badge_w = min(max(180, len(label) * 9 + 24), 480)
        badge_h = 28
        px = x - badge_w // 2
        py = y0 - badge_h - 6
        pill = (px, py, badge_w, badge_h)
        x0 = min(x0, px - 4)
        y0 = min(y0, py - 4)
        x1 = max(x1, px + badge_w + 4)
        y1 = max(y1, py + badge_h + 4)
    return x0, y0, max(1, x1 - x0), max(1, y1 - y0), pill


def _start_gdi_target_windows(
    x: int,
    y: int,
    *,
    label: str,
    color_rgb: tuple[int, int, int],
    radius: int,
    box: tuple[int, int, int, int] | None,
) -> Callable[[], None]:
    """Fallback Win32 GDI crosshair/circle highlight loop onto GetDC(0)."""
    from ctypes import wintypes

    ensure_dpi_aware()
    stop_event = threading.Event()
    colorref = rgb_to_colorref(color_rgb)
    text_color = _contrasting_text_colorref(color_rgb)
    r = max(10, int(radius))
    _, _, _, _, pill = _target_window_layout(x, y, radius=r, label=label, box=box)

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
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
        ]
        gdi32.CreateFontW.restype = wintypes.HFONT
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.Rectangle.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        gdi32.Rectangle.restype = wintypes.BOOL
        gdi32.Ellipse.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        gdi32.Ellipse.restype = wintypes.BOOL
        gdi32.MoveToEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        gdi32.MoveToEx.restype = wintypes.BOOL
        gdi32.LineTo.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        gdi32.LineTo.restype = wintypes.BOOL
        gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
        gdi32.SetBkMode.restype = ctypes.c_int
        gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
        gdi32.SetTextColor.restype = wintypes.COLORREF
        gdi32.TextOutW.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.LPCWSTR, ctypes.c_int]
        gdi32.TextOutW.restype = wintypes.BOOL

        h_null_brush = gdi32.GetStockObject(NULL_BRUSH)
        hfont = gdi32.CreateFontW(16, 0, 0, 0, 700, 0, 0, 0, 0, 0, 0, 0, 0, "Segoe UI")
        hpen_halo = gdi32.CreatePen(PS_SOLID, 6, 0x00FFFFFF)
        hpen = gdi32.CreatePen(PS_SOLID, 3, colorref)
        badge_brush = gdi32.CreateSolidBrush(colorref)
        try:
            cross_arm = r + 10
            while not stop_event.is_set():
                hdc = user32.GetDC(None)
                if hdc:
                    old_brush = gdi32.SelectObject(hdc, h_null_brush)
                    old_font = gdi32.SelectObject(hdc, hfont)
                    old_pen = gdi32.SelectObject(hdc, hpen_halo)
                    gdi32.Ellipse(hdc, x - r, y - r, x + r, y + r)
                    gdi32.SelectObject(hdc, hpen)
                    if box is not None:
                        bx, by, bw, bh = box
                        gdi32.Rectangle(hdc, bx, by, bx + bw, by + bh)
                    gdi32.Ellipse(hdc, x - r, y - r, x + r, y + r)
                    gdi32.MoveToEx(hdc, x - cross_arm, y, None)
                    gdi32.LineTo(hdc, x + cross_arm, y)
                    gdi32.MoveToEx(hdc, x, y - cross_arm, None)
                    gdi32.LineTo(hdc, x, y + cross_arm)
                    if label and pill is not None:
                        px, py, pw, ph = pill
                        gdi32.SelectObject(hdc, badge_brush)
                        gdi32.Rectangle(hdc, px, py, px + pw, py + ph)
                        gdi32.SetBkMode(hdc, TRANSPARENT_BK)
                        gdi32.SetTextColor(hdc, text_color)
                        gdi32.TextOutW(hdc, px + 10, py + 5, label, len(label))
                    gdi32.SelectObject(hdc, old_pen)
                    gdi32.SelectObject(hdc, old_font)
                    gdi32.SelectObject(hdc, old_brush)
                    user32.ReleaseDC(None, hdc)
                stop_event.wait(0.05)
        finally:
            gdi32.DeleteObject(hpen_halo)
            gdi32.DeleteObject(hpen)
            gdi32.DeleteObject(badge_brush)
            gdi32.DeleteObject(hfont)
            user32.InvalidateRect(None, None, True)

    t = threading.Thread(target=draw_loop, name="freefall-gdi-target", daemon=True)
    t.start()

    def stop() -> None:
        stop_event.set()
        t.join(timeout=1.0)
        try:
            ctypes.WinDLL("user32", use_last_error=True).InvalidateRect(None, None, True)
        except Exception:
            pass

    return stop


def _start_layered_target_windows(
    x: int,
    y: int,
    *,
    label: str,
    color_rgb: tuple[int, int, int],
    radius: int,
    box: tuple[int, int, int, int] | None,
    exclude_from_capture: bool,
) -> Callable[[], None]:
    """Primary Win32 layered colorkey click-target crosshair/ring window."""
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
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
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

    gdi32.GetStockObject.argtypes = [ctypes.c_int]
    gdi32.GetStockObject.restype = wintypes.HGDIOBJ
    gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.COLORREF]
    gdi32.CreatePen.restype = wintypes.HGDIOBJ
    gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
    gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
    gdi32.CreateFontW.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
    ]
    gdi32.CreateFontW.restype = wintypes.HFONT
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.Rectangle.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    gdi32.Rectangle.restype = wintypes.BOOL
    gdi32.Ellipse.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    gdi32.Ellipse.restype = wintypes.BOOL
    gdi32.MoveToEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    gdi32.MoveToEx.restype = wintypes.BOOL
    gdi32.LineTo.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.LineTo.restype = wintypes.BOOL
    gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
    gdi32.SetBkMode.restype = ctypes.c_int
    gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
    gdi32.SetTextColor.restype = wintypes.COLORREF

    stop_event = threading.Event()
    ready = threading.Event()
    state: dict[str, object] = {"thread_id": 0, "error": None}

    r = max(10, int(radius))
    win_x, win_y, win_w, win_h, pill = _target_window_layout(x, y, radius=r, label=label, box=box)
    lx, ly = x - win_x, y - win_y
    colorref = rgb_to_colorref(color_rgb)
    text_color = _contrasting_text_colorref(color_rgb)
    key_color = 0x00010101

    def run_loop() -> None:
        hinst = kernel32.GetModuleHandleW(None)
        cls_name = f"FreefallTarget_{uuid.uuid4().hex[:10]}"
        key_brush = gdi32.CreateSolidBrush(key_color)
        pill_brush = gdi32.CreateSolidBrush(colorref)
        h_null_brush = gdi32.GetStockObject(NULL_BRUSH)
        hpen_halo = gdi32.CreatePen(PS_SOLID, 6, 0x00FFFFFF)
        hpen = gdi32.CreatePen(PS_SOLID, 3, colorref)
        hfont = gdi32.CreateFontW(16, 0, 0, 0, 700, 0, 0, 0, 0, 0, 0, 0, 0, "Segoe UI")
        hwnd_val = 0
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
                    user32.FillRect(hdc, ctypes.byref(ps.rcPaint), key_brush)
                    old_brush = gdi32.SelectObject(hdc, h_null_brush)
                    old_pen = gdi32.SelectObject(hdc, hpen_halo)
                    old_font = gdi32.SelectObject(hdc, hfont)
                    gdi32.Ellipse(hdc, lx - r, ly - r, lx + r, ly + r)
                    gdi32.SelectObject(hdc, hpen)
                    if box is not None:
                        bx, by, bw, bh = box
                        lbx, lby = bx - win_x, by - win_y
                        gdi32.Rectangle(hdc, lbx, lby, lbx + bw, lby + bh)
                    gdi32.Ellipse(hdc, lx - r, ly - r, lx + r, ly + r)
                    cross_arm = r + 10
                    gdi32.MoveToEx(hdc, lx - cross_arm, ly, None)
                    gdi32.LineTo(hdc, lx + cross_arm, ly)
                    gdi32.MoveToEx(hdc, lx, ly - cross_arm, None)
                    gdi32.LineTo(hdc, lx, ly + cross_arm)
                    gdi32.SelectObject(hdc, pill_brush)
                    gdi32.Ellipse(hdc, lx - 4, ly - 4, lx + 4, ly + 4)
                    if label and pill is not None:
                        px, py, pw, ph = pill
                        lpx, lpy = px - win_x, py - win_y
                        rc = wintypes.RECT(lpx, lpy, lpx + pw, lpy + ph)
                        user32.FillRect(hdc, ctypes.byref(rc), pill_brush)
                        gdi32.SetBkMode(hdc, TRANSPARENT_BK)
                        gdi32.SetTextColor(hdc, text_color)
                        user32.DrawTextW(hdc, label, len(label), ctypes.byref(rc), DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
                    gdi32.SelectObject(hdc, old_font)
                    gdi32.SelectObject(hdc, old_pen)
                    gdi32.SelectObject(hdc, old_brush)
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
            wc.hbrBackground = key_brush
            wc.lpszMenuName = None
            wc.lpszClassName = cls_name
            wc.hIconSm = None

            if not user32.RegisterClassExW(ctypes.byref(wc)):
                raise OSError(ctypes.get_last_error(), "RegisterClassExW failed")
            registered = True

            ex_style = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_LAYERED
            hwnd = user32.CreateWindowExW(
                ex_style, cls_name, label or "Freefall Target", WS_POPUP | WS_VISIBLE,
                int(win_x), int(win_y), int(win_w), int(win_h),
                None, None, hinst, None,
            )
            if not hwnd:
                raise OSError(ctypes.get_last_error(), "CreateWindowExW failed")
            hwnd_val = int(hwnd)
            user32.SetLayeredWindowAttributes(hwnd, key_color, 0, LWA_COLORKEY)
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
            if hwnd_val:
                try:
                    user32.DestroyWindow(wintypes.HWND(hwnd_val))
                except Exception:
                    pass
            if registered:
                try:
                    user32.UnregisterClassW(cls_name, hinst)
                except Exception:
                    pass
            gdi32.DeleteObject(key_brush)
            gdi32.DeleteObject(pill_brush)
            gdi32.DeleteObject(hpen_halo)
            gdi32.DeleteObject(hpen)
            gdi32.DeleteObject(hfont)
            _ = proc_ref

    t = threading.Thread(target=run_loop, name="freefall-layered-target", daemon=True)
    t.start()
    ready.wait(timeout=2.0)

    if state["error"] is not None:
        stop_event.set()
        t.join(timeout=1.0)
        raise RuntimeError(f"Layered target highlight failed: {state['error']}") from state["error"]  # type: ignore[arg-type]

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


def start_click_target_highlight(
    x: int,
    y: int,
    *,
    label: str = "",
    color_rgb: tuple[int, int, int] = CONFIRM_TARGET_COLOR,
    radius: int = 22,
    box: tuple[int, int, int, int] | None = None,
    duration_s: float | None = None,
    exclude_from_capture: bool = True,
    on_log: Callable[[str], None] | None = None,
) -> ScreenHighlightHandle:
    """Highlight an exact virtual-screen click target `(x, y)` with a crosshair ring."""
    rx, ry = int(round(x)), int(round(y))
    r = max(10, int(radius))
    stop_fn: Callable[[], None] | None = None

    if sys.platform == "win32":
        try:
            stop_fn = _start_layered_target_windows(
                rx,
                ry,
                label=label,
                color_rgb=color_rgb,
                radius=r,
                box=box,
                exclude_from_capture=exclude_from_capture,
            )
        except Exception:
            stop_fn = _start_gdi_target_windows(
                rx,
                ry,
                label=label,
                color_rgb=color_rgb,
                radius=r,
                box=box,
            )

    if on_log is not None:
        on_log(f"[highlight-click] {label or 'Click target'} at ({rx}, {ry})")

    rect = box if box is not None else (rx - r, ry - r, r * 2, r * 2)
    handle = ScreenHighlightHandle(rect, label=label, color_rgb=color_rgb, stop_fn=stop_fn)
    if duration_s is not None:
        handle._attach_timer(duration_s)
    return handle


async def confirm_with_target_highlight(
    cmd: Any,
    verdict: Any,
    frame: Any,
    confirm_fn: Callable[[Any, Any], Awaitable[bool]],
    *,
    on_log: Callable[[str], None] | None = None,
) -> bool:
    """Show the command's coordinate click target while awaiting user confirmation, then clear it."""
    target = resolve_command_target(cmd, frame)
    handle: ScreenHighlightHandle | None = None
    if target is not None:
        handle = start_click_target_highlight(
            target["x"],
            target["y"],
            label=f"CONFIRM • {getattr(cmd, 'raw', '')}",
            box=target.get("box"),
            color_rgb=CONFIRM_TARGET_COLOR,
            exclude_from_capture=True,
            on_log=on_log,
        )
    try:
        return bool(await confirm_fn(cmd, verdict))
    finally:
        if handle is not None:
            handle.stop()
