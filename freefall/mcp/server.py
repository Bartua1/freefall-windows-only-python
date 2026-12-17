"""Pure-stdlib JSON-RPC 2.0 MCP server over stdio (zero mcp/pydantic/starlette deps)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from .. import __version__
from ..act.backend import make_input_backend
from ..act.executor import Executor
from ..act.focus import make_front_app
from ..app_notes import AppNotes
from ..brain import Brain, BrainConfig
from ..capture.capturer import Capturer
from ..capture.displays_win import pick_display
from ..capture.gdi_win import make_backend
from ..capture.ring import FrameRing
from ..clock import SessionClock
from ..commands import parse_line
from ..config import Config, load_config
from ..decide import Question, get_decider
from ..providers import get_provider
from ..recorder import SessionRecorder
from ..safety.gate import SafetyGate
from ..safety.killswitch import KillSwitch
from ..tasks import TaskStore
from ..types import DisplayGeometry

PROTOCOL_VERSION = "2024-11-05"

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "freefall_observe",
        "description": "Return the latest screen JPEG, frame sequence, mode, and active task states.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "freefall_run_task",
        "description": "Start a screen-and-keyboard task in the configured mode (dry-run by default).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Natural-language task instruction."},
                "mode": {"type": "string", "enum": ["dry-run", "live", "guide"]},
                "model": {"type": "string", "description": "Optional model override."},
            },
            "required": ["text"],
        },
    },
    {
        "name": "freefall_task_status",
        "description": "Look up one task by numeric id.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
        },
    },
    {
        "name": "freefall_tasks",
        "description": "List active, queued, and completed tasks in this session.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "freefall_act",
        "description": "Run validated command lines through the SafetyGate in the current mode.",
        "inputSchema": {
            "type": "object",
            "properties": {"lines": {"type": "array", "items": {"type": "string"}}},
            "required": ["lines"],
        },
    },
    {
        "name": "freefall_decide",
        "description": "Ask bounded predicate, choice, or score questions about the current screen.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "kind": {"type": "string", "enum": ["predicate", "choice", "score"]},
                            "instructions": {"type": "string"},
                            "options": {"type": "array", "items": {"type": "string"}},
                            "levels": {"type": "integer", "minimum": 2, "maximum": 10},
                        },
                        "required": ["name", "kind", "instructions"],
                    },
                }
            },
            "required": ["questions"],
        },
    },
    {
        "name": "freefall_stop",
        "description": "Trigger the kill switch to cancel the active task and release held input.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "freefall_set_mode",
        "description": "Switch mode between dry-run, live, and guide while idle.",
        "inputSchema": {
            "type": "object",
            "properties": {"mode": {"type": "string", "enum": ["dry-run", "live", "guide"]}},
            "required": ["mode"],
        },
    },
]


class SessionBridge:
    """In-process session state used by MCP tools."""

    def __init__(self, config: Config | None = None, *, fake: bool = False):
        self.config = config or load_config()
        self.fake = fake or sys.platform != "win32"
        self.mode = "dry-run" if self.config.dry_run else "live"
        self.clock = SessionClock()
        self.ring = FrameRing(size=self.config.ring_size)
        self.tasks = TaskStore(":memory:")
        self.killswitch = KillSwitch()
        self.capturer: Capturer | None = None
        self._active_task: asyncio.Task | None = None
        self._outcomes: dict[int, dict[str, Any]] = {}

    def _ensure_capturer(self) -> None:
        if self.capturer is not None:
            return
        if self.fake:
            display = DisplayGeometry(1, 0.0, 0.0, 1280.0, 720.0, 1.0, True)
            backend = make_backend(fake=True)
        else:
            display = pick_display(self.config.display, self.config.display_uid)
            backend = make_backend(fake=False)
        self.capturer = Capturer(
            backend,
            display,
            self.clock,
            self.ring,
            fps=self.config.fps,
            max_edge=self.config.max_edge,
            jpeg_quality=self.config.jpeg_quality,
        )
        self.capturer.capture_once()

    async def observe(self) -> dict[str, Any]:
        self._ensure_capturer()
        frame = self.capturer.capture_once() or self.ring.newest()
        if frame is None:
            raise RuntimeError("no screen frame available")
        return {
            "seq": frame.seq,
            "width": frame.width,
            "height": frame.height,
            "t": round(frame.t, 3),
            "mode": self.mode,
            "tasks": await self.list_tasks(),
            "jpeg": frame.b64(),
        }

    async def run_task(self, text: str, mode: str | None = None, model: str | None = None) -> dict[str, Any]:
        if self._active_task is not None and not self._active_task.done():
            raise ValueError("another task is already running; call freefall_stop first")
        chosen_mode = mode or self.mode
        if chosen_mode not in ("dry-run", "live", "guide"):
            raise ValueError(f"unsupported mode {chosen_mode!r}")
        if chosen_mode == "live" and not self.config.drive_allowed:
            raise PermissionError("live mode is disabled by config (drive_allowed=false)")
        self._ensure_capturer()
        self.killswitch = KillSwitch()
        task_rec = self.tasks.add(text, activate=True)
        live = chosen_mode == "live"
        guide = chosen_mode == "guide"
        provider = get_provider(model or self.config.model, self.config)
        decider = get_decider(self.config.decider, self.config)
        gate = SafetyGate(
            decider,
            threshold=self.config.risk_threshold,
            timeout_s=self.config.risk_timeout_s,
            mode=self.config.risk_check,
            live=live,
            confirmations=self.config.confirmations,
            platform="windows",
            fast_path=self.config.risk_fast_path,
        )
        backend = make_input_backend(live=live and not self.fake)
        executor = Executor(backend, self.clock, self.killswitch, live=live, allow_open_links=self.config.allow_open_links)
        bcfg = BrainConfig(
            max_turns=self.config.turns_for("drive" if live else "dry-run"),
            max_seconds=self.config.max_seconds,
            max_tokens=self.config.max_tokens,
            frames_per_turn=self.config.frames_per_turn,
            app_response_timeout_s=self.config.app_response_timeout_s,
            dry_run=not live,
            guide=guide,
            coordinate_space=self.config.coordinate_space,
            language=self.config.stt_language,
            platform="windows",
            app_client=True,
            show_events=False,
        )
        recorder = SessionRecorder(
            Path(self.config.runs_dir), self.clock, enabled=self.config.record_sessions
        )
        app_notes = AppNotes.in_data_dir(self.config.resolved_data_dir()) if self.config.app_notes else None
        brain = Brain(
            provider=provider,
            decider=decider,
            ring=self.ring,
            executor=executor,
            gate=gate,
            clock=self.clock,
            telemetry=recorder,
            tasks=self.tasks,
            killswitch=self.killswitch,
            config=bcfg,
            printer=lambda _m: None,
            app_notes=app_notes,
            front_app=make_front_app(),
        )

        async def _runner() -> None:
            try:
                res = await brain.run(text)
                self.tasks.done(task_rec.id)
                self._outcomes[task_rec.id] = {
                    "id": task_rec.id,
                    "title": text,
                    "status": res.status,
                    "summary": res.summary,
                    "error": res.error,
                    "turns": res.turns,
                    "commands": res.commands,
                }
            finally:
                recorder.close()

        self._active_task = asyncio.create_task(_runner())
        return {"task_id": task_rec.id, "mode": chosen_mode, "status": "running"}

    async def task_status(self, task_id: int) -> dict[str, Any]:
        if task_id in self._outcomes:
            return self._outcomes[task_id]
        rec = self.tasks.get(task_id)
        if rec is None:
            raise ValueError(f"unknown task id {task_id}")
        return {"id": rec.id, "title": rec.title, "status": rec.status, "notes": self.tasks.notes(rec.id)}

    async def list_tasks(self) -> list[dict[str, Any]]:
        out = []
        for t in self.tasks.list():
            item = {"id": t.id, "title": t.title, "status": t.status}
            if t.id in self._outcomes:
                item["outcome"] = self._outcomes[t.id]["status"]
                item["summary"] = self._outcomes[t.id]["summary"]
            out.append(item)
        return out

    async def act(self, lines: list[str]) -> list[str]:
        self._ensure_capturer()
        frame = self.ring.newest()
        if frame is None:
            raise RuntimeError("no screen frame available")
        live = self.mode == "live"
        decider = get_decider(self.config.decider, self.config)
        gate = SafetyGate(
            decider,
            threshold=self.config.risk_threshold,
            timeout_s=self.config.risk_timeout_s,
            mode=self.config.risk_check,
            live=False,  # MCP cannot answer interactive terminal prompts; confirm -> deny fail-closed
            confirmations=self.config.confirmations,
            platform="windows",
            fast_path=self.config.risk_fast_path,
        )
        backend = make_input_backend(live=live and not self.fake)
        executor = Executor(backend, self.clock, self.killswitch, live=live, allow_open_links=self.config.allow_open_links)
        results: list[str] = []
        for raw in lines:
            parsed = parse_line(raw, width=frame.width, height=frame.height)
            if parsed is None:
                results.append(f"ignored: {raw}")
                continue
            if not hasattr(parsed, "verb"):
                results.append(f"rejected: {parsed.reason}")
                continue
            verdict = await gate.check(parsed, frame, context="MCP freefall_act")
            if verdict.action != "allow":
                results.append(f"{verdict.action}: {parsed.raw} ({verdict.reason})")
                continue
            res = await executor.execute(parsed, frame)
            if res.error:
                results.append(f"error: {res.error}")
            else:
                results.append(f"ok ({self.mode}): {parsed.raw}")
        return results

    async def decide(self, questions_raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self._ensure_capturer()
        frame = self.ring.newest()
        decider = get_decider(self.config.decider, self.config)
        questions = [
            Question(
                name=q["name"],
                kind=q["kind"],
                instructions=q["instructions"],
                options=q.get("options"),
                levels=q.get("levels"),
            )
            for q in questions_raw
        ]
        answers = await decider.decide(questions, images=[frame] if frame else ())
        return [
            {
                "name": a.name,
                "kind": a.kind,
                "probability": a.probability,
                "choice": a.choice,
                "score": a.score,
                "backend": a.backend,
            }
            for a in answers
        ]

    async def stop(self) -> dict[str, Any]:
        self.killswitch.trigger("MCP freefall_stop")
        if self._active_task is not None and not self._active_task.done():
            await asyncio.gather(self._active_task, return_exceptions=True)
        return {"stopped": True}

    async def set_mode(self, mode: str) -> dict[str, Any]:
        if mode not in ("dry-run", "live", "guide"):
            raise ValueError(f"unsupported mode {mode!r}")
        if self._active_task is not None and not self._active_task.done():
            raise ValueError("cannot change mode while a task is running")
        if mode == "live" and not self.config.drive_allowed:
            raise PermissionError("live mode is disabled by config")
        self.mode = mode
        return {"mode": self.mode}

    async def close(self) -> None:
        if self._active_task is not None and not self._active_task.done():
            self.killswitch.trigger("MCP server closing")
            await asyncio.gather(self._active_task, return_exceptions=True)
        if self.capturer is not None:
            self.capturer.stop()
        self.tasks.close()


class MCPServer:
    """JSON-RPC 2.0 MCP message handler."""

    def __init__(self, bridge: SessionBridge):
        self.bridge = bridge

    @staticmethod
    def _ok(req_id: Any, result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _err(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    async def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return self._err(None, -32600, "Invalid Request")
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if not isinstance(method, str):
            return self._err(req_id, -32600, "Invalid Request")

        if method == "notifications/initialized":
            return None
        if method == "ping":
            return self._ok(req_id, {})
        if method == "initialize":
            return self._ok(
                req_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "freefall-python", "version": __version__},
                },
            )
        if method == "tools/list":
            return self._ok(req_id, {"tools": TOOLS_SPEC})
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                content = await self._call_tool(str(name), args)
                return self._ok(req_id, {"content": content, "isError": False})
            except Exception as exc:
                return self._ok(
                    req_id,
                    {"content": [{"type": "text", "text": str(exc)}], "isError": True},
                )
        if req_id is None:
            return None
        return self._err(req_id, -32601, f"Method not found: {method}")

    async def _call_tool(self, name: str, args: dict[str, Any]) -> list[dict[str, Any]]:
        if name == "freefall_observe":
            data = await self.bridge.observe()
            jpeg = data.pop("jpeg")
            return [
                {"type": "text", "text": json.dumps(data)},
                {"type": "image", "data": jpeg, "mimeType": "image/jpeg"},
            ]
        if name == "freefall_run_task":
            res = await self.bridge.run_task(args["text"], mode=args.get("mode"), model=args.get("model"))
            return [{"type": "text", "text": json.dumps(res)}]
        if name == "freefall_task_status":
            res = await self.bridge.task_status(int(args["id"]))
            return [{"type": "text", "text": json.dumps(res)}]
        if name == "freefall_tasks":
            res = await self.bridge.list_tasks()
            return [{"type": "text", "text": json.dumps(res)}]
        if name == "freefall_act":
            res = await self.bridge.act(list(args.get("lines") or []))
            return [{"type": "text", "text": json.dumps(res)}]
        if name == "freefall_decide":
            res = await self.bridge.decide(list(args.get("questions") or []))
            return [{"type": "text", "text": json.dumps(res)}]
        if name == "freefall_stop":
            res = await self.bridge.stop()
            return [{"type": "text", "text": json.dumps(res)}]
        if name == "freefall_set_mode":
            res = await self.bridge.set_mode(str(args["mode"]))
            return [{"type": "text", "text": json.dumps(res)}]
        raise ValueError(f"Unknown tool: {name}")


async def _serve_stdio(bridge: SessionBridge) -> None:
    server = MCPServer(bridge)
    try:
        while True:
            raw_line = await asyncio.to_thread(sys.stdin.readline)
            if not raw_line:
                break
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                resp = MCPServer._err(None, -32700, "Parse error")
            else:
                resp = await server.handle_message(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()
    finally:
        await bridge.close()


def run_stdio(config: Config | None = None, *, fake: bool = False) -> None:
    bridge = SessionBridge(config=config, fake=fake)
    asyncio.run(_serve_stdio(bridge))
