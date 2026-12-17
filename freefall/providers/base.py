"""Provider contract shared by the BYOK OpenAI connector and FakeProvider.

Pure Python stdlib (zero httpx, zero vendor SDKs).
"""

from __future__ import annotations

import http.client
import math
import re
import time
import urllib.error
from dataclasses import dataclass, field
from typing import AsyncIterator, Protocol, Sequence, runtime_checkable

from ..types import Frame, Message, ToolSpec

__all__ = [
    "Frame",
    "Message",
    "ToolSpec",
    "Provider",
    "StreamTiming",
    "ProviderError",
    "Delta",
    "parse_retry_after",
    "blip_delay",
    "next_step",
    "unreadable_reply",
]


class Delta(str):
    """Text delta tagged with character offset and attempt number."""

    offset: int
    attempt: int

    def __new__(cls, text: str, offset: int, attempt: int = 0) -> Delta:
        d = super().__new__(cls, text)
        d.offset = offset
        d.attempt = attempt
        return d


class ProviderError(RuntimeError):
    """Raised for HTTP or protocol errors; configured keys and tokens are redacted."""

    def __init__(self, *args: object, status: int | None = None, retry_after: float | None = None) -> None:
        from ..redact import redact

        super().__init__(*(redact(a) if isinstance(a, str) else a for a in args))
        self.status = status
        self.retry_after = retry_after


BLIP_STATUS = frozenset({429, 500, 502, 503, 504})
BLIP_WAIT_S = 1.0
BLIP_MAX_WAIT_S = 5.0
_HTTP_STATUS = re.compile(r"\bHTTP (\d{3})\b")


def parse_retry_after(value: str | None) -> float | None:
    try:
        s = float((value or "").strip())
    except ValueError:
        return None
    return s if s >= 0 and math.isfinite(s) else None


def _chain(exc: BaseException):
    seen: set[int] = set()
    e: BaseException | None = exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        yield e
        e = e.__cause__ or e.__context__


def _status(e: BaseException) -> int | None:
    status = getattr(e, "status", None) if isinstance(e, ProviderError) else None
    if status is None and isinstance(e, ProviderError):
        m = _HTTP_STATUS.search(str(e))
        status = int(m.group(1)) if m else None
    return status


def _network(e: BaseException) -> bool:
    return isinstance(
        e,
        (
            TimeoutError,
            OSError,
            urllib.error.URLError,
            http.client.HTTPException,
        ),
    )


def blip_delay(exc: BaseException) -> float | None:
    """Seconds to wait before retrying a transient server/network blip, or None."""
    for e in _chain(exc):
        if _status(e) in BLIP_STATUS:
            wait = getattr(e, "retry_after", None)
            return min(BLIP_MAX_WAIT_S, wait) if wait is not None else BLIP_WAIT_S
        if _network(e):
            return BLIP_WAIT_S
    return None


def next_step(exc: BaseException) -> str | None:
    """Actionable hint for a failed model call."""
    for e in _chain(exc):
        status = _status(e)
        if status in (401, 403):
            return "Check your API key (FREEFALL_API_KEY or config) and endpoint permissions."
        if status == 429:
            return "Rate limited: wait a moment or switch models."
        if status in BLIP_STATUS:
            return "Your AI server returned a temporary error; retry in a moment."
        if _network(e):
            return "Check your base_url, network connection, or proxy settings."
    return None


def unreadable_reply(exc: BaseException) -> bool:
    """True when the server aborted because its own output parser failed."""
    if not isinstance(exc, ProviderError):
        return False
    text = str(exc).lower()
    return "xml syntax error" in text or "tool call parsing failed" in text


@dataclass
class StreamTiming:
    """Wall-clock marks (time.monotonic seconds) for one streamed request."""

    request_start: float = field(default_factory=time.monotonic)
    headers_at: float | None = None
    first_token_at: float | None = None
    done_at: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    truncated: bool = False

    def mark_headers(self) -> None:
        if self.headers_at is None:
            self.headers_at = time.monotonic()

    def mark_token(self) -> None:
        if self.first_token_at is None:
            self.first_token_at = time.monotonic()

    def mark_done(self) -> None:
        self.done_at = time.monotonic()


@runtime_checkable
class Provider(Protocol):
    name: str
    supports_images: bool
    supports_audio_in: bool

    def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]: ...
