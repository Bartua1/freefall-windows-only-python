"""Lightweight pure-Win32 child-control inspector (skips password fields).

Produces an ElementTable compatible with Freefall's #N element commands without
requiring pywin32, comtypes, or UIAutomation packages.
"""

from __future__ import annotations

import ctypes
import sys
import uuid

from ..elements import MAX_ELEMENTS, ElementTable
from ..types import Frame

GWL_STYLE = -16
ES_PASSWORD = 0x0020
EM_GETPASSWORDCHAR = 0x00D2
SMTO_ABORTIFHUNG = 0x0002

_CLASS_ROLE_MAP = {
    "button": "button",
    "edit": "textfield",
    "richedit": "textarea",
    "richedit20w": "textarea",
    "richedit50w": "textarea",
    "combobox": "combobox",
    "listbox": "list",
    "systabcontrol32": "tab",
    "syslink": "link",
    "static": "text",
}


def map_win_class_to_role(class_name: str) -> str:
    low = (class_name or "").strip().lower()
    for prefix, role in _CLASS_ROLE_MAP.items():
        if low == prefix or low.startswith(prefix):
            return role
    return "element"


def inspect_window_controls(hwnd: int, frame: Frame) -> ElementTable | None:
    """Enumerate visible child controls of `hwnd` mapped to `frame` pixel coordinates.

    Strictly skips password fields (`ES_PASSWORD` or non-zero `EM_GETPASSWORDCHAR`).
    """
    if sys.platform != "win32" or not hwnd:
        return None
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
    user32.EnumChildWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsWindowEnabled.argtypes = [wintypes.HWND]
    user32.IsWindowEnabled.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    user32.SendMessageTimeoutW.restype = ctypes.c_size_t

    d = frame.display
    ox = d.x if d else 0.0
    oy = d.y if d else 0.0
    dw = d.width_pt if d and d.width_pt > 0 else float(frame.width)
    dh = d.height_pt if d and d.height_pt > 0 else float(frame.height)

    elements: dict[int, dict] = {}
    idx = 0

    def cb(child, _lp):
        nonlocal idx
        if len(elements) >= MAX_ELEMENTS:
            return False
        if not user32.IsWindowVisible(child):
            return True
        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(child, cls_buf, 128)
        cls_name = cls_buf.value
        role = map_win_class_to_role(cls_name)
        style = user32.GetWindowLongW(child, GWL_STYLE)
        if role in ("textfield", "textarea") or "edit" in cls_name.lower():
            if style & ES_PASSWORD:
                return True
            pw_char = ctypes.c_size_t(0)
            ok = user32.SendMessageTimeoutW(
                child, EM_GETPASSWORDCHAR, 0, 0, SMTO_ABORTIFHUNG, 50, ctypes.byref(pw_char)
            )
            if ok and pw_char.value != 0:
                return True

        rect = wintypes.RECT()
        if not user32.GetWindowRect(child, ctypes.byref(rect)):
            return True
        rw, rh = rect.right - rect.left, rect.bottom - rect.top
        if rw <= 2 or rh <= 2:
            return True

        fx = round((rect.left - ox) * frame.width / dw)
        fy = round((rect.top - oy) * frame.height / dh)
        fw = max(1, round(rw * frame.width / dw))
        fh = max(1, round(rh * frame.height / dh))
        cx, cy = fx + fw // 2, fy + fh // 2
        if not (0 <= cx < frame.width and 0 <= cy < frame.height):
            return True

        text = ""
        tlen = user32.GetWindowTextLengthW(child)
        if 0 < tlen <= 200:
            tbuf = ctypes.create_unicode_buffer(tlen + 1)
            user32.GetWindowTextW(child, tbuf, tlen + 1)
            text = " ".join(tbuf.value.split())[:120]

        idx += 1
        el: dict = {
            "role": role,
            "x": fx,
            "y": fy,
            "w": fw,
            "h": fh,
            "enabled": bool(user32.IsWindowEnabled(child)),
        }
        if text:
            if role in ("textfield", "textarea", "combobox"):
                el["value"] = text
            else:
                el["title"] = text
        elements[idx] = el
        return True

    proc = WNDENUMPROC(cb)
    user32.EnumChildWindows(hwnd, proc, 0)
    if not elements:
        return None
    return ElementTable(
        table=uuid.uuid4().hex[:12],
        frame_seq=frame.seq,
        width=frame.width,
        height=frame.height,
        elements=elements,
    )
