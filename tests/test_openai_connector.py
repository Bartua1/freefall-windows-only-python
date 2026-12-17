"""Tests for the pure-stdlib OpenAI connector, SSE streaming, proxy routing, and StructuredDecider."""

from __future__ import annotations

import asyncio
import email.message
import io
import json
import unittest
import urllib.error
from unittest.mock import patch

from freefall.config import Config
from freefall.decide.base import step_done
from freefall.decide.structured import StructuredDecider
from freefall.providers.base import Message, ProviderError
from freefall.providers.openai_connector import OpenAIConnectorProvider, list_remote_models
from freefall.types import Frame


class _FakeHTTPResponse:
    def __init__(self, body: bytes, content_type: str = "application/json") -> None:
        self._buf = io.BytesIO(body)
        self.headers = email.message.Message()
        self.headers["Content-Type"] = content_type

    def read(self) -> bytes:
        return self._buf.read()

    def __iter__(self):
        return iter(self._buf)

    def close(self) -> None:
        self._buf.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class _FakeOpenerRegistry:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.opener_calls: list[dict] = []
        self.reject_stream_options: bool = False
        self.mode: str = "sse"  # sse | json | error_secret

    def make_build_opener(self):
        reg = self

        def fake_build_url_opener(url: str, **kwargs):
            reg.opener_calls.append({"url": url, **kwargs})

            class _Opener:
                def open(self, req, timeout=None):
                    raw_body = req.data.decode("utf-8") if req.data else None
                    payload = json.loads(raw_body) if raw_body else None
                    reg.requests.append(
                        {
                            "url": req.full_url,
                            "method": req.get_method(),
                            "headers": dict(req.header_items()),
                            "payload": payload,
                            "timeout": timeout,
                        }
                    )
                    if req.get_method() == "GET" and req.full_url.endswith("/models"):
                        return _FakeHTTPResponse(
                            json.dumps({"data": [{"id": "vision-1", "owned_by": "local"}]}).encode("utf-8")
                        )
                    if reg.mode == "error_secret":
                        err_body = json.dumps({"error": {"message": "bad token sk-secret1234567890abcd"}}).encode("utf-8")
                        raise urllib.error.HTTPError(
                            req.full_url,
                            401,
                            "Unauthorized",
                            email.message.Message(),
                            io.BytesIO(err_body),
                        )
                    if reg.reject_stream_options and payload and "stream_options" in payload:
                        err_body = b'{"error": {"message": "Unknown parameter: stream_options"}}'
                        raise urllib.error.HTTPError(
                            req.full_url,
                            400,
                            "Bad Request",
                            email.message.Message(),
                            io.BytesIO(err_body),
                        )
                    if reg.mode == "json":
                        ans = json.dumps({"answers": [{"name": "step_done", "type": "predicate", "probability": 0.9}]})
                        body = json.dumps(
                            {
                                "choices": [{"message": {"content": ans}, "finish_reason": "stop"}],
                                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                            }
                        ).encode("utf-8")
                        return _FakeHTTPResponse(body, content_type="application/json")

                    events = [
                        {"choices": [{"delta": {"content": "click 100 200\n"}}]},
                        {
                            "choices": [{"delta": {"content": 'done "ok"\n'}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 20, "completion_tokens": 8},
                        },
                    ]
                    sse_bytes = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"
                    return _FakeHTTPResponse(sse_bytes.encode("utf-8"), content_type="text/event-stream")

            return _Opener()

        return fake_build_url_opener


class TestOpenAIConnector(unittest.TestCase):
    def setUp(self) -> None:
        self.reg = _FakeOpenerRegistry()
        self.base_url = "https://ai.corp.internal/v1"
        self.allowed = {("https", "ai.corp.internal", 443)}

    def test_streaming_chat_with_image_and_usage(self) -> None:
        provider = OpenAIConnectorProvider(
            "vision-1",
            base_url=self.base_url,
            api_key="sk-local-test-1234567890",
            allowed=self.allowed,
        )
        frame = Frame(jpeg=b"\xff\xd8\xff\xe0", width=640, height=360, t=0.1)

        async def run():
            chunks = [c async for c in provider.stream([Message("user", "Click OK")], images=[frame], max_tokens=200)]
            return "".join(chunks)

        with patch("freefall.providers.http_client.build_url_opener", side_effect=self.reg.make_build_opener()):
            text = asyncio.run(run())

        self.assertEqual(text, 'click 100 200\ndone "ok"\n')
        self.assertEqual(provider.timing.input_tokens, 20)
        self.assertEqual(provider.timing.output_tokens, 8)
        req = self.reg.requests[-1]
        self.assertEqual(req["headers"].get("Authorization"), "Bearer sk-local-test-1234567890")
        user_content = req["payload"]["messages"][-1]["content"]
        self.assertEqual(user_content[0]["type"], "image_url")
        self.assertTrue(user_content[0]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

    def test_retries_without_stream_options_on_400(self) -> None:
        self.reg.reject_stream_options = True
        provider = OpenAIConnectorProvider("vision-1", base_url=self.base_url, allowed=self.allowed)

        async def run():
            return "".join([c async for c in provider.stream([Message("user", "hi")])])

        with patch("freefall.providers.http_client.build_url_opener", side_effect=self.reg.make_build_opener()):
            text = asyncio.run(run())

        self.assertIn("click 100 200", text)
        self.assertEqual(len(self.reg.requests), 2)
        self.assertIn("stream_options", self.reg.requests[0]["payload"])
        self.assertNotIn("stream_options", self.reg.requests[1]["payload"])

    def test_list_remote_models_forwards_proxy_and_tls_settings(self) -> None:
        cfg = Config(
            base_url=self.base_url,
            model="vision-1",
            api_key="sk-test-1234567890",
            proxy={"http": "http://u:p@proxy.corp:8080", "https": "http://u:p@proxy.corp:8080", "no_proxy": "localhost"},
            verify_ssl=False,
            ca_bundle="/tmp/corp-ca.pem",
        )
        with patch("freefall.providers.http_client.build_url_opener", side_effect=self.reg.make_build_opener()):
            models = list_remote_models(cfg)

        self.assertEqual(models[0]["id"], "vision-1")
        call = self.reg.opener_calls[-1]
        self.assertEqual(call["proxies"]["https"], "http://u:p@proxy.corp:8080")
        self.assertEqual(call["no_proxy"], "localhost")
        self.assertFalse(call["verify_ssl"])
        self.assertEqual(call["ca_bundle"], "/tmp/corp-ca.pem")

    def test_http_error_scrubs_api_key(self) -> None:
        self.reg.mode = "error_secret"
        provider = OpenAIConnectorProvider("vision-1", base_url=self.base_url, allowed=self.allowed)

        async def run():
            async for _ in provider.stream([Message("user", "hi")]):
                pass

        with patch("freefall.providers.http_client.build_url_opener", side_effect=self.reg.make_build_opener()):
            with self.assertRaises(ProviderError) as ctx:
                asyncio.run(run())

        self.assertNotIn("sk-secret1234567890abcd", str(ctx.exception))
        self.assertEqual(ctx.exception.status, 401)

    def test_structured_decider_with_json_fallback(self) -> None:
        self.reg.mode = "json"
        provider = OpenAIConnectorProvider("vision-1", base_url=self.base_url, allowed=self.allowed)
        decider = StructuredDecider(provider)

        with patch("freefall.providers.http_client.build_url_opener", side_effect=self.reg.make_build_opener()):
            ans = asyncio.run(decider.decide([step_done()], text="clicked"))

        self.assertEqual(len(ans), 1)
        self.assertAlmostEqual(ans[0].probability or 0.0, 0.9)


if __name__ == "__main__":
    unittest.main()
