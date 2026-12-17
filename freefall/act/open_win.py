"""Windows `open "App"|"Folder"|"URL"` launcher and `copy X Y W H` clipboard image helper."""

from __future__ import annotations

import ctypes
import io
import os
import re
import shutil
import sys
from pathlib import Path

from PIL import Image

from ..open_links import SCHEME, link_error
from ..types import Frame
from .focus import activate_hwnd, find_windows_for_app

CF_DIB = 8
GMEM_MOVEABLE = 0x0002

KNOWN_FOLDERS = {
    "downloads": "Downloads",
    "documents": "Documents",
    "desktop": "Desktop",
    "pictures": "Pictures",
    "videos": "Videos",
    "music": "Music",
}

_BARE_DOMAIN = re.compile(
    r"^(?:www\.)?[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+(?:/[^\s]*)?$",
    re.I,
)
_FILE_EXTS = frozenset(
    {
        ".exe",
        ".lnk",
        ".bat",
        ".cmd",
        ".ps1",
        ".py",
        ".txt",
        ".md",
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".csv",
        ".json",
        ".xml",
        ".zip",
        ".7z",
        ".msi",
        ".png",
        ".jpg",
        ".jpeg",
    }
)


def _normalize_bare_url(name: str) -> str | None:
    """Convert bare web domains (e.g. 'gmail.com') to 'https://...' unless they look like local files."""
    if not _BARE_DOMAIN.match(name):
        return None
    suffix = Path(name.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]).suffix.lower()
    if suffix in _FILE_EXTS:
        return None
    if Path(name).expanduser().exists():
        return None
    return f"https://{name}"


def _find_start_menu_shortcut(name: str) -> Path | None:
    needle = name.strip().lower().removesuffix(".lnk").removesuffix(".exe")
    roots = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    ]
    partial: Path | None = None
    for root in roots:
        if not root.is_dir():
            continue
        for p in root.rglob("*.lnk"):
            stem = p.stem.lower()
            if stem == needle:
                return p
            if needle in stem and partial is None:
                partial = p
    return partial


def _find_registry_app(name: str) -> str | None:
    if sys.platform != "win32":
        return None
    import winreg

    candidates = [name] if name.lower().endswith(".exe") else [name + ".exe", name]
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for cand in candidates:
            subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{cand}"
            try:
                with winreg.OpenKey(root, subkey) as key:
                    val, _ = winreg.QueryValueEx(key, None)
                    if isinstance(val, str) and val.strip():
                        return val.strip().strip('"')
            except OSError:
                continue
    return None


def open_target(target: str, *, allow_links: bool = True) -> str:
    """Open an application, known folder, or safe HTTP(S)/mailto link on Windows."""
    name = target.strip()
    if not name:
        raise ValueError("open needs a target name")

    if SCHEME.match(name):
        if not allow_links:
            raise PermissionError("opening links is disabled by configuration")
        err = link_error(name)
        if err:
            raise ValueError(err)
        if sys.platform != "win32":
            raise RuntimeError("Windows open_target requires win32")
        os.startfile(name)  # noqa: S606 - validated http/https/mailto URL
        return name

    if sys.platform != "win32":
        raise RuntimeError("Windows open_target requires win32")

    # 1. Known user folder ("Downloads", "Documents", ...)
    folder_sub = KNOWN_FOLDERS.get(name.lower())
    if folder_sub:
        folder = Path.home() / folder_sub
        if folder.is_dir():
            os.startfile(str(folder))  # noqa: S606
            return str(folder)

    # 1b. Bare web domain without scheme (e.g. "gmail.com")
    bare_url = _normalize_bare_url(name)
    if bare_url is not None:
        if not allow_links:
            raise PermissionError("opening links is disabled by configuration")
        err = link_error(bare_url)
        if err:
            raise ValueError(err)
        os.startfile(bare_url)  # noqa: S606 - validated https:// URL
        return bare_url

    # 2. Explicit local path
    p = Path(name).expanduser()
    if p.exists():
        os.startfile(str(p))  # noqa: S606
        return str(p)

    # 3. Already running window
    wins = find_windows_for_app(name)
    if wins:
        activate_hwnd(wins[0]["hwnd"])
        return wins[0].get("exe") or wins[0].get("title") or name

    # 4. Start Menu shortcut
    lnk = _find_start_menu_shortcut(name)
    if lnk is not None:
        os.startfile(str(lnk))  # noqa: S606
        return lnk.stem

    # 5. Windows Registry App Paths or PATH executable
    reg_exe = _find_registry_app(name)
    if reg_exe:
        os.startfile(reg_exe)  # noqa: S606
        return reg_exe

    exe = shutil.which(name) or shutil.which(name + ".exe")
    if exe:
        os.startfile(exe)  # noqa: S606
        return exe

    # 6. Fallback shell resolve (e.g., calc, notepad, ms-settings:)
    try:
        os.startfile(name)  # noqa: S606
        return name
    except OSError as exc:
        raise FileNotFoundError(f"could not open {name!r}: {exc.strerror or exc}") from exc


def image_to_dib_bytes(img: Image.Image) -> bytes:
    """Encode a PIL Image as Windows CF_DIB (BMP without the 14-byte BITMAPFILEHEADER)."""
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="BMP")
    bmp = buf.getvalue()
    if len(bmp) <= 14:
        raise ValueError("invalid BMP buffer")
    return bmp[14:]


def copy_region_to_clipboard(frame: Frame, x: int, y: int, w: int, h: int) -> None:
    """Crop `(x, y, w, h)` from `frame` and copy it to the Windows clipboard as CF_DIB."""
    with Image.open(io.BytesIO(frame.jpeg)) as im:
        x0 = max(0, min(im.width - 1, int(x)))
        y0 = max(0, min(im.height - 1, int(y)))
        x1 = max(x0 + 1, min(im.width, x0 + int(w)))
        y1 = max(y0 + 1, min(im.height, y0 + int(h)))
        crop = im.crop((x0, y0, x1, y1))
    dib = image_to_dib_bytes(crop)

    if sys.platform != "win32":
        raise RuntimeError("Windows clipboard requires win32")

    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.restype = wintypes.BOOL

    h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(dib))
    if not h_mem:
        raise OSError(ctypes.get_last_error(), "GlobalAlloc failed")
    ptr = kernel32.GlobalLock(h_mem)
    if not ptr:
        kernel32.GlobalFree(h_mem)
        raise OSError(ctypes.get_last_error(), "GlobalLock failed")
    try:
        ctypes.memmove(ptr, dib, len(dib))
    finally:
        kernel32.GlobalUnlock(h_mem)

    if not user32.OpenClipboard(None):
        kernel32.GlobalFree(h_mem)
        raise OSError(ctypes.get_last_error(), "OpenClipboard failed")
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_DIB, h_mem):
            err = ctypes.get_last_error()
            kernel32.GlobalFree(h_mem)
            raise OSError(err, "SetClipboardData failed")
    finally:
        user32.CloseClipboard()
