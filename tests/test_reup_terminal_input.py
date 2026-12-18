from __future__ import annotations

import sys
import unittest
from unittest.mock import patch

from textual import events

if sys.platform != "win32":
    from ite.ui.reup.terminal_input import TerminalInput

_MOUSE = "\x1b[<35;42;8M"


@unittest.skipIf(sys.platform == "win32", "POSIX terminal driver")
class TerminalInputTests(unittest.TestCase):
    def test_damaged_mouse_burst_never_becomes_keys_at_any_read_boundary(self) -> None:
        data = "abc" + "\x1b[<35;42;" * 3 + _MOUSE + _MOUSE[1:] * 5 + "def"
        for split in range(1, len(data)):
            with self.subTest(split=split):
                source = TerminalInput()
                messages = [*source.feed(data[:split]), *source.feed(data[split:])]
                keys = "".join(
                    m.character or "" for m in messages if isinstance(m, events.Key)
                )
                self.assertEqual(keys, "abcdef")
                self.assertEqual(
                    sum(isinstance(m, events.MouseMove) for m in messages), 1
                )

    def test_timeout_recovers_without_eating_the_next_key(self) -> None:
        source = TerminalInput()
        self.assertEqual(list(source.tick()), [])
        self.assertEqual(list(source.feed("\x1b[<35;42;")), [])
        with patch("ite.ui.reup.terminal_input.monotonic", return_value=float("inf")):
            self.assertEqual(list(source.tick()), [])
            self.assertEqual(list(source.tick()), [])
        self.assertEqual([key.key for key in source.feed("a\x1b[A")], ["a", "up"])
        self.assertEqual(list(source.feed("\x1b")), [])
        with patch("ite.ui.reup.terminal_input.monotonic", return_value=float("inf")):
            self.assertEqual([key.key for key in source.tick()], ["escape"])

    def test_hover_flood_preserves_wheel_drag_click_and_keys(self) -> None:
        source = TerminalInput()
        data = _MOUSE * 1000 + "\x1b[<35;32;10M\x1b[<64;3;4M\x1b[<65;3;4M"
        data += "\x1b[<0;3;4M\x1b[<32;4;5M\x1b[<32;5;6M\x1b[<0;5;6m" + "x"
        messages = list(source.feed(data))
        self.assertEqual(
            [type(m) for m in messages],
            [
                events.MouseMove,
                events.MouseScrollUp,
                events.MouseScrollDown,
                events.MouseDown,
                events.MouseMove,
                events.MouseMove,
                events.MouseUp,
                events.Key,
            ],
        )
        self.assertEqual((messages[0].x, messages[0].y), (31, 9))

    def test_pasted_examples_are_literal_even_across_reads(self) -> None:
        source = TerminalInput()
        text = "example " + _MOUSE[1:] * 3 + "\n" + _MOUSE + " 🐍"
        data = "\x1b[200~" + text + "\x1b[201~"
        messages = [m for char in data for m in source.feed(char)]
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], events.Paste)
        self.assertEqual(messages[0].text, text)
        self.assertEqual([m.key for m in source.feed("z")], ["z"])

    def test_zero_pixel_resize_does_not_disable_input(self) -> None:
        source = TerminalInput()
        messages = list(source.feed("\x1b[48;25;80;0;0t" + _MOUSE + "x"))
        self.assertEqual([type(m) for m in messages], [events.Resize, events.Key])
        self.assertEqual(messages[-1].key, "x")
        messages = list(source.feed("\x1b[48;25;80;400;800t" + _MOUSE))
        self.assertIsInstance(messages[-1], events.MouseMove)

    def test_literal_brackets_and_keyboard_protocol_survive(self) -> None:
        source = TerminalInput()
        text = "array[0] <35;42;8M " + _MOUSE[1:]
        messages = list(source.feed(text))
        with patch("ite.ui.reup.terminal_input.monotonic", return_value=float("inf")):
            messages.extend(source.tick())
        self.assertEqual("".join(m.character for m in messages), text)
        self.assertEqual(
            [m.key for m in source.feed("\x1b[1;5C\x1b[Z")], ["ctrl+right", "shift+tab"]
        )
