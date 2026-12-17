"""Tests for Windows ctypes backends (import-safe on POSIX), mapping, executor, and privacy."""

from __future__ import annotations

import asyncio
import io
import unittest

from PIL import Image, ImageDraw

from freefall._win32 import OUR_TAG
from freefall.act.backend import DryRunBackend
from freefall.act.events import HeldState, OSEvent, plan_events, release_all
from freefall.act.executor import Executor
from freefall.act.interrupt import ESC_KEYCODE, UserInputMonitor
from freefall.act.interrupt_win import KBDLLHOOKSTRUCT, MSLLHOOKSTRUCT, WM_KEYDOWN, WM_LBUTTONDOWN, key_event, mouse_event
from freefall.act.mapping import Mapping
from freefall.act.open_win import image_to_dib_bytes
from freefall.act.uia_win import map_win_class_to_role
from freefall.act.windows import VK_NAMES, WindowsBackend, normalize_absolute
from freefall.capture.displays_win import _display_number
from freefall.clock import SessionClock
from freefall.commands import Command
from freefall.privacy import FrameGuard, lit_outside_rects
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame


class TestWindowsBackendsAndExecutor(unittest.TestCase):
    def test_normalize_absolute_and_vk_names(self) -> None:
        self.assertEqual(normalize_absolute(0, 0, 0, 0, 1920, 1080), (0, 0))
        self.assertEqual(normalize_absolute(1919, 1079, 0, 0, 1920, 1080), (65535, 65535))
        # Multi-monitor negative origin
        self.assertEqual(normalize_absolute(-1920, 0, -1920, 0, 3840, 1080), (0, 0))
        self.assertIn("control", VK_NAMES)
        self.assertIn("return", VK_NAMES)
        self.assertEqual(WindowsBackend.max_type_chars, 1000)

    def test_mapping_and_plan_events(self) -> None:
        disp = DisplayGeometry(1, -1920.0, 0.0, 1920.0, 1080.0, 1.0, False)
        frame = Frame(jpeg=b"", width=1280, height=720, t=0.0, display=disp)
        m = Mapping.for_frame(frame)
        gx, gy = m.to_global(640, 360)
        self.assertLess(gx, 0.0)
        self.assertGreater(gy, 0.0)

        held = HeldState()
        evs = plan_events(Command("press", {"keys": ["control", "t"]}, "press ctrl+t"), m, held)
        self.assertEqual([e.kind for e in evs], ["key_down", "key_down", "key_up", "key_up"])
        held.keys.append("shift")
        held.button = "left"
        rel = release_all(held)
        self.assertEqual([e.kind for e in rel], ["mouse_up", "key_up"])

    def test_interrupt_win_filters_our_tag_and_triggers_killswitch(self) -> None:
        kb_ours = KBDLLHOOKSTRUCT(vkCode=ESC_KEYCODE, scanCode=1, flags=0, time=0, dwExtraInfo=OUR_TAG)
        self.assertEqual(key_event(WM_KEYDOWN, kb_ours), ("key_down", ESC_KEYCODE, True))

        kb_user = KBDLLHOOKSTRUCT(vkCode=ESC_KEYCODE, scanCode=1, flags=0, time=0, dwExtraInfo=0)
        self.assertEqual(key_event(WM_KEYDOWN, kb_user), ("key_down", ESC_KEYCODE, False))

        ms_user = MSLLHOOKSTRUCT(mouseData=0, flags=0, time=0, dwExtraInfo=0)
        self.assertEqual(mouse_event(WM_LBUTTONDOWN, ms_user), ("mouse_down", False))

        ks = KillSwitch(window_s=1.0)
        mon = UserInputMonitor(ks)
        mon.handle("key_down", ESC_KEYCODE, tagged=True, now=1.0)
        self.assertEqual(mon.user_events, 0)
        mon.handle("key_down", ESC_KEYCODE, tagged=False, now=1.0)
        mon.handle("key_down", ESC_KEYCODE, tagged=False, now=1.3)
        self.assertTrue(ks.stopped)

    def test_display_number_and_uia_roles_and_dib(self) -> None:
        self.assertEqual(_display_number(r"\\.\DISPLAY2", 1), 2)
        self.assertEqual(_display_number("unknown", 3), 3)
        self.assertEqual(map_win_class_to_role("Button"), "button")
        self.assertEqual(map_win_class_to_role("RichEdit50W"), "textarea")
        img = Image.new("RGB", (32, 32), (10, 20, 30))
        dib = image_to_dib_bytes(img)
        self.assertGreater(len(dib), 40)

    def test_executor_element_expansion_and_dry_run(self) -> None:
        backend = DryRunBackend()
        ex = Executor(backend, SessionClock(), live=False)
        frame = Frame(jpeg=b"", width=1280, height=720, t=0.0)
        cmd = Command(
            "el_type",
            {"el": 1, "element": {"role": "textfield", "x": 100, "y": 50, "w": 80, "h": 30}, "text": "hello"},
            'type #1 "hello"',
        )
        res = asyncio.run(ex.execute(cmd, frame))
        self.assertIsNone(res.error)
        self.assertTrue(any(e.kind == "mouse_down" for e in res.events))
        self.assertTrue(any(e.kind == "unicode" and e.text == "hello" for e in res.events))

    def test_frame_guard_private_mode(self) -> None:
        img = Image.new("RGB", (320, 180), (0, 0, 0))
        ImageDraw.Draw(img).rectangle((20, 20, 120, 100), fill=(220, 220, 220))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        jpeg = buf.getvalue()

        self.assertLess(lit_outside_rects(jpeg, [[20, 20, 100, 80]]), 0.01)
        guard = FrameGuard(rects=[[20, 20, 100, 80]], size=(320, 180))
        self.assertTrue(guard(jpeg))

        # Lit pixel outside window rect trips the guard
        img2 = img.copy()
        ImageDraw.Draw(img2).rectangle((200, 100, 300, 170), fill=(250, 250, 250))
        buf2 = io.BytesIO()
        img2.save(buf2, format="JPEG", quality=90)
        self.assertFalse(guard(buf2.getvalue()))
        self.assertIsNotNone(guard.tripped)


if __name__ == "__main__":
    unittest.main()
