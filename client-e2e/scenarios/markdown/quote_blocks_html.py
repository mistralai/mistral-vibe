"""Blocks inside a quote keep its bar, one bar per nesting level, and an HTML block shows as written (VIBE-6500)."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}

_PROMPT = "quote some steps"
_ANSWER = "\n".join([
    "> Before you start:",
    ">",
    "> - back up the config",
    "> - stop the service",
    ">",
    "> ```",
    "> make backup",
    "> ```",
    ">",
    "> > Nested note.",
    "> >",
    "> > Second nested line.",
    "",
    "<details>",
    "<summary>Why?</summary>",
    "",
    "Because the migration rewrites it.",
    "",
    "</details>",
])

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    # Drag through the whole quote: bar-only gaps copy as blank lines, the fence as its code only.
    "\x1b[<0;1;12M\x1b[<32;119;23M\x1b[<0;119;23m",
]
expected_clipboard = (
    "Before you start:\n\n• back up the config\n• stop the service\n\nmake backup\n\n"
    "Nested note.\n\nSecond nested line."
)
screen_contains = ("▌ │ make backup",)
screen_rows = {
    11: "  ▌ Before you start:",
    12: "  ▌",
    13: "  ▌ • back up the config",
    14: "  ▌ • stop the service",
    20: "  ▌ ▌ Nested note.",
    21: "  ▌ ▌",
    22: "  ▌ ▌ Second nested line.",
    24: "  <details>",
    25: "  <summary>Why?</summary>",
    27: "  Because the migration rewrites it.",
    29: "  </details>",
}
