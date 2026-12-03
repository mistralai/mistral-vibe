"""Agent and approval policy builders for `/agent` and Shift+Tab scenarios."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
import json
from typing import Any

from e2e.app_server.config import FIXTURE_PATH

_runtime = json.loads(FIXTURE_PATH.read_text())["handshake"]["runtime/read"]["runtime"]
FIXTURE_AGENTS: list[dict[str, Any]] = _runtime["agents"]
FIXTURE_ACTIVE: dict[str, Any] = _runtime["activeAgent"]
FIXTURE_POLICIES: list[dict[str, Any]] = _runtime["approvalPolicies"]
FIXTURE_ACTIVE_POLICY: dict[str, Any] = _runtime["activeApprovalPolicy"]
REVIEWER = {
    "name": "reviewer",
    "displayName": "Reviewer",
    "description": "Custom agent that reviews changes",
    "agentType": "agent",
}
WITH_REVIEWER = [*FIXTURE_AGENTS, REVIEWER]


def runtime_read(
    agents: Sequence[Mapping[str, Any]],
    active: Mapping[str, Any] = FIXTURE_ACTIVE,
    policy: Mapping[str, Any] = FIXTURE_ACTIVE_POLICY,
) -> dict[str, Any]:
    """A `runtime/read` override seeding the session's agents and active policy."""
    return {
        "runtime": {
            "agents": deepcopy(list(agents)),
            "activeAgent": deepcopy(active),
            "activeApprovalPolicy": deepcopy(policy),
        }
    }


def fixture_policy(name: str) -> dict[str, Any]:
    """The fixture's approval policy named `name`."""
    return next(policy for policy in FIXTURE_POLICIES if policy["name"] == name)
