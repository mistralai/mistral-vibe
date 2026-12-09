"""Smart Approve on the local runtime: its ``tool_policy`` port, backed by the policy.

The local runtime asks the human and keeps the human's session grants itself, so
this adapter only translates: the runtime's call, rules and facts into the
policy's contract, and the policy's decision back. The runtime writes the
classification record onto the tool result, as before.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from vibe.app_server.approvals.policy import (
    Allow,
    AskUser,
    ConversationFacts,
    Deny,
    GatedCall,
    GitHold,
    RuleOutcome,
    Settlement,
)

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.session_protocol import JsonObject
    from mistralai_vibe_local_harness.vibe import (
        ToolPolicyCall,
        ToolPolicyDecision,
        ToolPolicyFacts,
        ToolPolicyRules,
        ToolPolicySettlement,
    )
    from vibe.app_server.smart_approve._policy import SmartApprovePolicy


class LocalToolPolicy:
    """The local runtime's ``ToolPolicy``, deciding through ``SmartApprovePolicy``."""

    def __init__(
        self, policy: SmartApprovePolicy, root_session_id: Callable[[], str]
    ) -> None:
        self._policy = policy
        self._root_session_id = root_session_id

    async def decide(
        self, call: ToolPolicyCall, rules: ToolPolicyRules, facts: ToolPolicyFacts
    ) -> ToolPolicyDecision:
        from mistralai_vibe_local_harness.vibe import (
            ToolPolicyAllow,
            ToolPolicyAskUser,
            ToolPolicyDeny,
        )

        answer = await self._policy.decide(
            self._gated(call),
            RuleOutcome(
                allowed_by=rules.allowed_by,
                shell_write_paths=rules.shell_write_paths,
                unplaced_shell_writes=rules.unplaced_shell_writes,
                writable_roots=rules.writable_roots,
                project_roots=rules.project_roots,
                shell_read_allowlisted=rules.shell_read_allowlisted,
                secret_dump=rules.secret_dump,
                powershell=rules.powershell,
                git_hold=(
                    GitHold(
                        rules.git_hold.reason,
                        rules.git_hold.can_remember,
                        rules.git_hold.kind,
                    )
                    if rules.git_hold is not None
                    else None
                ),
            ),
            ConversationFacts(
                last_user_message=facts.last_user_message,
                answers_since_user_message=facts.answers_since_user_message,
                delegated=facts.delegated,
            ),
        )
        match answer.decision:
            case Allow(note=note):
                return ToolPolicyAllow(note=note)
            case Deny(reason=reason):
                return ToolPolicyDeny(reason=reason)
            case AskUser(reason=reason):
                # The note a call the user approved shows, as the local gate
                # always showed it.
                return ToolPolicyAskUser(
                    reason=reason, approved_note=f"Approved: {reason}"
                )

    async def settled(
        self, call: ToolPolicyCall, settlement: ToolPolicySettlement
    ) -> JsonObject | None:
        record = await self._policy.settle(
            self._gated(call),
            Settlement(
                decision=settlement.decision, by=settlement.by, grant=settlement.grant
            ),
        )
        return None if record is None else dict(record)

    def _gated(self, call: ToolPolicyCall) -> GatedCall:
        return GatedCall(
            session_id=call.session_id,
            root_session_id=self._root_session_id(),
            turn_id=call.turn_id,
            tool_call_id=call.call_id,
            tool_name=call.tool_name,
            tool_id=call.tool_name,
            arguments=call.arguments,
            can_ask_user=call.can_ask_user,
        )


__all__ = ["LocalToolPolicy"]
