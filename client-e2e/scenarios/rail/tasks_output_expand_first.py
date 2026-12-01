"""Expanded, the output window grows to the room the screen leaves, so many more lines show."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import CTRL_X, DOWN, SETUP, handshake

__all__ = ["handshake"]

timeline: Timeline = [*SETUP, CTRL_X, "b", DOWN, "\r", "\x06"]

screen_contains = ("scanning invoices/batch-10.pdf", "progress 100%", "Ctrl+F collapse")
