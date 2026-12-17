"""Shared value types used across providers, deciders, capture, and the brain.

Kept dependency-free so every module can import it.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class Message:
    """One chat message. `content` is plain text; images travel separately."""

    role: Literal["system", "user", "assistant"]
    content: str


@dataclass
class DisplayGeometry:
    """Where a captured display sits in global virtual-screen space.

    The primary display starts at (0, 0) and Y grows downward. Geometry is in
    physical pixels on Windows (scale 1).
    """

    display_id: int
    x: float
    y: float
    width_pt: float
    height_pt: float
    scale: float = 1.0
    is_main: bool = True
    name: str = ""
    hardware_id: str = ""
    brand: str = ""
    model: str = ""
    device_name: str = ""

    def short_label(self) -> str:
        """Human-friendly monitor label for pickers, logs, and border badges."""
        suffix = " [Primary]" if self.is_main else ""
        if self.name:
            return f"Screen {self.display_id}: {self.name}{suffix}"
        return f"Screen {self.display_id} ({int(self.width_pt)}x{int(self.height_pt)}){suffix}"


@dataclass
class Frame:
    """One captured, downscaled, JPEG-encoded screen frame."""

    jpeg: bytes
    width: int  # screenshot pixel space the model sees (<= 1280 long edge)
    height: int
    t: float  # session clock seconds at capture
    seq: int = 0
    display: DisplayGeometry | None = None
    changed: bool = True  # passed the change gate
    diff: float = 0.0  # change score vs previous kept frame (0..255)
    label: str = ""  # e.g. "screen 1 of 2 (cursor here)"
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def mime(self) -> str:
        return "image/jpeg"

    def b64(self) -> str:
        return base64.b64encode(self.jpeg).decode("ascii")

    def data_url(self) -> str:
        return f"data:image/jpeg;base64,{self.b64()}"


@dataclass
class ToolSpec:
    """Optional function/tool description."""

    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=dict)
