"""Pure-stdlib HTTP and SSE client with explicit proxy, TLS, egress, and no-redirect controls."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import ssl
import threading
import urllib.error
import urllib.request
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

from ..redact import redact_provider_text
from ..safety.egress import EgressBlockedError, assert_allowed_url
from .base import ProviderError, StreamTiming, parse_retry_after


def should_bypass_proxy(url: str, no_proxy: str | None = None) -> bool:
    """Return True if `url` matches `no_proxy` (defaults to loopback hosts + NO_PROXY)."""
    if no_proxy is None:
        env_no = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
        no_proxy = f"127.0.0.1,localhost,::1,{env_no}" if env_no else "127.0.0.1,localhost,::1"
    if not no_proxy:
        return False
    host = (urlsplit(url).hostname or "").strip("[]").lower().rstrip(".")
    if not host:
        return False
    for entry in no_proxy.split(","):
        token = entry.strip().lower()
        if not token:
            continue
        if token == "*":
            return True
        if token.startswith("."):
            if host.endswith(token) or host == token[1:]:
                return True
        elif host == token or host.endswith("." + token):
            return True
    return False


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP 3xx redirects so API keys and screenshots cannot be redirected off-origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise EgressBlockedError(f"blocked HTTP {code} redirect to avoid leaking credentials or screen data")


def build_url_opener(
    url: str,
    *,
    proxies: dict[str, str] | None = None,
    no_proxy: str | None = None,
    verify_ssl: bool = True,
    ca_bundle: str = "",
) -> urllib.request.OpenerDirector:
    """Build a urllib opener with explicit proxy rules, TLS settings, and redirect blocking."""
    handlers: list[Any] = [NoRedirectHandler()]
    if proxies and not should_bypass_proxy(url, no_proxy):
        clean = {k: v for k, v in proxies.items() if k in ("http", "https") and v}
        handlers.append(urllib.request.ProxyHandler(clean))
    else:
        # Never fall back to implicit OS/registry proxy settings when bypassed or unconfigured.
        handlers.append(urllib.request.ProxyHandler({}))

    if not verify_ssl:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    elif ca_bundle:
        ctx = ssl.create_default_context(cafile=ca_bundle)
        handlers.append(urllib.request.HTTPSHandler(context=ctx))

    return urllib.request.build_opener(*handlers)


def _read_http_error(exc: urllib.error.HTTPError) -> ProviderError:
    try:
        raw = exc.read()
    except Exception:
        raw = b""
    finally:
        try:
            exc.close()
        except Exception:
            pass
    text = raw.decode("utf-8", errors="replace") if raw else str(exc.reason or "")
    retry_after = parse_retry_after(exc.headers.get("retry-after") if exc.headers else None)
    safe = redact_provider_text(text)[:300]
    return ProviderError(
        f"HTTP {exc.code}: {safe}" if safe else f"HTTP {exc.code}",
        status=exc.code,
        retry_after=retry_after,
    )


def http_json_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    proxies: dict[str, str] | None = None,
    no_proxy: str | None = None,
    verify_ssl: bool = True,
    ca_bundle: str = "",
    timeout: float = 30.0,
    allowed_origins: set[tuple[str, str, int]] | None = None,
    allow_cleartext_http: bool = False,
) -> dict[str, Any]:
    """Perform a synchronous JSON HTTP request after enforcing egress allowlist."""
    assert_allowed_url(url, allowed_origins, allow_cleartext_http=allow_cleartext_http)
    opener = build_url_opener(
        url,
        proxies=proxies,
        no_proxy=no_proxy,
        verify_ssl=verify_ssl,
        ca_bundle=ca_bundle,
    )
    req_headers = {"Accept": "application/json", **(headers or {})}
    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise _read_http_error(exc) from None
    except EgressBlockedError:
        raise
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
        raise ProviderError(f"network error: {redact_provider_text(str(exc))}") from exc
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise ProviderError(f"invalid JSON response: {exc}") from None
    if not isinstance(data, dict):
        raise ProviderError("expected a JSON object response")
    return data


async def async_sse_stream(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    timing: StreamTiming | None = None,
    proxies: dict[str, str] | None = None,
    no_proxy: str | None = None,
    verify_ssl: bool = True,
    ca_bundle: str = "",
    timeout: float = 120.0,
    allowed_origins: set[tuple[str, str, int]] | None = None,
    allow_cleartext_http: bool = False,
) -> AsyncIterator[dict[str, Any]]:
    """Stream Server-Sent Events JSON objects (or single JSON response fallback) asynchronously."""
    assert_allowed_url(url, allowed_origins, allow_cleartext_http=allow_cleartext_http)
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
    stop_event = threading.Event()

    def push(kind: str, item: Any) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, (kind, item))
        except RuntimeError:
            pass

    def worker() -> None:
        resp = None
        try:
            opener = build_url_opener(
                url,
                proxies=proxies,
                no_proxy=no_proxy,
                verify_ssl=verify_ssl,
                ca_bundle=ca_bundle,
            )
            body = json.dumps(payload).encode("utf-8")
            req_headers = {
                "Content-Type": "application/json",
                "Accept": "text/event-stream, application/json",
                **headers,
            }
            req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
            resp = opener.open(req, timeout=timeout)
            if timing is not None:
                timing.mark_headers()

            content_type = (resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in content_type and not payload.get("stream", True):
                raw = resp.read().decode("utf-8", errors="replace")
                push("event", json.loads(raw))
                push("done", None)
                return

            if "application/json" in content_type and "text/event-stream" not in content_type:
                raw = resp.read().decode("utf-8", errors="replace")
                push("event", json.loads(raw))
                push("done", None)
                return

            for raw_line in resp:
                if stop_event.is_set():
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except ValueError:
                        continue
                    if isinstance(chunk, dict):
                        push("event", chunk)
            push("done", None)
        except urllib.error.HTTPError as exc:
            push("error", _read_http_error(exc))
        except EgressBlockedError as exc:
            push("error", exc)
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
            push("error", ProviderError(f"network error: {redact_provider_text(str(exc))}"))
        except Exception as exc:
            push("error", ProviderError(f"stream error: {redact_provider_text(str(exc))}"))
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass

    thread = threading.Thread(target=worker, name="freefall-sse", daemon=True)
    thread.start()
    try:
        while True:
            kind, item = await queue.get()
            if kind == "done":
                break
            if kind == "error":
                raise item
            yield item
    finally:
        stop_event.set()
