"""End-to-end tests for Brain loop, StreamGuard, pure-stdlib MCP server, and CLI."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import tempfile
import unittest

from freefall.act.backend import DryRunBackend
from freefall.act.executor import Executor
from freefall.brain import Brain, BrainConfig
from freefall.capture.capturer import Capturer
from freefall.capture.gdi_win import FakeCaptureBackend
from freefall.capture.ring import FrameRing
from freefall.cli import main as cli_main
from freefall.clock import SessionClock
from freefall.config import Config
from freefall.decide.local import LocalDecider
from freefall.mcp.server import MCPServer, SessionBridge
from freefall.providers.fake import DEMO_SCRIPT, FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.tasks import TaskStore
from freefall.types import DisplayGeometry


class TestBrainLoop(unittest.TestCase):
    def test_brain_runs_demo_with_unreliable_stream(self) -> None:
        clock = SessionClock()
        ring = FrameRing()
        cap = Capturer(FakeCaptureBackend(), DisplayGeometry(1, 0, 0, 1280, 720, 1.0, True), clock, ring)
        cap.capture_once()

        provider = FakeProvider("demo", script=DEMO_SCRIPT, unreliable_seed=42, restart_after=3)
        decider = LocalDecider()
        ks = KillSwitch()
        gate = SafetyGate(decider, platform="windows", live=False)
        backend = DryRunBackend()
        ex = Executor(backend, clock, ks, live=False)
        tasks = TaskStore(":memory:")
        try:
            brain = Brain(
                provider=provider,
                decider=decider,
                ring=ring,
                executor=ex,
                gate=gate,
                clock=clock,
                tasks=tasks,
                killswitch=ks,
                config=BrainConfig(dry_run=True, platform="windows", app_client=True),
                printer=lambda _m: None,
            )
            res = asyncio.run(brain.run("run the demo"))
        finally:
            tasks.close()
        self.assertEqual(res.status, "done")
        self.assertGreater(res.commands, 0)
        self.assertTrue(any(e.kind == "unicode" and e.text == "hello from Freefall" for e in backend.events))

    def test_brain_guide_mode(self) -> None:
        clock = SessionClock()
        ring = FrameRing()
        cap = Capturer(FakeCaptureBackend(), DisplayGeometry(1, 0, 0, 1280, 720, 1.0, True), clock, ring)
        cap.capture_once()

        script = 'answer "Click File then Save."\npoint 100 200 "File"\n'
        provider = FakeProvider("guide-test", script=script)
        decider = LocalDecider()
        ks = KillSwitch()
        gate = SafetyGate(decider, platform="windows", live=False)
        ex = Executor(DryRunBackend(), clock, ks, live=False)
        tasks = TaskStore(":memory:")
        try:
            brain = Brain(
                provider=provider,
                decider=decider,
                ring=ring,
                executor=ex,
                gate=gate,
                clock=clock,
                tasks=tasks,
                killswitch=ks,
                config=BrainConfig(dry_run=True, guide=True, platform="windows"),
                printer=lambda _m: None,
            )
            res = asyncio.run(brain.run("how do I save?"))
        finally:
            tasks.close()
        self.assertEqual(res.status, "done")


class TestMCPStdioProtocol(unittest.TestCase):
    def test_mcp_roundtrip(self) -> None:
        async def run():
            bridge = SessionBridge(Config(model="fake:demo", dry_run=True), fake=True)
            srv = MCPServer(bridge)
            try:
                init = await srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                self.assertEqual(init["result"]["serverInfo"]["name"], "freefall-python")
                self.assertIsNone(await srv.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

                tools = await srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                names = {t["name"] for t in tools["result"]["tools"]}
                self.assertIn("freefall_observe", names)
                self.assertIn("freefall_run_task", names)

                obs = await srv.handle_message(
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "freefall_observe", "arguments": {}}}
                )
                self.assertFalse(obs["result"]["isError"])
                self.assertEqual(obs["result"]["content"][1]["mimeType"], "image/jpeg")

                act = await srv.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "freefall_act", "arguments": {"lines": ["scroll 640 360 0 120"]}},
                    }
                )
                self.assertFalse(act["result"]["isError"])
                self.assertIn("ok (dry-run)", act["result"]["content"][0]["text"])

                run_res = await srv.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {"name": "freefall_run_task", "arguments": {"text": "demo"}},
                    }
                )
                tid = json.loads(run_res["result"]["content"][0]["text"])["task_id"]
                await asyncio.sleep(0.1)
                status = await srv.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {"name": "freefall_task_status", "arguments": {"id": tid}},
                    }
                )
                self.assertEqual(json.loads(status["result"]["content"][0]["text"])["status"], "done")
            finally:
                await bridge.close()

        asyncio.run(run())


class TestCLISmoke(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli_main(argv)
        return code, buf.getvalue()

    def test_cli_instant_fake_demo_config_stt_doctor(self) -> None:
        code, out = self._run_cli(["run", "--fake", "--dry-run", "--text", "scroll down"])
        self.assertEqual(code, 0)
        self.assertIn("[instant]", out)

        code, out = self._run_cli(["run", "--fake", "--dry-run", "--model", "fake:demo", "--text", "search for report"])
        self.assertEqual(code, 0)
        self.assertIn("[done]", out)

        code, out = self._run_cli(["config", "paths"])
        self.assertEqual(code, 0)
        self.assertIn("Models dir:", out)

        code, out = self._run_cli(["config", "show"])
        self.assertEqual(code, 0)
        self.assertIn('"record_sessions": false', out)

        code, out = self._run_cli(["stt", "list"])
        self.assertEqual(code, 0)
        self.assertIn("Models directory:", out)

        code, out = self._run_cli(["doctor"])
        self.assertEqual(code, 0)
        self.assertIn("zero remote telemetry", out)

    def test_cli_notes_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = f"{tmp}/freefall.json"
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"data_dir": f"{tmp}/data"}, fh)
            code, _ = self._run_cli(["notes", "--config", cfg_path, "add", "Notepad", "Use plain text"])
            self.assertEqual(code, 0)
            code, out = self._run_cli(["notes", "--config", cfg_path, "list"])
            self.assertEqual(code, 0)
            self.assertIn("Use plain text", out)


if __name__ == "__main__":
    unittest.main()
