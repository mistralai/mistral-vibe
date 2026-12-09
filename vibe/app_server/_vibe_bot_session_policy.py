"""What a local session a Vibebot thread started may do.

A session a Vibebot thread started cannot ask the user: only a bot's
orchestrator does (Vibebot product decisions, 17 and 24 Nov, VIB2-433). Its
Code pane is not where the user looks, so it asks the thread that gave it its
task instead.
"""

from __future__ import annotations

from typing import Final

from vibe.app_server.protocol import SessionOptions

VIBE_BOT_SENDER_PREFIX: Final = "vibebot:"
# A Vibebot keeps a worker's newest reply whole in its workflow state, which
# Temporal refuses past 2 MB, so a bot thread gets the 4,000 it always had.
MAX_BOT_REPLY_CHARS: Final = 4000
# The bot's `LOCAL_WAITING_SUMMARY_MAX_LENGTH`, in UTF-16 code units as its
# JavaScript and Python validators count.
MAX_BOT_WAITING_SUMMARY_CHARS: Final = 1000
# Its `LOCAL_APPROVAL_TOOL_MAX_LENGTH`: a longer name goes unsaid, so the bot
# matches no rule to it and tells the wait.
MAX_BOT_TOOL_CHARS: Final = 256
_OFF_IN_BOT_SESSIONS: Final = ("ask_user_question",)


def is_vibe_bot_sender(session_id: str) -> bool:
    return session_id.startswith(VIBE_BOT_SENDER_PREFIX)


def bot_session_options(options: SessionOptions) -> SessionOptions:
    disabled = list(options.disabled_tools)
    disabled += [name for name in _OFF_IN_BOT_SESSIONS if name not in disabled]
    # Never the session-wide bypass, on a reopen either: as at its start
    # (`vibe_bot_start`), the bot's ceiling caps its policy.
    return options.model_copy(
        update={"disabled_tools": disabled, "todo_plan": False, "auto_approve": False}
    )


def cut_utf16(text: str, limit: int) -> str:
    units = text.encode("utf-16-le")
    if len(units) // 2 <= limit:
        return text
    return units[: (limit - 1) * 2].decode("utf-16-le", "ignore") + "…"
