"""On ansi-dark, a white band crosses the copied selection: named terminal colors cannot blend into a smooth light."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot
from scenarios.text_selection._copy_light import COPIED, REPLY, SELECT

env = {"SSH_TTY": "/dev/pts/0", "VIBE_THEME": "ansi-dark"}
handshake = {
    "config/read": {"config": {"theme": "ansi-dark"}},
    "runtime/read": {"runtime": {"config": {"theme": "ansi-dark"}}},
}

timeline: Timeline = [*REPLY, SELECT, advance(200), take_snapshot("200ms")]
clipboard_contains = (COPIED,)
