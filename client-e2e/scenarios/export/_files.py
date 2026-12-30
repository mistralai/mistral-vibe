"""Shared `/export` fixtures: a fixed `/tmp` folder and a history the server pages back in two reads."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from e2e.app_server.events import SESSION_ID

# A fixed shallow `/tmp` path keeps the goldens checkout-independent.
ROOT = Path("/tmp/vibe_e2e_fixtures/export")


def fresh(name: str) -> Path:
    """`ROOT/<name>`, removed so an earlier run's export never blocks this one."""
    path = ROOT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    return path


def _message(index: int, role: str, suffix: str = "") -> dict[str, Any]:
    text = f"Saved message {index:02d}{suffix}"
    return {
        "id": f"saved-{index:02d}",
        "sessionId": SESSION_ID,
        "type": "message",
        "role": role,
        "generationStatus": "completed",
        "content": [{"type": "text", "text": text}],
    }


# Newest page first, as `session/history/list` pages backward.
HANDSHAKE = {
    "session/history/list": [
        {
            "items": [
                _message(2, "user", "\n\n```rust\nlet x = 1;"),
                _message(3, "assistant"),
            ],
            "nextCursor": "saved-02",
        },
        {
            "items": [
                _message(0, "user"),
                _message(
                    1,
                    "assistant",
                    "\n\n<div>\n![diagram](https://example.org/diagram.png)\n</div>",
                ),
            ],
            "nextCursor": None,
        },
    ]
}
