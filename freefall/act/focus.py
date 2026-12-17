"""Foreground window & process tracking and activation on Windows (pure ctypes, import-safe on POSIX)."""

from __future__ import annotations

import ctypes
import sys
import time
from pathlib import Path
from typing import Any, Callable, Protocol

REFOCUS_TIMEOUT_S = 1.0
REFOCUS_POLL_S = 0.05
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SW_RESTORE = 9


class FrontApp(Protocol):
    def front_pid(self) -> int | None: ...
    def activate(self, pid: int) -> bool: ...
    def open_app(self, pid: int) -> bool: ...
    def bundle_id(self, pid: int) -> str | None: ...
    def app_name(self, pid: int) -> str | None: ...


def _pid_exe_name(pid: int) -> str | None:
    if sys.platform != "win32" or not pid:
        return None
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return Path(buf.value).name
    finally:
        kernel32.CloseHandle(handle)


def _enum_visible_windows() -> list[dict[str, Any]]:
    if sys.platform != "win32":
        return []
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    out: list[dict[str, Any]] = []
    exe_cache: dict[int, str | None] = {}

    def cb(hwnd, _lp):
        if not user32.IsWindowVisible(hwnd):
            return True
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        w, h = rect.right - rect.left, rect.bottom - rect.top
        if w <= 0 or h <= 0:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
        pid_val = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)
        if pid not in exe_cache:
            exe_cache[pid] = _pid_exe_name(pid)
        exe = exe_cache[pid] or ""
        if not title and not exe:
            return True
        out.append(
            {
                "hwnd": int(hwnd),
                "pid": pid,
                "exe": exe,
                "title": title,
                "rect": (int(rect.left), int(rect.top), int(w), int(h)),
            }
        )
        return True

    proc = WNDENUMPROC(cb)
    user32.EnumWindows(proc, 0)
    return out


def find_windows_for_app(app_name: str) -> list[dict[str, Any]]:
    """Return visible top-level windows matching `app_name` (exe stem, exe, or title)."""
    needle = app_name.strip().lower().removesuffix(".exe")
    if not needle:
        return []
    wins = _enum_visible_windows()
    exact: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    for w in wins:
        exe_stem = (w["exe"] or "").lower().removesuffix(".exe")
        title_l = (w["title"] or "").lower()
        if exe_stem == needle or title_l == needle:
            exact.append(w)
        elif needle in exe_stem or needle in title_l:
            partial.append(w)
    return exact or partial


def list_running_apps() -> list[dict[str, Any]]:
    """Return distinct visible running apps on Windows for GUI/CLI pickers."""
    seen: set[tuple[int, str]] = set()
    apps: list[dict[str, Any]] = []
    for w in _enum_visible_windows():
        if not w["title"]:
            continue
        name = (w["exe"] or "").removesuffix(".exe") or w["title"]
        key = (w["pid"], name.lower())
        if key in seen:
            continue
        seen.add(key)
        apps.append({"pid": w["pid"], "exe": w["exe"], "name": name, "title": w["title"], "hwnd": w["hwnd"]})
    return apps


def activate_hwnd(hwnd: int) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    h = wintypes.HWND(hwnd)
    if user32.IsIconic(h):
        user32.ShowWindow(h, SW_RESTORE)
    fg = user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    cur_tid = kernel32.GetCurrentThreadId()
    attached = False
    if fg_tid and fg_tid != cur_tid:
        attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
    try:
        user32.BringWindowToTop(h)
        ok = bool(user32.SetForegroundWindow(h))
    finally:
        if attached:
            user32.AttachThreadInput(cur_tid, fg_tid, False)
    return ok


def get_foreground_hwnd() -> int | None:
    """Return the active foreground HWND on Windows, else None."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    hwnd = user32.GetForegroundWindow()
    return int(hwnd) if hwnd else None


def hwnd_pid(hwnd: int | None) -> int | None:
    """Return the owning process ID for `hwnd` on Windows, else None."""
    if sys.platform != "win32" or not hwnd:
        return None
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value) or None


def restore_window_focus(prev_hwnd: int | None, *, own_pid: int | None = None, settle_s: float = 0.08) -> bool:
    """Restore keyboard focus to `prev_hwnd` unless it belongs to Freefall's own GUI."""
    if sys.platform != "win32" or not prev_hwnd:
        return False
    if own_pid is not None and hwnd_pid(prev_hwnd) == own_pid:
        return False
    if get_foreground_hwnd() == prev_hwnd:
        return True
    ok = activate_hwnd(prev_hwnd)
    if ok and settle_s > 0:
        time.sleep(settle_s)
    return ok


class WindowsFrontApp:
    """Win32 implementation of FrontApp."""

    def front_pid(self) -> int | None:
        if sys.platform != "win32":
            return None
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value) or None

    def activate(self, pid: int) -> bool:
        for w in _enum_visible_windows():
            if w["pid"] == pid and w["title"]:
                return activate_hwnd(w["hwnd"])
        for w in _enum_visible_windows():
            if w["pid"] == pid:
                return activate_hwnd(w["hwnd"])
        return False

    def open_app(self, pid: int) -> bool:
        return self.activate(pid)

    def bundle_id(self, pid: int) -> str | None:
        exe = _pid_exe_name(pid)
        return exe.lower() if exe else None

    def app_name(self, pid: int) -> str | None:
        exe = _pid_exe_name(pid)
        if exe:
            name = exe.removesuffix(".exe").removesuffix(".EXE")
            return "".join(ch for ch in name if ch.isprintable())[:60].strip() or None
        for w in _enum_visible_windows():
            if w["pid"] == pid and w["title"]:
                return "".join(ch for ch in w["title"] if ch.isprintable())[:60].strip() or None
        return None


def bring_to_front(
    front: FrontApp,
    pid: int,
    timeout_s: float = REFOCUS_TIMEOUT_S,
    poll_s: float = REFOCUS_POLL_S,
    sleep: Callable[[float], None] = time.sleep,
) -> str | None:
    if front.front_pid() == pid:
        return "already"

    def read_back() -> bool:
        for _ in range(max(1, round(timeout_s / poll_s))):
            sleep(poll_s)
            if front.front_pid() == pid:
                return True
        return False

    if front.activate(pid) and read_back():
        return "activate"
    if front.open_app(pid) and read_back():
        return "open"
    return None


def make_front_app() -> FrontApp | None:
    return WindowsFrontApp() if sys.platform == "win32" else None
