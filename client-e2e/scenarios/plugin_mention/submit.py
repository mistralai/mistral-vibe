"""A sent `@plugin` mention marks the entry's display content and stays colored in the transcript."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.plugins import mentionable_plugins
from e2e.app_server.scenario import Timeline, take_snapshot

_SUBMITTED = "ask @devtools to lint"
_DISPLAY = {
    "version": "1",
    "host": "vibe",
    "content": [{"type": "vibe.plugin_mention", "name": "devtools"}],
}
_ECHO = user_msg(_SUBMITTED)
_ECHO["params"]["entry"]["userDisplayContent"] = _DISPLAY

handshake = {
    "plugin_catalog/read": mentionable_plugins(),
    "workspace/prompt/prepare": {
        "prompt": {
            "displayText": _SUBMITTED,
            "promptText": _SUBMITTED,
            "images": [],
            "autoTitle": None,
            "mentions": {"count": 0, "contextTypes": {}, "fileExtensions": {}},
        }
    },
}

screen_contains = ("> ask @devtools to lint", "Linted.")

# The plugins land after `@`; typing on then puts the best plugin first.
timeline: Timeline = [
    "ask @",
    "dev",
    "\r",
    "to lint\r",
    turn_started(),
    _ECHO,
    assistant_msg("Linted."),
    turn_completed(),
    take_snapshot(),
]
