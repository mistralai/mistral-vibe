"""Unloaded sessions with auto-fix events to deliver: found from their PR reads,
and asked for with ``subscriptions/attention``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
import time

from vibe.app_server._pull_request_cache import (
    CachedPullRequest,
    Read,
    pull_request_cache,
)
from vibe.app_server._session_subscriptions import (
    SUBSCRIPTIONS_FILE,
    read_stored_subscriptions,
)
from vibe.app_server._subscription_index import subscription_index
from vibe.app_server._unified_subscriptions import archive_due, archive_waiting, logged
from vibe.app_server._utils import now_ms
from vibe.app_server.protocol import SubscriptionsAttentionParams
from vibe.core.git.forge_sync import PullRequestSnapshot
from vibe.core.subscriptions import (
    GitHubPullRequestSource,
    Subscription,
    evaluate_guards,
)

_SOURCE = GitHubPullRequestSource()


async def pending_events(
    session_dir: Path, external_key: str, snapshot: PullRequestSnapshot
) -> frozenset[str]:
    """The events a session no process holds would act on once loaded, read
    without touching its store or its checkout.
    """
    subscriptions = await asyncio.to_thread(
        read_stored_subscriptions, session_dir / SUBSCRIPTIONS_FILE
    )
    subscription = next(
        (item for item in subscriptions if item.external_key == external_key), None
    )
    if subscription is None:
        return frozenset()
    archive = _pending_archive(subscriptions, subscription, snapshot.state)
    if not subscription.is_evaluated:
        return archive
    if (await subscription_index().owners()).get(external_key) != session_dir.name:
        return archive
    return archive | frozenset(
        event.dedupe_key
        for event in _SOURCE.events(subscription, snapshot)
        if event.dedupe_key not in subscription.ledger
        and evaluate_guards(_SOURCE.guards(event.kind), subscription, event)
        != "skip_untrusted"
    )


def _pending_archive(
    subscriptions: Sequence[Subscription], subscription: Subscription, state: str
) -> frozenset[str]:
    if not archive_waiting(subscription):
        return frozenset()
    recorded = (
        subscription.archive_on_merge.pull_request_state
        if subscription.archive_on_merge is not None
        else None
    )
    if state in {"merged", "closed"} and recorded != state:
        return frozenset({f"archive_on_merge:{state}"})
    if archive_due(subscriptions):
        return frozenset({"archive_on_merge:due"})
    return frozenset()


# How long a session's same pending events stay quiet after an attention.
ATTENTION_QUIET_SECONDS = 300.0
_ATTENTION_MAX_QUIET_SECONDS = 3600.0


@dataclass(frozen=True, slots=True)
class _Asked:
    events: frozenset[str]
    at: float
    quiet: float


class SubscriptionAttention:
    """Tells a client which stored sessions have subscription events to
    deliver (``subscriptions/attention``), so it can load them.

    Each indexed session no process here holds has its subscribed PRs watched;
    a read with events not yet in the ledger asks for attention, once per set
    of events of a PR. The same set is asked for again after
    ``ATTENTION_QUIET_SECONDS``, then twice as long each time up to an hour: a
    session that loads and still cannot deliver is not reloaded every few
    minutes for as long as the PR keeps the event.
    """

    def __init__(
        self,
        notify: Callable[[str, SubscriptionsAttentionParams], None],
        *,
        loaded: Callable[[str], bool],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._notify = notify
        self._loaded = loaded
        self._clock = clock
        self._sessions: dict[str, frozenset[str]] = {}
        self._storage_root: str | None = None
        self._asked: dict[tuple[str, str], _Asked] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    async def scan(
        self,
        storage_root: str,
        watch: Callable[[str], Awaitable[bool]],
        unwatch: Callable[[str], object],
    ) -> None:
        self._storage_root = storage_root
        previous = self._sessions
        subscribed = await subscription_index().subscribed_sessions()
        self._sessions = {
            session_id: keys
            for session_id, keys in subscribed.items()
            if not self._loaded(session_id)
        }
        for session_id in previous.keys() - self._sessions.keys():
            unwatch(session_id)
        # Kept while the session is loaded too: one that loaded and could not
        # deliver must not be asked for again as soon as it is released.
        self._asked = {
            (session_id, key): asked
            for (session_id, key), asked in self._asked.items()
            if key in subscribed.get(session_id, ())
        }
        cache = pull_request_cache()
        for session_id, keys in list(self._sessions.items()):
            if not await watch(session_id):
                # Its project turned auto-fix off: a watch from an earlier
                # pass must stop too.
                unwatch(session_id)
                del self._sessions[session_id]
                continue
            for key in keys:
                entry = cache.get(key)
                if entry is not None:
                    self._spawn(session_id, entry)

    def stop_watching(self, unwatch: Callable[[str], object]) -> None:
        for session_id in self._sessions:
            unwatch(session_id)
        self._sessions = {}
        self._asked = {}

    def read(self, update: Read) -> None:
        entry = update.entry
        if not isinstance(entry, CachedPullRequest):
            return
        if entry.external_key not in self._sessions.get(update.session_id, ()):
            return
        self._spawn(update.session_id, entry)

    def close(self) -> None:
        for task in self._tasks:
            task.cancel()

    def _spawn(self, session_id: str, entry: CachedPullRequest) -> None:
        task = asyncio.create_task(
            logged(self._check(session_id, entry), session_id, entry.external_key)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _check(self, session_id: str, entry: CachedPullRequest) -> None:
        if self._storage_root is None or self._loaded(session_id):
            return
        pending = await pending_events(
            Path(self._storage_root) / "unified" / session_id,
            entry.external_key,
            entry.snapshot,
        )
        asked_for = (session_id, entry.external_key)
        if not pending:
            self._asked.pop(asked_for, None)
            return
        now = self._clock()
        asked = self._asked.get(asked_for)
        quiet = ATTENTION_QUIET_SECONDS
        if asked is not None and pending <= asked.events:
            if now - asked.at < asked.quiet:
                return
            quiet = min(asked.quiet * 2, _ATTENTION_MAX_QUIET_SECONDS)
        self._asked[asked_for] = _Asked(events=pending, at=now, quiet=quiet)
        self._notify(
            "subscriptions/attention",
            SubscriptionsAttentionParams(
                event_id=0, session_id=session_id, emitted_at=now_ms()
            ),
        )


__all__ = ["ATTENTION_QUIET_SECONDS", "SubscriptionAttention", "pending_events"]
