"""Display enumeration, EDID metadata lookup, and cursor position via Win32 ctypes (import-safe on POSIX)."""

from __future__ import annotations

import ctypes
import re
import sys

from .._win32 import ensure_dpi_aware
from ..types import DisplayGeometry

MONITORINFOF_PRIMARY = 1

# Standard PNP 3-letter manufacturer codes to human-readable brand names
PNP_BRAND_MAP: dict[str, str] = {
    "AAC": "Acer",
    "ACR": "Acer",
    "ACI": "ASUS",
    "AUS": "ASUS",
    "AOC": "AOC",
    "APP": "Apple",
    "AUO": "Internal Display",
    "BOE": "Internal Display",
    "BNQ": "BenQ",
    "CMN": "Internal Display",
    "DEL": "Dell",
    "EIZ": "EIZO",
    "ENC": "EIZO",
    "FUS": "Fujitsu",
    "GSM": "LG",
    "LGD": "LG",
    "HIQ": "Hyundai",
    "HPN": "HP",
    "HWP": "HP",
    "IVM": "Iiyama",
    "LEN": "Lenovo",
    "MEI": "Panasonic",
    "MSI": "MSI",
    "NEC": "NEC",
    "PHL": "Philips",
    "SAM": "Samsung",
    "SDC": "Samsung",
    "SEC": "Samsung",
    "SHP": "Sharp",
    "SNY": "Sony",
    "TOS": "Toshiba",
    "VIZ": "Vizio",
    "VSC": "ViewSonic",
}


def _slugify_id(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug or "display"


def _display_number(device: str, fallback: int) -> int:
    """'\\\\.\\DISPLAY2' -> 2 (stable per monitor), else the enumeration index."""
    match = re.search(r"(\d+)$", device or "")
    return int(match.group(1)) if match else fallback


def _require_windows() -> None:
    if sys.platform != "win32":
        raise RuntimeError("Win32 display enumeration is only available on Windows")


def _parse_edid_info(edid_bytes: bytes) -> dict[str, str]:
    """Parse a raw 128+ byte VESA EDID block for pnp_id, brand, model, and serial."""
    info = {"pnp_id": "", "brand": "", "model": "", "serial": ""}
    if not edid_bytes or len(edid_bytes) < 128:
        return info

    try:
        word = (edid_bytes[8] << 8) | edid_bytes[9]
        c1 = chr(((word >> 10) & 0x1F) + ord("A") - 1)
        c2 = chr(((word >> 5) & 0x1F) + ord("A") - 1)
        c3 = chr((word & 0x1F) + ord("A") - 1)
        pnp_id = f"{c1}{c2}{c3}"
        if pnp_id.isalpha():
            info["pnp_id"] = pnp_id
            info["brand"] = PNP_BRAND_MAP.get(pnp_id, pnp_id)

        num_serial = int.from_bytes(edid_bytes[12:16], byteorder="little", signed=False)
        if num_serial > 0:
            info["serial"] = f"{num_serial:X}"

        for offset in (54, 72, 90, 108):
            block = edid_bytes[offset : offset + 18]
            if len(block) < 18:
                continue
            if block[0] == 0 and block[1] == 0 and block[2] == 0:
                desc_type = block[3]
                raw_text = block[5:18].decode("latin1", errors="ignore").split("\n")[0].strip()
                raw_text = "".join(ch for ch in raw_text if 32 <= ord(ch) <= 126).strip()
                if desc_type == 0xFC and raw_text:
                    info["model"] = raw_text
                elif desc_type == 0xFF and raw_text:
                    info["serial"] = raw_text
    except Exception:
        pass

    return info


def _lookup_edid_from_windows_registry(hardware_id: str, instance_hint: str = "") -> dict[str, str]:
    """Read monitor EDID from HKLM\\SYSTEM\\CurrentControlSet\\Enum\\DISPLAY via stdlib winreg."""
    if sys.platform != "win32" or not hardware_id:
        return {}
    try:
        import winreg

        base_path = f"SYSTEM\\CurrentControlSet\\Enum\\DISPLAY\\{hardware_id}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base_path) as hw_key:
            num_subkeys, _, _ = winreg.QueryInfoKey(hw_key)
            subkeys = [winreg.EnumKey(hw_key, i) for i in range(num_subkeys)]
            if instance_hint:
                subkeys.sort(key=lambda k: (0 if instance_hint.lower() in k.lower() else 1, k))
            for sub in subkeys:
                try:
                    param_path = f"{base_path}\\{sub}\\Device Parameters"
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, param_path) as param_key:
                        edid_data, _ = winreg.QueryValueEx(param_key, "EDID")
                        if isinstance(edid_data, (bytes, bytearray)) and len(edid_data) >= 128:
                            parsed = _parse_edid_info(bytes(edid_data))
                            if parsed.get("model") or parsed.get("brand"):
                                return parsed
                except OSError:
                    continue
    except Exception:
        pass
    return {}


def _get_windows_display_device_info(gdi_device_name: str) -> dict[str, str]:
    """Query EnumDisplayDevicesW + Registry EDID for brand, model, and serial."""
    info = {"brand": "", "model": "", "serial": ""}
    if sys.platform != "win32" or not gdi_device_name:
        return info

    from ctypes import wintypes

    class _DISPLAY_DEVICEW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("DeviceName", wintypes.WCHAR * 32),
            ("DeviceString", wintypes.WCHAR * 128),
            ("StateFlags", wintypes.DWORD),
            ("DeviceID", wintypes.WCHAR * 128),
            ("DeviceKey", wintypes.WCHAR * 128),
        ]

    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.EnumDisplayDevicesW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(_DISPLAY_DEVICEW),
            wintypes.DWORD,
        ]
        user32.EnumDisplayDevicesW.restype = wintypes.BOOL

        dd = _DISPLAY_DEVICEW()
        dd.cb = ctypes.sizeof(_DISPLAY_DEVICEW)
        if not user32.EnumDisplayDevicesW(gdi_device_name, 0, ctypes.byref(dd), 0):
            return info

        friendly = (dd.DeviceString or "").strip()
        device_id = (dd.DeviceID or "").strip()

        dd_iface = _DISPLAY_DEVICEW()
        dd_iface.cb = ctypes.sizeof(_DISPLAY_DEVICEW)
        iface_id = ""
        if user32.EnumDisplayDevicesW(gdi_device_name, 0, ctypes.byref(dd_iface), 1):
            iface_id = (dd_iface.DeviceID or "").strip()

        hw_code = ""
        instance_hint = ""
        parts = device_id.split("\\")
        if len(parts) >= 2 and parts[1]:
            hw_code = parts[1].strip()
        if len(parts) >= 3 and parts[2]:
            instance_hint = parts[2].strip()

        if not hw_code and iface_id:
            m_hw = re.search(r"#DISPLAY#([^#]+)#([^#]+)#", iface_id, re.IGNORECASE)
            if m_hw:
                hw_code = m_hw.group(1)
                instance_hint = m_hw.group(2)

        edid = _lookup_edid_from_windows_registry(hw_code, instance_hint)
        brand = edid.get("brand", "")
        model = edid.get("model", "")
        serial = edid.get("serial", "") or hw_code

        if not brand and len(hw_code) >= 3:
            prefix = hw_code[:3].upper()
            brand = PNP_BRAND_MAP.get(prefix, prefix if prefix.isalpha() else "")

        generic_strings = {
            "generic pnp monitor",
            "generic non-pnp monitor",
            "monitor pnp genérico",
            "monitor pnp generico",
            "default monitor",
        }
        if not model and friendly and friendly.lower() not in generic_strings:
            model = friendly

        if not model and hw_code:
            model = f"{brand} {hw_code[3:]}" if brand else hw_code

        info["brand"] = brand
        info["model"] = model
        info["serial"] = serial
    except Exception:
        pass

    return info


def list_displays() -> list[DisplayGeometry]:
    """Enumerate all active Windows monitors with EDID metadata in physical virtual-screen coordinates."""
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

    raw: list[dict[str, object]] = []

    def collect(hmonitor, _hdc, _rect, _lparam):
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            return True
        rect = info.rcMonitor
        sz_device = (info.szDevice or "").strip()
        dev_info = _get_windows_display_device_info(sz_device)
        raw.append(
            {
                "display_id": _display_number(sz_device, len(raw) + 1),
                "x": float(rect.left),
                "y": float(rect.top),
                "width_pt": float(rect.right - rect.left),
                "height_pt": float(rect.bottom - rect.top),
                "is_main": bool(info.dwFlags & MONITORINFOF_PRIMARY),
                "device_name": sz_device,
                "brand": dev_info.get("brand", ""),
                "model": dev_info.get("model", ""),
                "serial": dev_info.get("serial", ""),
            }
        )
        return True

    callback = _MONITORENUMPROC(collect)
    if not user32.EnumDisplayMonitors(None, None, callback, 0):
        raise OSError(ctypes.get_last_error(), "EnumDisplayMonitors failed")

    raw.sort(key=lambda d: (not bool(d["is_main"]), float(d["x"]), float(d["y"])))

    base_labels: list[str] = []
    for idx, rm in enumerate(raw, 1):
        brand = str(rm["brand"] or "")
        model = str(rm["model"] or "")
        if model and brand and brand.lower() not in model.lower() and "internal" not in brand.lower():
            base = f"{brand} {model}"
        elif model:
            base = model
        elif brand:
            base = f"{brand} Display"
        else:
            base = f"Display {rm['display_id'] or idx}"
        base_labels.append(base)

    label_counts: dict[str, int] = {}
    for b in base_labels:
        label_counts[b] = label_counts.get(b, 0) + 1

    seen_labels: dict[str, int] = {}
    seen_ids: dict[str, int] = {}
    found: list[DisplayGeometry] = []
    for rm, base in zip(raw, base_labels):
        occ = seen_labels.get(base, 0) + 1
        seen_labels[base] = occ
        display_title = f"{base} #{occ}" if label_counts.get(base, 1) > 1 else base
        w_int = int(float(rm["width_pt"]))
        h_int = int(float(rm["height_pt"]))
        serial = str(rm["serial"] or "")
        raw_id = _slugify_id(f"{base}-{serial}" if serial else f"{base}-{rm['device_name'] or rm['display_id']}")
        id_occ = seen_ids.get(raw_id, 0) + 1
        seen_ids[raw_id] = id_occ
        final_id = f"{raw_id}-{id_occ}" if id_occ > 1 else raw_id

        found.append(
            DisplayGeometry(
                display_id=int(rm["display_id"]),
                x=float(rm["x"]),
                y=float(rm["y"]),
                width_pt=float(rm["width_pt"]),
                height_pt=float(rm["height_pt"]),
                scale=1.0,
                is_main=bool(rm["is_main"]),
                name=f"{display_title} ({w_int}x{h_int})",
                hardware_id=final_id,
                brand=str(rm["brand"] or "Display"),
                model=display_title,
                device_name=str(rm["device_name"] or ""),
            )
        )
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


def resolve_display(
    displays: list[DisplayGeometry],
    display_id: int = 0,
    display_uid: str = "",
    cursor_pos: tuple[float, float] | None = None,
) -> DisplayGeometry:
    """Resolve one DisplayGeometry from a list by hardware UID, 1-based display ID, or cursor position."""
    if not displays:
        raise RuntimeError("No displays detected")

    uid_q = (display_uid or "").strip().lower()
    if uid_q:
        # Exact match on hardware_id, name, model, or device_name
        for d in displays:
            if uid_q in {
                (d.hardware_id or "").lower(),
                (d.name or "").lower(),
                (d.model or "").lower(),
                (d.device_name or "").lower(),
            }:
                return d
        # Substring match fallback (if display_id isn't explicitly overriding)
        for d in displays:
            if (
                uid_q in (d.hardware_id or "").lower()
                or uid_q in (d.name or "").lower()
                or uid_q in (d.model or "").lower()
            ):
                return d

    if display_id > 0:
        for d in displays:
            if d.display_id == display_id:
                return d
        if 1 <= display_id <= len(displays):
            return displays[display_id - 1]
        raise RuntimeError(f"Display {display_id} not found")

    if cursor_pos is not None:
        cx, cy = cursor_pos
        for d in displays:
            if d.x <= cx < d.x + d.width_pt and d.y <= cy < d.y + d.height_pt:
                return d

    return displays[0]


def pick_display(display_id: int = 0, display_uid: str = "") -> DisplayGeometry:
    """Pick the requested display (hardware UID, 1-based ID, or 0 for the display under the cursor)."""
    displays = list_displays()
    if not displays:
        raise RuntimeError("No displays detected")
    cur: tuple[float, float] | None = None
    if display_id == 0 and not (display_uid or "").strip():
        try:
            cur = cursor_position()
        except Exception:
            cur = None
    return resolve_display(displays, display_id=display_id, display_uid=display_uid, cursor_pos=cur)


def fake_displays() -> list[DisplayGeometry]:
    """Synthetic dual-monitor layout for `--fake` mode and non-Windows testing."""
    return [
        DisplayGeometry(
            1,
            0.0,
            0.0,
            1280.0,
            720.0,
            1.0,
            True,
            name="Primary Display (1280x720)",
            hardware_id="fake-primary-1",
            brand="Virtual",
            model="Primary Display",
            device_name="\\\\.\\DISPLAY1",
        ),
        DisplayGeometry(
            2,
            1280.0,
            0.0,
            1280.0,
            720.0,
            1.0,
            False,
            name="Secondary Display (1280x720)",
            hardware_id="fake-secondary-2",
            brand="Virtual",
            model="Secondary Display",
            device_name="\\\\.\\DISPLAY2",
        ),
    ]
