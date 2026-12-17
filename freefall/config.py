"""Configuration loading, BYOK OpenAI endpoint resolution, proxy settings, and paths.

Supports JSON / JSONC (`freefall.json`, `freefall.jsonc`) and TOML (`freefall.toml`),
environment variables (`FREEFALL_*`, `OPENAI_*`, `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`),
and CLI overrides. Zero hardcoded cloud AI or telemetry endpoints.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import sys
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .redact import remember_env, remember_secret
from .types import DisplayGeometry
from .util import deep_merge, get_config_dir, get_data_dir, get_default_models_dir, parse_jsonc

MAX_CONFIG_BYTES = 1024 * 1024
JSON_CONFIG_FILENAMES = ("freefall.json", "freefall.jsonc")
TOML_CONFIG_FILENAMES = ("freefall.toml", "config.toml")

DEFAULT_MAX_TURNS = 6
DRIVE_MAX_TURNS = 10


class ConfigError(ValueError):
    """A config file could not be opened or parsed, or has invalid values."""


def is_loopback_host(host: str | None) -> bool:
    """True for localhost or a loopback IP (127.0.0.0/8, ::1, ::ffff:127.0.0.1)."""
    if not host:
        return False
    name = host.strip("[]").lower().rstrip(".")
    if name == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def check_base_url(label: str, url: str, *, allow_cleartext_http: bool = False) -> str:
    """Validate an AI server base URL and return it normalized without trailing slash.

    Refuses embedded credentials in the URL and cleartext http:// to non-loopback
    hosts unless explicitly opted in.
    """
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        _ = parts.port
    except ValueError:
        raise ConfigError(f"base URL for {label!r} is not a valid URL") from None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ConfigError(f"base URL for {label!r} must not contain credentials")
    if parts.scheme not in ("http", "https") or not host:
        raise ConfigError(f"base URL for {label!r} must be an http:// or https:// URL")
    cleartext_ok = allow_cleartext_http or os.environ.get("FREEFALL_ALLOW_CLEARTEXT_BASE_URL") == "1"
    if parts.scheme == "http" and not is_loopback_host(host) and not cleartext_ok:
        raise ConfigError(
            f"base URL for {label!r} uses cleartext http:// to {host!r}; use https://, "
            "a local SSH tunnel, or set allow_cleartext_http=true / FREEFALL_ALLOW_CLEARTEXT_BASE_URL=1"
        )
    return raw.rstrip("/")


@dataclass
class Config:
    # BYOK OpenAI-compatible planner endpoint (no hardcoded external URLs)
    model: str = ""  # e.g. "qwen2.5-vl-7b", "profile:model", or "fake:demo"
    base_url: str = ""  # e.g. "https://your-ai-server.example.com/v1" or "http://127.0.0.1:8000/v1"
    api_key: str = ""  # optional inline key; prefer api_key_env
    api_key_env: str = "FREEFALL_API_KEY"
    providers: dict[str, dict[str, Any]] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    timeout: float = 120.0
    reasoning_effort: str = ""
    allow_cleartext_http: bool = False

    # Proxy & TLS
    proxy: dict[str, Any] = field(
        default_factory=lambda: {
            "http": None,
            "https": None,
            "no_proxy": "127.0.0.1,localhost,::1",
        }
    )
    verify_ssl: bool = True
    ca_bundle: str = ""

    # Decision backend: local offline heuristic by default (zero extra egress)
    decider: str = "local"  # "local" | "structured" | "structured:<profile:model>" | "fake"
    decider_base_url: str = ""
    decider_model: str = ""
    decider_api_key: str = ""
    decider_api_key_env: str = "FREEFALL_DECIDER_API_KEY"

    # Mode
    dry_run: bool = True

    # Capture
    max_edge: int = 1280
    fps: float = 4.0
    jpeg_quality: int = 70
    change_threshold: float = 1.5
    heartbeat_s: float = 2.0
    ring_size: int = 8
    display: int = 0  # 0 = display under cursor, else 1-based monitor index
    display_uid: str = ""  # persistent hardware ID/slug of selected monitor
    highlight_active_screen: bool = True  # highlight screen border while capturing/running
    exclude_bundle_ids: list[str] = field(default_factory=list)

    # Brain
    max_turns: int = 0
    max_seconds: float = 120.0
    max_tokens: int = 600
    frames_per_turn: int = 1
    app_response_timeout_s: float = 1.5
    coordinate_space: str = "auto"  # auto | pixels | norm1000
    ocr_grounding: bool = True  # use local Windows WinRT OCR for #N click grounding when available
    ocr_max_elements: int = 120  # max OCR/UI elements per turn (1..150)

    # Safety
    risk_threshold: float = 0.6
    risk_timeout_s: float = 2.5
    risk_check: str = "mutating"  # mutating | off
    risk_fast_path: bool = True
    confirmations: bool = True
    drive_allowed: bool = True
    allow_open_links: bool = True
    allowed_providers: list[str] = field(default_factory=list)
    allowed_deciders: list[str] = field(default_factory=list)

    # Audio & offline Faster-Whisper (always local in <project>/models/)
    stt: str = "faster-whisper"  # "faster-whisper" | "off" | "fake:<text>"
    models_dir: str = ""  # "" -> <project>/models
    whisper_model: str = "auto"  # "auto" or subfolder name inside models_dir
    whisper_device: str = "cpu"  # "cpu" | "cuda" | "auto"
    whisper_compute_type: str = "int8"  # "int8" | "float16" | "float32"
    whisper_threads: int = 4
    whisper_beam_size: int = 1
    stt_language: str = ""
    partial_every_s: float = 1.0
    stt_early: str = "auto"  # auto | on | off

    # Local storage (zero telemetry; local JSONL recording is OFF by default)
    data_dir: str = ""  # "" -> util.get_data_dir()
    runs_dir: str = "runs"
    record_sessions: bool = False
    app_notes: bool = True

    def resolved_data_dir(self) -> Path:
        if self.data_dir.strip():
            return Path(self.data_dir).expanduser().resolve()
        return get_data_dir()

    def resolved_models_dir(self, cwd: str | Path | None = None) -> Path:
        if self.models_dir.strip():
            return Path(self.models_dir).expanduser().resolve()
        return get_default_models_dir(cwd=cwd)

    def turns_for(self, mode: str) -> int:
        if self.max_turns > 0:
            return self.max_turns
        return DRIVE_MAX_TURNS if mode == "drive" else DEFAULT_MAX_TURNS

    def register_secrets(self) -> None:
        """Ensure inline keys, named env vars, and proxy passwords are scrubbed from all logs."""
        if self.api_key_env:
            remember_env(self.api_key_env)
        if self.decider_api_key_env:
            remember_env(self.decider_api_key_env)
        if self.api_key:
            remember_secret(self.api_key)
        if self.decider_api_key:
            remember_secret(self.decider_api_key)
        for pcfg in self.providers.values():
            if isinstance(pcfg, dict):
                if pcfg.get("api_key_env"):
                    remember_env(str(pcfg["api_key_env"]))
                if pcfg.get("api_key"):
                    remember_secret(str(pcfg["api_key"]))
                if pcfg.get("apiKey"):
                    remember_secret(str(pcfg["apiKey"]))
        for url in (self.proxy.get("http"), self.proxy.get("https")):
            if isinstance(url, str) and url:
                try:
                    pw = urlsplit(url if "://" in url else f"//{url}").password
                    if pw:
                        remember_secret(pw)
                except ValueError:
                    pass

    def public_dict(self) -> dict[str, Any]:
        """Config dictionary safe for printing or logging (secrets redacted)."""
        out: dict[str, Any] = {}
        for f in fields(self):
            val = getattr(self, f.name)
            if f.name in ("api_key", "decider_api_key"):
                out[f.name] = "[set]" if val else ""
            elif f.name == "providers" and isinstance(val, dict):
                clean_p: dict[str, Any] = {}
                for k, v in val.items():
                    if isinstance(v, dict):
                        item = dict(v)
                        if item.get("api_key"):
                            item["api_key"] = "[set]"
                        if item.get("apiKey"):
                            item["apiKey"] = "[set]"
                        clean_p[k] = item
                out[f.name] = clean_p
            elif f.name == "proxy" and isinstance(val, dict):
                from .redact import redact

                clean_proxy = {}
                for pk, pv in val.items():
                    clean_proxy[pk] = redact(pv) if isinstance(pv, str) else pv
                out[f.name] = clean_proxy
            else:
                out[f.name] = val
        return out


def split_spec(spec: str) -> tuple[str, str]:
    """Split 'vendor:model' (or 'vendor/model') into (vendor, model)."""
    s = (spec or "").strip()
    if ":" in s:
        vendor, _, rest = s.partition(":")
        return vendor.strip().lower(), rest.strip()
    if "/" in s:
        vendor, _, rest = s.partition("/")
        # Only treat first segment as a profile prefix if it isn't a vendor/model id
        # unless resolved against cfg.providers later; return raw tuple here.
        return vendor.strip().lower(), rest.strip()
    return "", s


def resolve_endpoint(cfg: Config, model_spec: str | None = None) -> dict[str, Any]:
    """Resolve the active OpenAI-compatible endpoint, model ID, API key, headers, and proxy."""
    spec = (model_spec if model_spec is not None else cfg.model).strip()
    profile_name = ""
    model_id = spec
    if ":" in spec:
        head, _, tail = spec.partition(":")
        head_l = head.strip().lower()
        if head_l == "fake":
            return {
                "profile": "fake",
                "model": tail.strip() or "demo",
                "base_url": "",
                "api_key": "",
                "headers": {},
                "proxies": {},
                "no_proxy": "127.0.0.1,localhost,::1",
                "verify_ssl": True,
                "ca_bundle": "",
                "timeout": cfg.timeout,
                "allow_cleartext_http": True,
            }
        if head_l in ("openai", "openai-compatible", "local", "vllm", "ollama", "lmstudio") and head_l not in cfg.providers:
            profile_name = ""
            model_id = tail.strip()
        elif head.strip() in cfg.providers or head_l in cfg.providers:
            profile_name = head.strip() if head.strip() in cfg.providers else head_l
            model_id = tail.strip()
    elif "/" in spec:
        head, _, tail = spec.partition("/")
        if head.strip() in cfg.providers:
            profile_name = head.strip()
            model_id = tail.strip()

    p_cfg = cfg.providers.get(profile_name, {}) if profile_name else {}
    if not isinstance(p_cfg, dict):
        p_cfg = {}

    raw_base_url = str(p_cfg.get("base_url") or p_cfg.get("url") or cfg.base_url or "").strip()
    allow_http = bool(p_cfg.get("allow_cleartext_http", cfg.allow_cleartext_http))
    base_url = check_base_url(profile_name or "openai", raw_base_url, allow_cleartext_http=allow_http) if raw_base_url else ""

    if not model_id:
        model_id = str(p_cfg.get("model") or "").strip()

    api_key_env = str(p_cfg.get("api_key_env") or cfg.api_key_env or "FREEFALL_API_KEY").strip()
    api_key = (
        str(p_cfg.get("api_key") or p_cfg.get("apiKey") or "").strip()
        or (os.environ.get(api_key_env, "").strip() if api_key_env else "")
        or cfg.api_key.strip()
        or os.environ.get("FREEFALL_API_KEY", "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
    )

    headers: dict[str, str] = {}
    if isinstance(cfg.headers, dict):
        headers.update({str(k): str(v) for k, v in cfg.headers.items()})
    if isinstance(p_cfg.get("headers"), dict):
        headers.update({str(k): str(v) for k, v in p_cfg["headers"].items()})

    proxies = resolve_proxy_map(cfg, p_cfg)
    p_proxy = p_cfg.get("proxy") if isinstance(p_cfg.get("proxy"), dict) else {}
    no_proxy = str(
        p_proxy.get("no_proxy")
        or (cfg.proxy.get("no_proxy") if isinstance(cfg.proxy, dict) else "")
        or os.environ.get("NO_PROXY")
        or os.environ.get("no_proxy")
        or "127.0.0.1,localhost,::1"
    )
    verify_ssl = bool(p_cfg.get("verify_ssl", cfg.verify_ssl))
    ca_bundle = str(p_cfg.get("ca_bundle") or cfg.ca_bundle or "").strip()
    timeout = float(p_cfg.get("timeout") or cfg.timeout or 120.0)

    if api_key:
        remember_secret(api_key)

    return {
        "profile": profile_name or "default",
        "model": model_id,
        "base_url": base_url,
        "api_key": api_key,
        "headers": headers,
        "proxies": proxies,
        "no_proxy": no_proxy,
        "verify_ssl": verify_ssl,
        "ca_bundle": ca_bundle,
        "timeout": timeout,
        "allow_cleartext_http": allow_http,
    }


def resolve_proxy_map(cfg: Config | dict[str, Any] | None = None, profile_cfg: dict[str, Any] | None = None) -> dict[str, str]:
    """Resolve HTTP/HTTPS proxy URLs from environment and config (profile overrides global)."""
    proxies: dict[str, str] = {}
    env_http = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
    env_https = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if env_http:
        proxies["http"] = env_http.strip()
    if env_https:
        proxies["https"] = env_https.strip()

    sources: list[dict[str, Any]] = []
    if isinstance(cfg, Config):
        sources.append({"proxy": cfg.proxy})
    elif isinstance(cfg, dict):
        sources.append(cfg)
    if isinstance(profile_cfg, dict):
        sources.append(profile_cfg)

    for src in sources:
        proxy = src.get("proxy")
        if isinstance(proxy, str) and proxy.strip():
            proxies["http"] = proxy.strip()
            proxies["https"] = proxy.strip()
        elif isinstance(proxy, dict):
            if proxy.get("http"):
                proxies["http"] = str(proxy["http"]).strip()
            if proxy.get("https"):
                proxies["https"] = str(proxy["https"]).strip()
            if proxy.get("url"):
                u = str(proxy["url"]).strip()
                proxies["http"] = u
                proxies["https"] = u
    return proxies


def get_config_paths(directory: str | Path = ".", *, global_config_dir: str | Path | None = None) -> list[Path]:
    """Return ordered list of config files (lowest to highest precedence)."""
    cwd = Path(directory).resolve()
    gdir = Path(global_config_dir).resolve() if global_config_dir else get_config_dir()
    candidates: list[Path] = []
    for name in (*TOML_CONFIG_FILENAMES, *JSON_CONFIG_FILENAMES):
        candidates.append(gdir / name)
    for name in (*TOML_CONFIG_FILENAMES, *JSON_CONFIG_FILENAMES):
        candidates.append(cwd / ".freefall" / name)
    for name in (*TOML_CONFIG_FILENAMES, *JSON_CONFIG_FILENAMES):
        candidates.append(cwd / name)
    env_path = os.environ.get("FREEFALL_CONFIG")
    if env_path:
        candidates.append(Path(env_path).expanduser().resolve())
    return candidates


def _read_config_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        if path.exists():
            raise ConfigError(f"cannot read config {path}: not a regular file")
        raise FileNotFoundError(path)
    if path.stat().st_size > MAX_CONFIG_BYTES:
        raise ConfigError(f"cannot read config {path}: larger than {MAX_CONFIG_BYTES} bytes")
    raw = path.read_bytes().decode("utf-8-sig")
    if path.suffix.lower() == ".toml":
        data = tomllib.loads(raw)
    else:
        data = parse_jsonc(raw)
    if not isinstance(data, dict):
        raise ConfigError(f"config {path} must contain a JSON/TOML object")
    return data


def _normalize_proxy_value(val: Any, existing: dict[str, Any]) -> dict[str, Any]:
    if isinstance(val, str):
        s = val.strip()
        out = dict(existing)
        out["http"] = s or None
        out["https"] = s or None
        return out
    if isinstance(val, dict):
        out = dict(existing)
        for k in ("http", "https", "no_proxy"):
            if k in val:
                out[k] = val[k]
        if val.get("url"):
            out["http"] = str(val["url"]).strip()
            out["https"] = str(val["url"]).strip()
        return out
    raise ConfigError(f"config 'proxy' must be a string URL or object, got {val!r}")


def _checked(key: str, current: Any, value: Any) -> Any:
    if isinstance(current, bool):
        expected, ok = "a boolean", isinstance(value, bool)
    elif isinstance(current, int):
        expected, ok = "an integer", isinstance(value, int) and not isinstance(value, bool)
    elif isinstance(current, float):
        expected, ok = "a number", isinstance(value, (int, float)) and not isinstance(value, bool)
        if ok:
            value = float(value)
    elif isinstance(current, str):
        expected, ok = "a string", isinstance(value, str)
    elif isinstance(current, list):
        expected, ok = "a list of strings", isinstance(value, list) and all(isinstance(i, str) for i in value)
    elif isinstance(current, dict):
        expected, ok = "an object/table", isinstance(value, dict)
    else:
        return value
    if not ok:
        raise ConfigError(f"config {key!r} must be {expected}, got {value!r}")
    return value


def _apply_dict(cfg: Config, data: dict[str, Any]) -> None:
    valid_names = {f.name for f in fields(cfg)}
    for raw_k, val in data.items():
        if val is None:
            continue
        k = str(raw_k).replace("-", "_")
        if k == "proxy":
            cfg.proxy = _normalize_proxy_value(val, cfg.proxy)
        elif k == "providers":
            if not isinstance(val, dict):
                raise ConfigError("config 'providers' must be an object")
            cfg.providers = deep_merge(cfg.providers, val)
        elif k == "headers":
            if not isinstance(val, dict):
                raise ConfigError("config 'headers' must be an object")
            cfg.headers.update({str(hk): str(hv) for hk, hv in val.items()})
        elif k in valid_names:
            setattr(cfg, k, _checked(k, getattr(cfg, k), val))


def _coerce_env(current: Any, raw: str, env_name: str) -> Any:
    if isinstance(current, bool):
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(current, int):
        try:
            return int(raw)
        except ValueError:
            raise ConfigError(f"{env_name} must be an integer, got {raw!r}") from None
    if isinstance(current, float):
        try:
            val = float(raw)
        except ValueError:
            raise ConfigError(f"{env_name} must be a number, got {raw!r}") from None
        if not math.isfinite(val):
            raise ConfigError(f"{env_name} must be a finite number, got {raw!r}")
        return val
    if isinstance(current, list):
        return [p.strip() for p in raw.split(",") if p.strip()]
    return raw


def load_config(
    path: str | Path | None = None,
    overrides: dict[str, Any] | None = None,
    *,
    directory: str | Path = ".",
    global_config_dir: str | Path | None = None,
) -> Config:
    """Load Config from files (JSON/JSONC/TOML), env vars, and CLI overrides."""
    cfg = Config()
    paths = (
        [Path(path).expanduser().resolve()]
        if path is not None
        else get_config_paths(directory, global_config_dir=global_config_dir)
    )
    for p in paths:
        try:
            exists = p.exists()
        except OSError as exc:
            if path is not None:
                raise ConfigError(f"cannot access config {p}: {exc}") from exc
            continue
        if not exists:
            if path is not None:
                raise ConfigError(f"cannot read config {p}: file not found")
            continue
        try:
            data = _read_config_file(p)
        except ConfigError:
            raise
        except (OSError, ValueError) as exc:
            raise ConfigError(f"cannot read config {p}: {exc}") from exc
        _apply_dict(cfg, data)

    # Standard OpenAI fallback env vars (lowest env precedence)
    if os.environ.get("OPENAI_BASE_URL") and not cfg.base_url:
        cfg.base_url = os.environ["OPENAI_BASE_URL"].strip()
    if os.environ.get("OPENAI_MODEL") and not cfg.model:
        cfg.model = os.environ["OPENAI_MODEL"].strip()

    # FREEFALL_* env vars for scalar fields
    for f in fields(cfg):
        if f.name in ("proxy", "providers", "headers"):
            continue
        env_name = f"FREEFALL_{f.name.upper()}"
        raw = os.environ.get(env_name)
        if raw is not None:
            setattr(cfg, f.name, _coerce_env(getattr(cfg, f.name), raw, env_name))

    # Proxy env overrides
    if os.environ.get("FREEFALL_PROXY"):
        p_url = os.environ["FREEFALL_PROXY"].strip()
        cfg.proxy["http"] = p_url
        cfg.proxy["https"] = p_url
    if os.environ.get("FREEFALL_HTTP_PROXY"):
        cfg.proxy["http"] = os.environ["FREEFALL_HTTP_PROXY"].strip()
    if os.environ.get("FREEFALL_HTTPS_PROXY"):
        cfg.proxy["https"] = os.environ["FREEFALL_HTTPS_PROXY"].strip()
    if os.environ.get("FREEFALL_NO_PROXY"):
        cfg.proxy["no_proxy"] = os.environ["FREEFALL_NO_PROXY"].strip()

    if overrides:
        clean_ov = {k: v for k, v in overrides.items() if v is not None}
        _apply_dict(cfg, clean_ov)

    # Validation
    if cfg.ring_size < 1 or cfg.ring_size > sys.maxsize:
        raise ConfigError(f"ring_size must be >= 1, got {cfg.ring_size}")
    if cfg.max_turns < 0:
        raise ConfigError(f"max_turns must be >= 0, got {cfg.max_turns}")
    if cfg.frames_per_turn < 1:
        raise ConfigError(f"frames_per_turn must be >= 1, got {cfg.frames_per_turn}")
    if cfg.timeout <= 0:
        raise ConfigError(f"timeout must be > 0, got {cfg.timeout}")
    early = str(cfg.stt_early or "auto").strip().lower()
    if early not in ("auto", "on", "off"):
        raise ConfigError(f"stt_early must be auto, on, or off, got {cfg.stt_early!r}")
    cfg.stt_early = early
    space = str(cfg.coordinate_space or "auto").strip().lower()
    if space not in ("auto", "pixels", "norm1000"):
        raise ConfigError(f"coordinate_space must be auto, pixels, or norm1000, got {cfg.coordinate_space!r}")
    cfg.coordinate_space = space
    if cfg.ocr_max_elements < 1 or cfg.ocr_max_elements > 150:
        raise ConfigError(f"ocr_max_elements must be between 1 and 150, got {cfg.ocr_max_elements}")

    cfg.register_secrets()
    return cfg


def save_config_file(path: Path, updates: dict[str, Any]) -> Path:
    """Merge updates into a JSON config file, creating parent directories and restricting permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    current: dict[str, Any] = {}
    if path.is_file():
        try:
            current = _read_config_file(path)
        except Exception:
            current = {}
    merged = deep_merge(current, updates)
    path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return path


def save_global_config(updates: dict[str, Any], *, global_config_dir: str | Path | None = None) -> Path:
    gdir = Path(global_config_dir).resolve() if global_config_dir else get_config_dir()
    return save_config_file(gdir / "freefall.json", updates)


def save_project_config(directory: str | Path, updates: dict[str, Any]) -> Path:
    return save_config_file(Path(directory).resolve() / "freefall.json", updates)


def resolve_save_config_path(
    config_path: str | Path | None = None,
    *,
    directory: str | Path = ".",
    global_config_dir: str | Path | None = None,
) -> Path:
    """Resolve the active JSON config path so saved settings aren't shadowed by higher-precedence files."""
    if config_path is not None and str(config_path).strip():
        candidate = Path(config_path).expanduser().resolve()
        if candidate.suffix.lower() in (".json", ".jsonc", ""):
            return candidate
    env_cfg = os.environ.get("FREEFALL_CONFIG", "").strip()
    if env_cfg:
        candidate = Path(env_cfg).expanduser().resolve()
        if candidate.suffix.lower() in (".json", ".jsonc"):
            return candidate
    proj_json = Path(directory).resolve() / "freefall.json"
    if proj_json.is_file():
        return proj_json
    gdir = Path(global_config_dir).resolve() if global_config_dir else get_config_dir()
    return gdir / "freefall.json"


def save_selected_display(
    display: DisplayGeometry | None,
    *,
    config_path: str | Path | None = None,
    directory: str | Path = ".",
    global_config_dir: str | Path | None = None,
    use_global: bool = False,
) -> Path:
    """Persist the chosen display (or Auto when None) to `freefall.json`."""
    updates = (
        {"display": 0, "display_uid": ""}
        if display is None
        else {"display": int(display.display_id), "display_uid": display.hardware_id or ""}
    )
    if use_global:
        return save_global_config(updates, global_config_dir=global_config_dir)
    target = resolve_save_config_path(config_path, directory=directory, global_config_dir=global_config_dir)
    return save_config_file(target, updates)
