"""Textual-based reup TUI entrypoints."""

from __future__ import annotations

from ite.config.config import Config


def run_reup(config: Config) -> None:
    # Textual computes the screen interval at import time.
    from .refresh_rate import configure_textual_refresh

    configure_textual_refresh()
    from .app import run_reup as _run_reup

    _run_reup(config)


__all__ = ["run_reup"]
