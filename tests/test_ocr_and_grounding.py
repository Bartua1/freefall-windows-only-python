"""Tests for Gemma-4 norm1000 detection, double #N elements, OCR segmentation, and Brain grounding."""

from __future__ import annotations

import asyncio
import io
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from freefall.act.backend import DryRunBackend
from freefall.act.executor import Executor
from freefall.act.interrupt import ESC_KEYCODE, UserInputMonitor
from freefall.act.open_win import _normalize_bare_url
from freefall.brain import Brain, BrainConfig
import freefall.capture.confirm_win as confirm_win
from freefall.capture.gdi_win import FakeCaptureBackend
from freefall.capture.highlight_win import ScreenHighlightHandle, resolve_command_target
from freefall.capture.ocr_win import ocr_items_to_element_table, split_ocr_words
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import Command, LineParser, model_space, parse_line
from freefall.config import ConfigError, load_config
from freefall.elements import ElementStore, ElementTable
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import CHECK_VERBS, SafetyGate, Verdict
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame


def _make_jpeg(w: int = 1280, h: int = 720) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (30, 35, 45)).save(buf, format="JPEG", quality=70)
    return buf.getvalue()


class TestModelSpaceAndElementDouble(unittest.TestCase):
    def test_gemma4_uses_norm1000(self) -> None:
        for mid in (
            "gemma-4",
            "gemma-4-26b-a4b",
            "google/gemma-4-26b-a4b-it",
            "gemma4:26b",
            "qwen3-vl-8b",
            "gemini-2.5-flash",
        ):
            self.assertEqual(model_space(mid), "norm1000", mid)

        for mid in ("qwen2.5-vl-7b", "gpt-4o", "gemma3:12b"):
            self.assertEqual(model_space(mid), "pixels", mid)

    def test_double_element_parse_gate_highlight_and_execute(self) -> None:
        table = ElementTable(
            table="t1",
            frame_seq=1,
            width=1280,
            height=720,
            elements={
                1: {"role": "text", "title": "Inbox", "x": 80, "y": 140, "w": 60, "h": 24, "enabled": True},
                2: {"role": "text", "title": "Alvaro", "x": 400, "y": 220, "w": 120, "h": 28, "enabled": True},
            },
        )
        cmd = parse_line("double #2", width=1280, height=720, elements=table)
        self.assertIsNotNone(cmd)
        self.assertEqual(cmd.verb, "el_double")
        self.assertEqual(cmd.raw, "double #2")

        # Valid inside LineParser even under norm1000 space
        parser = LineParser(width=1280, height=720, space="norm1000", elements=table)
        parsed = parser.feed("double #2\n")
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].verb, "el_double")

        # Safety gate & pre-confirm target highlight both cover el_double
        self.assertIn("el_double", CHECK_VERBS)
        disp = DisplayGeometry(1, 0.0, 0.0, 1920.0, 1080.0, 1.0, True)
        frame = Frame(jpeg=b"x", width=1280, height=720, t=0.0, display=disp, seq=1)
        target = resolve_command_target(cmd, frame)
        self.assertIsNotNone(target)
        assert target is not None
        self.assertEqual(target["kind"], "element")
        self.assertIn("box", target)

        verdict = asyncio.run(SafetyGate(None, mode="mutating", live=False).check(cmd, frame))
        self.assertEqual(verdict.action, "allow")

        # Executor emits double click mapped from 1280x720 screenshot center (460, 234) -> 1920x1080 display
        backend = DryRunBackend()
        ex = Executor(backend, SessionClock(), live=False)
        res = asyncio.run(ex.execute(cmd, frame))
        self.assertIsNone(res.error)
        downs = [e for e in res.events if e.kind == "mouse_down"]
        self.assertEqual(len(downs), 2)
        self.assertEqual(downs[0].x, 690.8)
        self.assertEqual(downs[0].y, 351.8)


class TestOcrSegmentationAndElementTable(unittest.TestCase):
    def test_split_ocr_words_separates_tabs_and_keeps_phrases(self) -> None:
        words = [
            {"text": "Inbox", "x": 20, "y": 12, "w": 42, "h": 14},
            {"text": "-", "x": 68, "y": 12, "w": 8, "h": 14},
            {"text": "Outlook", "x": 82, "y": 12, "w": 64, "h": 14},
            # Wide gap between browser tabs:
            {"text": "Daisei", "x": 260, "y": 12, "w": 48, "h": 14},
            {"text": "-", "x": 314, "y": 12, "w": 8, "h": 14},
            {"text": "NAT", "x": 328, "y": 12, "w": 32, "h": 14},
            # Another tab:
            {"text": "GitHub", "x": 470, "y": 12, "w": 55, "h": 14},
        ]
        segs = split_ocr_words(words)
        self.assertEqual([s["text"] for s in segs], ["Inbox - Outlook", "Daisei - NAT", "GitHub"])
        self.assertEqual((segs[1]["x"], segs[1]["w"]), (260, 100))

    def test_ocr_items_scale_deduplicate_sort_and_truncate(self) -> None:
        frame = Frame(jpeg=b"x", width=1280, height=720, t=0.0, seq=3)
        base = ElementTable(
            table="base",
            frame_seq=3,
            width=1280,
            height=720,
            elements={
                1: {"role": "button", "title": "Send", "x": 100, "y": 200, "w": 60, "h": 30, "enabled": True},
            },
        )
        items = [
            {"text": "|", "x": 10, "y": 10, "w": 3, "h": 14},  # single-char punctuation noise -> dropped
            {"text": "Send", "x": 150, "y": 300, "w": 90, "h": 45},  # maps to (100,200 60x30) -> deduped
            {"text": "Alvaro", "x": 600, "y": 300, "w": 120, "h": 36},  # maps to (400,200 80x24)
            {"text": "Daisei - NAT", "x": 1200, "y": 27, "w": 150, "h": 24},  # maps to (800,18 100x16)
            {"text": "Extra Item", "x": 300, "y": 600, "w": 150, "h": 30},
        ]
        tbl = ocr_items_to_element_table(
            items,
            src_width=1920,
            src_height=1080,
            frame=frame,
            base_table=base,
            max_elements=3,
        )
        self.assertIsNotNone(tbl)
        assert tbl is not None
        self.assertTrue(tbl.truncated)
        self.assertEqual(len(tbl), 3)
        # #1 preserved from base_table; #2 sorted by top row ("Daisei - NAT"); #3 "Alvaro"
        self.assertEqual(tbl.get(1)["title"], "Send")
        self.assertEqual(tbl.get(2)["title"], "Daisei - NAT")
        self.assertEqual((tbl.get(2)["x"], tbl.get(2)["y"], tbl.get(2)["w"], tbl.get(2)["h"]), (800, 18, 100, 16))
        self.assertEqual(tbl.get(3)["title"], "Alvaro")
        self.assertEqual((tbl.get(3)["x"], tbl.get(3)["y"], tbl.get(3)["w"], tbl.get(3)["h"]), (400, 200, 80, 24))


class TestBrainWithOcrRefreshAndConfig(unittest.TestCase):
    def test_brain_runs_element_commands_from_refresh_elements(self) -> None:
        disp = DisplayGeometry(1, 0.0, 0.0, 1920.0, 1080.0, 1.0, True)
        ring = FrameRing(size=4)
        frame = Frame(jpeg=_make_jpeg(1280, 720), width=1280, height=720, t=0.1, display=disp, changed=True)
        ring.push(frame)

        seen_prompts: list[str] = []

        class _ScriptProvider(FakeProvider):
            coordinate_space = "norm1000"

            def __init__(self) -> None:
                super().__init__("ocr-test", script='press #1\ndouble #2\ndone "opened"\n')

            async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
                seen_prompts.append(str(messages[-1].content))
                async for ch in super().stream(messages, images=images, tools=tools, max_tokens=max_tokens):
                    yield ch

        store = ElementStore()

        async def refresh(f: Frame) -> ElementTable:
            return ElementTable(
                table="ocr1",
                frame_seq=f.seq,
                width=f.width,
                height=f.height,
                elements={
                    1: {"role": "text", "title": "Inbox", "x": 40, "y": 100, "w": 60, "h": 20, "enabled": True},
                    2: {"role": "text", "title": "Alvaro", "x": 400, "y": 200, "w": 100, "h": 30, "enabled": True},
                },
            )

        ex = Executor(DryRunBackend(), SessionClock(), live=False)
        gate = SafetyGate(None, mode="off", live=False)
        brain = Brain(
            provider=_ScriptProvider(),
            decider=None,
            ring=ring,
            executor=ex,
            gate=gate,
            clock=SessionClock(),
            config=BrainConfig(dry_run=True, max_turns=2, coordinate_space="auto"),
            printer=lambda _m: None,
            elements=store,
            refresh_elements=refresh,
        )
        res = asyncio.run(brain.run("Open Alvaro email"))
        self.assertEqual(res.status, "done")
        self.assertTrue(any(c.startswith("press #1") for c in brain.confirmed), brain.confirmed)
        self.assertTrue(any(c.startswith("double #2") for c in brain.confirmed), brain.confirmed)
        self.assertTrue(seen_prompts and '#1 text "Inbox"' in seen_prompts[0])
        self.assertTrue(FakeCaptureBackend().grab_full(disp).size == (1280, 720))

    def test_ocr_and_coordinate_space_config_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "freefall.json"
            p.write_text(
                json.dumps(
                    {
                        "coordinate_space": "norm1000",
                        "ocr_grounding": False,
                        "ocr_max_elements": 80,
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(p)
            self.assertEqual(cfg.coordinate_space, "norm1000")
            self.assertFalse(cfg.ocr_grounding)
            self.assertEqual(cfg.ocr_max_elements, 80)

            p.write_text(json.dumps({"ocr_max_elements": 500}), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(p)

            p.write_text(json.dumps({"coordinate_space": "bogus"}), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(p)


class TestNonActivatingConfirmMonitorAndBareUrl(unittest.TestCase):
    def test_user_input_monitor_pause_resume_and_escape_killswitch(self) -> None:
        ks = KillSwitch(window_s=1.0)
        mon = UserInputMonitor(ks)
        mon.pause()
        # Mouse & key events during pause must not bump user_events
        mon.handle("mouse_move", None, tagged=False, now=10.0)
        mon.handle("mouse_down", None, tagged=False, now=10.1)
        mon.handle("key_down", 0x41, tagged=False, now=10.2)
        self.assertEqual(mon.user_events, 0)

        # Simulated resume + 0.25s grace period suppresses events right at grace boundary
        mon._paused = False
        mon._resume_at = 20.25
        mon.handle("mouse_down", None, tagged=False, now=20.10)
        self.assertEqual(mon.user_events, 0)
        # Once past grace window, user events increment normally
        mon.handle("key_down", 0x41, tagged=False, now=20.30)
        self.assertEqual(mon.user_events, 1)

        # Double-Esc killswitch MUST still trigger even while paused
        mon.pause()
        mon.handle("key_down", ESC_KEYCODE, tagged=False, now=30.0)
        mon.handle("key_down", ESC_KEYCODE, tagged=False, now=30.2)
        self.assertTrue(ks.stopped)

    def test_popup_rect_placement_dodges_target_and_buttons(self) -> None:
        primary = DisplayGeometry(1, 0.0, 0.0, 1920.0, 1080.0, 1.0, True)
        rx, ry, rw, rh = confirm_win.compute_confirm_popup_rect(primary, None)
        self.assertEqual((rw, rh), (confirm_win.POPUP_W, confirm_win.POPUP_H))
        self.assertEqual(rx, (1920 - rw) // 2)
        self.assertEqual(ry, 44)

        # Overlapping target at top-center pushes popup toward bottom of monitor
        rx2, ry2, _, _ = confirm_win.compute_confirm_popup_rect(primary, (960, 100))
        self.assertGreater(ry2, 500)

        # Secondary negative-origin monitor stays inside its bounds
        sec = DisplayGeometry(2, -1920.0, 0.0, 1920.0, 1080.0, 1.0, False)
        sx, sy, sw, sh = confirm_win.compute_confirm_popup_rect(sec, None)
        self.assertLess(sx, 0)
        self.assertGreaterEqual(sx, -1920)
        self.assertGreaterEqual(sy, 0)

        allow_r, deny_r = confirm_win.popup_button_rects(sw, sh)
        self.assertLess(deny_r[2], allow_r[0])  # Deny strictly left of Allow, non-overlapping
        self.assertEqual(allow_r[1], deny_r[1])

    def test_confirm_nonactivating_lifecycle_pause_highlight_and_focus_restore(self) -> None:
        disp = DisplayGeometry(1, 0.0, 0.0, 1920.0, 1080.0, 1.0, True)
        frame = Frame(jpeg=b"x", width=1280, height=720, t=0.0, display=disp, seq=1)
        cmd = Command("click", {"x": 640, "y": 360, "button": "left", "count": 1}, "click 640 360")
        verdict = Verdict("confirm", "test confirmation")

        ks = KillSwitch()
        mon = UserInputMonitor(ks)
        events: list[str] = []
        created_hl: list[ScreenHighlightHandle] = []

        orig_pause = mon.pause
        orig_resume = mon.resume

        def track_pause():
            events.append("pause")
            orig_pause()

        def track_resume(grace_s: float = 0.25):
            events.append("resume")
            orig_resume(grace_s=grace_s)

        mon.pause = track_pause  # type: ignore[method-assign]
        mon.resume = track_resume  # type: ignore[method-assign]

        def spy_hl(*_args, **kwargs):
            h = ScreenHighlightHandle((0, 0, 10, 10), stop_fn=lambda: events.append("hl_stop"))
            created_hl.append(h)
            events.append("hl_start")
            return h

        restore_calls: list[int | None] = []

        async def _run() -> None:
            with patch.object(confirm_win, "start_click_target_highlight", side_effect=spy_hl), patch.object(
                confirm_win, "get_foreground_hwnd", return_value=12345
            ), patch.object(
                confirm_win,
                "restore_window_focus",
                side_effect=lambda h, **_kw: restore_calls.append(h) or True,
            ), patch.object(confirm_win.sys, "platform", "win32"):
                with patch.object(confirm_win, "show_nonactivating_confirm_win", return_value=True):
                    ok = await confirm_win.confirm_nonactivating(cmd, verdict, frame, display=disp, monitor=mon)
                    self.assertTrue(ok)
                    self.assertEqual(restore_calls, [12345])
                    self.assertFalse(created_hl[0].active)

                with patch.object(confirm_win, "show_nonactivating_confirm_win", return_value=False):
                    ok2 = await confirm_win.confirm_nonactivating(cmd, verdict, frame, display=disp, monitor=mon)
                    self.assertFalse(ok2)
                    self.assertEqual(restore_calls, [12345])  # not called on deny

        asyncio.run(_run())
        self.assertEqual(events[:4], ["hl_start", "pause", "hl_stop", "resume"])

    def test_normalize_bare_url_handles_domains_and_ignores_files(self) -> None:
        self.assertEqual(_normalize_bare_url("gmail.com"), "https://gmail.com")
        self.assertEqual(_normalize_bare_url("docs.python.org/3/"), "https://docs.python.org/3/")
        self.assertIsNone(_normalize_bare_url("Word"))
        self.assertIsNone(_normalize_bare_url("report.docx"))
        self.assertIsNone(_normalize_bare_url("notes.txt"))


if __name__ == "__main__":
    unittest.main()
