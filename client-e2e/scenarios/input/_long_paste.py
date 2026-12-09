"""A prompt sending a twelve-row paste collapsed, as the server echoes it, and its answered turn."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    paste,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

TEXT = "\n".join(f"row {number}" for number in range(12))
PASTE = f"{TEXT}\n"
PROMPT = "summarize "
SUBMITTED = f"{PROMPT}{TEXT}"
PLACEHOLDER = "[Pasted 74 characters]"
ANSWER = "Twelve rows."


def _fingerprint(text: str) -> str:
    """FNV-1a 64, as the client marks a collapsed paste."""
    value = 0xCBF29CE484222325
    for byte in text.encode():
        value = ((value ^ byte) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return f"{value:016x}"


# The display content the client annotates the entry with, as the server echoes it.
_DISPLAY = {
    "version": "1",
    "host": "vibe",
    "content": [
        {
            "type": "vibe.collapsed_paste",
            "start": len(PROMPT),
            "chars": len(TEXT),
            "hash": _fingerprint(TEXT),
            "pasted": len(PASTE),
        }
    ],
}
ECHO = user_msg(SUBMITTED)
ECHO["params"]["entry"]["userDisplayContent"] = _DISPLAY

# The recorded prepare request carries the expanded text, not the placeholder.
HANDSHAKE = {
    "workspace/prompt/prepare": {
        "prompt": {
            "displayText": SUBMITTED,
            "promptText": SUBMITTED,
            "images": [],
            "autoTitle": None,
            "mentions": {"count": 0, "contextTypes": {}, "fileExtensions": {}},
        }
    }
}


def sent_turn() -> Timeline:
    """Type the prompt, paste, submit, then the echo and a one-line answer."""
    return [
        PROMPT + paste(PASTE),
        "\r",
        turn_started(),
        ECHO,
        assistant_msg(ANSWER),
        turn_completed(),
    ]


OTHER = "\n".join(f"line {number}" for number in range(12))
TWO_SUBMITTED = f"compare {TEXT} with {OTHER}"


def marker(start: int, text: str) -> dict[str, object]:
    """The collapsed-paste marker for `text` sent at byte `start`, pasted without a trailing newline."""
    return {
        "type": "vibe.collapsed_paste",
        "start": start,
        "chars": len(text),
        "hash": _fingerprint(text),
        "pasted": len(text),
    }


TWO_ECHO = user_msg(TWO_SUBMITTED)
TWO_ECHO["params"]["entry"]["userDisplayContent"] = {
    "version": "1",
    "host": "vibe",
    "content": [
        marker(len("compare "), TEXT),
        marker(len(f"compare {TEXT} with "), OTHER),
    ],
}
TWO_HANDSHAKE = {
    "workspace/prompt/prepare": {
        "prompt": {
            **HANDSHAKE["workspace/prompt/prepare"]["prompt"],
            "displayText": TWO_SUBMITTED,
            "promptText": TWO_SUBMITTED,
        }
    }
}


def two_pastes_turn() -> Timeline:
    """Send `compare <TEXT> with <OTHER>`, both pasted and collapsed, then a one-line answer."""
    return [
        "compare " + paste(TEXT) + " with " + paste(OTHER),
        "\r",
        turn_started(),
        TWO_ECHO,
        assistant_msg(ANSWER),
        turn_completed(),
    ]
