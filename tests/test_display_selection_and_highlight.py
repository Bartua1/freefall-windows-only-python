"""Tests for multi-monitor EDID metadata, persistent display selection, and border highlighting."""

from __future__ import annotations

import asyncio
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from freefall.capture.displays_win import _parse_edid_info, fake_displays, resolve_display
from freefall.capture.highlight_win import (
    CONFIRM_TARGET_COLOR,
    PREVIEW_COLOR,
    ScreenHighlightHandle,
    confirm_with_target_highlight,
    highlight_display_once,
    resolve_command_target,
    rgb_to_colorref,
    start_click_target_highlight,
    start_display_highlight,
)
from freefall.commands import Command
from freefall.config import load_config, resolve_save_config_path, save_selected_display
from freefall.types import DisplayGeometry, Frame

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _craft_edid(pnp: str, numeric_serial: int, model_name: str, serial_str: str) -> bytes:
    buf = bytearray(128)
    buf[0:8] = b"\x00\xff\xff\xff\xff\xff\xff\x00"
    c1 = ord(pnp[0]) - ord("A") + 1
    c2 = ord(pnp[1]) - ord("A") + 1
    c3 = ord(pnp[2]) - ord("A") + 1
    word = (c1 << 10) | (c2 << 5) | c3
    buf[8] = (word >> 8) & 0xFF
    buf[9] = word & 0xFF
    buf[12:16] = numeric_serial.to_bytes(4, byteorder="little", signed=False)

    def write_desc(offset: int, tag: int, text: str) -> None:
        buf[offset : offset + 5] = bytes([0, 0, 0, tag, 0])
        raw = (text + "\n").encode("latin1")[:13]
        raw = raw.ljust(13, b" ")
        buf[offset + 5 : offset + 18] = raw

    write_desc(54, 0xFC, model_name)
    write_desc(72, 0xFF, serial_str)
    return bytes(buf)


class TestDisplayGeometryAndEdid(unittest.TestCase):
    def test_backwards_compatibility_and_short_label(self) -> None:
        d_plain = DisplayGeometry(1, 0.0, 0.0, 1920.0, 1080.0, 1.0, True)
        self.assertEqual(d_plain.short_label(), "Screen 1 (1920x1080) [Primary]")

        d_rich = DisplayGeometry(
            2,
            -1920.0,
            0.0,
            1920.0,
            1080.0,
            1.0,
            False,
            name="Dell U2419H (1920x1080)",
            hardware_id="dell-u2419h-xyz",
        )
        self.assertEqual(d_rich.short_label(), "Screen 2: Dell U2419H (1920x1080)")

    def test_parse_edid_info_extracts_brand_model_and_serial(self) -> None:
        edid_dell = _craft_edid("DEL", 0x1234ABCD, "DELL U2419H", "ABC123456")
        info = _parse_edid_info(edid_dell)
        self.assertEqual(info["pnp_id"], "DEL")
        self.assertEqual(info["brand"], "Dell")
        self.assertEqual(info["model"], "DELL U2419H")
        self.assertEqual(info["serial"], "ABC123456")

        edid_lg = _craft_edid("GSM", 0x0000BEEF, "LG ULTRAGEAR", "")
        # Clear 0xFF descriptor so numeric serial from bytes 12-15 is preserved
        buf = bytearray(edid_lg)
        buf[72:90] = b"\x00" * 18
        info_lg = _parse_edid_info(bytes(buf))
        self.assertEqual(info_lg["pnp_id"], "GSM")
        self.assertEqual(info_lg["brand"], "LG")
        self.assertEqual(info_lg["model"], "LG ULTRAGEAR")
        self.assertEqual(info_lg["serial"], "BEEF")


class TestResolveAndPersistDisplay(unittest.TestCase):
    def setUp(self) -> None:
        self.displays = [
            DisplayGeometry(
                1,
                0.0,
                0.0,
                1920.0,
                1080.0,
                1.0,
                True,
                name="Dell U2419H (1920x1080)",
                hardware_id="dell-u2419h-111",
                brand="Dell",
                model="Dell U2419H",
                device_name="\\\\.\\DISPLAY1",
            ),
            DisplayGeometry(
                2,
                -1920.0,
                0.0,
                1920.0,
                1080.0,
                1.0,
                False,
                name="LG 27GL850 (1920x1080)",
                hardware_id="lg-27gl850-222",
                brand="LG",
                model="LG 27GL850",
                device_name="\\\\.\\DISPLAY2",
            ),
        ]

    def test_resolve_by_uid_even_when_display_index_shifts(self) -> None:
        # Ask for display_id=99 but matching display_uid: UID wins cleanly
        picked = resolve_display(self.displays, display_id=99, display_uid="lg-27gl850-222")
        self.assertEqual(picked.display_id, 2)
        self.assertEqual(picked.x, -1920.0)

    def test_resolve_by_id_cursor_and_fallback(self) -> None:
        self.assertEqual(resolve_display(self.displays, display_id=2).hardware_id, "lg-27gl850-222")
        self.assertEqual(resolve_display(self.displays, display_id=0, cursor_pos=(-500.0, 200.0)).display_id, 2)
        self.assertEqual(resolve_display(self.displays, display_id=0, cursor_pos=(500.0, 200.0)).display_id, 1)
        self.assertEqual(resolve_display(self.displays, display_id=0).display_id, 1)
        with self.assertRaises(RuntimeError):
            resolve_display(self.displays, display_id=99)

    def test_save_selected_display_persists_to_freefall_json_and_resets_auto(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            proj_cfg = tmp_path / "freefall.json"
            proj_cfg.write_text('{"model": "fake:demo"}\n', encoding="utf-8")

            resolved = resolve_save_config_path(directory=tmp_path, global_config_dir=tmp_path / "global")
            self.assertEqual(resolved, proj_cfg.resolve())

            saved = save_selected_display(self.displays[1], directory=tmp_path, global_config_dir=tmp_path / "global")
            self.assertEqual(saved, proj_cfg.resolve())

            loaded = load_config(directory=tmp_path, global_config_dir=tmp_path / "global")
            self.assertEqual(loaded.display, 2)
            self.assertEqual(loaded.display_uid, "lg-27gl850-222")
            self.assertEqual(loaded.model, "fake:demo")

            save_selected_display(None, directory=tmp_path, global_config_dir=tmp_path / "global")
            reloaded = load_config(directory=tmp_path, global_config_dir=tmp_path / "global")
            self.assertEqual(reloaded.display, 0)
            self.assertEqual(reloaded.display_uid, "")

            # --global forces writing to global config dir
            g_saved = save_selected_display(
                self.displays[0],
                directory=tmp_path,
                global_config_dir=tmp_path / "global",
                use_global=True,
            )
            self.assertEqual(g_saved, (tmp_path / "global" / "freefall.json").resolve())


class TestScreenHighlightLifecycle(unittest.TestCase):
    def test_rgb_to_colorref_converts_bgr(self) -> None:
        self.assertEqual(rgb_to_colorref((0x12, 0x34, 0x56)), 0x00563412)
        self.assertEqual(rgb_to_colorref((0, 215, 0)), 0x0000D700)

    def test_highlight_handle_context_manager_and_auto_stop(self) -> None:
        logs: list[str] = []
        disp = fake_displays()[1]

        with start_display_highlight(disp, label="UnitTest", color_rgb=PREVIEW_COLOR, on_log=logs.append) as handle:
            self.assertIsInstance(handle, ScreenHighlightHandle)
            self.assertTrue(handle.active)
            self.assertEqual(handle.rect, (1280, 0, 1280, 720))
        self.assertFalse(handle.active)
        handle.stop()  # idempotent
        self.assertEqual(len(logs), 1)
        self.assertIn("UnitTest", logs[0])

        timed = highlight_display_once(disp, duration_s=0.06, label="Flash")
        self.assertTrue(timed.active)
        time.sleep(0.18)
        self.assertFalse(timed.active)


class TestConfirmClickTargetHighlight(unittest.TestCase):
    def _make_frame(self) -> Frame:
        disp = DisplayGeometry(2, -1920.0, 0.0, 1920.0, 1080.0, 1.0, False)
        return Frame(jpeg=b"x", width=1280, height=720, t=0.0, display=disp)

    def test_resolve_command_target_for_coordinates_elements_and_non_coords(self) -> None:
        frame = self._make_frame()

        click_cmd = Command("click", {"x": 640, "y": 360, "button": "left", "count": 1}, "click 640 360")
        t_click = resolve_command_target(click_cmd, frame)
        self.assertIsNotNone(t_click)
        assert t_click is not None
        self.assertLessEqual(abs(t_click["x"] - (-960)), 1)
        self.assertLessEqual(abs(t_click["y"] - 540), 1)
        self.assertEqual(t_click["kind"], "point")

        dbl_cmd = Command("double", {"x": 640, "y": 360}, "double 640 360")
        t_dbl = resolve_command_target(dbl_cmd, frame)
        self.assertIsNotNone(t_dbl)
        assert t_dbl is not None
        self.assertLessEqual(abs(t_dbl["x"] - (-960)), 1)

        drag_cmd = Command("drag", {"x1": 100, "y1": 200, "x2": 300, "y2": 400}, "drag 100 200 300 400")
        t_drag = resolve_command_target(drag_cmd, frame)
        self.assertIsNotNone(t_drag)
        assert t_drag is not None
        self.assertEqual(t_drag["kind"], "drag")
        self.assertIn("x2", t_drag)
        self.assertIn("y2", t_drag)

        el_cmd = Command("el_press", {"el": 3, "element": {"x": 600, "y": 320, "w": 80, "h": 40}}, "press #3")
        t_el = resolve_command_target(el_cmd, frame)
        self.assertIsNotNone(t_el)
        assert t_el is not None
        self.assertEqual(t_el["kind"], "element")
        self.assertIn("box", t_el)
        self.assertGreater(t_el["box"][2], 80)

        press_cmd = Command("press", {"keys": ["control", "w"]}, "press ctrl+w")
        self.assertIsNone(resolve_command_target(press_cmd, frame))
        self.assertIsNone(resolve_command_target(click_cmd, None))

    def test_start_click_target_highlight_lifecycle_and_timer(self) -> None:
        logs: list[str] = []
        with start_click_target_highlight(
            500, 300, label="CONFIRM • click 500 300", color_rgb=CONFIRM_TARGET_COLOR, on_log=logs.append
        ) as handle:
            self.assertTrue(handle.active)
            self.assertEqual(len(logs), 1)
            self.assertIn("500, 300", logs[0])
        self.assertFalse(handle.active)

        timed = start_click_target_highlight(100, 200, duration_s=0.06)
        self.assertTrue(timed.active)
        time.sleep(0.18)
        self.assertFalse(timed.active)

    def test_confirm_with_target_highlight_active_only_during_prompt(self) -> None:
        frame = self._make_frame()
        click_cmd = Command("click", {"x": 640, "y": 360, "button": "left", "count": 1}, "click 640 360")
        created: list[ScreenHighlightHandle] = []

        orig = start_click_target_highlight

        def spy(*args, **kwargs):
            h = orig(*args, **kwargs)
            created.append(h)
            return h

        async def _run_cases() -> None:
            with patch("freefall.capture.highlight_win.start_click_target_highlight", side_effect=spy):
                async def yes_confirm(_c, _v) -> bool:
                    self.assertEqual(len(created), 1)
                    self.assertTrue(created[0].active)
                    return True

                ok = await confirm_with_target_highlight(click_cmd, object(), frame, yes_confirm)
                self.assertTrue(ok)
                self.assertFalse(created[0].active)

                async def no_confirm(_c, _v) -> bool:
                    self.assertEqual(len(created), 2)
                    self.assertTrue(created[1].active)
                    return False

                ok2 = await confirm_with_target_highlight(click_cmd, object(), frame, no_confirm)
                self.assertFalse(ok2)
                self.assertFalse(created[1].active)

                async def boom_confirm(_c, _v) -> bool:
                    self.assertEqual(len(created), 3)
                    self.assertTrue(created[2].active)
                    raise RuntimeError("prompt timeout")

                with self.assertRaises(RuntimeError):
                    await confirm_with_target_highlight(click_cmd, object(), frame, boom_confirm)
                self.assertFalse(created[2].active)

                async def plain_yes(_c, _v) -> bool:
                    return True

                press_cmd = Command("press", {"keys": ["control", "w"]}, "press ctrl+w")
                ok3 = await confirm_with_target_highlight(press_cmd, object(), frame, plain_yes)
                self.assertTrue(ok3)
                self.assertEqual(len(created), 3)  # no new highlight for non-coordinate cmd

        asyncio.run(_run_cases())


class TestDisplaysCLI(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "freefall", *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_displays_list_select_highlight_and_run(self) -> None:
        res_list = self._run_cli("displays", "list", "--fake")
        self.assertEqual(res_list.returncode, 0, res_list.stderr)
        self.assertIn("Primary Display", res_list.stdout)
        self.assertIn("Secondary Display", res_list.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = pathlib.Path(tmp) / "freefall.json"
            res_sel = self._run_cli("displays", "select", "2", "--fake", "--config", str(cfg_file))
            self.assertEqual(res_sel.returncode, 0, res_sel.stderr)
            self.assertTrue(cfg_file.is_file())
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(data["display"], 2)
            self.assertEqual(data["display_uid"], "fake-secondary-2")

            res_list_sel = self._run_cli("displays", "list", "--fake", "--config", str(cfg_file))
            self.assertEqual(res_list_sel.returncode, 0, res_list_sel.stderr)
            self.assertIn("[selected]", res_list_sel.stdout)

        res_hl = self._run_cli("displays", "highlight", "2", "--duration", "0.08", "--fake")
        self.assertEqual(res_hl.returncode, 0, res_hl.stderr)
        self.assertIn("Highlighting", res_hl.stdout)

        res_run = self._run_cli("run", "--fake", "--dry-run", "--display", "2", "--text", "scroll down")
        self.assertEqual(res_run.returncode, 0, res_run.stderr)


if __name__ == "__main__":
    unittest.main()
