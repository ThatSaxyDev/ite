"""Choose the terminal paint rate before Textual initializes its screen timer."""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys


def _mac_refresh_rate() -> int:
    # NSScreen exposes the maximum for variable-refresh displays (including
    # ProMotion), where a fixed Core Graphics mode may report zero Hz.
    ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    pointer = ctypes.c_void_p
    for lookup in (objc.objc_getClass, objc.sel_registerName):
        lookup.argtypes = [ctypes.c_char_p]
        lookup.restype = pointer
    selector = objc.sel_registerName
    send = ctypes.CFUNCTYPE(pointer, pointer, pointer)(("objc_msgSend", objc))
    number = ctypes.CFUNCTYPE(ctypes.c_long, pointer, pointer)(("objc_msgSend", objc))
    item = ctypes.CFUNCTYPE(pointer, pointer, pointer, ctypes.c_ulong)(
        ("objc_msgSend", objc)
    )
    responds = ctypes.CFUNCTYPE(ctypes.c_bool, pointer, pointer, pointer)(
        ("objc_msgSend", objc)
    )
    drain = ctypes.CFUNCTYPE(None, pointer, pointer)(("objc_msgSend", objc))
    pool = send(objc.objc_getClass(b"NSAutoreleasePool"), selector(b"new"))
    try:
        screens = send(objc.objc_getClass(b"NSScreen"), selector(b"screens"))
        maximum = selector(b"maximumFramesPerSecond")
        # A terminal process has no NSWindow of its own. Use the fastest
        # connected screen so moving the window won't cap a faster display.
        rate = 0
        for index in range(number(screens, selector(b"count"))):
            screen = item(screens, selector(b"objectAtIndex:"), index)
            if responds(screen, selector(b"respondsToSelector:"), maximum):
                rate = max(rate, number(screen, maximum))
        return rate
    finally:
        drain(pool, selector(b"drain"))


def _windows_refresh_rate() -> int:
    if sys.platform != "win32":
        return 0
    user = ctypes.windll.user32
    user.GetDC.restype = ctypes.c_void_p
    dc = user.GetDC(None)
    if not dc:
        return 0
    try:
        return ctypes.windll.gdi32.GetDeviceCaps(ctypes.c_void_p(dc), 116)  # VREFRESH
    finally:
        user.ReleaseDC(None, ctypes.c_void_p(dc))


def _x11_refresh_rate() -> int:
    # The star identifies each output's active mode, not every mode offered.
    result = subprocess.run(
        ["xrandr", "--current"],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=0.3,
        check=False,
    )
    rates = re.findall(rb"\b(\d+(?:\.\d+)?)\*", result.stdout)
    return max((round(float(rate)) for rate in rates), default=0)


def display_refresh_rate() -> int:
    """Use a high-refresh fallback when the terminal can't identify a display."""
    rate = 0
    try:
        if not os.environ.get("SSH_CONNECTION"):
            if sys.platform == "darwin":
                rate = _mac_refresh_rate()
            elif sys.platform == "win32":
                rate = _windows_refresh_rate()
            elif os.environ.get("DISPLAY"):
                rate = _x11_refresh_rate()
    except (
        AttributeError,
        OSError,
        subprocess.TimeoutExpired,
        ValueError,
        OverflowError,
    ):
        pass
    return rate if rate > 1 else 120


def configure_textual_refresh() -> None:
    """Initialize Textual's import-time setting without changing subprocesses."""
    if "TEXTUAL_FPS" in os.environ or "textual.constants" in sys.modules:
        return
    os.environ["TEXTUAL_FPS"] = str(display_refresh_rate())
    try:
        from textual import constants  # noqa: F401
    finally:
        del os.environ["TEXTUAL_FPS"]
