"""`p` pauses the highlighted loop with `loops/pause` (its row reads `paused`, `r` is hidden) and `p` again resumes it with `loops/resume`."""

from __future__ import annotations

from e2e.app_server.events import loops_updated, scheduled_loop
from e2e.app_server.scenario import Timeline, take_snapshot

_SOON = scheduled_loop(
    "soon",
    "PR watch #42\nCheck the PR's CI and reviews.",
    in_seconds=290,
    interval_seconds=1_200,
)
_NIGHTLY = scheduled_loop(
    "nightly",
    "Nightly report\nSummarize the day.",
    in_seconds=86_400,
    interval_seconds=86_400,
)
_PAUSED = {**_NIGHTLY, "paused": True}

handshake = {
    "session/start": {
        "state": {"session": {"harness": "unified", "loops": [_SOON, _NIGHTLY]}}
    },
    "loops/pause": {"loop": _PAUSED},
    "loops/resume": {"loop": _NIGHTLY},
}
on_request = {
    "loops/pause": [loops_updated([_SOON, _PAUSED])],
    "loops/resume": [loops_updated([_SOON, _NIGHTLY])],
}
request_methods = {
    "loops/pause",
    "loops/resume",
    "loops/run",
    "turn/start",
    "session/turn/enqueue",
    "telemetry/record",
}

_DOWN = "\x1b[B"
timeline: Timeline = ["/loop\r", _DOWN, "p", take_snapshot(), "p", take_snapshot()]

screen_contains = ("Nightly report", "every 1d", "p pause", "r run now")
screen_excludes = ("Failed to", "paused")
