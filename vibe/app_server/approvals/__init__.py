"""Vibe's approval decisions for Sessions on the target runtime.

``ApprovalGate`` answers the runtime's approval callbacks from Vibe's rules,
grants, the Session's ``ToolCallPolicy`` and the user. ``policy`` holds the
contract a tool call policy such as Smart Approve implements. The Session API
transport lives in ``approvals.session_api``, imported only where a Session runs
on the Session API, so app server startup loads no Session API module.
"""

from __future__ import annotations

from vibe.app_server.approvals.gate import (
    TARGET_PERMISSION_POLICY,
    USER_DENIAL_REASON,
    AnswerRejectedError,
    ApprovalClosedError,
    ApprovalGate,
    ApprovalLine,
    ApprovalPrompts,
    ApprovalRecorder,
    ApprovalRules,
    ApprovalTransport,
    ListedSubagent,
    OpenApproval,
    RuleAnswer,
    SessionMode,
    SubagentLookup,
    TurnEndedError,
    UnlistedSubagent,
    UserAnswer,
    vibe_tool_name,
)

__all__ = [
    "TARGET_PERMISSION_POLICY",
    "USER_DENIAL_REASON",
    "AnswerRejectedError",
    "ApprovalClosedError",
    "ApprovalGate",
    "ApprovalLine",
    "ApprovalPrompts",
    "ApprovalRecorder",
    "ApprovalRules",
    "ApprovalTransport",
    "ListedSubagent",
    "OpenApproval",
    "RuleAnswer",
    "SessionMode",
    "SubagentLookup",
    "TurnEndedError",
    "UnlistedSubagent",
    "UserAnswer",
    "vibe_tool_name",
]
