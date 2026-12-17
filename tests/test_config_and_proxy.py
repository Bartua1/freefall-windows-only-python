"""Tests for JSONC/TOML configuration loading, BYOK endpoints, proxy handling, and secret redaction."""

from __future__ import annotations

import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from freefall.config import ConfigError, load_config, resolve_endpoint, save_project_config
from freefall.providers.http_client import build_url_opener, should_bypass_proxy
from freefall.redact import MARK, error_text, redact, redact_provider_text


class TestConfigAndProfiles(unittest.TestCase):
    def test_jsonc_and_toml_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            gdir = root / "global"
            gdir.mkdir()
            (gdir / "freefall.toml").write_text(
                'base_url = "https://global.example.com/v1"\nmodel = "global-model"\n',
                encoding="utf-8",
            )
            proj = root / "proj"
            proj.mkdir()
            (proj / "freefall.jsonc").write_text(
                """{
                  // Project overrides global
                  "base_url": "https://project.example.com/v1",
                  "model": "vllm:qwen2.5-vl",
                  "proxy": {
                    "http": "http://u:secretPass123@proxy.corp:8080",
                    "https": "http://u:secretPass123@proxy.corp:8080",
                    "no_proxy": "127.0.0.1,localhost,.corp.local",
                  },
                  "providers": {
                    "vllm": {
                      "base_url": "http://127.0.0.1:8000/v1",
                      "api_key_env": "MY_VLLM_KEY"
                    }
                  }
                }""",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"MY_VLLM_KEY": "sk-test-vllm-999999999"}, clear=False):
                cfg = load_config(directory=proj, global_config_dir=gdir)
                ep = resolve_endpoint(cfg)
                self.assertEqual(ep["profile"], "vllm")
                self.assertEqual(ep["model"], "qwen2.5-vl")
                self.assertEqual(ep["base_url"], "http://127.0.0.1:8000/v1")
                self.assertEqual(ep["api_key"], "sk-test-vllm-999999999")
                self.assertEqual(ep["proxies"]["https"], "http://u:secretPass123@proxy.corp:8080")
                pub = cfg.public_dict()
                self.assertIn(MARK, pub["proxy"]["https"])
                self.assertNotIn("secretPass123", pub["proxy"]["https"])

    def test_cleartext_remote_url_rejected_unless_opted_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                directory=tmp,
                global_config_dir=tmp,
                overrides={"base_url": "http://remote.example.com/v1", "model": "m"},
            )
            with self.assertRaises(ConfigError):
                resolve_endpoint(cfg)
            cfg2 = load_config(
                directory=tmp,
                global_config_dir=tmp,
                overrides={"base_url": "http://remote.example.com/v1", "model": "m", "allow_cleartext_http": True},
            )
            self.assertEqual(resolve_endpoint(cfg2)["base_url"], "http://remote.example.com/v1")

    def test_save_project_config_merges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            save_project_config(tmp, {"model": "m1", "base_url": "https://a.example.com/v1"})
            save_project_config(tmp, {"model": "m2"})
            cfg = load_config(directory=tmp, global_config_dir=tmp)
            self.assertEqual(cfg.model, "m2")
            self.assertEqual(cfg.base_url, "https://a.example.com/v1")


class TestProxyAndRedaction(unittest.TestCase):
    def test_no_proxy_matching(self) -> None:
        np = "127.0.0.1,localhost,::1,.internal"
        self.assertTrue(should_bypass_proxy("http://127.0.0.1:8000/v1", np))
        self.assertTrue(should_bypass_proxy("http://localhost:11434/v1", np))
        self.assertTrue(should_bypass_proxy("https://ai.corp.internal/v1", np))
        self.assertFalse(should_bypass_proxy("https://ai.external.com/v1", np))

    def test_build_url_opener_installs_empty_proxy_on_bypass(self) -> None:
        import urllib.request

        with patch.dict(os.environ, {"HTTP_PROXY": "http://os-proxy:9999", "HTTPS_PROXY": "http://os-proxy:9999"}):
            opener = build_url_opener(
                "http://127.0.0.1:8000/v1/chat/completions",
                proxies={"http": "http://proxy:8080", "https": "http://proxy:8080"},
                no_proxy="127.0.0.1,localhost",
            )
            # ProxyHandler({}) prevents urllib from picking up OS/env proxies; build_opener omits empty ProxyHandler.
            proxy_handlers = [h for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
            self.assertEqual(proxy_handlers, [])

            opener_proxied = build_url_opener(
                "https://ai.external.example/v1/chat/completions",
                proxies={"http": "http://proxy:8080", "https": "http://proxy:8080"},
                no_proxy="127.0.0.1,localhost",
            )
            proxied = [h for h in opener_proxied.handlers if isinstance(h, urllib.request.ProxyHandler)]
            self.assertEqual(len(proxied), 1)
            self.assertEqual(proxied[0].proxies, {"http": "http://proxy:8080", "https": "http://proxy:8080"})

    def test_redaction_scrubs_keys_urls_and_preserves_support_ids(self) -> None:
        with patch.dict(os.environ, {"FREEFALL_API_KEY": "mySuperSecretKey12345"}, clear=False):
            msg = (
                "Authorization: Bearer mySuperSecretKey12345 failed at "
                "https://user:pwSecret123@proxy.corp:8080/path?api_key=abc123456 "
                "request_id: req_abc123xyz"
            )
            cleaned = redact_provider_text(msg)
            self.assertNotIn("mySuperSecretKey12345", cleaned)
            self.assertNotIn("pwSecret123", cleaned)
            self.assertNotIn("abc123456", cleaned)
            self.assertIn("req_abc123xyz", cleaned)
            err = error_text(RuntimeError("failed calling https://api.corp.com/v1/chat?key=secret999"))
            self.assertNotIn("secret999", err)
            self.assertIn("https://api.corp.com/...", err)


if __name__ == "__main__":
    unittest.main()
