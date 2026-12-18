"""A Pro account with a Vibe plan budget, session statistics, and a click on the footer's usage gauge."""

from __future__ import annotations

from typing import Any

from e2e.app_server.config import COLUMNS, ROWS
from e2e.app_server.events import SESSION_ID

BUDGET = {
    "usagePercentage": 42.4,
    "resetAt": "2026-12-01T00:00:00Z",
    "paygEnabled": False,
}


def handshake(budget: dict[str, Any] | None = BUDGET) -> dict[str, Any]:
    """An `account/read` answering a Pro plan with `budget`."""
    return {
        "account/read": {
            "account": {
                "status": "ready",
                "plan": {"kind": "chat", "name": "INDIVIDUAL", "title": "Pro"},
                "planOffer": None,
                "rateLimitAction": None,
                "budget": budget,
            }
        }
    }


def stats_updated() -> dict[str, Any]:
    """A `session/statsUpdated` with token counts large enough to show their exact values."""
    return {
        "method": "session/statsUpdated",
        "params": {
            "sessionId": SESSION_ID,
            "emittedAt": 1_787_593_260_000,
            "stats": {
                "steps": 3,
                "contextTokens": 13_579,
                "sessionPromptTokens": 12_345,
                "sessionCachedTokens": 2_000,
                "sessionCompletionTokens": 1_234,
                "lastTurnPromptTokens": 4_000,
                "lastTurnCompletionTokens": 600,
                "lastTurnCachedTokens": 1_000,
                "inputPricePerMillion": 0.4,
                "outputPricePerMillion": 2.0,
            },
            "contextWindow": 600_000,
        },
    }


# The footer's right side, ending at the last column: the usage gauge, then the context gauge.
_RIGHT = "usage ██▌    42% · ctx        0/600k"
_USAGE_X = COLUMNS - len(_RIGHT) + 3
HOVER_USAGE = f"\x1b[<35;{_USAGE_X};{ROWS}M"
CLICK_USAGE = f"\x1b[<0;{_USAGE_X};{ROWS}M\x1b[<0;{_USAGE_X};{ROWS}m"
CTRL_X = "\x18"
ESCAPE = "\x1b[27u"
