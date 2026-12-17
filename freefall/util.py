"""Pure stdlib utility helpers: JSONC parsing, deep merge, and Windows/POSIX paths."""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any


def strip_jsonc_comments(text: str) -> str:
    """Strip // line comments, /* block comments */, and trailing commas from JSONC."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    escaped = False

    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in ("\n", "\r"):
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1

    cleaned = "".join(out)
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    return cleaned


def parse_jsonc(text: str) -> Any:
    """Parse JSON with // or /* */ comments and trailing commas."""
    return json.loads(strip_jsonc_comments(text))


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge two dictionaries without mutating inputs."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def get_project_root() -> Path:
    """Return the root folder of this freefall-python checkout or installed repo."""
    return Path(__file__).resolve().parent.parent


def get_default_models_dir(cwd: str | Path | None = None) -> Path:
    """Resolve the default local Faster-Whisper models folder (`<project>/models`).

    Checks `<cwd>/models` first when running from a workspace that contains it,
    otherwise uses `<package_parent>/models`.
    """
    if cwd is not None:
        candidate = Path(cwd).resolve() / "models"
        if candidate.is_dir():
            return candidate
    cwd_models = Path.cwd().resolve() / "models"
    if cwd_models.is_dir():
        return cwd_models
    return get_project_root() / "models"


def get_config_dir() -> Path:
    """Return the user config directory (respects FREEFALL_CONFIG_DIR)."""
    override = os.environ.get("FREEFALL_CONFIG_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "freefall"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "freefall"


def get_data_dir() -> Path:
    """Return the local user data directory (respects FREEFALL_DATA_DIR)."""
    override = os.environ.get("FREEFALL_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "freefall"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "freefall"
