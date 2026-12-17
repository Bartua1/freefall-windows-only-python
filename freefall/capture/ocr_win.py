"""Local optional Windows WinRT OCR for per-turn `#N` click grounding.

Uses Windows built-in `Windows.Media.Ocr.OcrEngine` (100% local, zero cloud
egress) when `winrt` packages are installed on Windows, and gracefully returns
empty / skips on POSIX or when `winrt` is absent.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import unicodedata
import uuid
from io import BytesIO
from typing import Any, Callable, Sequence

from PIL import Image

from ..act.focus import find_windows_for_app
from ..act.uia_win import inspect_window_controls
from ..elements import MAX_ELEMENTS, MAX_TEXT, ElementTable
from ..types import DisplayGeometry, Frame

_thread_local = threading.local()

_LANGUAGE_CANDIDATES: dict[str, list[str]] = {
    "es": ["es-ES", "es", "es-419"],
    "en": ["en-US", "en", "en-GB"],
    "fr": ["fr-FR", "fr"],
    "de": ["de-DE", "de"],
    "it": ["it-IT", "it"],
    "pt": ["pt-PT", "pt-BR", "pt"],
}


def winrt_ocr_available() -> bool:
    """Return True on Windows when optional WinRT OCR packages can be imported."""
    if sys.platform != "win32":
        return False
    try:
        from winrt.windows.globalization import Language  # noqa: F401
        from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap  # noqa: F401
        from winrt.windows.media.ocr import OcrEngine  # noqa: F401
        from winrt.windows.storage.streams import DataWriter  # noqa: F401

        return True
    except ImportError:
        return False


def _language_tags(language: str) -> list[str]:
    lang = (language or "").strip()
    if not lang:
        return []
    low = lang.lower()
    if low in _LANGUAGE_CANDIDATES:
        return list(_LANGUAGE_CANDIDATES[low])
    short = low.split("-", 1)[0].split("_", 1)[0]
    tags = [lang]
    for candidate in _LANGUAGE_CANDIDATES.get(short, []):
        if candidate not in tags:
            tags.append(candidate)
    return tags


def _get_ocr_engine(language: str = ""):
    """Create or reuse a thread-local Windows WinRT `OcrEngine`."""
    from winrt.windows.globalization import Language
    from winrt.windows.media.ocr import OcrEngine

    key = (language or "").strip().lower()
    cache = getattr(_thread_local, "engines", None)
    if cache is None:
        cache = {}
        _thread_local.engines = cache
    if key in cache:
        return cache[key]

    engine = None
    for tag in _language_tags(language):
        try:
            lang = Language(tag)
            if OcrEngine.is_language_supported(lang):
                engine = OcrEngine.try_create_from_language(lang)
                if engine is not None:
                    break
        except Exception:
            continue

    if engine is None:
        try:
            engine = OcrEngine.try_create_from_user_profile_languages()
        except Exception:
            engine = None

    if engine is None:
        for fallback_tag in ("es-ES", "en-US"):
            try:
                lang = Language(fallback_tag)
                if OcrEngine.is_language_supported(lang):
                    engine = OcrEngine.try_create_from_language(lang)
                    if engine is not None:
                        break
            except Exception:
                continue

    if engine is not None:
        cache[key] = engine
    return engine


def _collapse_text(text: str) -> str:
    """Strip control/format characters and collapse internal whitespace."""
    cleaned = "".join(
        ch if ch.isprintable() else (" " if unicodedata.category(ch) != "Cf" else "") for ch in str(text or "")
    )
    return " ".join(cleaned.split())


def _clean_ocr_text(text: str) -> str:
    """Normalize whitespace and drop single-char non-alphanumeric punctuation noise."""
    cleaned = _collapse_text(text)
    if not cleaned:
        return ""
    if len(cleaned) == 1 and not cleaned.isalnum():
        return ""
    return cleaned[:MAX_TEXT]


def _norm_key(text: str) -> str:
    return " ".join(str(text or "").casefold().split())


def split_ocr_words(
    words: Sequence[dict[str, Any]],
    *,
    gap_factor: float = 1.8,
    min_gap_px: int = 24,
) -> list[dict[str, Any]]:
    """Group horizontal words on a line into phrase segments split by wide visual gaps.

    Keeps multi-word UI labels together while separating distinct tabs, buttons,
    or columns on the same horizontal row.
    """
    valid: list[dict[str, Any]] = []
    for w in words:
        text = _collapse_text(w.get("text", ""))
        if not text:
            continue
        try:
            x = int(round(float(w["x"])))
            y = int(round(float(w["y"])))
            bw = int(round(float(w["w"])))
            bh = int(round(float(w["h"])))
        except (KeyError, TypeError, ValueError):
            continue
        if bw <= 0 or bh <= 0:
            continue
        valid.append({"text": text, "x": x, "y": y, "w": bw, "h": bh})

    if not valid:
        return []

    valid.sort(key=lambda item: (item["x"], item["y"]))
    segments: list[dict[str, Any]] = []
    cur_words = [valid[0]]
    seg_min_x = valid[0]["x"]
    seg_min_y = valid[0]["y"]
    seg_max_x = valid[0]["x"] + valid[0]["w"]
    seg_max_y = valid[0]["y"] + valid[0]["h"]
    total_h = float(valid[0]["h"])

    def flush() -> None:
        text = _clean_ocr_text(" ".join(item["text"] for item in cur_words))
        if text:
            segments.append(
                {
                    "text": text,
                    "x": seg_min_x,
                    "y": seg_min_y,
                    "w": max(1, seg_max_x - seg_min_x),
                    "h": max(1, seg_max_y - seg_min_y),
                }
            )

    for word in valid[1:]:
        avg_h = total_h / len(cur_words)
        threshold = max(float(min_gap_px), float(gap_factor) * max(avg_h, 10.0))
        if word["x"] - seg_max_x > threshold:
            flush()
            cur_words = [word]
            seg_min_x = word["x"]
            seg_min_y = word["y"]
            seg_max_x = word["x"] + word["w"]
            seg_max_y = word["y"] + word["h"]
            total_h = float(word["h"])
        else:
            cur_words.append(word)
            seg_min_x = min(seg_min_x, word["x"])
            seg_min_y = min(seg_min_y, word["y"])
            seg_max_x = max(seg_max_x, word["x"] + word["w"])
            seg_max_y = max(seg_max_y, word["y"] + word["h"])
            total_h += float(word["h"])

    flush()
    return segments


def ocr_items_to_element_table(
    items: Sequence[dict[str, Any]],
    *,
    src_width: int,
    src_height: int,
    frame: Frame,
    base_table: ElementTable | None = None,
    max_elements: int = 120,
) -> ElementTable | None:
    """Scale OCR segments to `frame` pixels, deduplicate, and merge with `base_table`."""
    cap = min(max(1, int(max_elements)), MAX_ELEMENTS)
    sw = max(1, int(src_width))
    sh = max(1, int(src_height))
    fw_frame = max(1, int(frame.width))
    fh_frame = max(1, int(frame.height))

    elements: dict[int, dict[str, Any]] = {}
    existing: list[tuple[str, int, int, int]] = []
    truncated = False

    if base_table is not None and base_table.fits(frame.width, frame.height):
        for el in base_table.elements.values():
            if len(elements) >= cap:
                truncated = True
                break
            idx = len(elements) + 1
            copied = dict(el)
            elements[idx] = copied
            label = copied.get("title") or copied.get("label") or copied.get("value") or ""
            nk = _norm_key(label)
            if nk:
                cx = int(copied["x"]) + int(copied["w"]) // 2
                cy = int(copied["y"]) + int(copied["h"]) // 2
                tol = max(24, int(copied["w"]), int(copied["h"]))
                existing.append((nk, cx, cy, tol))
        if base_table.truncated:
            truncated = True

    mapped_items: list[tuple[tuple[int, int], dict[str, Any]]] = []
    for raw in items:
        text = _clean_ocr_text(raw.get("text", raw.get("Text", "")))
        if not text:
            continue
        try:
            rx = float(raw["x"] if "x" in raw else raw["X"])
            ry = float(raw["y"] if "y" in raw else raw["Y"])
            rw = float(raw["w"] if "w" in raw else raw["W"])
            rh = float(raw["h"] if "h" in raw else raw["H"])
        except (KeyError, TypeError, ValueError):
            continue
        if rw <= 0 or rh <= 0:
            continue

        fx = max(0, min(fw_frame - 1, round(rx * fw_frame / sw)))
        fy = max(0, min(fh_frame - 1, round(ry * fh_frame / sh)))
        fw = max(1, round(rw * fw_frame / sw))
        fh = max(1, round(rh * fh_frame / sh))
        fw = min(fw, fw_frame - fx)
        fh = min(fh, fh_frame - fy)
        cx = fx + fw // 2
        cy = fy + fh // 2
        if not (0 <= cx < fw_frame and 0 <= cy < fh_frame):
            continue
        el = {
            "role": "text",
            "title": text[:MAX_TEXT],
            "x": fx,
            "y": fy,
            "w": fw,
            "h": fh,
            "enabled": True,
        }
        mapped_items.append(((round(fy / 12), fx), el))

    mapped_items.sort(key=lambda pair: pair[0])

    for _sort_key, el in mapped_items:
        nk = _norm_key(el["title"])
        cx = el["x"] + el["w"] // 2
        cy = el["y"] + el["h"] // 2
        tol = max(24, el["w"], el["h"])
        is_dup = False
        for e_key, ex, ey, e_tol in existing:
            if e_key == nk and abs(cx - ex) <= max(tol, e_tol) and abs(cy - ey) <= max(tol, e_tol):
                is_dup = True
                break
        if is_dup:
            continue
        if len(elements) >= cap:
            truncated = True
            break
        idx = len(elements) + 1
        elements[idx] = el
        existing.append((nk, cx, cy, tol))

    if not elements:
        return None
    return ElementTable(
        table=uuid.uuid4().hex[:12],
        frame_seq=frame.seq,
        width=frame.width,
        height=frame.height,
        elements=elements,
        truncated=truncated,
    )


def _image_to_bgra_bytes(img: Image.Image) -> tuple[bytes, int, int]:
    rgba = img.convert("RGBA") if img.mode != "RGBA" else img
    return rgba.tobytes("raw", "BGRA"), rgba.width, rgba.height


async def scan_image_ocr(img: Image.Image, *, language: str = "") -> list[dict[str, Any]]:
    """Run local Windows WinRT OCR on a PIL image and return word-split text segments."""
    if sys.platform != "win32":
        return []
    try:
        from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.storage.streams import DataWriter
    except ImportError:
        return []

    engine = _get_ocr_engine(language)
    if engine is None:
        return []

    raw_bytes, width, height = await asyncio.to_thread(_image_to_bgra_bytes, img)
    if not raw_bytes or width <= 0 or height <= 0:
        return []

    writer = DataWriter()
    writer.write_bytes(raw_bytes)
    software_bitmap = SoftwareBitmap.create_copy_from_buffer(
        writer.detach_buffer(),
        BitmapPixelFormat.BGRA8,
        width,
        height,
    )
    result = await engine.recognize_async(software_bitmap)

    segments: list[dict[str, Any]] = []
    for line in result.lines:
        words: list[dict[str, Any]] = []
        for word in line.words:
            rect = word.bounding_rect
            words.append(
                {
                    "text": word.text,
                    "x": rect.x,
                    "y": rect.y,
                    "w": rect.width,
                    "h": rect.height,
                }
            )
        segments.extend(split_ocr_words(words))
    return segments


async def build_turn_element_table(
    frame: Frame,
    *,
    cap_backend: Any,
    display: DisplayGeometry,
    target_app: str | None = None,
    ocr_enabled: bool = True,
    language: str = "",
    max_elements: int = 120,
    on_log: Callable[[str], None] | None = None,
) -> ElementTable | None:
    """Build a per-turn `ElementTable` from optional Win32 child controls and Windows WinRT OCR."""
    base_table: ElementTable | None = None
    if target_app and sys.platform == "win32":
        def _inspect() -> ElementTable | None:
            wins = find_windows_for_app(target_app)
            if wins:
                return inspect_window_controls(wins[0]["hwnd"], frame)
            return None

        base_table = await asyncio.to_thread(_inspect)

    if ocr_enabled and sys.platform == "win32" and winrt_ocr_available():
        t0 = time.perf_counter()
        if hasattr(cap_backend, "grab_full"):
            img = await asyncio.to_thread(cap_backend.grab_full, display)
        else:
            img = await asyncio.to_thread(lambda: Image.open(BytesIO(frame.jpeg)).convert("RGB"))
        async with asyncio.timeout(3.0):
            items = await scan_image_ocr(img, language=language)
        table = ocr_items_to_element_table(
            items,
            src_width=img.width,
            src_height=img.height,
            frame=frame,
            base_table=base_table,
            max_elements=max_elements,
        )
        if on_log is not None and table is not None:
            ms = (time.perf_counter() - t0) * 1000
            on_log(f"[ocr] {len(table)} element(s) grounded ({ms:.0f} ms)")
        return table

    return base_table
