"""What a session a Vibebot thread starts on this machine may do.

Pure rules over plain values: the app server reads the user's config and
applies them to the start (``_unified_harness_backend_adapter``).
"""

from __future__ import annotations

from typing import Final

from vibe.app_server.protocol import SessionStartParams
from vibe.core.agents.manager import POLICY_ORDER
from vibe.core.agents.models import ApprovalPolicyName

_POLICY_RANKS: Final = {name.value: rank for rank, name in enumerate(POLICY_ORDER)}


def _policy_rank(policy: str) -> int:
    # A custom or unknown policy counts as one the bot may not exceed: `ask`.
    return _POLICY_RANKS.get(policy, -1)


def vibe_bot_policy(ceiling: str, requested: str | None) -> str:
    """The policy a session a Vibebot thread starts on this machine runs: the
    stricter of the machine's ceiling (`vibe_bot_max_approval_policy`, smart
    approve unless the user lowers it) and the bot's request. The user's own
    `default_approval_policy` is for the sessions they drive, so it does not
    cap one that must work alone (Gabriel, 24 Nov). A custom or unknown
    policy runs `ask`.
    """
    candidates = [ceiling] if requested is None else [ceiling, requested]
    policy = min(candidates, key=_policy_rank)
    if _policy_rank(policy) < 0:
        return ApprovalPolicyName.ASK.value
    return policy


def vibe_bot_start(params: SessionStartParams, *, ceiling: str) -> SessionStartParams:
    """A start a Vibebot thread asked for, from the cloud, runs
    `vibe_bot_policy` and never the session-wide bypass: the bot can only
    lower trust.
    """
    options = params.agent_config
    policy = vibe_bot_policy(ceiling, options.approval_policy)
    return params.model_copy(
        update={
            "agent_config": options.model_copy(
                update={"approval_policy": policy, "auto_approve": False}
            )
        }
    )
