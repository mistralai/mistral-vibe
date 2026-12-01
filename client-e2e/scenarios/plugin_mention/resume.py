"""A resumed prompt shows its `@plugin` mention colored again, rebuilt from its display-content marker."""

from __future__ import annotations

from typing import Any

from e2e.app_server.scenario import Timeline, take_snapshot

_ID = "00000000-0000-4000-8000-000000000003"


def _message(entry_id: str, role: str, text: str, display: Any) -> dict[str, Any]:
    return {
        "id": entry_id,
        "sessionId": _ID,
        "turnId": "turn-saved",
        "createdAt": 1787821243000,
        "updatedAt": 1787821243000,
        "generationStatus": "completed",
        "relatedEntryId": None,
        "type": "message",
        "role": role,
        "content": [{"type": "text", "text": text}],
        "source": None,
        "userDisplayContent": display,
    }


_DISPLAY = {
    "version": "1",
    "host": "vibe",
    "content": [{"type": "vibe.plugin_mention", "name": "devtools"}],
}

client_args = ("--resume", _ID)
handshake = {
    "session/resume": {
        "state": {
            "history": [
                _message("saved-u1", "user", "ask @devtools and @docs", _DISPLAY),
                _message("saved-a1", "assistant", "Linted.", None),
            ]
        }
    }
}

screen_contains = ("> ask @devtools and @docs",)

timeline: Timeline = [take_snapshot()]
