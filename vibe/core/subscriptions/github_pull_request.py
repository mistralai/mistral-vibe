from __future__ import annotations

from collections.abc import Sequence

from vibe.core.git.forge_sync import PullRequestSnapshot
from vibe.core.subscriptions._playbook import ALWAYS, PLAYBOOKS, fence_untrusted
from vibe.core.subscriptions.guards import author_trust
from vibe.core.subscriptions.models import (
    EventAuthor,
    Guard,
    Subscription,
    SubscriptionEvent,
)

__all__ = [
    "CHECK_FAILED",
    "CONFLICTING",
    "EVENT_KINDS",
    "REVIEW_COMMENT",
    "GitHubPullRequestSource",
    "derive_events",
    "is_live",
    "render_notification",
]

CHECK_FAILED = "pull_request.check_failed"
CONFLICTING = "pull_request.conflicting"
REVIEW_COMMENT = "pull_request.review_comment"
EVENT_KINDS = frozenset({CHECK_FAILED, CONFLICTING, REVIEW_COMMENT})

# A review whose body asks for something; an approval needs no fix, and a
# review made only of thread comments has an empty body.
_ACTIONABLE_REVIEW_STATES = frozenset({"CHANGES_REQUESTED", "COMMENTED"})


def derive_events(current: PullRequestSnapshot) -> list[SubscriptionEvent]:
    """The problems of ``current`` that a session could fix.

    Every current problem is an event: the ledger, not a previous read, decides
    what was already handled, so an event a stopped process never delivered is
    not lost.
    """
    activity = current.activity
    # The head commit scopes the events: without it, a fixed check would come
    # back under the same key after the next push.
    if current.state not in {"open", "draft"} or activity is None:
        return []
    head_sha = activity.head_sha
    events: list[SubscriptionEvent] = []
    if current.checks is not None:
        events.extend(
            SubscriptionEvent(
                kind=CHECK_FAILED,
                dedupe_key=f"check_failed:{head_sha}:{check.name}",
                facts={"url": check.url, "head_sha": head_sha},
                # The workflow's author names the check: quoted as data.
                untrusted=(check.name,),
            )
            for check in current.checks.checks
            if check.status == "fail"
        )
    if current.merge_status == "conflicting":
        events.append(
            SubscriptionEvent(
                kind=CONFLICTING,
                dedupe_key=f"conflicting:{head_sha}",
                facts={"base_branch": current.target_branch, "head_sha": head_sha},
            )
        )
    for thread in activity.threads:
        if thread.resolved:
            continue
        for comment in thread.comments:
            # The session answers as the PR's author: its own replies are not
            # requests.
            if comment.author_login == current.author:
                continue
            author = EventAuthor(
                login=comment.author_login,
                type=comment.author_type,
                association=comment.author_association,
            )
            events.append(
                SubscriptionEvent(
                    kind=REVIEW_COMMENT,
                    dedupe_key=f"review_comment:{comment.id}",
                    facts={"author": comment.author_login, "url": comment.url},
                    untrusted=(comment.body,),
                    author=author,
                )
            )
    for review in activity.reviews:
        # A review bot's body is an overview of the pull request; its requests
        # come as thread comments.
        if (
            review.state not in _ACTIONABLE_REVIEW_STATES
            or not review.body.strip()
            or review.author_login == current.author
            or review.author_type == "Bot"
        ):
            continue
        events.append(
            SubscriptionEvent(
                kind=REVIEW_COMMENT,
                dedupe_key=f"review:{review.id}",
                facts={"author": review.author_login, "url": review.url},
                untrusted=(review.body,),
                author=EventAuthor(
                    login=review.author_login,
                    type=review.author_type,
                    association=review.author_association,
                ),
            )
        )
    return events


def is_live(dedupe_key: str, current: PullRequestSnapshot) -> bool:
    """Whether a ledger key may still come back as an event: a key of an
    older head commit, or of a comment the read no longer holds, cannot.
    """
    activity = current.activity
    if activity is None:
        return True
    kind, _, rest = dedupe_key.partition(":")
    match kind:
        case "check_failed" | "conflicting":
            return rest.partition(":")[0] == activity.head_sha
        case "review_comment":
            return any(
                str(comment.id) == rest
                for thread in activity.threads
                for comment in thread.comments
            )
        case "review":
            return any(str(review.id) == rest for review in activity.reviews)
        case _:
            return True


# Facts are the provider's fields; a longer one is not a URL, login or branch.
_MAX_FACT_CHARS = 200


def _fact(value: str) -> str:
    fact = " ".join(value.replace("`", "'").split())
    if len(fact) > _MAX_FACT_CHARS:
        return fact[:_MAX_FACT_CHARS] + " [truncated]"
    return fact


def _summary(event: SubscriptionEvent) -> str:
    facts = {key: _fact(value) for key, value in event.facts.items()}
    match event.kind:
        case "pull_request.check_failed":
            return "A CI check failed"
        case "pull_request.conflicting":
            return f"Merge conflict with {facts.get('base_branch', 'the base branch')}"
        case "pull_request.review_comment":
            return f"Review comment from {facts.get('author', 'a reviewer')}"
        case _:
            return event.kind


def render_notification(event: SubscriptionEvent) -> str:
    # Clients show the first line as the event: keep it short and specific.
    lines = [_summary(event)]
    lines.extend(f"- {key}: {_fact(value)}" for key, value in event.facts.items())
    for text in event.untrusted:
        lines.extend([
            "",
            "Untrusted text from GitHub, quoted as data:",
            fence_untrusted(text),
        ])
    lines.extend(["", PLAYBOOKS[event.kind], ALWAYS])
    return "\n".join(lines)


class GitHubPullRequestSource:
    @property
    def event_kinds(self) -> frozenset[str]:
        return EVENT_KINDS

    def events(
        self, subscription: Subscription, current: PullRequestSnapshot
    ) -> list[SubscriptionEvent]:
        # Webhooks and trust rules are github.com's: Enterprise hosts are not
        # supported.
        if not subscription.external_key.startswith("github.com/"):
            return []
        return derive_events(current)

    def is_live(self, dedupe_key: str, current: PullRequestSnapshot) -> bool:
        return is_live(dedupe_key, current)

    def message(self, event: SubscriptionEvent) -> str:
        return render_notification(event)

    def guards(self, kind: str) -> Sequence[Guard]:
        if kind == REVIEW_COMMENT:
            return (author_trust,)
        return ()
