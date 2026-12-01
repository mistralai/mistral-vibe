"""Ctrl+F twice grows the output window then shrinks it back to its last lines."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import CTRL_X, DOWN, SETUP, handshake

__all__ = ["handshake"]

request_methods = {"telemetry/record"}

CTRL_F = "\x06"

timeline: Timeline = [*SETUP, CTRL_X, "b", DOWN, "\r", CTRL_F, CTRL_F]

screen_contains = ("progress 100%", "Ctrl+F expand")
screen_excludes = ("batch-27", "Ctrl+F collapse")
