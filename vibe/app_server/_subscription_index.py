"""Which sessions of this machine subscribe to what.

Each session's ``subscriptions.json`` is the truth; this index lets a process
find the subscribers of a webhook delivery, or the PRs every session
subscribes to, without opening each session. ``rebuild`` restores it from the
session files.

One session per PR: the index alone records which session owns a PR
(``claims``). Only turning auto-fix on claims a PR, and only its owner
delivers (``owner``); a PR nobody owns stays unowned until the user turns
auto-fix on somewhere. Archiving the owner sets its claim aside
(``archived_claims``) and unarchiving gives it back, unless another session
claimed the PR meanwhile. No session ever rewrites another's file.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from vibe.app_server._session_data_store import read_session_metadata
from vibe.app_server._session_projection import metadata_archived_at_ms
from vibe.app_server._session_subscriptions import (
    SUBSCRIPTIONS_FILE,
    read_stored_subscriptions,
)
from vibe.core.paths import VIBE_HOME
from vibe.core.subscriptions import Subscription
from vibe.core.utils.file_lock import async_file_lock
from vibe.observability.logging import logger
from vibe.utils.io import atomic_replace, file_write_lock

__all__ = [
    "ClaimedFrom",
    "Released",
    "SubscriptionIndex",
    "SubscriptionIndexError",
    "subscription_index",
    "subscription_index_path",
]

_LOCK_TIMEOUT_SECONDS = 10.0
_DEFAULTS_SETTLED_KEPT = 1000
_FORMAT = "vibe.subscription-index/v1"


class SubscriptionIndexError(Exception):
    pass


def subscription_index_path() -> Path:
    return VIBE_HOME.path / "subscriptions" / "index.json"


# A field a newer build adds must not make the index unreadable here: Desktop
# and the CLI each ship their own app server and share it.
class _IndexEntry(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    routing_key: str
    external_key: str


class _StoredIndexV1(BaseModel):
    model_config = ConfigDict(extra="ignore")

    format: Literal["vibe.subscription-index/v1"] = _FORMAT
    sessions: dict[str, list[_IndexEntry]] = Field(default_factory=dict)
    # The session each claimed external key belongs to.
    claims: dict[str, str] = Field(default_factory=dict)
    # The claims of archived owners, given back when they are unarchived.
    archived_claims: dict[str, str] = Field(default_factory=dict)
    # Not claimed: any number of sessions may wait for the same PR to merge.
    # An older Vibe that writes the index drops it until the next rebuild.
    archive_on_merge: dict[str, list[_IndexEntry]] = Field(default_factory=dict)
    # An older Vibe that writes the index drops it.
    defaults_settled: list[str] = Field(default_factory=list)


def _entries(subscriptions: Iterable[Subscription]) -> list[_IndexEntry]:
    # Only subscriptions that may wake their session need their PR read.
    return list(
        dict.fromkeys(
            _IndexEntry(
                routing_key=subscription.routing_key,
                external_key=subscription.external_key,
            )
            for subscription in subscriptions
            if subscription.is_evaluated
        )
    )


def _archive_entries(subscriptions: Iterable[Subscription]) -> list[_IndexEntry]:
    return list(
        dict.fromkeys(
            _IndexEntry(
                routing_key=subscription.routing_key,
                external_key=subscription.external_key,
            )
            for subscription in subscriptions
            if subscription.archive_on_merge is not None
        )
    )


def _set_archive_entries(
    stored: _StoredIndexV1, session_id: str, entries: list[_IndexEntry]
) -> None:
    if entries:
        stored.archive_on_merge[session_id] = entries
    else:
        stored.archive_on_merge.pop(session_id, None)


def _set_entries(
    stored: _StoredIndexV1, session_id: str, entries: list[_IndexEntry]
) -> None:
    # Only the owner of a PR delivers, so only its owner needs it read.
    kept = [
        entry
        for entry in entries
        if stored.claims.get(entry.external_key) == session_id
    ]
    if kept:
        stored.sessions[session_id] = kept
    else:
        stored.sessions.pop(session_id, None)


def _owned_by(claims: dict[str, str], session_id: str) -> set[str]:
    return {key for key, owner in claims.items() if owner == session_id}


class SubscriptionIndex:
    def __init__(self, path: Path) -> None:
        self._path = path

    async def update(
        self, session_id: str, subscriptions: Sequence[Subscription]
    ) -> None:
        entries = _entries(subscriptions)
        archive_entries = _archive_entries(subscriptions)

        def apply(stored: _StoredIndexV1) -> None:
            _set_entries(stored, session_id, entries)
            _set_archive_entries(stored, session_id, archive_entries)

        await self._mutate(apply)

    async def claim(self, session_id: str, external_key: str) -> ClaimedFrom:
        """Make ``session_id`` the owner of ``external_key``; the other
        sessions' entries for it leave the index. Returns what it replaced,
        for ``undo_claim``.
        """
        replaced = ClaimedFrom(owner=None, entry=None, archived_owner=None)

        def apply(stored: _StoredIndexV1) -> None:
            nonlocal replaced
            owner = stored.claims.get(external_key)
            replaced = ClaimedFrom(
                owner=owner,
                entry=next(
                    (
                        entry
                        for entry in stored.sessions.get(owner or "", [])
                        if entry.external_key == external_key
                    ),
                    None,
                ),
                archived_owner=stored.archived_claims.get(external_key),
            )
            _claim(stored, session_id, external_key)

        await self._mutate(apply)
        return replaced

    async def undo_claim(
        self, session_id: str, external_key: str, replaced: ClaimedFrom
    ) -> None:
        """Put back what ``claim`` replaced, unless the PR changed hands since."""

        def apply(stored: _StoredIndexV1) -> None:
            if stored.claims.get(external_key) == session_id:
                pass
            elif (
                stored.archived_claims.get(external_key) == session_id
                and external_key not in stored.claims
            ):
                # Archived since: its claim was set aside, not given away.
                del stored.archived_claims[external_key]
            else:
                return
            if replaced.owner is None:
                stored.claims.pop(external_key, None)
            else:
                stored.claims[external_key] = replaced.owner
                entries = stored.sessions.setdefault(replaced.owner, [])
                if replaced.entry is not None and replaced.entry not in entries:
                    entries.append(replaced.entry)
            if replaced.archived_owner is not None:
                stored.archived_claims[external_key] = replaced.archived_owner
            _set_entries(stored, session_id, stored.sessions.get(session_id, []))

        await self._mutate(apply)

    async def transfer(
        self, source_id: str, target_id: str, *, only: frozenset[str] | None = None
    ) -> frozenset[str]:
        """Give ``target_id`` the PRs ``source_id`` owns, in one step: the
        target replaces the source (``/clear``, a rewind). With ``only``, the
        source's other PRs are released. Returns the PRs given.
        """
        moved: set[str] = set()

        def apply(stored: _StoredIndexV1) -> None:
            for key, owner in list(stored.claims.items()):
                if owner != source_id:
                    continue
                if only is None or key in only:
                    stored.claims[key] = target_id
                    moved.add(key)
                else:
                    del stored.claims[key]
            stored.sessions.pop(source_id, None)
            stored.archive_on_merge.pop(source_id, None)

        await self._mutate(apply)
        return frozenset(moved)

    async def claim_unowned(
        self, session_id: str, external_key: str, *, archived_owner_counts: bool = False
    ) -> bool:
        """Claim ``external_key`` unless another session owns it: one that
        turned auto-fix on since was the user's last choice.
        """
        claimed = False

        def apply(stored: _StoredIndexV1) -> None:
            nonlocal claimed
            owners = [stored.claims.get(external_key, session_id)]
            if archived_owner_counts:
                owners.append(stored.archived_claims.get(external_key, session_id))
            if all(owner == session_id for owner in owners):
                _claim(stored, session_id, external_key)
                claimed = True

        await self._mutate(apply)
        return claimed

    async def release(self, session_id: str, external_key: str) -> Released:
        """Returns what it released, for ``undo_release``."""
        released = Released(claim=False, archived_claim=False)

        def apply(stored: _StoredIndexV1) -> None:
            nonlocal released
            released = Released(
                claim=stored.claims.get(external_key) == session_id,
                archived_claim=stored.archived_claims.get(external_key) == session_id,
            )
            if released.claim:
                del stored.claims[external_key]
            if released.archived_claim:
                del stored.archived_claims[external_key]

        await self._mutate(apply)
        return released

    async def undo_release(
        self, session_id: str, external_key: str, released: Released
    ) -> None:
        """Put back what ``release`` took, unless another session claimed the
        PR since.
        """

        def apply(stored: _StoredIndexV1) -> None:
            if released.claim and external_key not in stored.claims:
                stored.claims[external_key] = session_id
            if released.archived_claim and external_key not in stored.archived_claims:
                stored.archived_claims[external_key] = session_id

        await self._mutate(apply)

    async def settle_default(self, external_key: str) -> None:
        def apply(stored: _StoredIndexV1) -> None:
            if external_key not in stored.defaults_settled:
                stored.defaults_settled = [*stored.defaults_settled, external_key][
                    -_DEFAULTS_SETTLED_KEPT:
                ]

        await self._mutate(apply)

    async def default_settled(self, external_key: str) -> bool:
        stored = await asyncio.to_thread(self._read)
        return external_key in stored.defaults_settled

    async def owner(self, external_key: str) -> str | None:
        return (await self.owners()).get(external_key)

    async def holder(self, external_key: str) -> str | None:
        stored = await asyncio.to_thread(self._read)
        return stored.claims.get(external_key) or stored.archived_claims.get(
            external_key
        )

    async def owners(self) -> dict[str, str]:
        stored = await asyncio.to_thread(self._read)
        return dict(stored.claims)

    async def archive(self, session_id: str) -> None:
        def apply(stored: _StoredIndexV1) -> None:
            _set_entries(stored, session_id, [])
            _set_archive_entries(stored, session_id, [])
            for key in _owned_by(stored.claims, session_id):
                stored.archived_claims[key] = stored.claims.pop(key)

        await self._mutate(apply)

    async def unarchive(
        self, session_id: str, subscriptions: Sequence[Subscription]
    ) -> None:
        entries = _entries(subscriptions)
        archive_entries = _archive_entries(subscriptions)

        def apply(stored: _StoredIndexV1) -> None:
            for key in _owned_by(stored.archived_claims, session_id):
                del stored.archived_claims[key]
                stored.claims.setdefault(key, session_id)
            _set_entries(stored, session_id, entries)
            _set_archive_entries(stored, session_id, archive_entries)

        await self._mutate(apply)

    async def forget(self, session_ids: Iterable[str]) -> None:
        """Drop deleted sessions: their entries and every claim they hold."""
        gone = frozenset(session_ids)

        def apply(stored: _StoredIndexV1) -> None:
            for session_id in gone:
                stored.sessions.pop(session_id, None)
                stored.archive_on_merge.pop(session_id, None)
            stored.claims = {
                key: owner for key, owner in stored.claims.items() if owner not in gone
            }
            stored.archived_claims = {
                key: owner
                for key, owner in stored.archived_claims.items()
                if owner not in gone
            }

        await self._mutate(apply)

    async def rebuild(
        self, session_dirs: Iterable[Path], *, scanned: Iterable[Path]
    ) -> None:
        """Rebuild the entries and claims of the ``scanned`` session folders
        from ``session_dirs``, the ones of them that subscribe. A session stored
        under another root keeps its entries and claims: its own process
        rebuilds them.
        """
        folders = {folder.name: folder for folder in scanned}
        subscribing = {directory.name: directory for directory in session_dirs}

        # The session files are read under the lock: an update made while
        # they are read would otherwise be overwritten with older entries.
        def apply(stored: _StoredIndexV1) -> None:
            unlisted = {
                session_id
                for session_id in stored.claims.values()
                if session_id in folders and session_id not in subscribing
            }
            # A session archived without its claims set aside (a crash in
            # between) gets them set aside now, as archiving would have.
            archived = {
                session_id
                for session_id in unlisted
                if metadata_archived_at_ms(read_session_metadata(folders[session_id]))
                is not None
            }
            for key, owner in list(stored.claims.items()):
                if owner in archived:
                    stored.archived_claims[key] = stored.claims.pop(key)
            waiting = {
                session_id
                for session_id in stored.archive_on_merge
                if session_id in folders and session_id not in subscribing
            }
            # The scan ran before the lock: a session that subscribed and
            # claimed a PR since then is read again rather than dropped.
            late = {
                session_id: folders[session_id]
                for session_id in (unlisted - archived) | waiting
                if (folders[session_id] / SUBSCRIPTIONS_FILE).exists()
            }
            found = {
                session_id: read_stored_subscriptions(directory / SUBSCRIPTIONS_FILE)
                for session_id, directory in (subscribing | late).items()
            }
            # An owner keeps its key while auto-fix stays on there.
            stored.claims = {
                key: session_id
                for key, session_id in stored.claims.items()
                if session_id not in folders
                or any(
                    subscription.external_key == key and subscription.enabled
                    for subscription in found.get(session_id, [])
                )
            }
            stored.sessions = {
                session_id: entries
                for session_id, entries in stored.sessions.items()
                if session_id not in folders
            }
            stored.archive_on_merge = {
                session_id: entries
                for session_id, entries in stored.archive_on_merge.items()
                if session_id not in folders
            }
            for session_id, subscriptions in found.items():
                _set_entries(stored, session_id, _entries(subscriptions))
                _set_archive_entries(
                    stored, session_id, _archive_entries(subscriptions)
                )

        await self._mutate(apply)

    async def subscribed_external_keys(self) -> frozenset[str]:
        stored = await asyncio.to_thread(self._read)
        return frozenset(
            entry.external_key
            for entries in stored.sessions.values()
            for entry in entries
        )

    async def subscribed_sessions(self) -> dict[str, frozenset[str]]:
        stored = await asyncio.to_thread(self._read)
        sessions: dict[str, frozenset[str]] = {}
        for watched in (stored.sessions, stored.archive_on_merge):
            for session_id, entries in watched.items():
                sessions[session_id] = sessions.get(session_id, frozenset()) | {
                    entry.external_key for entry in entries
                }
        return sessions

    def _read(self) -> _StoredIndexV1:
        try:
            return self._read_for_update()
        except SubscriptionIndexError:
            logger.warning("Unreadable subscription index", exc_info=True)
            return _StoredIndexV1()

    def _read_for_update(self) -> _StoredIndexV1:
        """The stored index; refuses one it cannot read, since writing over it
        would drop every claim: only the index records them.
        """
        try:
            data = self._path.read_bytes()
        except FileNotFoundError:
            return _StoredIndexV1()
        except OSError as exc:
            raise SubscriptionIndexError(f"Cannot read {self._path}") from exc
        try:
            return _StoredIndexV1.model_validate_json(data)
        except ValidationError as exc:
            try:
                stored_format = json.loads(data).get("format")
            except (ValueError, AttributeError):
                stored_format = None
            if stored_format not in {None, _FORMAT}:
                raise SubscriptionIndexError(
                    f"{self._path} has the format {stored_format!r} of a newer Vibe"
                ) from exc
            # Unreadable for good: its claims are lost either way, and with
            # them its entries, which only owners keep. Each PR's auto-fix
            # shows off until the user turns it on again.
            logger.warning("Corrupt subscription index, starting over", exc_info=True)
            return _StoredIndexV1()

    async def _mutate(self, apply: Callable[[_StoredIndexV1], object]) -> None:
        try:
            async with self._locked() as stored:
                await asyncio.to_thread(apply, stored)
                await self._write(stored)
        # A lock another process holds past the timeout (a TimeoutError) or a
        # failed write: callers handle one error for every failed update.
        except OSError as exc:
            raise SubscriptionIndexError(f"Cannot update {self._path}") from exc

    @asynccontextmanager
    async def _locked(self) -> AsyncIterator[_StoredIndexV1]:
        self._path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        # Every app-server process of the machine writes the index.
        async with (
            file_write_lock(self._path),
            async_file_lock(
                self._path.with_name(f".{self._path.name}.lock"),
                timeout=_LOCK_TIMEOUT_SECONDS,
            ),
        ):
            yield await asyncio.to_thread(self._read_for_update)

    async def _write(self, stored: _StoredIndexV1) -> None:
        self._path.touch(mode=0o600, exist_ok=True)
        # Left out while empty, so a build without them still reads the index.
        exclude = {
            name
            for name in ("archive_on_merge", "defaults_settled")
            if not getattr(stored, name)
        }
        await atomic_replace(
            self._path, stored.model_dump_json(indent=2, exclude=exclude or None) + "\n"
        )


@dataclass(frozen=True, slots=True)
class Released:
    claim: bool
    archived_claim: bool


@dataclass(frozen=True, slots=True)
class ClaimedFrom:
    owner: str | None
    entry: _IndexEntry | None
    archived_owner: str | None


def _claim(stored: _StoredIndexV1, session_id: str, external_key: str) -> None:
    stored.claims[external_key] = session_id
    stored.archived_claims.pop(external_key, None)
    for other, entries in list(stored.sessions.items()):
        _set_entries(stored, other, entries)


def subscription_index() -> SubscriptionIndex:
    return SubscriptionIndex(subscription_index_path())
