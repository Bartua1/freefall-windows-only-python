"""OS input backend selector: DryRunBackend records events, WindowsBackend posts them."""

from __future__ import annotations

from .events import OSEvent


class DryRunBackend:
    name = "dry-run"

    def __init__(self) -> None:
        self.events: list[OSEvent] = []

    def post(self, e: OSEvent) -> None:
        self.events.append(e)


def live_backend():
    from .windows import WindowsBackend

    return WindowsBackend()


def make_input_backend(live: bool):
    return live_backend() if live else DryRunBackend()
