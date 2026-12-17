"""Tests for Gemma-4 norm1000 detection, double #N elements, OCR segmentation, and Brain grounding."""

from __future__ import annotations

import asyncio
import io
import json
import pathlib
import tempfile
import unittest

from PIL import Image

from freefall.act.backend import DryRunBackend
from freefall.act.executor import Executor
from freefall.brain import Brain, BrainConfig
from freefall.capture.gdi_win import FakeCaptureBackend
from freefall.capture.highlight_win import resolve_command_target
from freefall.capture.ocr_win import ocr_items_to_element_table, split_ocr_words
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import LineParser, model_space, parse_line
from freefall.config import ConfigError, load_config
from freefall.elements import ElementStore, ElementTable
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import CHECK_VERBS, SafetyGate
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


if __name__ == "__main__":
    unittest.main()
