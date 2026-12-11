"""The resume picker shows a saved model and measured usage instead of the configured default."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.sessions_page._sessions import listed, session

client_args = ("--resume",)
handshake = listed(
    session(
        3,
        "Saved implementation",
        model="saved-custom-model",
        reasoningEffort="high",
        tokenUsage={"inputTokens": 95_300, "outputTokens": 781, "totalTokens": 96_081},
    )
)
timeline: Timeline = [take_snapshot()]
screen_contains = (
    "Model      saved-custom-model",
    "high",
    "reasoning",
    "Tokens     95.3k in · 781 out",
)
screen_excludes = ("(default)",)
