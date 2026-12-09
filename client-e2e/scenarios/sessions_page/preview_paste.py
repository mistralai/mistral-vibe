"""A click on a paste's placeholder in the preview shows it in full where it sits, and Ctrl+O leaves it so."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot
from e2e.pty.mouse import click
from scenarios.input._long_paste import TEXT, marker
from scenarios.sessions_page._sessions import listed, session

_DOCS = "00000000-0000-4000-8000-000000000002"
_PROMPT = "summarize "


def _message(index: int, role: str, text: str) -> dict[str, object]:
    return {
        "id": f"docs-{index}",
        "sessionId": _DOCS,
        "turnId": "turn-1",
        "type": "message",
        "role": role,
        "generationStatus": "completed",
        "content": [{"type": "text", "text": text}],
    }


_PASTED = {
    **_message(30, "user", f"{_PROMPT}{TEXT}"),
    "userDisplayContent": {
        "version": "1",
        "host": "vibe",
        "content": [marker(len(_PROMPT), TEXT)],
    },
}

_HISTORY = [
    _message(0, "user", "Refresh the docs for the new flag"),
    *(
        _message(index, "assistant", f"Draft section {index:02d}")
        for index in range(1, 30)
    ),
    _PASTED,
    _message(31, "assistant", "Twelve rows."),
]

handshake = {
    **listed(session(1, "Current work"), session(2, "Docs refresh")),
    f"session/read#{_DOCS}": {
        "state": {"eventId": 1, "session": {"id": _DOCS}, "history": _HISTORY}
    },
}
request_methods = {"session/read"}

# One-based cells: on the placeholder after `> summarize ` in the preview's prompt row.
_PLACEHOLDER = (95, 34)
_CTRL_O = "\x0f"

timeline: Timeline = [
    "/sessions",
    "\r",
    "\x1b[B",
    advance(200),
    click(*_PLACEHOLDER),
    take_snapshot("shown"),
    _CTRL_O,
]
screen_contains = ("> summarize row 0", "  row 1")
screen_excludes = ("[Pasted 73 characters]",)
