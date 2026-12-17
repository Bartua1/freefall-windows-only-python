"""BYOK OpenAI-compatible Chat Completions connector and /models discovery.

Connects ONLY to the user-configured base_url using pure Python stdlib HTTP/TLS
and configurable proxies. Zero hardcoded cloud URLs or telemetry.
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Sequence

from ..commands import model_space
from ..config import Config, resolve_endpoint
from ..redact import redact_provider_text
from ..safety.egress import allowed_origins
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec
from .http_client import async_sse_stream, http_json_request


def build_chat_payload(
    model: str,
    messages: list[Message],
    images: Sequence[Frame],
    max_tokens: int,
    *,
    include_stream_options: bool = True,
    reasoning_effort: str = "",
) -> dict[str, Any]:
    out: list[dict[str, Any]] = [{"role": m.role, "content": m.content} for m in messages]
    if images:
        if not out or out[-1]["role"] != "user":
            out.append({"role": "user", "content": ""})
        text = out[-1]["content"]
        parts: list[dict[str, Any]] = [{"type": "image_url", "image_url": {"url": f.data_url()}} for f in images]
        if text:
            parts.append({"type": "text", "text": text})
        out[-1]["content"] = parts
    payload: dict[str, Any] = {
        "model": model,
        "messages": out,
        "stream": True,
        "max_tokens": max_tokens,
        "temperature": 0.2,
    }
    if include_stream_options:
        payload["stream_options"] = {"include_usage": True}
    if reasoning_effort.strip():
        payload["reasoning_effort"] = reasoning_effort.strip()
    return payload


class OpenAIConnectorProvider:
    """OpenAI-compatible /v1/chat/completions streaming provider."""

    supports_images = True
    supports_audio_in = False

    def __init__(
        self,
        model: str,
        *,
        base_url: str,
        api_key: str = "",
        headers: dict[str, str] | None = None,
        proxies: dict[str, str] | None = None,
        no_proxy: str | None = None,
        verify_ssl: bool = True,
        ca_bundle: str = "",
        timeout: float = 120.0,
        reasoning_effort: str = "",
        allowed: set[tuple[str, str, int]] | None = None,
        allow_cleartext_http: bool = False,
        profile: str = "openai",
    ):
        self.model = model
        self.profile = profile
        self.name = f"{profile}:{model}" if profile and profile != "default" else f"openai:{model}"
        self.base_url = base_url.rstrip("/")
        self._key = api_key
        self._extra_headers = dict(headers or {})
        self.proxies = dict(proxies or {})
        self.no_proxy = no_proxy
        self.verify_ssl = verify_ssl
        self.ca_bundle = ca_bundle
        self.timeout = timeout
        self.reasoning_effort = reasoning_effort
        self.allowed_origins = allowed
        self.allow_cleartext_http = allow_cleartext_http
        self.timing = StreamTiming()
        self.coordinate_space = model_space(model)

    def request_headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json", **self._extra_headers}
        if self._key and not any(k.lower() == "authorization" for k in h):
            h["Authorization"] = f"Bearer {self._key}"
        return h

    def _extract_events(self, ev: dict[str, Any]) -> list[str]:
        if "error" in ev:
            err = ev["error"]
            msg = err.get("message", "") if isinstance(err, dict) else str(err)
            raise ProviderError(f"OpenAI server error: {redact_provider_text(msg)[:240]}")

        out: list[str] = []
        choices = ev.get("choices") or []
        for choice in choices:
            delta = choice.get("delta") or choice.get("message") or {}
            text = delta.get("content")
            if isinstance(text, str) and text:
                out.append(text)
            elif isinstance(text, list):
                for part in text:
                    if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"]:
                        out.append(part["text"])
            if choice.get("finish_reason") == "length":
                self.timing.truncated = True
        usage = ev.get("usage")
        if isinstance(usage, dict):
            self.timing.input_tokens = usage.get("prompt_tokens")
            self.timing.output_tokens = usage.get("completion_tokens")
        return out

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if not self.base_url:
            raise ProviderError("No model server base_url configured. Set base_url in freefall.json or --base-url.")
        if not self.model:
            raise ProviderError("No model configured. Set model in freefall.json or --model.")

        self.timing = StreamTiming()
        url = f"{self.base_url}/chat/completions"
        include_usage = True
        emitted_any = False

        while True:
            payload = build_chat_payload(
                self.model,
                messages,
                images,
                max_tokens,
                include_stream_options=include_usage,
                reasoning_effort=self.reasoning_effort,
            )
            try:
                async for ev in async_sse_stream(
                    url,
                    headers=self.request_headers(),
                    payload=payload,
                    timing=self.timing,
                    proxies=self.proxies,
                    no_proxy=self.no_proxy,
                    verify_ssl=self.verify_ssl,
                    ca_bundle=self.ca_bundle,
                    timeout=self.timeout,
                    allowed_origins=self.allowed_origins,
                    allow_cleartext_http=self.allow_cleartext_http,
                ):
                    for chunk in self._extract_events(ev):
                        emitted_any = True
                        self.timing.mark_token()
                        yield chunk
                break
            except ProviderError as exc:
                # Some OpenAI-compatible servers reject `stream_options` with 400/422.
                if (
                    include_usage
                    and not emitted_any
                    and exc.status in (400, 422)
                    and "stream_options" in str(exc).lower()
                ):
                    include_usage = False
                    continue
                raise

        self.timing.mark_done()


def list_remote_models(cfg: Config, model_spec: str | None = None) -> list[dict[str, str]]:
    """Query `GET {base_url}/models` on the user's configured OpenAI server."""
    ep = resolve_endpoint(cfg, model_spec)
    base_url = ep["base_url"]
    if not base_url:
        raise ProviderError("No base_url configured. Set base_url in config or pass --base-url.")
    headers = dict(ep["headers"])
    if ep["api_key"] and not any(k.lower() == "authorization" for k in headers):
        headers["Authorization"] = f"Bearer {ep['api_key']}"
    payload = http_json_request(
        f"{base_url}/models",
        method="GET",
        headers=headers,
        proxies=ep["proxies"],
        no_proxy=ep["no_proxy"],
        verify_ssl=ep["verify_ssl"],
        ca_bundle=ep["ca_bundle"],
        timeout=min(15.0, float(ep["timeout"])),
        allowed_origins=allowed_origins(cfg),
        allow_cleartext_http=ep["allow_cleartext_http"],
    )
    items = payload.get("data")
    if not isinstance(items, list):
        items = payload.get("models") if isinstance(payload.get("models"), list) else []
    models: list[dict[str, str]] = []
    for item in items:
        if isinstance(item, dict):
            mid = str(item.get("id") or item.get("name") or item.get("model") or "").strip()
            if mid:
                models.append({"id": mid, "owned_by": str(item.get("owned_by") or "")})
        elif isinstance(item, str) and item.strip():
            models.append({"id": item.strip(), "owned_by": ""})
    return models


def create(model: str, config: Config, *, profile: str = "default") -> OpenAIConnectorProvider:
    spec = f"{profile}:{model}" if profile and profile != "default" else model
    ep = resolve_endpoint(config, spec)
    return OpenAIConnectorProvider(
        ep["model"] or model,
        base_url=ep["base_url"],
        api_key=ep["api_key"],
        headers=ep["headers"],
        proxies=ep["proxies"],
        no_proxy=ep["no_proxy"],
        verify_ssl=ep["verify_ssl"],
        ca_bundle=ep["ca_bundle"],
        timeout=ep["timeout"],
        reasoning_effort=config.reasoning_effort,
        allowed=allowed_origins(config),
        allow_cleartext_http=ep["allow_cleartext_http"],
        profile=ep["profile"],
    )
