"""Which sessions of this machine subscribe to what.

Each session's ``subscriptions.json`` is the truth; this index lets a process
find the subscribers of a webhook delivery, or the PRs every session
subscribes to, without opening each session. ``rebuild`` restores it from the
session files.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from vibe.app_server._session_subscriptions import (
    SUBSCRIPTIONS_FILE,
    read_stored_subscriptions,
)
from vibe.core.paths import VIBE_HOME
from vibe.core.subscriptions import Subscription
from vibe.core.utils.file_lock import async_file_lock
from vibe.observability.logging import logger
from vibe.utils.io import atomic_replace, file_write_lock

__all__ = ["SubscriptionIndex", "subscription_index_path"]

_LOCK_TIMEOUT_SECONDS = 10.0


def subscription_index_path() -> Path:
    return VIBE_HOME.path / "subscriptions" / "index.json"


class _IndexEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    routing_key: str
    external_key: str


class _StoredIndexV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal["vibe.subscription-index/v1"] = "vibe.subscription-index/v1"
    sessions: dict[str, list[_IndexEntry]] = Field(default_factory=dict)


def _entries(subscriptions: Iterable[Subscription]) -> list[_IndexEntry]:
    # Only subscriptions that may wake their session need their PR read.
    return list(
        dict.fromkeys(
            _IndexEntry(
                routing_key=subscription.routing_key,
                external_key=subscription.external_key,
            )
            for subscription in subscriptions
            if subscription.enabled and subscription.state == "active"
        )
    )


class SubscriptionIndex:
    def __init__(self, path: Path) -> None:
        self._path = path

    async def update(
        self, session_id: str, subscriptions: Sequence[Subscription]
    ) -> None:
        entries = _entries(subscriptions)

        def apply(stored: _StoredIndexV1) -> None:
            if entries:
                stored.sessions[session_id] = entries
            else:
                stored.sessions.pop(session_id, None)

        await self._mutate(apply)

    async def remove(self, session_id: str) -> None:
        await self._mutate(lambda stored: stored.sessions.pop(session_id, None))

    async def rebuild(self, session_dirs: Iterable[Path]) -> None:
        directories = list(session_dirs)

        # The session files are read under the lock: an update made while
        # they are read would otherwise be overwritten with older entries.
        def apply(stored: _StoredIndexV1) -> None:
            found = {
                directory.name: _entries(
                    read_stored_subscriptions(directory / SUBSCRIPTIONS_FILE)
                )
                for directory in directories
            }
            stored.sessions = {
                session_id: entries for session_id, entries in found.items() if entries
            }

        await self._mutate(apply)

    async def subscribed_external_keys(self) -> frozenset[str]:
        stored = await asyncio.to_thread(self._read)
        return frozenset(
            entry.external_key
            for entries in stored.sessions.values()
            for entry in entries
        )

    def _read(self) -> _StoredIndexV1:
        try:
            return _StoredIndexV1.model_validate_json(self._path.read_bytes())
        except FileNotFoundError:
            return _StoredIndexV1()
        except (OSError, ValidationError):
            # The session files are the truth: a corrupt index starts over and
            # the next rebuild fills it again.
            logger.warning("Unreadable subscription index", exc_info=True)
            return _StoredIndexV1()

    async def _mutate(self, apply: Callable[[_StoredIndexV1], object]) -> None:
        self._path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        # Every app-server process of the machine writes the index.
        async with (
            file_write_lock(self._path),
            async_file_lock(
                self._path.with_name(f".{self._path.name}.lock"),
                timeout=_LOCK_TIMEOUT_SECONDS,
            ),
        ):
            stored = await asyncio.to_thread(self._read)
            await asyncio.to_thread(apply, stored)
            self._path.touch(mode=0o600, exist_ok=True)
            await atomic_replace(self._path, stored.model_dump_json(indent=2) + "\n")
