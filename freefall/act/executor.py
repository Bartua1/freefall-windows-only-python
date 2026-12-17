"""Executor: runs validated commands as Windows OS input (live) or records them (dry-run)."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Callable

from ..clock import SessionClock
from ..commands import ELEMENT_VERBS, Command
from ..safety.killswitch import KillSwitch
from ..types import Frame
from .events import HeldState, OSEvent, plan_events, release_all
from .mapping import Mapping

INPUT_VERBS = {"move", "click", "double", "drag", "scroll", "type", "press", "hold", "release", "wait"}


def type_refusal(n: int, limit: int) -> str | None:
    if n <= limit:
        return None
    return (
        f"type of {n} characters refused: this computer types at most {limit} characters in one "
        f"type line. Nothing was typed. Split the text into type lines of at most {limit} characters each."
    )


@dataclass
class ExecResult:
    command: Command
    events: list[OSEvent] = field(default_factory=list)
    posted_t: float | None = None
    posted_client_t: float | None = None
    injected: bool = False
    error: str | None = None
    opened_app: str | None = None


class Executor:
    def __init__(
        self,
        backend,
        clock: SessionClock,
        killswitch: KillSwitch | None = None,
        live: bool = False,
        *,
        allow_open_links: bool = True,
    ):
        self.backend = backend
        self.clock = clock
        self.killswitch = killswitch or KillSwitch()
        self.live = live
        self.allow_open_links = allow_open_links
        self.user_event_count: Callable[[], int] | None = None
        self.held = HeldState()
        self.pointer: tuple[float, float] | None = None
        self.pressed_at: tuple[float, float] | None = None

    def _expand_element_command(self, cmd: Command) -> list[Command] | None:
        """Translate `#N` element commands into coordinate clicks/typing on Windows."""
        el = cmd.args.get("element")
        if not isinstance(el, dict):
            return None
        cx = int(el["x"] + el["w"] // 2)
        cy = int(el["y"] + el["h"] // 2)
        if cmd.verb in ("el_press", "el_focus"):
            return [Command("click", {"x": cx, "y": cy, "button": "left", "count": 1}, f"click {cx} {cy}")]
        if cmd.verb == "el_double":
            return [Command("double", {"x": cx, "y": cy}, f"double {cx} {cy}")]
        if cmd.verb == "el_type":
            return [
                Command("click", {"x": cx, "y": cy, "button": "left", "count": 1}, f"click {cx} {cy}"),
                Command("type", {"text": cmd.args["text"]}, cmd.raw),
            ]
        return None

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        res = ExecResult(cmd)
        if cmd.verb == "open":
            if not self.live:
                res.posted_t = self.clock.now()
                res.opened_app = cmd.args.get("text")
                return res
            from .open_win import open_target

            try:
                opened = await asyncio.to_thread(
                    open_target, cmd.args["text"], allow_links=self.allow_open_links
                )
            except Exception as exc:
                res.error = str(exc)
                return res
            res.opened_app = opened
            res.posted_t = self.clock.now()
            res.injected = True
            return res

        if cmd.verb == "copy":
            if not self.live:
                res.posted_t = self.clock.now()
                return res
            if frame is None:
                res.error = "copy needs a screen frame"
                return res
            from .open_win import copy_region_to_clipboard

            try:
                await asyncio.to_thread(
                    copy_region_to_clipboard,
                    frame,
                    cmd.args["x"],
                    cmd.args["y"],
                    cmd.args["w"],
                    cmd.args["h"],
                )
            except Exception as exc:
                res.error = str(exc)
                return res
            res.posted_t = self.clock.now()
            res.injected = True
            return res

        cmds_to_plan: list[Command] = [cmd]
        if cmd.verb in ELEMENT_VERBS:
            expanded = self._expand_element_command(cmd)
            if expanded is None:
                res.error = "element command has no target bounds"
                return res
            cmds_to_plan = expanded
        elif cmd.verb not in INPUT_VERBS:
            res.posted_t = self.clock.now()
            return res

        limit = getattr(self.backend, "max_type_chars", None)
        for sub_cmd in cmds_to_plan:
            if sub_cmd.verb == "type" and limit is not None:
                res.error = type_refusal(len(sub_cmd.args.get("text", "")), limit)
                if res.error:
                    return res

        try:
            mapping = Mapping.for_frame(frame) if frame is not None else None
            held_copy = deepcopy(self.held)
            planned: list[OSEvent] = []
            for sub_cmd in cmds_to_plan:
                planned.extend(plan_events(sub_cmd, mapping, held_copy))
            res.events = planned
        except Exception as exc:
            res.error = str(exc)
            return res

        try:
            await self._post_events(res)
        except BaseException:
            self.release_all()
            raise
        if res.error:
            self.release_all()
        res.posted_t = self.clock.now()
        res.injected = self.live and res.error is None
        return res

    async def _post_events(self, res: ExecResult) -> None:
        prev: OSEvent | None = None
        count = self.user_event_count if self.live and res.command.verb in ("type", "el_type") else None
        before = count() if count is not None else 0
        posted = 0
        for index, ev in enumerate(res.events, 1):
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            if ev.kind == "sleep":
                await asyncio.sleep(ev.ms / 1000.0)
                continue
            if self.live and prev is not None and prev.kind == "mouse_move" and ev.kind == "mouse_down":
                await asyncio.sleep(0.015)
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            self.backend.post(ev)
            posted = index
            if self.live and ev.kind == "unicode":
                await asyncio.sleep(0)
                if self.killswitch.stopped:
                    res.error = "stopped by kill switch"
                    break
                if count is not None and count() != before:
                    res.error = "typing interrupted by user input"
                    break
            if ev.kind == "key_down" and ev.key not in self.held.keys:
                self.held.keys.append(ev.key)
            elif ev.kind == "key_up" and ev.key in self.held.keys:
                self.held.keys.remove(ev.key)
            elif ev.kind == "mouse_down":
                self.held.button = ev.button
                self.pressed_at = (ev.x, ev.y) if ev.x is not None and ev.y is not None else self.pointer
            elif ev.kind == "mouse_up":
                self.held.button = None
                self.pressed_at = None
            if ev.x is not None and ev.y is not None:
                self.pointer = (ev.x, ev.y)
            prev = ev
        if self.live and res.error:
            del res.events[posted:]

    def release_all(self) -> list[OSEvent]:
        back = self.pressed_at if self.held.button else None
        self.pressed_at = None
        evs = release_all(self.held)
        if back is not None:
            x, y = back
            evs = [OSEvent("mouse_drag", x, y, button=evs[0].button)] + [
                OSEvent("mouse_up", x, y, button=e.button) if e.kind == "mouse_up" else e for e in evs
            ]
            self.pointer = back
        for ev in evs:
            try:
                self.backend.post(ev)
            except Exception:
                pass
        return evs
