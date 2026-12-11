"""Scenario: every link keeps its exact target and label after wheel-scroll redraws; unit tests pin the bytes."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_PROMPT = "list the reports"
_URL = "https://storage.example.com/reports/{:02}/summary.pdf"
_WHEEL_UP = "\x1b[<64;60;10M"
_ANSWER = "\n\n".join(
    f"Report {index}: {_URL.format(index)} and [notes {index}](https://docs.mistral.ai/n{index})"
    for index in range(1, 31)
)

# Three wheel steps up show reports 11 to 27; the jump-to-bottom hint covers the end of 27's URL and the start of its notes.
screen_hyperlinks = (
    *(
        link
        for index in range(11, 27)
        for link in (
            (_URL.format(index), _URL.format(index)),
            (f"notes {index}", f"https://docs.mistral.ai/n{index}"),
        )
    ),
    ("https://storage.example.com/reports", _URL.format(27)),
    ("tes 27", "https://docs.mistral.ai/n27"),
)

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    _WHEEL_UP,
    _WHEEL_UP,
    _WHEEL_UP,
]
