"""Platform resolution for Freefall Windows Edition."""

from __future__ import annotations

PLATFORMS = ("windows", "macos", "linux")
PLATFORM_NAMES = {"windows": "Windows", "macos": "macOS", "linux": "Linux"}


def local_platform() -> str:
    """Default platform for this Windows-first migration."""
    return "windows"


def resolve_platform(platform: str | None) -> str:
    if platform is None:
        return local_platform()
    if platform not in PLATFORMS:
        raise ValueError(f"unknown platform {platform!r}")
    return platform
