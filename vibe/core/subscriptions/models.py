from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "EventAuthor",
    "Guard",
    "GuardVerdict",
    "LedgerEntry",
    "LedgerOutcome",
    "Source",
    "Subscription",
    "SubscriptionEvent",
    "SubscriptionSource",
    "SubscriptionState",
]

SubscriptionSource = Literal["github_pull_request"]
SubscriptionState = Literal["active", "paused", "ended"]
LedgerOutcome = Literal["delivered", "skipped_untrusted"]
GuardVerdict = Literal["deliver", "skip_untrusted", "pause"]


class LedgerEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: LedgerOutcome
    at: float = Field(allow_inf_nan=False)


class Subscription(BaseModel):
    """A session's interest in an external object, such as a pull request.

    ``ledger`` maps each event's dedupe key to what was done with it, so an
    event is handled once however often its source reports it.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    source: SubscriptionSource
    # The key webhook deliveries are routed by.
    routing_key: str
    # The key of the object in the PR status cache.
    external_key: str
    enabled: bool = True
    state: SubscriptionState = "active"
    pause_reason: str | None = None
    # Wake-ups since the user last took a turn.
    budget_used: int = Field(default=0, ge=0)
    ledger: dict[str, LedgerEntry] = Field(default_factory=dict)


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
