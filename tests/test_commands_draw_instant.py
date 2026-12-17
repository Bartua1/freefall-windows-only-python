"""Tests for command grammar, norm1000 scaling, draw grammar, open_links, and instant commands."""

from __future__ import annotations

import unittest

from freefall import instant
from freefall.commands import NORM1000, Command, LineParser, Rejected, parse_all, parse_line
from freefall.elements import ElementTable
from freefall.open_links import instant_link, link_error


class TestCommandsAndDraw(unittest.TestCase):
    def test_line_parser_pixels_and_norm1000(self) -> None:
        cmds = parse_all('click 640 360\ntype "hello"\npress ctrl+t\ndone "ok"\n', width=1280, height=720)
        self.assertEqual([c.verb for c in cmds if isinstance(c, Command)], ["click", "type", "press", "done"])

        norm_cmds = parse_all("click 500 500\n", width=1280, height=720, space=NORM1000)
        self.assertIsInstance(norm_cmds[0], Command)
        self.assertEqual(norm_cmds[0].args["x"], 640)
        self.assertEqual(norm_cmds[0].args["y"], 360)

        bad = parse_line("click 2000 100", width=1280, height=720)
        self.assertIsInstance(bad, Rejected)

    def test_element_commands_and_draw_secret_refusal(self) -> None:
        table = ElementTable("t1", 1, 1280, 720, {1: {"role": "button", "title": "Search", "x": 100, "y": 50, "w": 80, "h": 30}})
        p = LineParser(width=1280, height=720, elements=table)
        res = p.feed('press #1\nbox 10 20 100 40 "Step 1"\nanswer "Enter your password now"\n')
        self.assertIsInstance(res[0], Command)
        self.assertEqual(res[0].verb, "el_press")
        self.assertIsInstance(res[1], Command)
        self.assertEqual(res[1].verb, "box")
        self.assertIsInstance(res[2], Rejected)


class TestOpenLinksAndInstant(unittest.TestCase):
    def test_open_links(self) -> None:
        self.assertEqual(instant_link("example.com"), "https://example.com")
        self.assertIsNone(instant_link("notepad.exe"))
        self.assertIsNone(instant_link("report.txt"))
        self.assertIsNone(link_error("https://example.com/path"))
        self.assertIsNotNone(link_error("javascript:alert(1)"))
        self.assertIsNone(link_error("mailto:sam@example.com?subject=Hi"))

    def test_instant_windows_shortcuts_and_repeat(self) -> None:
        z_in = instant.match("zoom in", platform="windows")
        self.assertIsNotNone(z_in)
        self.assertEqual(instant.plan(z_in, 1280, 720), ["press control+="])

        # Browser-only shortcut requires a known browser app
        self.assertIsNone(instant.match("new tab", platform="windows", app="notepad.exe"))
        nt = instant.match("new tab", platform="windows", app="msedge.exe")
        self.assertIsNotNone(nt)
        self.assertEqual(instant.plan(nt, 1280, 720), ["press control+t"])

        # Spanish browser shortcut
        back = instant.match("atrás", platform="windows", app="chrome.exe")
        self.assertIsNotNone(back)
        self.assertEqual(instant.plan(back, 1280, 720), ["press alt+left"])

        # Repeat scroll within 15s
        rep = instant.match("a little more", last_scroll=(10.0, 0, 360), now=12.0, platform="windows")
        self.assertIsNotNone(rep)
        self.assertEqual(instant.plan(rep, 1280, 720), ["scroll 640 360 0 180"])


if __name__ == "__main__":
    unittest.main()
