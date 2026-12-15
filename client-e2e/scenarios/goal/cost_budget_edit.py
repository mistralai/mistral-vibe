"""On a priced model, `/goal edit` sends a typed cost budget; the server's refusal shows and the form reopens with it."""

from __future__ import annotations

from e2e.app_server.events import goal
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.goal._fixtures import model_prices, started_with

_UNPRICED = (
    "The current model has no configured prices, so a cost budget cannot be enforced."
)

handshake = {
    **started_with(goal()),
    **model_prices(True),
    "goal/set": {"error": {"code": "invalid_params", "message": _UNPRICED}},
}

timeline: Timeline = ["/goal edit\r", "\t", "\t", "$5", take_snapshot("typed"), "\r"]

screen_contains = (_UNPRICED, "Cost budget", "$5")
