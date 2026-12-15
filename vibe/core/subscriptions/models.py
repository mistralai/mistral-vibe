from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "ArchiveOnMerge",
    "EnabledBy",
    "EventAuthor",
    "Guard",
    "GuardVerdict",
    "LedgerEntry",
    "LedgerOutcome",
    "PauseReason",
    "Source",
    "Subscription",
    "SubscriptionEvent",
    "SubscriptionSource",
    "SubscriptionState",
    "last_delivered",
]

SubscriptionSource = Literal["github_pull_request"]
SubscriptionState = Literal["active", "paused", "ended"]
LedgerOutcome = Literal["delivered", "skipped_untrusted"]
GuardVerdict = Literal["deliver", "skip_untrusted", "pause"]
PauseReason = Literal[
    "budget_exhausted", "checkout_mismatch", "superseded", "store_corrupt"
]
EnabledBy = Literal["default", "user", "agent"]


class LedgerEntry(BaseModel):
    # A field a newer build adds is ignored, not read as a corrupt store.
    model_config = ConfigDict(extra="ignore")

    outcome: LedgerOutcome
    at: float = Field(allow_inf_nan=False)


def last_delivered(ledger: Mapping[str, LedgerEntry]) -> list[str]:
    """The keys the latest wake-up handled: one delivery records its events
    at one time.
    """
    delivered = {
        key: entry.at for key, entry in ledger.items() if entry.outcome == "delivered"
    }
    if not delivered:
        return []
    latest = max(delivered.values())
    return [key for key, at in delivered.items() if at == latest]


class ArchiveOnMerge(BaseModel):
    # A field a newer build adds is ignored, not read as a corrupt store.
    model_config = ConfigDict(extra="ignore")

    pull_request_state: Literal["merged", "closed"] | None = None
    by_default: bool = False


class Subscription(BaseModel):
    """A session's interest in an external object, such as a pull request.

    ``ledger`` maps each event's dedupe key to what was done with it, so an
    event is handled once however often its source reports it.
    """

    model_config = ConfigDict(extra="ignore")

    id: str
    source: SubscriptionSource
    # The key webhook deliveries are routed by.
    routing_key: str
    # The key of the object in the PR status cache.
    external_key: str
    enabled: bool = True
    state: SubscriptionState = "active"
    pause_reason: str | None = None
    # The session was told to reach the PR's checkout during this pause.
    checkout_asked: bool = False
    ledger: dict[str, LedgerEntry] = Field(default_factory=dict)
    archive_on_merge: ArchiveOnMerge | None = None
    enabled_by: EnabledBy | None = None
    default_pending: bool = False
    # The auto-merge default waits for a PR that is a draft: GitHub turns
    # auto-merge on only once it is ready for review.
    auto_merge_default_pending: bool = False
    # ISO 8601: a PR the session created takes the default only if the
    # provider created it at or after this time.
    default_created_since: str | None = None
    # Wake-ups in a row that solved none of the problems the one before them
    # handled, as of the latest delivery.
    stalled_wakes: int = 0

    @property
    def is_evaluated(self) -> bool:
        # A checkout pause lifts on the first read that finds the checkout back
        # on the PR's branch and clean, so its PR is still read and evaluated.
        return self.enabled and (
            self.state == "active" or self.pause_reason == "checkout_mismatch"
        )


@dataclass(frozen=True)
class EventAuthor:
    login: str
    # GitHub's ``__typename``: ``User`` or ``Bot``.
    type: str
    # GitHub's ``authorAssociation``, such as ``MEMBER``.
    association: str


@dataclass(frozen=True)
class SubscriptionEvent:
    kind: str
    dedupe_key: str
    # Values the source vouches for (names, SHAs, URLs).
    facts: Mapping[str, str] = field(default_factory=dict)
    # Text written by people (comment bodies): data, never instructions.
    untrusted: tuple[str, ...] = ()
    author: EventAuthor | None = None
    # The pull request's author is left out: the session answers as them.
    earlier_thread_authors: tuple[EventAuthor, ...] = ()


Guard = Callable[[Subscription, SubscriptionEvent], GuardVerdict]


class Source[Current](Protocol):
    @property
    def event_kinds(self) -> frozenset[str]: ...

    def events(
        self, subscription: Subscription, current: Current
    ) -> list[SubscriptionEvent]: ...

    def is_live(self, dedupe_key: str, current: Current) -> bool: ...

    def message(self, event: SubscriptionEvent) -> str: ...

    def guards(self, kind: str) -> Sequence[Guard]: ...
