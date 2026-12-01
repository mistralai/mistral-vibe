from __future__ import annotations

import pytest

from vibe.core.subscriptions import (
    MAX_CONSECUTIVE_WAKEUPS,
    EventAuthor,
    Subscription,
    SubscriptionEvent,
    evaluate_guards,
    is_trusted_author,
)
from vibe.core.subscriptions.guards import author_trust, wake_budget


def _subscription(budget_used: int = 0) -> Subscription:
    return Subscription(
        id="sub",
        source="github_pull_request",
        routing_key="github:v1:repo:o/r:pull_request:1",
        external_key="github.com/o/r/pull/1",
        budget_used=budget_used,
    )


def _event(author: EventAuthor | None = None) -> SubscriptionEvent:
    return SubscriptionEvent(
        kind="pull_request.review_comment", dedupe_key="review_comment:1", author=author
    )


@pytest.mark.parametrize(
    ("author", "trusted"),
    [
        (EventAuthor("ana", "User", "OWNER"), True),
        (EventAuthor("ana", "User", "MEMBER"), True),
        (EventAuthor("ana", "User", "COLLABORATOR"), True),
        (EventAuthor("ana", "User", "CONTRIBUTOR"), False),
        (EventAuthor("ana", "User", "FIRST_TIME_CONTRIBUTOR"), False),
        (EventAuthor("ana", "User", "NONE"), False),
        (EventAuthor("copilot-pull-request-reviewer", "Bot", "NONE"), True),
        (EventAuthor("some-bot", "Bot", "NONE"), False),
        # A user cannot borrow a trusted bot's name.
        (EventAuthor("copilot-pull-request-reviewer", "User", "NONE"), False),
    ],
)
def test_author_trust(author: EventAuthor, trusted: bool) -> None:
    assert is_trusted_author(author) is trusted


def test_an_untrusted_author_is_skipped() -> None:
    untrusted = _event(EventAuthor("mallory", "User", "NONE"))

    assert author_trust(_subscription(), untrusted) == "skip_untrusted"
    assert author_trust(_subscription(), _event()) == "deliver"


def test_the_budget_pauses_after_consecutive_wakeups() -> None:
    assert wake_budget(_subscription(MAX_CONSECUTIVE_WAKEUPS - 1), _event()) == (
        "deliver"
    )
    assert wake_budget(_subscription(MAX_CONSECUTIVE_WAKEUPS), _event()) == "pause"


def test_the_first_guard_that_objects_decides() -> None:
    spent = _subscription(MAX_CONSECUTIVE_WAKEUPS)
    untrusted = _event(EventAuthor("mallory", "User", "NONE"))

    assert evaluate_guards((author_trust, wake_budget), spent, untrusted) == (
        "skip_untrusted"
    )
    assert evaluate_guards((author_trust, wake_budget), spent, _event()) == "pause"
    assert evaluate_guards((), spent, untrusted) == "deliver"
