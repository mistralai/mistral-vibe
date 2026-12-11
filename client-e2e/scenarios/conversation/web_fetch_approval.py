"""Web-fetch approval card shows full URL with query string, internal host label, and warning reason."""

from __future__ import annotations

from e2e.app_server.events import (
    tool_approval,
    tool_approval_added,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

env = {"VIBE_INPUT_GRACE_PERIOD_MS": "0", "VIBE_TYPING_GRACE_PERIOD_MS": "0"}
handshake = {"callback/result": {"accepted": True}}

_URL = "https://corp.internal/export?token=secret123&mode=full"
_PERMISSIONS = [
    {
        "scope": "url_pattern",
        "invocationPattern": "https://corp.internal",
        "sessionPattern": "https://corp.internal",
        "label": "fetching from https://corp.internal (internal host)",
    }
]
_REASON = "Internal host (corp.internal). Warning: inspect full URL before approving."

timeline: Timeline = [
    "fetch the internal export\r",
    turn_started(),
    user_msg("fetch the internal export"),
    tool_approval_added(
        "vibe.web_fetch",
        "web_fetch",
        {"url": _URL},
        required_permissions=_PERMISSIONS,
        callback_id="callback-web-fetch",
    ),
    tool_approval(
        "vibe.web_fetch",
        "web_fetch",
        {"url": _URL},
        required_permissions=_PERMISSIONS,
        callback_id="callback-web-fetch",
        reason=_REASON,
    ),
]

screen_contains = (
    "fetching from https://corp.internal (internal host)",
    "URL: https://corp.internal/export?token=secret123&mode=full",
    "Warning: inspect full URL before approving.",
)
