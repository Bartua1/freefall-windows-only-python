"""Strict outbound egress allowlist & zero-leakage URL policy.

Data (screen frames, transcripts, prompts) may ONLY leave the PC to the exact
origin(s) (scheme, host, port) configured by the user in their Config.
Any attempt to reach an unconfigured host or follow a redirect is blocked before
any socket is opened.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from ..config import Config, check_base_url, is_loopback_host, split_spec

OFFLINE_DECIDERS = frozenset({"local", "heuristic", "none", "fake"})
OFFLINE_PROVIDERS = frozenset({"fake"})
OFFLINE_STT = frozenset({"faster-whisper", "off", "fake"})


class EgressBlockedError(PermissionError):
    """Raised when an outbound request targets an unconfigured host or forbidden redirect."""


def origin_of(url: str) -> tuple[str, str, int]:
    """Return canonical (scheme, lower_host, port) for an http(s) URL."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").strip("[]").lower().rstrip(".")
    if scheme not in ("http", "https") or not host:
        raise EgressBlockedError(f"blocked non-HTTP(S) URL: {url!r}")
    port = parts.port
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def allowed_origins(cfg: Config) -> set[tuple[str, str, int]]:
    """Every outbound origin explicitly configured by the user."""
    origins: set[tuple[str, str, int]] = set()
    urls: list[tuple[str, bool]] = []
    if cfg.base_url:
        urls.append((cfg.base_url, cfg.allow_cleartext_http))
    if cfg.decider_base_url:
        urls.append((cfg.decider_base_url, cfg.allow_cleartext_http))
    for pcfg in cfg.providers.values():
        if isinstance(pcfg, dict):
            u = pcfg.get("base_url") or pcfg.get("url")
            if isinstance(u, str) and u.strip():
                urls.append((u.strip(), bool(pcfg.get("allow_cleartext_http", cfg.allow_cleartext_http))))
    for raw_url, allow_http in urls:
        try:
            normalized = check_base_url("egress", raw_url, allow_cleartext_http=allow_http)
        except Exception:
            continue
        if normalized:
            origins.add(origin_of(normalized))
    return origins


def assert_allowed_url(
    url: str,
    allowed: set[tuple[str, str, int]] | None,
    *,
    allow_cleartext_http: bool = False,
) -> tuple[str, str, int]:
    """Verify `url` is a valid http(s) endpoint belonging to `allowed` origins."""
    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise EgressBlockedError("URL must not contain embedded credentials")
    origin = origin_of(url)
    scheme, host, _ = origin
    if scheme == "http" and not is_loopback_host(host) and not allow_cleartext_http:
        raise EgressBlockedError(
            f"blocked cleartext http:// request to non-loopback host {host!r}; use https:// or opt in explicitly"
        )
    if allowed is not None and origin not in allowed:
        raise EgressBlockedError(
            f"blocked outbound request to unconfigured origin {scheme}://{host}:{origin[2]} "
            "(only user-configured AI server URLs are permitted)"
        )
    return origin


def is_local(kind: str, spec: str, cfg: Config) -> bool:
    """True when `spec` keeps everything on this computer."""
    vendor, rest = split_spec(spec)
    if kind == "decider":
        if vendor in OFFLINE_DECIDERS or (not vendor and spec.strip().lower() in OFFLINE_DECIDERS):
            return True
        if vendor == "structured":
            return False if not rest else is_local("provider", rest, cfg)
        return False
    if vendor in OFFLINE_PROVIDERS or spec.strip().lower() in OFFLINE_PROVIDERS:
        return True
    from ..config import resolve_endpoint

    try:
        ep = resolve_endpoint(cfg, spec)
    except Exception:
        return False
    if not ep["base_url"]:
        return False
    return is_loopback_host(urlsplit(ep["base_url"]).hostname)


def stt_is_local(spec: str, cfg: Config) -> bool:
    """True when STT keeps voice strictly on this computer."""
    vendor, _ = split_spec(spec)
    name = vendor or (spec or "").strip().lower()
    return name in OFFLINE_STT or name in ("faster_whisper", "whisper")
