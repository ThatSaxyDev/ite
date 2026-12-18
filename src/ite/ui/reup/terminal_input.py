"""Frame mouse reports before Textual can replay broken ones as keystrokes."""

from __future__ import annotations

import os
import re
import selectors
from codecs import getincrementaldecoder
from collections.abc import Iterator
from time import monotonic

from textual import constants, events
from textual._xterm_parser import XTermParser
from textual.drivers.linux_driver import LinuxDriver
from textual.message import Message

_ESC = "\x1b"
_PASTE_START = "\x1b[200~"
_PASTE_END = "\x1b[201~"
_MOUSE_PREFIX = "\x1b[<"
_COORDINATES = re.compile(r"[0-9;-]*")
_REPORT = r"\[<[0-9]{1,5};-?[0-9]{1,7};-?[0-9]{1,7}[Mm]"
_MOUSE = re.compile(_ESC + _REPORT)
# Require adjacent reports for unframed input. A single example is valid text.
_ORPHANS = re.compile(rf"(?:{_REPORT})+")
_PARTIAL = re.compile(r"\[(?:<[0-9;-]{0,26})?\Z")


class TerminalInput:
    """Keep valid mouse and keyboard events, dropping interrupted SGR reports.

    Textual reissues partial escapes as individual keys on timeout or when
    interrupted by the next escape. Buffer just the ambiguous suffix across
    reads and never apply report detection to bracketed paste content.
    """

    def __init__(self, debug: bool = False) -> None:
        self.parser = XTermParser(debug)
        self.pending = ""
        self.deadline = 0.0
        self.in_burst = False
        self.paste: list[str] | None = None

    def feed(self, data: str) -> Iterator[Message]:
        # A busy pointer can generate hundreds of hover updates per read.
        # Preserve ordering around clicks, drags, wheel input and keys.
        hover = None
        for event in self._parse(data):
            if isinstance(event, events.MouseMove) and not event.button:
                hover = event
                continue
            if hover is not None:
                yield hover
                hover = None
            yield event
        if hover is not None:
            yield hover

    def _plain(self, text: str, *, at_end: bool) -> Iterator[Message]:
        # A read may end anywhere inside a burst. Hold at most one complete
        # candidate and a partial neighbor until the next read or timeout.
        partial = _PARTIAL.search(text) if at_end else None
        if partial:
            self.pending = partial[0]
            text = text[: partial.start()]
        offset = 0
        for match in _ORPHANS.finditer(text):
            if match.start() > offset:
                yield from self.parser.feed(text[offset : match.start()])
                self.in_burst = False
            if self.in_burst or match[0].count("[") > 1:
                self.in_burst = True
            elif at_end and match.end() == len(text):
                self.pending = match[0] + self.pending
            else:
                yield from self.parser.feed(match[0])
            offset = match.end()
        if offset < len(text):
            self.in_burst = False
            yield from self.parser.feed(text[offset:])
        if self.pending or self.in_burst:
            # A literal opening bracket is common in code. Wait at most one
            # high-refresh frame for an adjacent read to disambiguate it.
            self.deadline = monotonic() + (
                0.008 if self.pending == "[" else constants.ESCAPE_DELAY
            )

    def _parse(self, data: str) -> Iterator[Message]:
        data = self.pending + data
        self.pending = ""
        pos = 0
        while pos < len(data):
            if self.paste is not None:
                end = data.find(_PASTE_END, pos)
                if end < 0:
                    # Retain a possible partial closing marker for the next read.
                    tail = data.rfind(_ESC, pos)
                    if tail < pos or not _PASTE_END.startswith(data[tail:]):
                        tail = len(data)
                    self.paste.append(data[pos:tail])
                    self.pending = data[tail:]
                    return
                self.paste.append(data[pos:end])
                text = "".join(self.paste).replace("\0", "")
                self.paste = None
                yield events.Paste(text)
                pos = end + len(_PASTE_END)
                continue

            start = data.find(_ESC, pos)
            if start != pos:
                end = len(data) if start < 0 else start
                yield from self._plain(data[pos:end], at_end=end == len(data))
                pos = end
                continue

            self.in_burst = False
            if data.startswith(_PASTE_START, pos):
                self.paste = []
                pos += len(_PASTE_START)
                continue
            if data.startswith(_MOUSE_PREFIX, pos):
                fields = _COORDINATES.match(data, pos + len(_MOUSE_PREFIX))
                assert fields is not None
                end = fields.end()
                if end == len(data):
                    if end - pos <= 32:
                        self.pending = data[pos:]
                        self.deadline = monotonic() + constants.ESCAPE_DELAY
                    return
                if data[end] in "Mm":
                    end += 1
                    if _MOUSE.fullmatch(data, pos, end):
                        # Decode once instead of parsing every prefix of the
                        # report as a possible keyboard shortcut. A resize can
                        # transiently report zero rows, columns or pixels.
                        try:
                            mouse = self.parser.parse_mouse_code(data[pos:end])
                        except ZeroDivisionError:
                            mouse = None
                        if mouse is not None:
                            yield mouse
                # Leave any interrupting character for the next iteration.
                pos = end
                continue
            if len(data) - pos < len(_PASTE_START) and _PASTE_START.startswith(
                data[pos:]
            ):
                self.pending = data[pos:]
                self.deadline = monotonic() + constants.ESCAPE_DELAY
                return
            yield from self.parser.feed(_ESC)
            pos += 1

    def tick(self) -> Iterator[Message]:
        if self.paste is None and monotonic() >= self.deadline:
            self.in_burst = False
            pending, self.pending = self.pending, ""
            if pending == _ESC:
                yield events.Key("escape", _ESC)
            elif pending and not pending.startswith(_MOUSE_PREFIX):
                yield from self.parser.feed(pending)
        yield from self.parser.tick()


class ReupTerminalDriver(LinuxDriver):
    """Use Reup's input framing on macOS and Linux only."""

    def run_input_thread(self) -> None:
        source = TerminalInput(self._debug)
        decode = getincrementaldecoder("utf-8")(errors="replace").decode
        with selectors.SelectSelector() as selector:
            selector.register(self.fileno, selectors.EVENT_READ)
            while not self.exit_event.is_set():
                timeout = 0.1
                if source.pending and source.paste is None:
                    timeout = min(timeout, max(0.0, source.deadline - monotonic()))
                if selector.select(timeout):
                    chunk = os.read(self.fileno, 4096)
                    if not chunk:
                        break
                    for message in source.feed(decode(chunk)):
                        self.process_message(message)
                for message in source.tick():
                    self.process_message(message)
