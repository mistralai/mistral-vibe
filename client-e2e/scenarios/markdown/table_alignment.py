"""Aligned table headers and wrapped cells keep links and partial selections on the text."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Action, Timeline, take_snapshot

env = {"SSH_TTY": "/dev/pts/0"}
_PROMPT = "show the release checklist"
_URL = "https://example.com/logs"
_ANSWER = "\n".join([
    "| Job | State | Report |",
    "| :--- | :---: | ---: |",
    f"| Build | passed | [logs]({_URL}) |",
    (
        "| Run all tests on Linux before merging the release candidate "
        "| Verify the installation before publishing the release notes "
        "| Read the release notes before upgrading to the next version |"
    ),
])

screen_contains = (
    "│ Job                                 │                State                │",
    "│                               Report │",
    "│               passed                │                                 logs │",
    "│    publishing the release notes     │        upgrading to the next version │",
)
expected_actions = [Action("open_url", _URL)]
expected_clipboard = "release"

# One-based SGR coordinates: click the first letter of logs, then drag on the centered continuation.
_CLICK = "\x1b[<0;113;14M\x1b[<0;113;14m"
_DRAG = "\x1b[<0;61;17M\x1b[<32;67;17M\x1b[<0;67;17m"

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    _CLICK,
    _DRAG,
    take_snapshot(),
]
