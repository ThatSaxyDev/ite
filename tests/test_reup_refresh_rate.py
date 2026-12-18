from __future__ import annotations

import os
import subprocess
import sys
from unittest.mock import patch

import pytest

from ite.ui.reup import refresh_rate


@pytest.mark.parametrize(
    "detected, override, expected",
    [(60, None, 60), (120, None, 120), (165, None, 165), (240, "75", 75)],
)
def test_refresh_clocks_match_in_fresh_process(detected, override, expected, tmp_path):
    # Import-time Textual constants must be tested in a new interpreter.
    env = os.environ.copy()
    env.pop("TEXTUAL_FPS", None)
    if override:
        env["TEXTUAL_FPS"] = override
    code = f"""
import os
from pathlib import Path
from ite.ui.reup import refresh_rate
from ite.config.config import Config
refresh_rate.display_refresh_rate = lambda: {detected}
refresh_rate.configure_textual_refresh()
from textual import constants, screen
from ite.ui.reup.app import ReupApp
from ite.ui.reup.assistant_typing import AssistantTypingBuffer
app = ReupApp(Config(cwd=Path({str(tmp_path)!r}), cloud_auth_enabled=False))
assert constants.MAX_FPS == {expected}
assert screen.UPDATE_PERIOD == 1 / {expected}
assert app.animator._timer._interval == 1 / {expected}
assert AssistantTypingBuffer(None).interval == 1 / {expected}
assert os.environ.get("TEXTUAL_FPS") == {override!r}
"""
    subprocess.run([sys.executable, "-c", code], env=env, check=True, timeout=30)


def test_x11_uses_fastest_active_mode():
    output = b"1920x1080  240.00  59.94*+\n2560x1440  164.96*  120.00"
    with patch.object(
        subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)
    ):
        assert refresh_rate._x11_refresh_rate() == 165


def test_unavailable_display_still_allows_high_refresh(monkeypatch):
    monkeypatch.setenv("SSH_CONNECTION", "remote")
    assert refresh_rate.display_refresh_rate() == 120
