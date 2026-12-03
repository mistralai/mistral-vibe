"""Double Escape in a resumed session whose loaded page has no prompt pages older history in until it highlights the last one."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_SESSION = "00000000-0000-4000-8000-000000000003"
_ESCAPE = "\x1b[27u"


def _message(index: int, role: str, text: str) -> dict[str, object]:
    return {
        "id": f"saved-{index:02d}",
        "sessionId": _SESSION,
        "type": "message",
        "role": role,
        "generationStatus": "completed",
        "content": [{"type": "text", "text": text}],
    }


def _answers(start: int, end: int) -> list[dict[str, object]]:
    return [
        _message(index, "assistant", f"Step {index:02d} done")
        for index in range(start, end)
    ]


handshake = {
    "session/resume": {
        "state": {"history": _answers(21, 41), "historyBeforeCursor": "saved-21"}
    },
    "session/history/list": [
        {"items": _answers(1, 21), "nextCursor": "saved-01"},
        {"items": [_message(0, "user", "Fix the footer")], "nextCursor": None},
    ],
    "session/rewind/read": {"hasFileChanges": False, "paths": []},
}
client_args = ("-c",)
request_methods = {"session/continue", "session/history/list", "session/rewind/read"}
settle_per_key = True
screen_contains = ("Edit message from here", "Fix the footer")

timeline: Timeline = [_ESCAPE * 2]
