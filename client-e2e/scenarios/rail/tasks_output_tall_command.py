"""A command wrapping to more rows than half the window shows whole above a long output, never cut with `…`."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import CTRL_X, DOWN, SETUP, TASKS, tasks_handshake

_TALL = (
    'echo "Starting a deliberately verbose dummy background task whose only purpose is to produce'
    ' a very long command line so that the terminal UI has to wrap it across several rows"'
    " && for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30;"
    ' do echo "iteration $i of 30: lorem ipsum dolor sit amet consectetur adipiscing elit sed do'
    ' eiusmod tempor incididunt ut labore et dolore magna aliqua"; echo "done with iteration $i, sleeping'
    ' before the next one so that the output keeps streaming slowly into the window"; sleep 1; done'
    ' && echo "all thirty iterations finished, the dummy background task now exits cleanly with status 0"'
)

handshake = tasks_handshake([TASKS[0], _TALL])

timeline: Timeline = [*SETUP, CTRL_X, "b", DOWN, "\r"]

request_methods = ("session/backgroundProcess/output",)

screen_contains = (
    "$ echo",
    'exits cleanly with status 0"',
    "batch-36.pdf",
    "progress 100%",
)
