"""On a model without configured prices, `/goal edit` disables the cost budget field, says why, and Tab skips it."""

from __future__ import annotations

from e2e.app_server.events import goal
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.goal._fixtures import model_prices, started_with

handshake = {**started_with(goal()), **model_prices(False)}

# Tab goes to the token budget, then back to the objective, past the cost budget.
timeline: Timeline = ["/goal edit\r", "\t", "\t", " now", take_snapshot()]

screen_contains = (
    "Cost budget",
    "Cost budgets need a model with configured prices.",
    "Make the parity suite pass now",
)
screen_excludes = ("No limit (e.g. $5, 0.50)",)
