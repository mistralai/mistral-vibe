"""`n` adds a hook to the highlighted hook's file through the form; the notice says it applies to new sessions."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS, USER, hook
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.hooks_command._data import NOTIFY, listed

_CREATED = hook("ping", "session_start", "echo hi", match="startup")

handshake = {"hooks/list": listed(), "hooks/save": listed([NOTIFY, _CREATED])}
request_methods = METHODS | {"telemetry/record"}

_DOWN, _RIGHT, _UP = "\x1b[B", "\x1b[C", "\x1b[A"
timeline: Timeline = [
    "/hooks\r",
    # The notify hook, in the user file: the form saves there.
    _DOWN,
    _DOWN,
    "n",
    "ping",
    # Event: post_agent, then right twice cycles to session_start (wrapping).
    "\t",
    _RIGHT,
    _RIGHT,
    _RIGHT,
    "\t",
    "startup",
    "\t",
    "echo hi",
    take_snapshot("form"),
    "\r",
    take_snapshot("saved"),
]

screen_contains = (
    f"Added hook ping in {USER}. It applies to new sessions: run /clear to start one.",
    "ping",
)
screen_excludes = ("New hook",)
