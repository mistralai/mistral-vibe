"""A highlighted summarize option says what it summarizes and holds the instructions typed on its row."""

from __future__ import annotations

from e2e.app_server.scenario import take_snapshot
from scenarios.rewind._summarize import conversation, handshake

__all__ = ["handshake"]

timeline = [*conversation, "\x1b[B", take_snapshot("placeholder"), "keep the paths"]

screen_contains = (
    "This message and the ones after it will be summarized.",
    "2. Summarize from here  keep the paths",
    "3. Summarize up to here",
)
