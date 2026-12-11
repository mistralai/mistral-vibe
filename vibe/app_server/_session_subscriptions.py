from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
import secrets
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict

from vibe.core.subscriptions import (
    ArchiveOnMerge,
    EnabledBy,
    LedgerEntry,
    LedgerOutcome,
    PauseReason,
    Subscription,
    last_delivered,
)
from vibe.utils.io import atomic_replace, file_write_lock, read_safe_async

__all__ = [
    "MAX_LEDGER_ENTRIES",
    "SUBSCRIPTIONS_FILE",
    "SessionSubscriptions",
    "SubscriptionStoreError",
    "read_stored_subscriptions",
]

SUBSCRIPTIONS_FILE = "subscriptions.json"
MAX_LEDGER_ENTRIES = 500


class SubscriptionStoreError(RuntimeError):
    pass


class _StoredSubscriptionsV1(BaseModel):
    # As the index: what a newer build adds is ignored, not read as corrupt.
    model_config = ConfigDict(extra="ignore")

    format: Literal["vibe.subscriptions/v1"] = "vibe.subscriptions/v1"
    subscriptions: list[Subscription]


def read_stored_subscriptions(path: Path) -> list[Subscription]:
    """Best-effort read for callers that do not own the session's store: a
    missing or corrupt file yields no subscriptions.
    """
    try:
        if not path.exists():
            return []
        stored = _StoredSubscriptionsV1.model_validate_json(path.read_text())
    except Exception:
        return []
    return [subscription.model_copy(deep=True) for subscription in stored.subscriptions]


def _pruned(
    ledger: dict[str, LedgerEntry],
    recorded: Collection[str],
    live: Callable[[str], bool] | None,
) -> dict[str, LedgerEntry]:
    """Drop the keys that can no longer come back as events.

    Age is no guide: the oldest entries are the longest-open problems, and a
    dropped key that is still live would wake the session again. The size cap
    is a safety net for a ledger recorded without a read (``live`` is
    ``None``); it never drops a live key.
    """
    # The latest wake-up's keys stay until the next one: whether it made
    # progress is read from them.
    held = {*recorded, *last_delivered(ledger)}
    kept = {
        key: entry
        for key, entry in ledger.items()
        if key in held or live is None or live(key)
    }
    excess = len(kept) - MAX_LEDGER_ENTRIES
    if live is not None or excess <= 0:
        return kept
    oldest = sorted(
        (key for key in kept if key not in recorded), key=lambda key: kept[key].at
    )
    for key in oldest[:excess]:
        del kept[key]
    return kept


def _disowned(subscription: Subscription) -> Subscription:
    update: dict[str, object] = {
        "enabled": False,
        "enabled_by": None,
        "default_pending": False,
        "auto_merge_default_pending": subscription.auto_merge_default_pending
        and not subscription.default_pending,
    }
    if subscription.state == "paused":
        update |= {"state": "active", "pause_reason": None, "checkout_asked": False}
    return subscription.model_copy(update=update)


def _forked(subscription: Subscription) -> Subscription:
    return _disowned(subscription).model_copy(
        update={"archive_on_merge": None, "auto_merge_default_pending": False}
    )


class SessionSubscriptions:
    def __init__(self, path: Path, *, persistent: Callable[[], bool]) -> None:
        self._path = path
        self._persistent = persistent
        self._subscriptions: list[Subscription] = []
        self._lock = asyncio.Lock()
        self._loaded = False

    async def restore(self) -> None:
        if not self._path.exists():
            async with self._lock:
                self._loaded = True
            return
        try:
            raw = (await read_safe_async(self._path, raise_on_error=True)).text
            stored = _StoredSubscriptionsV1.model_validate_json(raw)
        except Exception as exc:
            raise SubscriptionStoreError(
                f"Failed to read subscriptions at {self._path}: {exc}"
            ) from exc
        async with self._lock:
            self._subscriptions = [
                subscription.model_copy(deep=True)
                for subscription in stored.subscriptions
            ]
            self._loaded = True

    async def quarantine_corrupt_store(self) -> Path:
        async with self._lock:
            quarantine_path = self._path.with_name(
                f"{self._path.stem}.corrupt-{secrets.token_hex(4)}{self._path.suffix}"
            )
            try:
                async with file_write_lock(self._path):
                    await asyncio.to_thread(self._path.replace, quarantine_path)
            except Exception as exc:
                raise SubscriptionStoreError(
                    f"Failed to preserve corrupt subscriptions at {self._path}: {exc}"
                ) from exc
            self._subscriptions = []
            self._loaded = True
            return quarantine_path

    async def replace(self, subscriptions: Sequence[Subscription]) -> None:
        async with self._lock:
            await self._commit(subscriptions)

    def snapshot(self) -> list[Subscription]:
        # Every mutation replaces the list wholesale on the event loop, so a
        # synchronous read never sees a half-applied update.
        return [
            subscription.model_copy(deep=True) for subscription in self._subscriptions
        ]

    async def upsert(self, subscription: Subscription) -> Subscription:
        async with self._lock:
            replaced = False
            subscriptions: list[Subscription] = []
            for item in self._subscriptions:
                if item.id == subscription.id:
                    subscriptions.append(subscription)
                    replaced = True
                else:
                    subscriptions.append(item)
            if not replaced:
                subscriptions.append(subscription)
            await self._commit(subscriptions)
            return subscription.model_copy(deep=True)

    def find(self, external_key: str) -> Subscription | None:
        return next(
            (
                subscription.model_copy(deep=True)
                for subscription in self._subscriptions
                if subscription.external_key == external_key
            ),
            None,
        )

    async def pause(
        self, subscription_id: str, reason: PauseReason, *, checkout_asked: bool = False
    ) -> Subscription | None:
        return await self._update(
            subscription_id,
            lambda subscription: subscription.model_copy(
                update={
                    "state": "paused",
                    "pause_reason": reason,
                    "checkout_asked": checkout_asked,
                }
            ),
        )

    async def pause_for_budget(
        self, subscription_id: str, stalled_wakes: int
    ) -> Subscription | None:
        return await self._update(
            subscription_id,
            lambda subscription: subscription.model_copy(
                update={
                    "state": "paused",
                    "pause_reason": "budget_exhausted",
                    "checkout_asked": False,
                    "stalled_wakes": stalled_wakes,
                }
            ),
        )

    async def clear_stalled_wakes(self, subscription_id: str) -> Subscription | None:
        return await self._update(
            subscription_id,
            lambda subscription: subscription.model_copy(update={"stalled_wakes": 0}),
        )

    async def resume(self, subscription_id: str) -> Subscription | None:
        return await self._update(
            subscription_id,
            lambda subscription: subscription.model_copy(
                update={
                    "state": "active",
                    "pause_reason": None,
                    "checkout_asked": False,
                }
            ),
        )

    async def mark_checkout_asked(self, subscription_id: str) -> Subscription | None:
        return await self._update(
            subscription_id,
            lambda subscription: subscription.model_copy(
                update={"checkout_asked": True}
            ),
        )

    async def set_enabled(
        self, subscription_id: str, enabled: bool, *, by: EnabledBy
    ) -> Subscription | None:
        """Turn a subscription on or off. Turning it on is the user taking
        charge again: it resumes, whatever paused it.
        """
        settled: dict[str, object] = {
            "enabled_by": by,
            "default_pending": False,
            "stalled_wakes": 0,
        }
        return await self._update(
            subscription_id,
            lambda subscription: subscription.model_copy(
                update={
                    "enabled": True,
                    "state": "active",
                    "pause_reason": None,
                    "checkout_asked": False,
                }
                | settled
                if enabled
                else {"enabled": False} | settled
            ),
        )

    async def settle_default(self, subscription_id: str) -> Subscription | None:
        return await self._update(
            subscription_id,
            lambda subscription: subscription.model_copy(
                update={"default_pending": False}
            ),
        )

    async def settle_auto_merge_default(
        self, subscription_id: str
    ) -> Subscription | None:
        return await self._update(
            subscription_id,
            lambda subscription: subscription.model_copy(
                update={"auto_merge_default_pending": False}
            ),
        )

    async def record(
        self,
        subscription_id: str,
        dedupe_key: str,
        outcome: LedgerOutcome,
        *,
        live: Callable[[str], bool] | None = None,
        now: float | None = None,
    ) -> Subscription | None:
        """Note what was done with an event.

        ``live`` tells, from the read the event came from, which ledger keys
        may still come back (``Source.is_live``); the others are dropped.
        """
        return await self._record(subscription_id, [dedupe_key], outcome, live, now)

    async def record_delivery(
        self,
        subscription_id: str,
        dedupe_keys: Sequence[str],
        *,
        stalled_wakes: int,
        live: Callable[[str], bool] | None = None,
        now: float | None = None,
    ) -> Subscription | None:
        return await self._record(
            subscription_id,
            dedupe_keys,
            "delivered",
            live,
            now,
            {"stalled_wakes": stalled_wakes},
        )

    async def _record(
        self,
        subscription_id: str,
        dedupe_keys: Sequence[str],
        outcome: LedgerOutcome,
        live: Callable[[str], bool] | None,
        now: float | None,
        update: dict[str, object] | None = None,
    ) -> Subscription | None:
        async with self._lock:
            subscription = next(
                (item for item in self._subscriptions if item.id == subscription_id),
                None,
            )
            if subscription is None:
                return None
            entry = LedgerEntry(
                outcome=outcome, at=now if now is not None else time.time()
            )
            ledger = subscription.ledger | dict.fromkeys(dedupe_keys, entry)
            recorded = subscription.model_copy(
                update={"ledger": _pruned(ledger, dedupe_keys, live)} | (update or {}),
                deep=True,
            )
            await self._commit([
                recorded if item.id == subscription_id else item
                for item in self._subscriptions
            ])
            return recorded.model_copy(deep=True)

    async def set_archive_on_merge(
        self, subscription_id: str, checked: bool, *, by_default: bool = False
    ) -> Subscription | None:
        def change(subscription: Subscription) -> Subscription:
            archive = (
                (subscription.archive_on_merge or ArchiveOnMerge()).model_copy(
                    update={"by_default": by_default}
                )
                if checked
                else None
            )
            return subscription.model_copy(
                update={"archive_on_merge": archive, "default_pending": False}
            )

        return await self._update(subscription_id, change)

    async def record_pull_request_state(
        self, subscription_id: str, state: Literal["merged", "closed"]
    ) -> Subscription | None:
        def change(subscription: Subscription) -> Subscription:
            archive = subscription.archive_on_merge
            if archive is None:
                return subscription
            return subscription.model_copy(
                update={
                    "archive_on_merge": archive.model_copy(
                        update={"pull_request_state": state}
                    )
                }
            )

        return await self._update(subscription_id, change)

    async def clear_archive_on_merge(self) -> None:
        async with self._lock:
            if all(item.archive_on_merge is None for item in self._subscriptions):
                return
            await self._commit([
                item.model_copy(update={"archive_on_merge": None})
                for item in self._subscriptions
            ])

    async def _update(
        self, subscription_id: str, change: Callable[[Subscription], Subscription]
    ) -> Subscription | None:
        async with self._lock:
            current = next(
                (item for item in self._subscriptions if item.id == subscription_id),
                None,
            )
            if current is None:
                return None
            changed = change(current)
            if changed != current:
                await self._commit([
                    changed if item.id == subscription_id else item
                    for item in self._subscriptions
                ])
            return changed.model_copy(deep=True)

    async def copy_from_fork(self, parent_path: Path) -> None:
        """Start a fork with its parent's subscriptions, disabled: the parent
        keeps answering for the PR until the user turns the fork's on. The
        fork is a new session: the parent's pauses stay with the parent.
        """
        await self.replace([
            _forked(subscription)
            for subscription in read_stored_subscriptions(parent_path)
        ])

    async def carry_over(self, source_path: Path, owned: Callable[[str], bool]) -> None:
        """Start a session that replaces its source on screen (/clear, a rewind)
        with the source's subscriptions as they stand: to the user it is the
        same session. Auto-fix on a PR the source does not own is copied off,
        as a fork's is.
        """
        await self.replace([
            subscription.model_copy(update={"checkout_asked": False})
            if owned(subscription.external_key)
            else _disowned(subscription)
            for subscription in read_stored_subscriptions(source_path)
        ])

    async def persist(self) -> None:
        async with self._lock:
            if self._loaded:
                await self._persist(
                    _StoredSubscriptionsV1(subscriptions=self._subscriptions)
                )

    async def _commit(self, subscriptions: Sequence[Subscription]) -> None:
        candidate = _StoredSubscriptionsV1(subscriptions=list(subscriptions))
        await self._persist(candidate)
        self._subscriptions = candidate.subscriptions
        self._loaded = True

    async def _persist(self, stored: _StoredSubscriptionsV1) -> None:
        if not self._persistent():
            return
        try:
            self._path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            # Ledger keys and comment URLs describe private repositories: the
            # file is created owner-only; an existing file keeps its mode.
            self._path.touch(mode=0o600, exist_ok=True)
            payload = stored.model_dump_json(indent=2, exclude_none=True) + "\n"
            async with file_write_lock(self._path):
                await atomic_replace(self._path, payload)
        except Exception as exc:
            raise SubscriptionStoreError(
                f"Failed to persist subscriptions at {self._path}: {exc}"
            ) from exc
