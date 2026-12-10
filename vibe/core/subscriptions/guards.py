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
    "MAX_STALLED_WAKES",
    "MAX_WAKE_TURNS",
    "TRUSTED_ASSOCIATIONS",
    "TRUSTED_BOT_LOGINS",
    "author_trust",
    "evaluate_guards",
    "is_trusted_author",
]

TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
# Bots have no association with the repository: only these review bots
# (GitHub Copilot, Cursor Bugbot, Mistral's Felix) may wake a session.
TRUSTED_BOT_LOGINS = frozenset({
    "copilot-pull-request-reviewer",
    "cursor",
    "mistralai-felix",
})
# Wake-ups in a row that solve none of the problems the wake-up before them
# handled before a subscription pauses, until the user writes again.
MAX_STALLED_WAKES = 3
# Wake turns since the user last wrote before every subscription pauses,
# whatever they solved: a flaky check would otherwise start the count over
# forever.
MAX_WAKE_TURNS = 20


def is_trusted_author(author: EventAuthor) -> bool:
    if author.type == "Bot":
        return author.login.lower() in TRUSTED_BOT_LOGINS
    return author.association in TRUSTED_ASSOCIATIONS


def author_trust(_subscription: Subscription, event: SubscriptionEvent) -> GuardVerdict:
    if event.author is None or is_trusted_author(event.author):
        return "deliver"
    return "skip_untrusted"


def evaluate_guards(
    guards: Sequence[Guard], subscription: Subscription, event: SubscriptionEvent
) -> GuardVerdict:
    for guard in guards:
        verdict = guard(subscription, event)
        if verdict != "deliver":
            return verdict
    return "deliver"
