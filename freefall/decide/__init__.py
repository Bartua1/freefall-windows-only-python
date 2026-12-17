"""Decision backend factory: local (offline), structured (BYOK OpenAI), fake."""

from __future__ import annotations

from ..config import Config, split_spec
from .base import Answer, Decider, MalformedDecision, Question
from .fake import FakeDecider
from .local import LocalDecider
from .structured import StructuredDecider

__all__ = [
    "Answer",
    "Decider",
    "MalformedDecision",
    "Question",
    "LocalDecider",
    "StructuredDecider",
    "FakeDecider",
    "get_decider",
]


def get_decider(spec: str | None, config: Config) -> Decider:
    raw = (spec if spec is not None else config.decider).strip() or "local"
    vendor, rest = split_spec(raw)
    key = vendor or raw.lower()
    if key in ("local", "heuristic", "none"):
        return LocalDecider()
    if key == "fake":
        from .fake import create

        return create(rest, config)
    if key == "structured":
        from .structured import create

        return create(rest, config)
    raise ValueError(f"Unknown decider {raw!r}; use 'local', 'structured', 'structured:<model>', or 'fake'")
