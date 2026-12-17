"""Listen-only Windows input monitor: real user input interrupts the agent, Esc x2 kills."""

from __future__ import annotations

import sys
import threading
import time
from typing import Callable

from ..safety.killswitch import KillSwitch

ESC_KEYCODE = 0x1B


class UserInputMonitor:
    def __init__(
        self,
        killswitch: KillSwitch,
        on_user_input: Callable[[str, int | None, float], None] | None = None,
        on_kill: Callable[[], None] | None = None,
    ):
        self.killswitch = killswitch
        self.on_user_input = on_user_input
        self.on_kill = on_kill
        self.last_user_input: float | None = None
        self.user_events = 0
        self.error: str | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._hook_thread_id: int | None = None
        self._paused = False
        self._resume_at = 0.0

    def pause(self) -> None:
        """Temporarily suppress user-input counting (e.g. while a confirmation popup is open)."""
        self._paused = True

    def resume(self, grace_s: float = 0.25) -> None:
        """Re-enable user-input counting after an optional settle grace window."""
        self._resume_at = time.monotonic() + max(0.0, float(grace_s))
        self._paused = False

    def is_paused(self, now: float | None = None) -> bool:
        """Return True while paused or within the post-resume settle grace window."""
        if self._paused:
            return True
        cur = time.monotonic() if now is None else now
        return cur < self._resume_at

    def handle(self, kind: str, keycode: int | None, tagged: bool, now: float | None = None) -> None:
        if tagged:
            return
        now = time.monotonic() if now is None else now
        if kind == "key_down" and keycode == ESC_KEYCODE:
            if self.killswitch.on_escape(now) and self.on_kill:
                self.on_kill()
                return
        if self.is_paused(now):
            return
        self.last_user_input = now
        self.user_events += 1
        if self.on_user_input:
            self.on_user_input(kind, keycode, now)

    def idle_for(self) -> float:
        if self.last_user_input is None:
            return float("inf")
        return time.monotonic() - self.last_user_input

    def _run(self) -> None:
        if sys.platform != "win32":
            self.error = "Windows low-level input monitor requires win32"
            self._ready.set()
            return
        try:
            from .interrupt_win import run_hook

            run_hook(self)
        except Exception as exc:
            self.error = f"Windows input monitor failed: {exc}"
            if self._ready.is_set():
                self.killswitch.trigger(self.error)
            self._ready.set()

    def start(self) -> "UserInputMonitor":
        self._thread = threading.Thread(target=self._run, name="freefall-input-tap", daemon=True)
        self._thread.start()
        if not self._ready.wait(2.0):
            self.error = "input monitor startup timed out"
        return self

    def stop(self) -> None:
        if sys.platform == "win32":
            from .interrupt_win import stop_hook

            stop_hook(self)
