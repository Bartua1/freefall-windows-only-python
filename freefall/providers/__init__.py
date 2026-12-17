"""Provider factory: routes `fake:...` to FakeProvider and everything else to OpenAIConnectorProvider."""

from __future__ import annotations

from ..config import Config, resolve_endpoint, split_spec
from ..safety.egress import allowed_origins
from .base import Provider
from .fake import create as create_fake
from .openai_connector import OpenAIConnectorProvider


def get_provider(spec: str | None, config: Config) -> Provider:
    raw = (spec if spec is not None else config.model).strip()
    vendor, rest = split_spec(raw)
    if vendor == "fake" or raw.lower() == "fake":
        return create_fake(rest or "demo", config)

    ep = resolve_endpoint(config, raw)
    return OpenAIConnectorProvider(
        ep["model"],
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
