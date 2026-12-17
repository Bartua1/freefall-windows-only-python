"""Privacy, minimal-dependency AST audit, zero-telemetry, and strict egress tests."""

from __future__ import annotations

import ast
import os
import pathlib
import sys
import tempfile
import unittest
import urllib.request
from unittest.mock import patch

from freefall.clock import SessionClock
from freefall.config import Config
from freefall.providers.http_client import NoRedirectHandler, http_json_request
from freefall.recorder import SessionRecorder
from freefall.safety.egress import EgressBlockedError, allowed_origins, assert_allowed_url

PACKAGE_ROOT = pathlib.Path(__file__).resolve().parent.parent / "freefall"


class TestDependencyAndUrlAudit(unittest.TestCase):
    def test_only_minimal_third_party_imports_used(self) -> None:
        stdlib = sys.stdlib_module_names
        allowed_external = {"PIL", "faster_whisper", "numpy", "winrt"}
        found_external: dict[str, set[str]] = {}
        for path in sorted(PACKAGE_ROOT.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top not in stdlib and top != "freefall":
                            found_external.setdefault(top, set()).add(str(path.relative_to(PACKAGE_ROOT)))
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    if top not in stdlib and top != "freefall":
                        found_external.setdefault(top, set()).add(str(path.relative_to(PACKAGE_ROOT)))

        unexpected = set(found_external) - allowed_external
        self.assertEqual(unexpected, set(), f"Unexpected external imports: {found_external}")
        # numpy may only appear optionally inside faster_whisper_stt.py
        if "numpy" in found_external:
            self.assertEqual(found_external["numpy"], {"audio/faster_whisper_stt.py"})
        # winrt may only appear optionally inside capture/ocr_win.py
        if "winrt" in found_external:
            self.assertEqual(found_external["winrt"], {"capture/ocr_win.py"})

    def test_no_hardcoded_cloud_ai_or_telemetry_urls(self) -> None:
        forbidden_hosts = (
            "api.openai.com",
            "openrouter.ai",
            "api.anthropic.com",
            "generativelanguage.googleapis.com",
            "api.deepseek.com",
            "ai-gateway.vercel.sh",
            "opencode.ai",
            "huggingface.co",
            "https://telemetry.",
            "http://telemetry.",
            "sentry.io",
            "posthog.com",
        )
        for path in sorted(PACKAGE_ROOT.rglob("*.py")):
            content = path.read_text(encoding="utf-8").lower()
            for host in forbidden_hosts:
                self.assertNotIn(host, content, f"Forbidden host {host!r} found in {path}")

    def test_default_config_has_zero_recording_and_local_decider(self) -> None:
        cfg = Config()
        self.assertFalse(cfg.record_sessions)
        self.assertEqual(cfg.decider, "local")
        self.assertEqual(cfg.stt, "faster-whisper")
        self.assertEqual(cfg.base_url, "")
        self.assertEqual(allowed_origins(cfg), set())

    def test_recorder_writes_nothing_when_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec = SessionRecorder(tmp, SessionClock(), enabled=False)
            rec.event("test", secret="nope")
            rec.close()
            self.assertEqual(list(pathlib.Path(tmp).iterdir()), [])


class TestEgressAndRedirectBlocking(unittest.TestCase):
    def test_egress_allows_only_configured_origins(self) -> None:
        cfg = Config(base_url="https://ai.corp.internal:8443/v1")
        allowed = allowed_origins(cfg)
        self.assertEqual(allowed, {("https", "ai.corp.internal", 8443)})
        assert_allowed_url("https://ai.corp.internal:8443/v1/chat/completions", allowed)
        with self.assertRaises(EgressBlockedError):
            assert_allowed_url("https://other.example.com/v1/chat/completions", allowed)
        with self.assertRaises(EgressBlockedError):
            assert_allowed_url("http://ai.corp.internal:8443/v1/chat/completions", allowed)
        with self.assertRaises(EgressBlockedError):
            assert_allowed_url("https://user:pass@ai.corp.internal:8443/v1/models", allowed)

    def test_cleartext_non_loopback_blocked_by_default(self) -> None:
        with self.assertRaises(EgressBlockedError):
            assert_allowed_url("http://remote-ai.example.com/v1/models", None)
        # Loopback http is allowed
        assert_allowed_url("http://127.0.0.1:8000/v1/models", None)

    def test_http_redirects_are_refused(self) -> None:
        handler = NoRedirectHandler()
        req = urllib.request.Request("https://ai.example.com/v1/models")
        with self.assertRaises(EgressBlockedError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/steal")

        class _RedirectingOpener:
            def open(self, request, timeout=None):
                return handler.redirect_request(request, None, 302, "Found", {}, "https://evil.example.com/steal")

        allowed = {("https", "ai.example.com", 443)}
        with patch("freefall.providers.http_client.build_url_opener", return_value=_RedirectingOpener()):
            with self.assertRaises(EgressBlockedError):
                http_json_request("https://ai.example.com/v1/models", allowed_origins=allowed)

    def test_hf_offline_telemetry_env_flags(self) -> None:
        from freefall.audio.faster_whisper_stt import disable_hub_telemetry

        disable_hub_telemetry()
        self.assertEqual(os.environ.get("HF_HUB_OFFLINE"), "1")
        self.assertEqual(os.environ.get("HF_HUB_DISABLE_TELEMETRY"), "1")
        self.assertEqual(os.environ.get("DO_NOT_TRACK"), "1")


if __name__ == "__main__":
    unittest.main()
