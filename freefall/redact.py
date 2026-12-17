"""Scrub credentials from text before it is shown or logged.

Provider gateways sometimes echo the request back in an error: the key in a
`?key=` query, an `Authorization: Bearer ...` header, a proxy password, or the
raw key in a message. `redact` replaces every configured secret and common token
shape with `[redacted]`. Pure stdlib (no httpx).
"""

from __future__ import annotations

import os
import re
import urllib.request
from urllib.parse import unquote, urlsplit

MARK = "[redacted]"

_extra_envs: set[str] = set()
_extra_secrets: set[str] = set()
_SECRET_SUFFIXES = ("_API_KEY", "_KEY", "_TOKEN", "_SECRET")
_MIN_SECRET_LEN = 8

_AUTH_SCHEMES = (
    r"(?:Token|ApiKey|API-Key|OAuth|Digest|Negotiate|Hawk|Mutual|HOBA"
    r"|MAC|HMAC|AWS4-HMAC-SHA256|SCRAM-SHA-[0-9]+)"
)
MAX_SCAN = 64 * 1024
_TOKEN = re.compile(r"\S+")


def _scrub_url_credentials(match: re.Match[str]) -> str:
    """Scrub user:password@ in a URL, keeping scheme and host:port readable."""
    token = match.group(0)
    start = token.find("://")
    if start < 0:
        return token
    at = token.rfind("@")
    if at < start + 3:
        return token
    return token[:start] + "://" + MARK + token[at:]


_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=\-]{6,}", re.I), r"\1 " + MARK),
    (re.compile(r"(authorization\"?\s*[:=]\s*\"?" + _AUTH_SCHEMES + r"\s+)[^\s\"',;&}]{6,}", re.I), r"\1" + MARK),
    (
        re.compile(
            r"(authorization\"?\s*[:=]\s*\"?)"
            r"(?!\s*(?:(?:Bearer|Basic)|" + _AUTH_SCHEMES + r")\b)[^\r\n\"']+",
            re.I,
        ),
        r"\1" + MARK,
    ),
    (
        re.compile(
            r"([?&;](?:key|api[_-]?key|apikey|access[_-]?token|token|secret|sig|signature"
            r"|x-amz-signature|x-amz-security-token|x-amz-credential|x-goog-signature|x-goog-credential)=)"
            r"[^&\s\"'<>]+",
            re.I,
        ),
        r"\1" + MARK,
    ),
    (
        re.compile(
            r"((?:x-goog-api-key|x-api-key|api[_-]?key|access[_-]?token|authorization)\"?\s*[:=]\s*\"?)"
            r"(?!Bearer\b|Basic\b|" + _AUTH_SCHEMES + r"\b)[^\s\"',;&}]{6,}",
            re.I,
        ),
        r"\1" + MARK,
    ),
    (
        re.compile(
            r"(\b(?:signature|accountkey|sharedaccesskey|sharedaccesssignature)\"?\s*=\s*\"?)[^\s\"',;&}]{6,}",
            re.I,
        ),
        r"\1" + MARK,
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), MARK),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{8,}"), MARK),
    (re.compile(r"\bvck_[A-Za-z0-9_\-]{16,}"), MARK),
    (re.compile(r"\boc_sk_[A-Za-z0-9_\-]{8,}"), MARK),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"), MARK),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"), MARK),
]


def remember_env(name: str) -> None:
    """Treat env var `name` as holding a secret from now on."""
    if name:
        _extra_envs.add(name)


def remember_secret(value: str | None) -> None:
    """Treat a literal secret string (e.g. an inline config API key or proxy password) as sensitive."""
    if value and len(value) >= _MIN_SECRET_LEN:
        _extra_secrets.add(value)


def _secret_env_names() -> set[str]:
    names = {
        "FREEFALL_API_KEY",
        "FREEFALL_DECIDER_API_KEY",
        "OPENAI_API_KEY",
        "API_KEY",
        *_extra_envs,
    }
    names |= {k for k in os.environ if k.upper().endswith(_SECRET_SUFFIXES)}
    return names


def configured_secrets() -> list[str]:
    """Values of every configured secret env var and remembered literal secret, longest first."""
    values = {os.environ.get(n, "") for n in _secret_env_names()} | set(_extra_secrets)
    return sorted((v for v in values if len(v) >= _MIN_SECRET_LEN), key=len, reverse=True)


def proxy_passwords(extra_proxies: dict[str, str] | None = None) -> list[str]:
    """Passwords in proxy URLs (from process env, system settings, and explicit proxy map)."""
    try:
        proxies = dict(urllib.request.getproxies())
    except Exception:
        proxies = {}
    if extra_proxies:
        proxies.update(extra_proxies)
    out: set[str] = set()
    for url in proxies.values():
        if not isinstance(url, str) or not url:
            continue
        try:
            password = urlsplit(url if "://" in url else f"//{url}").password
        except ValueError:
            continue
        if password:
            out |= {password, unquote(password)}
    return sorted(out)


def redact(text: str, extra: tuple[str, ...] | list[str] = ()) -> str:
    """`text` with configured keys, proxy passwords, `extra` values, URL credentials and token shapes scrubbed."""
    if not text:
        return text
    text = text[:MAX_SCAN]
    candidates = (*proxy_passwords(), *extra)
    values = sorted(
        {*configured_secrets(), *(v for v in candidates if v and len(v) >= _MIN_SECRET_LEN)},
        key=len,
        reverse=True,
    )
    for value in values:
        if value in text:
            text = text.replace(value, MARK)
    if "://" in text:
        text = _TOKEN.sub(_scrub_url_credentials, text)
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


_KEYISH_RUN = re.compile(r"(?<![A-Za-z0-9_\-*+/=])[A-Za-z0-9_\-*+/=]{12,}(?![A-Za-z0-9_\-*+/=])")
_LONG_PIECE = 16
_BASE64_MIN = 20
_SUPPORT_ID = re.compile(r"(?:req_|gen-)[A-Za-z0-9]", re.I)
_ID_LABEL = re.compile(
    r"\b(?:request[\s_-]?id|cf[\s_-]?ray|trace[\s_-]?id|trace|correlation[\s_-]?id)"
    r"[\"']?\s*(?:[:=]|is)?\s*[\"'`(]?\s*$",
    re.I,
)


def _looks_random(piece: str) -> bool:
    if len(piece) < _LONG_PIECE:
        return False
    digits = sum(c.isdigit() for c in piece)
    letters = sum(c.isalpha() for c in piece)
    return digits >= 2 and letters >= 2 and len(set(piece)) >= 10


def _looks_base64(run: str) -> bool:
    compact = "".join(c for c in run if c.isalnum())
    if len(compact) < _BASE64_MIN or not _looks_random(compact):
        return False
    kinds = ["d" if c.isdigit() else "u" if c.isupper() else "l" for c in compact]
    switches = sum(a != b for a, b in zip(kinds, kinds[1:]))
    return switches >= 0.3 * len(compact)


def _is_support_id(match: re.Match[str]) -> bool:
    run = match.group(0)
    if _SUPPORT_ID.match(run):
        return True
    before = match.string[max(0, match.start() - 40) : match.start()]
    return bool(_ID_LABEL.search(before))


def _scrub_keyish(match: re.Match[str]) -> str:
    run = match.group(0)
    if _is_support_id(match):
        return run
    if "****" in run and re.search(r"[A-Za-z0-9]", run):
        return MARK
    if any(_looks_random(p) for p in re.split(r"[-_*+/=]", run)):
        return MARK
    if any(c in run for c in "+/=") and _looks_base64(run):
        return MARK
    return run


def scrub_long_tokens(text: str) -> str:
    """Scrub unknown random-looking key tokens while keeping support/request IDs."""
    if not text:
        return text
    return _KEYISH_RUN.sub(_scrub_keyish, text[:MAX_SCAN])


def redact_provider_text(text: str, extra: tuple[str, ...] | list[str] = ()) -> str:
    """`redact`, then `scrub_long_tokens`: for a provider's error message."""
    return scrub_long_tokens(redact(text, extra))


_URL = re.compile(r"\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s'\"<>]+")


def _url_end(url: str) -> int:
    end = len(url)
    host_start = url.find("://") + 3
    host_end = min((j for j in (url.find(c, host_start) for c in "/?#") if j >= 0), default=end)
    paren = min((j for j in (url.find(c, host_start, host_end) for c in "()") if j >= 0), default=-1)
    if paren >= 0:
        end = paren
    open_at: list[int] = []
    for i, ch in enumerate(url[:end]):
        if ch == "(":
            open_at.append(i)
        elif ch == ")":
            if open_at:
                open_at.pop()
            else:
                end = i
                break
    if open_at and open_at[0] < end:
        end = open_at[0]
    while end and url[end - 1] in ".,;:!?":
        end -= 1
    return end


def _url_origin(match: re.Match[str]) -> str:
    whole = match.group(0)
    end = _url_end(whole)
    url, tail = whole[:end], whole[end:]
    if tail:
        tail = _URL.sub(_url_origin, tail) if "://" in tail else tail
    scheme_end = url.find("://")
    at = url.rfind("@")
    if at > scheme_end:
        url = url[: scheme_end + 3] + url[at + 1 :]
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return "[url]" + tail
    if not host:
        return "[url]" + tail
    rest = "/..." if parts.path.strip("/") or parts.query or parts.fragment else ""
    return f"{parts.scheme}://{host}{f':{port}' if port else ''}{rest}{tail}"


def error_text(exc: BaseException, limit: int = 300) -> str:
    """One safe line describing `exc`, with secrets scrubbed and URLs trimmed to origin."""
    name = type(exc).__name__
    detail = str(exc).strip()
    if name == "JSONDecodeError":
        detail = f"the reply was not valid JSON ({detail})"
    url = getattr(exc, "url", None) or getattr(getattr(exc, "request", None), "url", None)
    host: str | None = None
    if isinstance(url, str) and url:
        try:
            host = urlsplit(url).hostname
        except ValueError:
            host = None
    elif url is not None:
        host = getattr(url, "host", None)
    text = detail if name == "ProviderError" and detail else f"{name}: {detail}" if detail else name
    if host and host not in detail:
        text += f" ({host})"
    text = _URL.sub(_url_origin, redact(text))
    return " ".join(text.split())[:limit]
