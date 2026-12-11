"""A Turn that Vibe starts from context alone, such as a PR auto-fix event."""

from __future__ import annotations

from vibe.app_server.protocol import TurnStartParams


class ContextTurnStartParams(TurnStartParams):
    """The local runtime records the message as a context message that starts the
    Turn, and a target Session sends it with a context-only ``message/send``.
    """

    as_context: bool = True


__all__ = ["ContextTurnStartParams"]
