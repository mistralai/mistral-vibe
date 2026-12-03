"""Display markers of user-role messages the user did not type."""

from __future__ import annotations

from vibe.app_server._loop_prompt import SCHEDULED_LOOP_DISPLAY_BLOCK
from vibe.app_server._session_message import (
    SESSION_MESSAGE_DISPLAY_BLOCK,
    SESSION_REPLY_DROPPED_DISPLAY_BLOCK,
)

SUBSCRIPTION_EVENT_DISPLAY_BLOCK = "vibe.subscription_event"
NOT_TYPED_BY_USER = frozenset({
    SESSION_MESSAGE_DISPLAY_BLOCK,
    SESSION_REPLY_DROPPED_DISPLAY_BLOCK,
    SCHEDULED_LOOP_DISPLAY_BLOCK,
    SUBSCRIPTION_EVENT_DISPLAY_BLOCK,
})

__all__ = ["NOT_TYPED_BY_USER", "SUBSCRIPTION_EVENT_DISPLAY_BLOCK"]
