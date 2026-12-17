"""Pure-stdlib Win32 non-activating (`WS_EX_NOACTIVATE`) confirmation card.

Displays an Allow / Deny confirmation popup on Windows without stealing
keyboard focus from the target application (browser, Outlook, Word, Start Menu),
pauses `UserInputMonitor` so clicking the popup does not trip takeover
detection, highlights click targets while open, and restores focus on approval.
"""

from __future__ import annotations

import asyncio
import ctypes
import os
import sys
import threading
import uuid
from typing import Any, Awaitable, Callable

from .._win32 import ensure_dpi_aware
from ..act.focus import get_foreground_hwnd, restore_window_focus
from ..types import DisplayGeometry
from .highlight_win import (
    CONFIRM_TARGET_COLOR,
    resolve_command_target,
    rgb_to_colorref,
    start_click_target_highlight,
)

POPUP_W = 460
POPUP_H = 164

WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_NOOWNERZORDER = 0x0200
WDA_EXCLUDEFROMCAPTURE = 0x00000011

WM_DESTROY = 0x0002
WM_PAINT = 0x000F
WM_CLOSE = 0x0010
WM_QUIT = 0x0012
WM_MOUSEACTIVATE = 0x0021
WM_TIMER = 0x0113
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202

MA_NOACTIVATE = 3
TRANSPARENT_BK = 1
DT_LEFT = 0x00000000
DT_CENTER = 0x00000001
DT_VCENTER = 0x00000004
DT_SINGLELINE = 0x00000020
DT_END_ELLIPSIS = 0x00008000
DT_NOPREFIX = 0x00000800
PS_SOLID = 0
TIMER_STOP_ID = 1


def compute_confirm_popup_rect(
    display: DisplayGeometry | None,
    target_xy: tuple[int, int] | None = None,
    *,
    width: int = POPUP_W,
    height: int = POPUP_H,
) -> tuple[int, int, int, int]:
    """Place the confirmation card top-right on `display` (clear of Start Menu), dodging `target_xy`."""
    if display is not None:
        dx = int(round(display.x))
        dy = int(round(display.y))
        dw = max(width + 20, int(round(display.width_pt)))
        dh = max(height + 20, int(round(display.height_pt)))
    else:
        dx, dy, dw, dh = 0, 0, 1920, 1080

    w = min(int(width), max(260, dw - 24))
    h = min(int(height), max(140, dh - 24))

    def clamp_xy(cx: int, cy: int) -> tuple[int, int]:
        rx = max(dx + 12, min(dx + dw - w - 12, cx))
        ry = max(dy + 12, min(dy + dh - h - 12, cy))
        return rx, ry

    candidates = [
        clamp_xy(dx + dw - w - 24, dy + 24),       # top-right (default: clear of Win10/11 Start Menu)
        clamp_xy(dx + 24, dy + 24),                # top-left
        clamp_xy(dx + dw - w - 24, dy + dh - h - 64),  # bottom-right
        clamp_xy(dx + 24, dy + dh - h - 64),       # bottom-left
    ]
    px, py = candidates[0]

    if target_xy is not None:
        tx, ty = int(target_xy[0]), int(target_xy[1])
        pad = 48

        def collides(cx: int, cy: int) -> bool:
            return (cx - pad) <= tx <= (cx + w + pad) and (cy - pad) <= ty <= (cy + h + pad)

        if collides(px, py):
            clear = [c for c in candidates[1:] if not collides(*c)]
            if clear:
                px, py = clear[0]
            else:
                px, py = max(
                    candidates,
                    key=lambda c: (c[0] + w / 2 - tx) ** 2 + (c[1] + h / 2 - ty) ** 2,
                )

    return px, py, w, h


def popup_button_rects(
    width: int = POPUP_W, height: int = POPUP_H
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
    """Return `(allow_rect, deny_rect)` in client coordinates `(x0, y0, x1, y1)`."""
    btn_w = 104
    btn_h = 34
    gap = 12
    margin_r = 18
    margin_b = 14
    y1 = max(btn_h + 4, int(height) - margin_b)
    y0 = y1 - btn_h
    allow_x1 = int(width) - margin_r
    allow_x0 = allow_x1 - btn_w
    deny_x1 = allow_x0 - gap
    deny_x0 = deny_x1 - btn_w
    return (allow_x0, y0, allow_x1, y1), (deny_x0, y0, deny_x1, y1)


def _point_in_rect(px: int, py: int, rect: tuple[int, int, int, int]) -> bool:
    return rect[0] <= px <= rect[2] and rect[1] <= py <= rect[3]


def _lparam_xy(lparam: int) -> tuple[int, int]:
    x = lparam & 0xFFFF
    y = (lparam >> 16) & 0xFFFF
    if x >= 0x8000:
        x -= 0x10000
    if y >= 0x8000:
        y -= 0x10000
    return x, y


def show_nonactivating_confirm_win(
    title: str,
    command_text: str,
    reason_text: str,
    *,
    target_text: str = "",
    display: DisplayGeometry | None = None,
    target_xy: tuple[int, int] | None = None,
    stop_check: Callable[[], bool] | None = None,
) -> bool:
    """Show a blocking pure-Win32 non-activating Allow/Deny popup on its own message thread."""
    if sys.platform != "win32":
        raise RuntimeError("show_nonactivating_confirm_win requires Windows")
    from ctypes import wintypes

    ensure_dpi_aware()
    px, py, pw, ph = compute_confirm_popup_rect(display, target_xy)
    allow_rect, deny_rect = popup_button_rects(pw, ph)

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
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
    user32.SetTimer.restype = ctypes.c_size_t
    user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    user32.KillTimer.restype = wintypes.BOOL
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT), wintypes.BOOL]
    user32.InvalidateRect.restype = wintypes.BOOL
    user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(_PAINTSTRUCT)]
    user32.BeginPaint.restype = wintypes.HDC
    user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(_PAINTSTRUCT)]
    user32.EndPaint.restype = wintypes.BOOL
    user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
    user32.FillRect.restype = ctypes.c_int
    user32.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
    user32.DrawTextW.restype = ctypes.c_int
    user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    user32.LoadCursorW.restype = wintypes.HANDLE
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL

    gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
    gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
    gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.COLORREF]
    gdi32.CreatePen.restype = wintypes.HGDIOBJ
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
    gdi32.Rectangle.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    gdi32.Rectangle.restype = wintypes.BOOL

    result: dict[str, Any] = {"approved": False, "error": None}
    ui_state: dict[str, Any] = {
        "hover": None,
        "pressed": None,
        "drag_origin": None,
        "win_pos": (px, py),
    }

    def run_dialog() -> None:
        hinst = kernel32.GetModuleHandleW(None)
        cls_name = f"FreefallConfirm_{uuid.uuid4().hex[:10]}"
        bg_brush = gdi32.CreateSolidBrush(rgb_to_colorref((27, 32, 43)))
        accent_brush = gdi32.CreateSolidBrush(rgb_to_colorref(CONFIRM_TARGET_COLOR))
        allow_brush = gdi32.CreateSolidBrush(rgb_to_colorref((34, 150, 84)))
        allow_hover_brush = gdi32.CreateSolidBrush(rgb_to_colorref((44, 178, 102)))
        deny_brush = gdi32.CreateSolidBrush(rgb_to_colorref((190, 56, 56)))
        deny_hover_brush = gdi32.CreateSolidBrush(rgb_to_colorref((218, 72, 72)))
        border_pen = gdi32.CreatePen(PS_SOLID, 1, rgb_to_colorref((72, 84, 106)))

        font_title = gdi32.CreateFontW(18, 0, 0, 0, 700, 0, 0, 0, 0, 0, 0, 0, 0, "Segoe UI")
        font_body = gdi32.CreateFontW(15, 0, 0, 0, 500, 0, 0, 0, 0, 0, 0, 0, 0, "Segoe UI")
        font_btn = gdi32.CreateFontW(15, 0, 0, 0, 700, 0, 0, 0, 0, 0, 0, 0, 0, "Segoe UI")

        hwnd = None
        registered = False

        def draw_text(hdc, text: str, x0: int, y0: int, x1: int, y1: int, color_rgb: tuple[int, int, int], font, flags: int) -> None:
            if not text:
                return
            old_f = gdi32.SelectObject(hdc, font)
            gdi32.SetBkMode(hdc, TRANSPARENT_BK)
            gdi32.SetTextColor(hdc, rgb_to_colorref(color_rgb))
            rc = wintypes.RECT(x0, y0, x1, y1)
            user32.DrawTextW(hdc, text, len(text), ctypes.byref(rc), flags | DT_NOPREFIX)
            gdi32.SelectObject(hdc, old_f)

        def hit_button(px_c: int, py_c: int) -> str | None:
            if _point_in_rect(px_c, py_c, allow_rect):
                return "allow"
            if _point_in_rect(px_c, py_c, deny_rect):
                return "deny"
            return None

        def wndproc(h, msg, wparam, lparam):
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == WM_TIMER and int(wparam) == TIMER_STOP_ID:
                if stop_check is not None and stop_check():
                    result["approved"] = False
                    user32.PostQuitMessage(0)
                    return 0
                user32.SetWindowPos(
                    h,
                    wintypes.HWND(HWND_TOPMOST),
                    0,
                    0,
                    0,
                    0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER,
                )
                return 0
            if msg == WM_MOUSEMOVE:
                if ui_state["drag_origin"] is not None:
                    if int(wparam) & 0x0001:  # MK_LBUTTON
                        pt = wintypes.POINT()
                        if user32.GetCursorPos(ctypes.byref(pt)):
                            sx0, sy0, wx0, wy0 = ui_state["drag_origin"]
                            nx = wx0 + (int(pt.x) - sx0)
                            ny = wy0 + (int(pt.y) - sy0)
                            ui_state["win_pos"] = (nx, ny)
                            user32.SetWindowPos(
                                h,
                                wintypes.HWND(HWND_TOPMOST),
                                nx,
                                ny,
                                0,
                                0,
                                SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER,
                            )
                        return 0
                    ui_state["drag_origin"] = None
                hov = hit_button(*_lparam_xy(int(lparam)))
                if hov != ui_state["hover"]:
                    ui_state["hover"] = hov
                    user32.InvalidateRect(h, None, False)
                return 0
            if msg == WM_LBUTTONDOWN:
                btn = hit_button(*_lparam_xy(int(lparam)))
                ui_state["pressed"] = btn
                if btn is None:
                    pt = wintypes.POINT()
                    if user32.GetCursorPos(ctypes.byref(pt)):
                        wx0, wy0 = ui_state["win_pos"]
                        ui_state["drag_origin"] = (int(pt.x), int(pt.y), int(wx0), int(wy0))
                else:
                    ui_state["drag_origin"] = None
                return 0
            if msg == WM_LBUTTONUP:
                ui_state["drag_origin"] = None
                btn = hit_button(*_lparam_xy(int(lparam)))
                pressed = ui_state["pressed"]
                ui_state["pressed"] = None
                if btn is not None and (pressed is None or pressed == btn):
                    result["approved"] = btn == "allow"
                    user32.PostQuitMessage(0)
                return 0
            if msg == WM_CLOSE:
                result["approved"] = False
                user32.PostQuitMessage(0)
                return 0
            if msg == WM_PAINT:
                ps = _PAINTSTRUCT()
                hdc = user32.BeginPaint(h, ctypes.byref(ps))
                if hdc:
                    rc_card = wintypes.RECT(0, 0, pw, ph)
                    user32.FillRect(hdc, ctypes.byref(rc_card), bg_brush)
                    old_p = gdi32.SelectObject(hdc, border_pen)
                    old_b = gdi32.SelectObject(hdc, bg_brush)
                    gdi32.Rectangle(hdc, 0, 0, pw, ph)
                    gdi32.SelectObject(hdc, old_b)
                    gdi32.SelectObject(hdc, old_p)

                    rc_bar = wintypes.RECT(1, 1, pw - 1, 5)
                    user32.FillRect(hdc, ctypes.byref(rc_bar), accent_brush)

                    draw_text(
                        hdc,
                        title,
                        18,
                        12,
                        pw - 18,
                        34,
                        (245, 248, 255),
                        font_title,
                        DT_LEFT | DT_SINGLELINE | DT_END_ELLIPSIS,
                    )
                    draw_text(
                        hdc,
                        f"Command: {command_text}",
                        18,
                        40,
                        pw - 18,
                        62,
                        (255, 210, 120),
                        font_body,
                        DT_LEFT | DT_SINGLELINE | DT_END_ELLIPSIS,
                    )
                    if target_text:
                        draw_text(
                            hdc,
                            target_text,
                            18,
                            64,
                            pw - 18,
                            84,
                            (185, 210, 240),
                            font_body,
                            DT_LEFT | DT_SINGLELINE | DT_END_ELLIPSIS,
                        )
                        reason_y = 86
                    else:
                        reason_y = 66
                    draw_text(
                        hdc,
                        f"Reason: {reason_text}",
                        18,
                        reason_y,
                        pw - 18,
                        allow_rect[1] - 6,
                        (200, 208, 224),
                        font_body,
                        DT_LEFT | DT_SINGLELINE | DT_END_ELLIPSIS,
                    )

                    for btn_name, rect, base_b, hov_b, caption in (
                        ("deny", deny_rect, deny_brush, deny_hover_brush, "Deny"),
                        ("allow", allow_rect, allow_brush, allow_hover_brush, "Allow"),
                    ):
                        r_btn = wintypes.RECT(*rect)
                        user32.FillRect(hdc, ctypes.byref(r_btn), hov_b if ui_state["hover"] == btn_name else base_b)
                        draw_text(
                            hdc,
                            caption,
                            rect[0],
                            rect[1],
                            rect[2],
                            rect[3],
                            (255, 255, 255),
                            font_btn,
                            DT_CENTER | DT_VCENTER | DT_SINGLELINE,
                        )

                    user32.EndPaint(h, ctypes.byref(ps))
                return 0
            return user32.DefWindowProcW(h, msg, wparam, lparam)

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
            wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(32512))  # IDC_ARROW
            wc.hbrBackground = bg_brush
            wc.lpszMenuName = None
            wc.lpszClassName = cls_name
            wc.hIconSm = None
            if not user32.RegisterClassExW(ctypes.byref(wc)):
                raise OSError(ctypes.get_last_error(), "RegisterClassExW failed")
            registered = True

            ex_style = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            hwnd = user32.CreateWindowExW(
                ex_style,
                cls_name,
                title,
                WS_POPUP,
                px,
                py,
                pw,
                ph,
                None,
                None,
                hinst,
                None,
            )
            if not hwnd:
                raise OSError(ctypes.get_last_error(), "CreateWindowExW failed")

            try:
                user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
            except Exception:
                pass
            user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            user32.SetWindowPos(
                hwnd,
                wintypes.HWND(HWND_TOPMOST),
                px,
                py,
                pw,
                ph,
                SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_NOOWNERZORDER,
            )
            user32.SetTimer(hwnd, TIMER_STOP_ID, 150, None)

            msg = wintypes.MSG()
            while True:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            result["error"] = exc
        finally:
            if hwnd:
                try:
                    user32.KillTimer(hwnd, TIMER_STOP_ID)
                except Exception:
                    pass
                try:
                    user32.DestroyWindow(hwnd)
                except Exception:
                    pass
            if registered:
                try:
                    user32.UnregisterClassW(cls_name, hinst)
                except Exception:
                    pass
            for obj in (
                bg_brush,
                accent_brush,
                allow_brush,
                allow_hover_brush,
                deny_brush,
                deny_hover_brush,
                border_pen,
                font_title,
                font_body,
                font_btn,
            ):
                gdi32.DeleteObject(obj)
            _ = proc_ref

    run_dialog()
    if result["error"] is not None:
        raise result["error"]
    return bool(result["approved"])


async def confirm_nonactivating(
    cmd: Any,
    verdict: Any,
    frame: Any,
    *,
    display: DisplayGeometry | None = None,
    monitor: Any = None,
    killswitch: Any = None,
    fallback_confirm: Callable[[Any, Any, dict | None], Awaitable[bool]] | None = None,
    on_log: Callable[[str], None] | None = None,
) -> bool:
    """Confirm an action without stealing focus or tripping the user input monitor."""
    target = resolve_command_target(cmd, frame)
    hl = None
    if target is not None:
        hl = start_click_target_highlight(
            target["x"],
            target["y"],
            label=f"CONFIRM • {cmd.raw}",
            box=target.get("box"),
            color_rgb=CONFIRM_TARGET_COLOR,
            exclude_from_capture=True,
            on_log=on_log,
        )

    prev_hwnd = get_foreground_hwnd() if sys.platform == "win32" else None
    if monitor is not None and hasattr(monitor, "pause"):
        monitor.pause()

    approved = False
    try:
        if sys.platform == "win32":
            target_xy = (target["x"], target["y"]) if target is not None else None
            target_line = (
                f"Target on screen: ({target['x']}, {target['y']}) — highlighted" if target is not None else ""
            )
            stop_fn = (lambda: bool(killswitch.stopped)) if killswitch is not None else None
            try:
                approved = await asyncio.to_thread(
                    show_nonactivating_confirm_win,
                    "Freefall — Confirm Action",
                    str(getattr(cmd, "raw", "")),
                    str(getattr(verdict, "reason", "")),
                    target_text=target_line,
                    display=display,
                    target_xy=target_xy,
                    stop_check=stop_fn,
                )
            except Exception as exc:
                if on_log is not None:
                    on_log(f"[confirm] non-activating popup failed ({exc}); using fallback dialog.")
                if fallback_confirm is not None:
                    approved = await fallback_confirm(cmd, verdict, target)
        elif fallback_confirm is not None:
            approved = await fallback_confirm(cmd, verdict, target)
    finally:
        if hl is not None:
            hl.stop()
        if approved and prev_hwnd and sys.platform == "win32":
            await asyncio.to_thread(restore_window_focus, prev_hwnd, own_pid=os.getpid(), settle_s=0.08)
        if monitor is not None and hasattr(monitor, "resume"):
            monitor.resume(grace_s=0.25)

    return bool(approved)
