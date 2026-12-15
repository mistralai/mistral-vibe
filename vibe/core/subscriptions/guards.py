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
    "author_trust",
    "evaluate_guards",
    "is_trusted_author",
]

TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
# Wake-ups in a row that solve none of the problems the wake-up before them
# handled before a subscription pauses, until the user writes again.
MAX_STALLED_WAKES = 3
# Wake turns since the user last wrote before every subscription pauses,
# whatever they solved: a flaky check would otherwise start the count over
# forever.
MAX_WAKE_TURNS = 20


def is_trusted_author(author: EventAuthor) -> bool:
    # Bots have no association with the repository, but only a GitHub App
    # installed on it can comment there.
    return author.type == "Bot" or author.association in TRUSTED_ASSOCIATIONS


def _bot_answers_an_untrusted_author(event: SubscriptionEvent) -> bool:
    if event.author is None or event.author.type != "Bot":
        return False
    return not all(map(is_trusted_author, event.earlier_thread_authors))


def author_trust(_subscription: Subscription, event: SubscriptionEvent) -> GuardVerdict:
    if event.author is None:
        return "deliver"
    if not is_trusted_author(event.author) or _bot_answers_an_untrusted_author(event):
        return "skip_untrusted"
    return "deliver"


def evaluate_guards(
    guards: Sequence[Guard], subscription: Subscription, event: SubscriptionEvent
) -> GuardVerdict:
    for guard in guards:
        verdict = guard(subscription, event)
        if verdict != "deliver":
            return verdict
    return "deliver"
