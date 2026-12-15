"""Shared goal handshakes: a session that already has a goal."""

from __future__ import annotations

import json
from typing import Any

from e2e.app_server.config import FIXTURE_PATH

ESCAPE = "\x1b[27u"

_CONFIG = json.loads(FIXTURE_PATH.read_text())["handshake"]["runtime/read"]["runtime"][
    "config"
]


def started_with(value: dict[str, Any]) -> dict[str, Any]:
    """A handshake whose started session already carries `value` as its goal."""
    return {"session/start": {"state": {"session": {"goal": value}}}}


# A partial estimate: two priced models, one unpriced.
RUNNING_COST: dict[str, Any] = {
    "amountUsd": 1.42,
    "isPartial": True,
    "models": [
        {"model": "Claude Opus 5.5", "amountUsd": 1.3},
        {"model": "Mistral Large 4", "amountUsd": 0.12},
        {"model": "GLM 5.3", "amountUsd": None},
    ],
}

# A complete estimate from one priced model.
FINAL_COST: dict[str, Any] = {
    "amountUsd": 2.1,
    "isPartial": False,
    "models": [{"model": "Mistral Large 4", "amountUsd": 2.1}],
}


def with_cost(
    notice: dict[str, Any], cost: dict[str, Any], budget: float | None = None
) -> dict[str, Any]:
    """`notice` with `cost`, and a cost budget when given, on its goal detail."""
    notice["detail"]["cost"] = cost
    if budget is not None:
        notice["detail"]["costBudgetUsd"] = budget
    return notice


def model_prices(available: bool) -> dict[str, Any]:
    """A `runtime/read` override whose session model has configured prices or not."""
    active = {**_CONFIG["activeModel"], "costBudgetAvailable": available}
    models = [
        {**model, "costBudgetAvailable": available}
        if model["alias"] == active["alias"]
        else model
        for model in _CONFIG["models"]
    ]
    return {
        "runtime/read": {
            "runtime": {"config": {"activeModel": active, "models": models}}
        }
    }
