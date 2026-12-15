"""Smart Approve: a model decides whether each tool call may run on its own.

The module owns the classifier, its prompt, the outcome policy, the protected
paths, the deny counters and the escalation decision. It decides calls through
``ToolCallPolicy`` (``vibe.app_server.approvals.policy``); whoever gates the
call (the target runtime's approval gate, or the local runtime's ``classify``
mode through ``LocalToolPolicy``) asks the user and keeps the grants.

The Session wiring builds one ``SmartApproveSlot`` per derivation, binds it to
the Session once the Session exists, and hands ``local_tool_policy`` to the
local runtime.
"""

from __future__ import annotations

from vibe.app_server.smart_approve._classifier import (
    CLASSIFY_TIMEOUT_S,
    Classifier,
    ClassifierRoute,
    ModelClassifier,
)
from vibe.app_server.smart_approve._local import LocalToolPolicy
from vibe.app_server.smart_approve._policy import (
    BROWSER_APPROVAL_REASON,
    SMART_APPROVE_FIELD,
    SmartApprovePolicy,
    SmartApproveSessions,
)
from vibe.app_server.smart_approve._prompt import (
    CLASSIFIER_PROMPT,
    CLASSIFIER_PROMPT_VERSION,
)
from vibe.app_server.smart_approve._wiring import (
    ClassifierRoutes,
    SmartApproveSlot,
    local_tool_policy,
    smart_approve_policy,
)

__all__ = [
    "BROWSER_APPROVAL_REASON",
    "CLASSIFIER_PROMPT",
    "CLASSIFIER_PROMPT_VERSION",
    "CLASSIFY_TIMEOUT_S",
    "SMART_APPROVE_FIELD",
    "Classifier",
    "ClassifierRoute",
    "ClassifierRoutes",
    "LocalToolPolicy",
    "ModelClassifier",
    "SmartApprovePolicy",
    "SmartApproveSessions",
    "SmartApproveSlot",
    "local_tool_policy",
    "smart_approve_policy",
]
