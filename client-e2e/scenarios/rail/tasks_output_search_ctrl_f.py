"""In the output's focused search, Ctrl+F moves the caret like in every text field, instead of growing the window."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import CTRL_X, DOWN, SETUP, handshake

__all__ = ["handshake"]

_HOME = "\x1b[H"
_CTRL_F = "\x06"

timeline: Timeline = [
    *SETUP,
    CTRL_X,
    "b",
    DOWN,
    "\r",
    "/",
    "idexed",
    _HOME,
    _CTRL_F,
    "n",
]

screen_contains = ("indexed 36 PDFs", "1/1", "Esc leave search")
screen_excludes = ("Ctrl+F collapse", "Ctrl+F expand")
