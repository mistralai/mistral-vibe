"""A resumed session showing messages 40-59, with two older pages of 20 to load."""

from __future__ import annotations

_SESSION = "00000000-0000-4000-8000-000000000003"


def page(start: int, end: int) -> list[dict[str, object]]:
    return [
        {
            "id": f"saved-{index:02d}",
            "sessionId": _SESSION,
            "type": "message",
            "role": "assistant",
            "generationStatus": "completed",
            "content": [{"type": "text", "text": f"Saved message {index:02d}"}],
        }
        for index in range(start, end)
    ]


def handshake(last_page: dict[str, object]) -> dict[str, object]:
    """Resume on messages 40-59; the first older page holds 20-39, then `last_page` answers."""
    return {
        "session/resume": {
            "state": {"history": page(40, 60), "historyBeforeCursor": "saved-40"}
        },
        "session/history/list": [
            {"items": page(20, 40), "nextCursor": "saved-20"},
            last_page,
        ],
    }
