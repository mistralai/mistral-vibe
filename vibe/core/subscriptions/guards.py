from __future__ import annotations

from collections.abc import Sequence

from vibe.core.subscriptions.models import (
    EventAuthor,
    Guard,
    GuardVerdict,
    Subscription,
    SubscriptionEvent,
)

__all__ = [
    "MAX_CONSECUTIVE_WAKEUPS",
    "TRUSTED_ASSOCIATIONS",
    "TRUSTED_BOT_LOGINS",
    "author_trust",
    "evaluate_guards",
    "is_trusted_author",
    "wake_budget",
]

TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
# Bots have no association with the repository: only these review bots may
# wake a session.
TRUSTED_BOT_LOGINS = frozenset({"copilot-pull-request-reviewer"})
# Wake-ups a subscription may cause before the user takes a turn again.
MAX_CONSECUTIVE_WAKEUPS = 3


def is_trusted_author(author: EventAuthor) -> bool:
    if author.type == "Bot":
        return author.login.lower() in TRUSTED_BOT_LOGINS
    return author.association in TRUSTED_ASSOCIATIONS


def author_trust(_subscription: Subscription, event: SubscriptionEvent) -> GuardVerdict:
    if event.author is None or is_trusted_author(event.author):
        return "deliver"
    return "skip_untrusted"


def wake_budget(subscription: Subscription, _event: SubscriptionEvent) -> GuardVerdict:
    if subscription.budget_used >= MAX_CONSECUTIVE_WAKEUPS:
        return "pause"
    return "deliver"


def evaluate_guards(
    guards: Sequence[Guard], subscription: Subscription, event: SubscriptionEvent
) -> GuardVerdict:
    for guard in guards:
        verdict = guard(subscription, event)
        if verdict != "deliver":
            return verdict
    return "deliver"
