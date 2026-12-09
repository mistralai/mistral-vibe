"""Rebuildable metadata catalogue for persisted Unified sessions.

`UnifiedSessionCatalog.entries()` reconciles the entries it holds in memory
against every session's `CURRENT` pointer and active recovery journal. Full
private stores remain authoritative and are loaded only for new or changed
entries. A folder with no pointer and no saved data holds a session not saved
yet: it is skipped, and a sweep removes it once no process holds it, it holds
only a host's own files, and it has not changed for an hour.

What persists across processes is one small summary file per session, next to
its pointer, keyed like an entry. The store holding the lease writes it
(`listing_summary_writer`): at once for a session that is not running, and for
a running one only once it has stayed unchanged for a moment, since every
append moves its key on. A listing that had to load the store writes it too. A
summary is used only while its key is the session's current one, so one that
is missing or behind costs a listing a load, never a wrong row. No document
holding every session is written: a cold listing reads each session's summary.
The first time one is missing or behind, the process migrates the catalogue
document an earlier build wrote into summaries, once per version of that
document (`.session-index.migrated` records it), then reads summaries only.

A reconciliation costs a few `lstat` calls per session. Callers that arrive
while one runs share the next one, and a caller paging through one listing
may reuse a recent one, so a listing costs at most one reconciliation, not one
per page. A caller may also take the last one, brought up to date for the
sessions this process changed, and have the next one run in the background.
`recorded_entries()` reads what is recorded without any reconciliation.
"""

from __future__ import annotations

import atexit
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, field
import hashlib
import logging
import math
import os
from pathlib import Path
import re
import shutil
import stat
import threading
import time
from typing import Literal, Self
import weakref

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mistralai_vibe_local_harness.session_protocol import PublicSession
from mistralai_vibe_local_harness.vibe import _session_log
from mistralai_vibe_local_harness.vibe._errors import HarnessSessionBusyError
from mistralai_vibe_local_harness.vibe._projection import with_session_preview
from mistralai_vibe_local_harness.vibe._storage import (
    READABLE_STORE_FORMAT_MINOR,
    CurrentPointerV1,
    HeldGeneration,
    ImportProvenanceV1,
    LogPointerV1,
    SessionLease,
    SessionMetadataV1,
    StoredSession,
    UnifiedSessionStore,
    _read_document_bytes,
    _reject_symlink_components,
    _validate_session_id,
    session_is_live,
)
from mistralai_vibe_local_harness.vibe._subagents._models import (
    SessionIdentity,
    SubagentSessionIdentity,
)

# Written whole by earlier builds; this one migrates it into summaries once.
_LEGACY_CATALOG_FILENAME = ".session-index.json"
# The size and modification time of the document last migrated, so a later
# process migrates it again only once an earlier build rewrote it.
_LEGACY_MIGRATED_FILENAME = ".session-index.migrated"
_SUMMARY_FILENAME = "listing-summary.json"
_SUMMARY_MAX_BYTES = 1 << 20
_RUNNING_SUMMARY_QUIET_SECONDS = 1.0
_DRAIN_WAIT_SECONDS = 1.0
_NO_FOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
# A safety margin, not a retention budget: a session holds its lease from its
# start, but a host may write its own files into the folder around that lease
# (just before the start, or just after the close); an hour leaves those writes
# alone.
_NEVER_SAVED_GRACE_SECONDS = 60 * 60
# What a host writes beside a session before its first save. A folder holding
# anything else may be a store this build does not know, so it is kept.
_PRE_SAVE_FILES = frozenset({"meta.json", "scheduled-loops.json", "tool-calls.jsonl"})
# A leftover of a host's atomic write, or one of its files it set aside as
# unreadable.
_PRE_SAVE_LEFTOVER = re.compile(
    r"\.vibe-[0-9a-f]{16}\.tmp|meta\.json\.unreadable-.+|scheduled-loops\.corrupt-.+\.json"
)
# What a first save writes: a folder holding either without a pointer lost one,
# unless its first save is under way.
_SAVED_DATA = ("journal", "generations", _session_log.LOGS_DIRNAME)

# Room for the children a root's resume reads and clients then read again.
_READ_STORE_CACHE_SIZE = 32
_RETIREMENTS_REMEMBERED = 1024
_READ_STORE_CACHE_BYTES = 32 * 1024 * 1024
# A read that took more bytes from disk stays only while its caller holds it.
_READ_STORE_ENTRY_BYTES = 4 * 1024 * 1024

logger = logging.getLogger(__name__)

type LiveStoredSession = Callable[[], HeldGeneration | None]

# Writers replace a document by renaming a new file over it and never rewrite
# one in place, so an unchanged inode, size, and timestamps mean unchanged bytes.
type _FileSignature = tuple[int, int, int, int]


def _file_signature(result: os.stat_result) -> _FileSignature:
    return (result.st_ino, result.st_size, result.st_mtime_ns, result.st_ctime_ns)


@dataclass(frozen=True, slots=True)
class _PointerDigest:
    signature: _FileSignature
    current_sha256: str
    journal_path: str | None
    """None for a log session, whose current log can change under one pointer."""


@dataclass(frozen=True, slots=True)
class _Unloadable:
    # The key whose store will fail again, or None to retry on every sweep:
    # the key could not be read, or the load failed on a passing I/O error.
    key: SessionCatalogKeyV1 | None
    reason: str


@dataclass(frozen=True, slots=True)
class _Sweep:
    started_at: float
    finished_at: float
    session_ids: frozenset[str] | None
    with_subagents: bool
    found: tuple[SessionCatalogEntryV1, ...]
    # Stored sessions this sweep saw but could not list, such as one whose
    # pointer was not written yet.
    unread: frozenset[str] = frozenset()

    def answers(
        self,
        oldest_start: float,
        oldest_finish: float,
        changed_at: float,
        with_subagents: bool,
        session_ids: Callable[[], frozenset[str] | None],
    ) -> bool:
        if self.started_at <= changed_at:
            return False
        if self.started_at < oldest_start and self.finished_at < oldest_finish:
            return False
        if with_subagents and not self.with_subagents:
            return False
        return self.session_ids is not None and self.session_ids == session_ids()


class _SweepYielded(Exception):
    """A background sweep gave its turn to a listing."""


type _Basis = tuple[_Sweep, frozenset[str]]


class SharedReadStores:
    """Stores read without being opened, one pool per storage root.

    Every Host of the process reads and opens through it, so a resume on any
    Host takes the read another Host made and retires it, and a read keeps
    nothing past the pool's budgets: a count, a total of bytes read, and a size
    over which a read is not kept at all. Hosts call it from their own loops,
    hence the lock.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stores: OrderedDict[str, tuple[object, UnifiedSessionStore]] = (
            OrderedDict()
        )
        self._retirements = 0
        self._retired_at: OrderedDict[str, int] = OrderedDict()
        self._forgotten_through = 0

    @property
    def retirements(self) -> int:
        """Counts retirements: a read of a session that was retired after the
        read began, at the count it noted, is not admitted.
        """
        return self._retirements

    def __contains__(self, session_id: object) -> bool:
        with self._lock:
            return session_id in self._stores

    def __len__(self) -> int:
        with self._lock:
            return len(self._stores)

    def __iter__(self) -> Iterator[str]:
        with self._lock:
            return iter(tuple(self._stores))

    def retained_bytes(self) -> int:
        with self._lock:
            return sum(store.last_load_bytes for _, store in self._stores.values())

    def get(self, session_id: str) -> UnifiedSessionStore | None:
        """The read of ``session_id``, unless a caller has loaded it past the
        size a read may be kept at.
        """
        with self._lock:
            entry = self._stores.get(session_id)
            if entry is None:
                return None
            if entry[1].last_load_bytes > _READ_STORE_ENTRY_BYTES:
                self._drop(session_id)
                return None
            return entry[1]

    def admit(
        self, owner: object, store: UnifiedSessionStore, *, since: int | None = None
    ) -> None:
        """Keep ``store``, the newest read of ``owner``, unless it is too big or a
        retirement came after ``since`` (``retirements`` as the read began); drop
        the reads a caller grew past the cap, then the oldest past the budgets.
        """
        with self._lock:
            for session_id in [
                session_id
                for session_id, (_, kept) in self._stores.items()
                if kept.last_load_bytes > _READ_STORE_ENTRY_BYTES
            ]:
                self._drop(session_id)
            if since is not None and (
                since < self._forgotten_through
                or since < self._retired_at.get(store.session_id, 0)
            ):
                return
            if store.last_load_bytes > _READ_STORE_ENTRY_BYTES:
                self._drop(store.session_id, keeping=store)
                return
            self._drop(store.session_id, keeping=store)
            self._stores[store.session_id] = (owner, store)
            self._stores.move_to_end(store.session_id)
            retained = self.retained_bytes()
            while self._stores and (
                len(self._stores) > _READ_STORE_CACHE_SIZE
                or retained > _READ_STORE_CACHE_BYTES
            ):
                _, (_, evicted) = self._stores.popitem(last=False)
                evicted.release_chunk_bodies()
                retained -= evicted.last_load_bytes

    def retire(self, session_ids: Iterable[str]) -> None:
        with self._lock:
            self._retirements += 1
            for session_id in session_ids:
                self._drop(session_id)
                self._retired_at[session_id] = self._retirements
                self._retired_at.move_to_end(session_id)
            while len(self._retired_at) > _RETIREMENTS_REMEMBERED:
                _, forgotten = self._retired_at.popitem(last=False)
                self._forgotten_through = forgotten

    def release(self, owner: object) -> None:
        """Drop the reads ``owner`` last admitted."""
        with self._lock:
            for session_id in [
                session_id
                for session_id, (kept_by, _) in self._stores.items()
                if kept_by is owner
            ]:
                self._drop(session_id)

    def _drop(
        self, session_id: str, *, keeping: UnifiedSessionStore | None = None
    ) -> None:
        entry = self._stores.pop(session_id, None)
        if entry is not None and entry[1] is not keeping:
            entry[1].release_chunk_bodies()


@dataclass(slots=True, weakref_slot=True)
class SessionCatalogCache:
    """Parsed catalogue state one process reuses across reconciliations.

    Each reconciliation still compares file signatures, so a change written
    by any process is picked up by the next one. Full sweeps run one at a
    time through one cache; single-session lookups, listings answered from
    the last sweep, ``recorded_entries`` and deferred summary writes (on the
    flusher thread) may run beside them, and only update ``pointers``,
    ``unloadable``, ``reread`` and ``recorded``.
    """

    pointers: dict[str, _PointerDigest] = field(default_factory=dict)
    unloadable: dict[str, _Unloadable] = field(default_factory=dict)
    # An entry for each stored session the last sweep found or
    # ``recorded_entries`` read; checked against the session's key before use.
    recorded: dict[str, SessionCatalogEntryV1] = field(default_factory=dict)
    # Whether this process migrated the catalogue document an earlier build
    # wrote into summaries.
    legacy_migrated: bool = False
    # Held for the migration, so readers that miss a summary meanwhile wait
    # for the summaries it writes.
    legacy_lock: threading.Lock = field(default_factory=threading.Lock)
    # Entries taken from sessions as they closed, until the next sweep.
    closed: dict[str, SessionCatalogEntryV1] = field(default_factory=dict)
    # The reads of sessions no Host holds, whichever Host made them.
    read_stores: SharedReadStores = field(default_factory=SharedReadStores)
    # How to read each session open in this process from memory, whichever
    # Host holds it. Held weakly: a holder dropped without unregistering takes
    # its registration with it.
    open_sessions: dict[str, weakref.WeakMethod[LiveStoredSession]] = field(
        default_factory=dict
    )
    last_sweep: _Sweep | None = None
    # When this process last changed what a listing shows, in a way no single
    # session names: no sweep taken before it answers a later caller.
    changed_at: float = 0.0
    # When this process last changed each of these sessions: a sweep taken
    # before answers only once those sessions are read again.
    changed_ids: dict[str, float] = field(default_factory=dict)
    # Entries read again since the last sweep, so the next read of the same
    # session needs only its key. Closing a session drops its entry.
    reread: dict[str, SessionCatalogEntryV1] = field(default_factory=dict)
    sweeping: bool = False
    sweep_done: threading.Condition = field(default_factory=threading.Condition)
    refresh: threading.Thread | None = None
    refresh_failure: str | None = None
    # Flushes and listings waiting for a turn: a background sweep gives its
    # turn to them.
    turns_wanted: int = 0
    # When the sweep running now started, if one runs, and whether it reads
    # subagents.
    running_since: float | None = None
    running_with_subagents: bool = False

    def mark_changed(self, session_id: str | None = None) -> None:
        with self.sweep_done:
            if session_id is None:
                self.changed_at = time.monotonic()
            else:
                self.changed_ids[session_id] = time.monotonic()

    def basis(self, sweep: _Sweep) -> _Basis:
        """``sweep`` with the sessions marked changed since it started; taken
        under the lock ``keep_sweep`` prunes marks under.
        """
        with self.sweep_done:
            # A snapshot: a holder dropped on this thread may mark it meanwhile.
            return sweep, frozenset(
                session_id
                for session_id, changed_at in tuple(self.changed_ids.items())
                if changed_at >= sweep.started_at
            )

    def keep_sweep(self, sweep: _Sweep) -> None:
        with self.sweep_done:
            self.last_sweep = sweep
            self.reread = {}
            self.changed_ids = {
                session_id: changed_at
                for session_id, changed_at in tuple(self.changed_ids.items())
                if changed_at >= sweep.started_at
            }


_shared_caches: weakref.WeakValueDictionary[Path, SessionCatalogCache] = (
    weakref.WeakValueDictionary()
)
_shared_caches_lock = threading.Lock()


def shared_session_catalog_cache(storage_root: Path) -> SessionCatalogCache:
    """The cache every Host of this process uses for ``storage_root``, so
    that their sweeps run one at a time and reuse each other's loads.
    """
    root = storage_root.expanduser().resolve()
    with _shared_caches_lock:
        cache = _shared_caches.get(root)
        if cache is None:
            cache = SessionCatalogCache()
            _shared_caches[root] = cache
        return cache


class _CatalogModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionCatalogKeyV1(_CatalogModel):
    current_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # A log session's key names its current log.
    journal_path: str = Field(
        pattern=r"^(journal/[0-9]{16}|logs/[0-9]{16}-[0-9a-f]{32})\.jsonl$"
    )
    journal_size: int = Field(ge=0)
    # Nanosecond timestamps exceed the integer range a double holds exactly, so
    # preserve the exact filesystem value as decimal text.
    journal_mtime_ns: str = Field(pattern=r"^[0-9]+$")

    @property
    def is_log(self) -> bool:
        return self.journal_path.startswith(f"{_session_log.LOGS_DIRNAME}/")


class SessionCatalogEntryV1(_CatalogModel):
    session_id: str
    key: SessionCatalogKeyV1
    session: PublicSession
    metadata: SessionMetadataV1
    identity: SessionIdentity
    import_provenance: ImportProvenanceV1 | None = None

    @model_validator(mode="after")
    def validate_session_identity(self) -> Self:
        if (
            self.session.id != self.session_id
            or self.identity.session_id != self.session_id
            or self.metadata.root_session_id != self.identity.root_session_id
            or self.metadata.parent_session_id != self.identity.parent_session_id
        ):
            raise ValueError("catalogue entry session identities disagree")
        return self


class _ListingSummaryV1(_CatalogModel):
    # A build that derives an entry differently bumps this, so it never trusts
    # an older build's summary whose key still matches.
    summary_version: Literal[1] = 1
    entry: SessionCatalogEntryV1


class _SessionCatalogV1(_CatalogModel):
    catalog_version: Literal[1] = 1
    entries: list[SessionCatalogEntryV1]

    @model_validator(mode="after")
    def validate_entry_order(self) -> Self:
        session_ids = [entry.session_id for entry in self.entries]
        if session_ids != sorted(set(session_ids)):
            raise ValueError("catalogue entries must have unique sorted session IDs")
        return self


class UnifiedSessionCatalog:
    """Read and reconcile the persisted query projection of Unified stores."""

    def __init__(
        self, storage_root: Path, cache: SessionCatalogCache | None = None
    ) -> None:
        self._storage_root = storage_root
        self._unified_root = storage_root / "unified"
        self._cache = cache if cache is not None else SessionCatalogCache()
        self._yields_turn = False

    def entries(
        self,
        live: Collection[str] = frozenset(),
        *,
        with_subagents: bool = True,
        reuse_within: float = 0.0,
        reuse_after_finish: float | None = None,
        answer_from_last_within: float | None = None,
    ) -> tuple[SessionCatalogEntryV1, ...]:
        """Every loadable stored session except the ``live`` ones, which the
        caller lists from its own memory. A sweep reads every session open in
        this process from its holder's memory (``register_open``), so it does
        not depend on ``live`` and serves every caller.

        Without ``with_subagents``, a session already known to be a subagent
        is not checked and may be left out. A reconciliation that started at
        most ``reuse_within`` seconds before this call, or after it, answers
        it while the set of stored sessions is unchanged and no change was
        marked since it started (``mark_changed``); so does one that finished
        at most ``reuse_after_finish`` seconds before it, when that is given.
        Any other change written since then shows from the next
        reconciliation.

        With ``answer_from_last_within``, a finished reconciliation that
        started at most that many seconds before this call (it read every
        session after that) answers it at once, even while another one runs,
        and one starts in the background when the answer is older than the
        reuse windows above allow. Past that bound, a call waits for a
        reconciliation that started within it, running or new. Either way,
        sessions this process changed (``mark_changed`` with an id) or holds
        open, and sessions created or deleted since, are read again first.
        """
        now = time.monotonic()
        oldest_start = now - reuse_within
        oldest_finish = (
            math.inf if reuse_after_finish is None else now - reuse_after_finish
        )
        if answer_from_last_within is not None:
            recent = self._recent_answer(now - answer_from_last_within, with_subagents)
            if recent is not None:
                last, found = recent
                if last.started_at < oldest_start and last.finished_at < oldest_finish:
                    self._refresh_in_background(with_subagents)
                return tuple(entry for entry in found if entry.session_id not in live)

        bound = (
            None if answer_from_last_within is None else now - answer_from_last_within
        )

        def within_bound(started_at: float | None) -> bool:
            return (
                bound is not None
                and started_at is not None
                and started_at >= bound
                and started_at > self._cache.changed_at
            )

        # Listed once, outside the lock `_take_turn` holds while it asks, so
        # marking a change never waits on the scan. A sweep this reuses is
        # brought up to date against a fresh listing anyway.
        stored_session_ids = self._stored_session_ids()

        def reusable() -> _Basis | None:
            last = self._cache.last_sweep
            if last is None:
                return None
            if last.answers(
                oldest_start,
                oldest_finish,
                self._cache.changed_at,
                with_subagents,
                lambda: stored_session_ids,
            ) or (
                within_bound(last.started_at)
                and last.session_ids is not None
                and (last.with_subagents or not with_subagents)
            ):
                return self._cache.basis(last)
            return None

        # A sweep running now that started within the bound answers once it
        # ends: waiting for it costs less than making it give its turn up.
        with self._cache.sweep_done:
            running_answers = within_bound(self._cache.running_since) and (
                self._cache.running_with_subagents or not with_subagents
            )
        turn = self._take_turn(reusable, wanted=not running_answers)
        if isinstance(turn, tuple):
            found = self._brought_up_to_date(*turn, with_subagents)
            if found is None:
                found = turn[0].found
        else:
            found = self._sweep_and_keep(with_subagents)
        return tuple(entry for entry in found if entry.session_id not in live)

    def _sweep_and_keep(
        self, with_subagents: bool
    ) -> tuple[SessionCatalogEntryV1, ...]:
        """Sweep in the turn the caller holds, keep the result, end the turn."""
        try:
            started_at = time.monotonic()
            with self._cache.sweep_done:
                self._cache.running_since = started_at
                self._cache.running_with_subagents = with_subagents
            session_ids, found, unread = self._sweep(with_subagents=with_subagents)
            self._cache.keep_sweep(
                _Sweep(
                    started_at,
                    time.monotonic(),
                    session_ids,
                    with_subagents,
                    found,
                    unread,
                )
            )
        finally:
            with self._cache.sweep_done:
                self._cache.running_since = None
            self._end_turn()
        return found

    def _recent_answer(
        self, oldest_start: float, with_subagents: bool
    ) -> tuple[_Sweep, tuple[SessionCatalogEntryV1, ...]] | None:
        cache = self._cache
        with cache.sweep_done:
            last = cache.last_sweep
            if (
                last is None
                or last.started_at < oldest_start
                or last.started_at <= cache.changed_at
                or (with_subagents and not last.with_subagents)
            ):
                return None
            basis = cache.basis(last)
        found = self._brought_up_to_date(*basis, with_subagents)
        return None if found is None else (last, found)

    def _brought_up_to_date(
        self, last: _Sweep, marked: frozenset[str], with_subagents: bool
    ) -> tuple[SessionCatalogEntryV1, ...] | None:
        """``last``'s entries, with sessions open in this process read from
        memory, and read again: the ``marked`` ones, the ones created or
        deleted since it started, and the ones it could not list; None when
        the store cannot be listed.
        """
        session_ids = self._stored_session_ids()
        if session_ids is None or last.session_ids is None:
            return None
        recheck = (marked | (session_ids - last.session_ids) | last.unread) & (
            session_ids
        )
        found = [
            self._open_now(entry)
            for entry in last.found
            if entry.session_id in session_ids and entry.session_id not in recheck
        ]
        if recheck:
            prior_by_id = {entry.session_id: entry for entry in last.found}
            for session_id in sorted(recheck):
                entry = self._read_again(
                    session_id, prior_by_id.get(session_id), with_subagents
                )
                if entry is not None:
                    found.append(entry)
        return tuple(found)

    def _read_again(
        self, session_id: str, prior: SessionCatalogEntryV1 | None, with_subagents: bool
    ) -> SessionCatalogEntryV1 | None:
        cache = self._cache
        # Prefer the entry read again: closing drops it, so it is the newer one
        # unless a read finishes after the close, which costs one more load.
        # Either is checked against the session's current key before use.
        prior = cache.reread.get(session_id) or cache.closed.get(session_id, prior)
        if (
            not with_subagents
            and prior is not None
            and isinstance(prior.identity, SubagentSessionIdentity)
        ):
            return prior
        if (read_open := self._open_reader(session_id)) is not None and (
            entry := self._open_entry(session_id, read_open, prior)
        ) is not None:
            return entry
        entry = self._reconciled_entry(
            session_id, os.fspath(self._unified_root / session_id), prior
        )
        if entry is None:
            # A stored session that cannot be read again now keeps the newest
            # entry known for it, as one open here does; the next sweep decides.
            return prior
        if entry is not prior:
            cache.reread[session_id] = entry
        return entry

    def _refresh_in_background(self, with_subagents: bool) -> None:
        cache = self._cache
        with cache.sweep_done:
            if cache.sweeping or (
                cache.refresh is not None and cache.refresh.is_alive()
            ):
                return
            cache.refresh = threading.Thread(
                target=self._refresh,
                args=(with_subagents, time.monotonic()),
                name="session-catalog-refresh",
                daemon=True,
            )
            cache.refresh.start()

    def _refresh(self, with_subagents: bool, requested_at: float) -> None:
        cache = self._cache
        background = UnifiedSessionCatalog(self._storage_root, cache)
        background._yields_turn = True

        def swept_since() -> _Basis | None:
            last = cache.last_sweep
            if last is not None and last.started_at >= requested_at:
                return last, frozenset()
            return None

        try:
            if background._take_turn(swept_since) == "mine":
                background._sweep_and_keep(with_subagents)
        except _SweepYielded:
            return
        except Exception as exc:
            # Once per reason: a refresh is asked for on every listing.
            reason = f"{type(exc).__name__}: {exc}"
            if cache.refresh_failure != reason:
                cache.refresh_failure = reason
                logger.warning("Could not refresh the session catalogue", exc_info=exc)
            return
        cache.refresh_failure = None

    def _open_now(self, entry: SessionCatalogEntryV1) -> SessionCatalogEntryV1:
        read = self._open_reader(entry.session_id)
        if read is None:
            return entry
        current = self._open_entry(entry.session_id, read, entry)
        return current if current is not None else entry

    def mark_changed(self, session_id: str | None = None) -> None:
        """Note that this process just changed what a listing shows: the
        session ``session_id``, or anything when no id is given.
        """
        self._cache.mark_changed(session_id)

    def remember_closed(
        self, session_id: str, load: Callable[[], StoredSession]
    ) -> None:
        """Keep the entry of a session that just closed, read from ``load``
        (its store, which answers from memory unless the session moved on
        on disk since), so the next sweep needs no load of it, and flush any
        deferred summary write for it.
        """
        _validate_session_id(session_id)
        session_root = self._unified_root / session_id
        _reject_symlink_components(self._storage_root, session_root)
        summary_key = _flusher_root(self._storage_root) / session_id / _SUMMARY_FILENAME
        key = self._read_key(session_id, os.fspath(session_root))
        if key is None:
            _quiet_flusher.cancel(summary_key)
            return
        self._cache.closed[session_id] = _entry(session_id, key, load())
        self._cache.reread.pop(session_id, None)
        _quiet_flusher.flush(summary_key)

    def flush_summary_writes(self) -> None:
        _quiet_flusher.drain(_flusher_root(self._storage_root))

    def _take_turn(
        self,
        reusable: Callable[[], _Basis | None] = lambda: None,
        *,
        wanted: bool = False,
    ) -> _Basis | Literal["mine"]:
        """Wait to run alone among sweeps through this cache: ``mine`` once it
        may (then call ``_end_turn``), or the sweep ``reusable`` accepts
        instead. While a ``wanted`` turn waits, a background sweep gives its
        turn up.
        """
        cache = self._cache
        waiting = False
        with cache.sweep_done:
            try:
                while True:
                    reused = reusable()
                    if reused is not None:
                        return reused
                    if not cache.sweeping:
                        cache.sweeping = True
                        return "mine"
                    if wanted and not waiting:
                        waiting = True
                        cache.turns_wanted += 1
                    cache.sweep_done.wait()
            finally:
                if waiting:
                    cache.turns_wanted -= 1

    def _end_turn(self) -> None:
        with self._cache.sweep_done:
            self._cache.sweeping = False
            self._cache.sweep_done.notify_all()

    def _stored_session_ids(self) -> frozenset[str] | None:
        try:
            with os.scandir(self._unified_root) as listing:
                return frozenset(item.name for item in listing if _is_real_dir(item))
        except OSError:
            return None

    def _sweep(
        self, *, with_subagents: bool
    ) -> tuple[
        frozenset[str] | None, tuple[SessionCatalogEntryV1, ...], frozenset[str]
    ]:
        if not self._unified_root.exists():
            return None, (), frozenset()
        _reject_symlink_components(self._storage_root, self._unified_root)
        with os.scandir(self._unified_root) as listing:
            session_roots = sorted(
                (item.name, item.path) for item in listing if _is_real_dir(item)
            )
        cache = self._cache
        recorded = dict(cache.recorded)
        closed = dict(cache.closed)
        reread = dict(cache.reread)

        found: list[SessionCatalogEntryV1] = []
        kept: dict[str, SessionCatalogEntryV1] = {}
        seen: set[str] = set()
        skipped: set[str] = set()
        for session_id, session_path in session_roots:
            if self._yields_turn and cache.turns_wanted:
                raise _SweepYielded
            seen.add(session_id)
            prior = (
                reread.get(session_id)
                or closed.get(session_id)
                or recorded.get(session_id)
            )
            # A session's identity never changes, so a known subagent stays one.
            if (
                not with_subagents
                and prior is not None
                and isinstance(prior.identity, SubagentSessionIdentity)
            ):
                kept[session_id] = prior
                skipped.add(session_id)
                continue
            entry = None
            if (read_open := self._open_reader(session_id)) is not None:
                entry = self._open_entry(session_id, read_open, prior)
                if entry is not None:
                    cache.unloadable.pop(session_id, None)
            if entry is None:
                entry = self._reconciled_entry(session_id, session_path, prior)
            if entry is None:
                self._remove_if_never_saved(session_id, session_path)
                # Gone since the scan: the next scan will not list it either.
                if not os.path.lexists(session_path):
                    seen.discard(session_id)
                continue
            kept[session_id] = entry
            found.append(entry)

        _keep_swept(cache, seen, kept, closed)
        listed = {entry.session_id for entry in found}
        return frozenset(seen), tuple(found), frozenset(seen - listed - skipped)

    def _reconciled_entry(
        self, session_id: str, session_path: str, prior: SessionCatalogEntryV1 | None
    ) -> SessionCatalogEntryV1 | None:
        """The entry of the session stored at ``session_path``: ``prior`` while
        its key holds, else its summary, else a load, which is written as the
        summary so the next process to list it loads nothing.
        """
        key: SessionCatalogKeyV1 | None = None
        try:
            _validate_session_id(session_id)
            key = self._read_key(session_id, session_path)
            if key is None:
                self._cache.unloadable.pop(session_id, None)
                return None
            if prior is not None and prior.key == key:
                return prior
            failure = self._cache.unloadable.get(session_id)
            if failure is not None and failure.key == key:
                return None
            entry = self._summary_or_migrate(session_id, session_path, key)
            if entry is None:
                entry = self._load_entry(session_id, key)
                self._save_summary(session_path, entry)
        except Exception as exc:
            # A session deleted while the store is listed is gone, not broken.
            if not os.path.lexists(session_path):
                return None
            self._report_unloadable(session_id, key, exc)
            return None
        self._cache.unloadable.pop(session_id, None)
        return entry

    def _remove_if_never_saved(self, session_id: str, session_path: str) -> None:
        """Remove the folder of a session that ended before its first save:
        no pointer, only a host's own files, none changed within the grace
        period, and no process holding its lease. Those files are all a later
        reader would find, and no reader can open it.
        """
        try:
            _validate_session_id(session_id)
        except ValueError:
            return
        cutoff = time.time() - _NEVER_SAVED_GRACE_SECONDS
        try:
            if not _never_saved_since(session_path, cutoff):
                return
            lease = SessionLease(self._storage_root, session_id).acquire()
        except (HarnessSessionBusyError, OSError):
            # Held by a live process, or not readable now: the next sweep checks again.
            return
        try:
            if not _never_saved_since(session_path, cutoff):
                return
            shutil.rmtree(session_path)
        except OSError as exc:
            logger.debug(
                "Could not remove never-saved session %s", session_id, exc_info=exc
            )
            return
        finally:
            lease.release()
        logger.info("Removed session %s, which was never saved", session_id)

    def _report_unloadable(
        self, session_id: str, key: SessionCatalogKeyV1 | None, exc: Exception
    ) -> None:
        # Once per session and reason: an unloadable store is checked on every
        # sweep, and a traceback each time would flood the log.
        reason = f"{type(exc).__name__}: {exc}"
        known = self._cache.unloadable.get(session_id)
        passing = _caused_by_io(exc)
        self._cache.unloadable[session_id] = _Unloadable(
            key=None if passing else key, reason=reason
        )
        if known is None or known.reason != reason:
            logger.warning("Skipping unloadable session %s", session_id, exc_info=exc)

    def recorded_entries(self) -> tuple[SessionCatalogEntryV1, ...]:
        """The entries this process holds, or else the session's summary, for
        sessions still stored, without checking any against its store: a
        session changed since may show as it was, and one with neither is
        left out. For diagnostics that must not cost a sweep.
        """
        session_ids = self._stored_session_ids()
        if session_ids is None:
            return ()
        cache = self._cache
        recorded: list[SessionCatalogEntryV1] = []
        for session_id in sorted(session_ids):
            entry = (
                cache.reread.get(session_id)
                or cache.closed.get(session_id)
                or cache.recorded.get(session_id)
            )
            if entry is None:
                session_path = os.fspath(self._unified_root / session_id)
                entry = self._summary_or_migrate(session_id, session_path, None)
                if entry is None:
                    continue
                cache.recorded.setdefault(session_id, entry)
            recorded.append(entry)
        return tuple(recorded)

    def entry(
        self, session_id: str, store: UnifiedSessionStore | None = None
    ) -> SessionCatalogEntryV1 | None:
        """Read one entry without reconciling every unrelated session."""
        found = self._entries_for((session_id,), store)
        return found[0] if found else None

    def entries_for(
        self, session_ids: Iterable[str], live: Collection[str] = frozenset()
    ) -> tuple[SessionCatalogEntryV1, ...]:
        """Read these entries, in this order, without reconciling every
        unrelated session; an id with no loadable store, or a ``live`` one
        (see ``entries``), is left out.
        """
        return self._entries_for(
            (
                session_id
                for session_id in dict.fromkeys(session_ids)
                if session_id not in live
            ),
            None,
        )

    def _entries_for(
        self, session_ids: Iterable[str], store: UnifiedSessionStore | None
    ) -> tuple[SessionCatalogEntryV1, ...]:
        if not self._unified_root.exists():
            return ()
        cache = self._cache
        found: list[SessionCatalogEntryV1] = []
        for session_id in session_ids:
            # Same order as `_read_again`: read again, kept at close, swept.
            prior = (
                cache.reread.get(session_id)
                or cache.closed.get(session_id)
                or cache.recorded.get(session_id)
            )
            if (read_open := self._open_reader(session_id)) is not None and (
                entry := self._open_entry(session_id, read_open, prior)
            ) is not None:
                found.append(entry)
                continue
            try:
                _validate_session_id(session_id)
                session_root = self._unified_root / session_id
                _reject_symlink_components(self._storage_root, session_root)
                session_path = os.fspath(session_root)
                key = self._read_key(session_id, session_path)
                if key is None:
                    continue
                if prior is not None and prior.key == key:
                    found.append(prior)
                    continue
                entry = self._summary_or_migrate(session_id, session_path, key)
                if entry is None:
                    entry = self._load_entry(session_id, key, store)
                    self._save_summary(session_path, entry)
            except Exception:
                continue
            cache.reread[session_id] = entry
            found.append(entry)
        return tuple(found)

    def _summary_or_migrate(
        self, session_id: str, session_path: str, key: SessionCatalogKeyV1 | None
    ) -> SessionCatalogEntryV1 | None:
        """The session's summary (see ``_summary_entry``), looked for again
        once the catalogue document an earlier build wrote is migrated, which
        the first miss does for every session.
        """
        migrated_before = self._cache.legacy_migrated
        entry = _summary_entry(session_id, session_path, key)
        if entry is None and not migrated_before:
            self._migrate_legacy()
            entry = _summary_entry(session_id, session_path, key)
        return entry

    def _migrate_legacy(self) -> None:
        """Write summaries from the catalogue document an earlier build wrote,
        at most once per process, and per version of that document across
        processes. The document itself is left for those builds and not kept.
        """
        cache = self._cache
        if cache.legacy_migrated:
            return
        with cache.legacy_lock:
            if cache.legacy_migrated:
                return
            stamp = self._legacy_stamp()
            if stamp is not None and not self._legacy_stamped(stamp):
                self._write_legacy_summaries(stamp)
            cache.legacy_migrated = True

    def _legacy_stamped(self, stamp: bytes) -> bool:
        try:
            return (
                self._unified_root / _LEGACY_MIGRATED_FILENAME
            ).read_bytes() == stamp
        except OSError:
            return False

    def _legacy_stamp(self) -> bytes | None:
        try:
            document = os.lstat(self._unified_root / _LEGACY_CATALOG_FILENAME)
        except OSError:
            return None
        return f"{document.st_size} {document.st_mtime_ns}\n".encode()

    def _legacy_entries(self) -> list[SessionCatalogEntryV1]:
        try:
            value, _canonical = _read_document_bytes(
                self._unified_root / _LEGACY_CATALOG_FILENAME
            )
            return _SessionCatalogV1.model_validate(value).entries
        except Exception:
            return []

    def _write_legacy_summaries(self, stamp: bytes) -> None:
        """A summary for each session the document records: its entry when
        the session has no summary at all, which identity-only readers such as
        ``recorded_entries`` can use even once its key is behind, and over a
        summary that is behind when the entry's key is current. The stamp is
        written last, also for a document this build cannot read.
        """
        for entry in self._legacy_entries():
            try:
                _validate_session_id(entry.session_id)
                session_root = self._unified_root / entry.session_id
                _reject_symlink_components(self._storage_root, session_root)
                session_path = os.fspath(session_root)
                key = self._read_key(entry.session_id, session_path)
                if key is None:
                    continue
                summary = _summary_entry(entry.session_id, session_path, None)
                if summary is None or (summary.key != key and entry.key == key):
                    _replace_summary(
                        session_root / _SUMMARY_FILENAME, _summary_body(entry)
                    )
            except Exception:
                continue
        try:
            _replace_summary(self._unified_root / _LEGACY_MIGRATED_FILENAME, stamp)
        except OSError:
            return

    def _save_summary(self, session_path: str, entry: SessionCatalogEntryV1) -> None:
        """Write ``entry``, which a listing loaded, as its session's summary
        while its key holds, so the next process to list it loads nothing.
        Never raises: the summary only saves a later listing a load.
        """
        try:
            # Narrows, without closing, the window in which a store that moved
            # on during the load wrote a newer summary this one replaces; a
            # summary left behind only costs a load until the next change.
            if self._read_key(entry.session_id, session_path) != entry.key:
                return
            _replace_summary(
                Path(session_path, _SUMMARY_FILENAME), _summary_body(entry)
            )
        except Exception:
            logger.debug(
                "Could not write the listing summary of %s",
                entry.session_id,
                exc_info=True,
            )

    def register_open(self, session_id: str, read: LiveStoredSession) -> None:
        """Let sweeps and lookups read ``session_id`` from ``read``, a bound
        method of its holder answering from memory, until ``unregister_open``.
        """
        cache = self._cache
        open_sessions = cache.open_sessions

        def forget(reference: weakref.WeakMethod[LiveStoredSession]) -> None:
            if open_sessions.get(session_id) is reference:
                del open_sessions[session_id]
                cache.mark_changed(session_id)

        open_sessions[session_id] = weakref.WeakMethod(read, forget)
        # A recent sweep may have seen it before it could be read.
        cache.mark_changed(session_id)

    def unregister_open(self, session_id: str, read: LiveStoredSession) -> None:
        """Stop reading ``session_id`` from ``read``. Another holder that
        registered the session since keeps its registration.
        """
        # A recent sweep holds the row read from memory when it ran, which the
        # session may have changed since, whoever holds it now.
        self.mark_changed(session_id)
        registered = self._cache.open_sessions.get(session_id)
        if registered is None:
            return
        current = registered()
        if current is None or current == read:
            del self._cache.open_sessions[session_id]

    def listing_summary_writer(
        self, session_id: str
    ) -> Callable[[HeldGeneration], None]:
        """What a store holding ``session_id``'s lease calls with each
        generation it caches (``UnifiedSessionStore``'s ``on_cached``): it
        rewrites the session's summary file, which listings in any process
        read instead of loading the store while its key holds. Never raises:
        a summary that is missing or behind only costs a load.
        """
        _validate_session_id(session_id)
        return _SummaryWriter(self, session_id)

    def open_session_generation(self, session_id: str) -> HeldGeneration | None:
        """What a holder of ``session_id`` open in this process holds in
        memory, or None when none is registered or it holds no load.
        """
        read = self._open_reader(session_id)
        if read is None:
            return None
        try:
            return read()
        except Exception:
            logger.debug(
                "Could not read session %s from memory", session_id, exc_info=True
            )
            return None

    def _open_reader(self, session_id: str) -> LiveStoredSession | None:
        registered = self._cache.open_sessions.get(session_id)
        return registered() if registered is not None else None

    def _open_entry(
        self,
        session_id: str,
        read_open: LiveStoredSession,
        prior: SessionCatalogEntryV1 | None,
    ) -> SessionCatalogEntryV1 | None:
        """The entry of a session open in this process, or None to check it on
        disk: its holder may have no load to answer from.
        """
        try:
            return self._memory_entry(session_id, read_open, prior)
        except Exception:
            # Only a load is lost: the disk check that follows reports a store
            # that is itself broken, once.
            logger.debug(
                "Could not read session %s from memory", session_id, exc_info=True
            )
            return None

    def _memory_entry(
        self,
        session_id: str,
        read: LiveStoredSession,
        prior: SessionCatalogEntryV1 | None,
    ) -> SessionCatalogEntryV1 | None:
        held = read()
        if held is None:
            return None
        key = _held_key(held)
        if prior is not None and prior.key == key:
            return prior
        return _entry(session_id, key, held.session)

    def _load_entry(
        self,
        session_id: str,
        key: SessionCatalogKeyV1,
        store: UnifiedSessionStore | None = None,
    ) -> SessionCatalogEntryV1:
        store = store or UnifiedSessionStore(self._storage_root, session_id)
        return _entry(session_id, key, store.load())

    def _read_key(
        self, session_id: str, session_path: str
    ) -> SessionCatalogKeyV1 | None:
        """The key of the session stored at ``session_path``, a directory the
        caller has checked is no symbolic link: three ``lstat`` calls when its
        pointer is unchanged. None when it has no pointer and no saved data:
        it was never saved.
        """
        pointer = self._read_pointer(session_id, Path(session_path, "CURRENT"))
        if pointer is None:
            return None
        journal_path = pointer.journal_path
        if journal_path is None:
            log = _session_log.current_log(Path(session_path))
            if log is None:
                raise ValueError("session log is missing")
            journal_path = f"{_session_log.LOGS_DIRNAME}/{log.path.name}"
        else:
            journal_root = os.lstat(os.path.join(session_path, "journal"))
            if not stat.S_ISDIR(journal_root.st_mode):
                raise ValueError("recovery journal root must be a directory")
        journal_stat = os.lstat(os.path.join(session_path, journal_path))
        if not stat.S_ISREG(journal_stat.st_mode):
            raise ValueError("recovery journal must be a regular file")
        return SessionCatalogKeyV1(
            current_sha256=pointer.current_sha256,
            journal_path=journal_path,
            journal_size=journal_stat.st_size,
            journal_mtime_ns=str(journal_stat.st_mtime_ns),
        )

    def _read_pointer(
        self, session_id: str, current_path: Path
    ) -> _PointerDigest | None:
        # Sampled before the read: a replacement in between leaves the new bytes
        # filed under the old signature, which never matches again.
        try:
            current_stat = os.lstat(current_path)
        except FileNotFoundError:
            if any(
                os.path.lexists(current_path.with_name(name)) for name in _SAVED_DATA
            ) and not session_is_live(self._storage_root, session_id):
                raise
            return None
        if not stat.S_ISREG(current_stat.st_mode):
            raise ValueError("CURRENT must be a regular file")
        signature = _file_signature(current_stat)
        cached = self._cache.pointers.get(session_id)
        if cached is not None and cached.signature == signature:
            return cached
        current_value, current_bytes = _read_document_bytes(current_path)
        current = (
            LogPointerV1.model_validate(current_value)
            if LogPointerV1.describes(current_value)
            else CurrentPointerV1.model_validate(current_value)
        )
        if current.session_id != session_id:
            raise ValueError("CURRENT names another session")
        if current.store_format_minor > READABLE_STORE_FORMAT_MINOR:
            raise ValueError("CURRENT requires a newer store reader")
        digest = _PointerDigest(
            signature=signature,
            current_sha256=hashlib.sha256(current_bytes).hexdigest(),
            journal_path=(
                None
                if isinstance(current, LogPointerV1)
                else f"journal/{current.snapshot_sequence + 1:016d}.jsonl"
            ),
        )
        self._cache.pointers[session_id] = digest
        return digest


def _flusher_root(storage_root: Path) -> Path:
    return storage_root.expanduser().resolve() / "unified"


class _SummaryWriter:
    """Writes the summary of a generation that is not running at once. While
    the session runs, every append moves its key on, so only a generation that
    stays current for ``_RUNNING_SUMMARY_QUIET_SECONDS``, such as one waiting
    on a tool or a model, is written, from the shared flusher thread.
    """

    def __init__(self, catalog: UnifiedSessionCatalog, session_id: str) -> None:
        self._catalog = catalog
        self._session_id = session_id
        self._path = catalog._unified_root / session_id / _SUMMARY_FILENAME
        self._key = (
            _flusher_root(catalog._storage_root) / session_id / _SUMMARY_FILENAME
        )
        self._lock = threading.Lock()
        self._latest: HeldGeneration | None = None
        self._written: SessionCatalogKeyV1 | None = None

    def __call__(self, held: HeldGeneration) -> None:
        # The store calls this after its write landed: a failure here must
        # not fail that write.
        try:
            with self._lock:
                self._latest = held
                status = held.session.projection_state.snapshot.session.status
                if status.type == "running":
                    _quiet_flusher.schedule(self._key, self.flush)
                    return
                _quiet_flusher.cancel(self._key)
                self._write_latest(deferred=False)
        except Exception:
            logger.debug(
                "Could not write the listing summary of %s",
                self._session_id,
                exc_info=True,
            )

    def flush(self) -> None:
        with self._lock:
            self._write_latest(deferred=True)

    def _write_latest(self, *, deferred: bool) -> None:
        held = self._latest
        if held is None:
            return
        key = _held_key(held)
        if key == self._written:
            return
        session_id = self._session_id
        try:
            # A deferred write may come after the store let its lease go: the
            # session may have moved on in another process, or been deleted.
            if deferred and key != self._catalog._read_key(
                session_id, os.fspath(self._path.parent)
            ):
                return
            _replace_summary(
                self._path, _summary_body(_entry(session_id, key, held.session))
            )
        except Exception:
            logger.debug(
                "Could not write the listing summary of %s", session_id, exc_info=True
            )
            return
        self._written = key


class _QuietFlusher:
    """Runs each scheduled write once its session has been quiet, on one
    daemon thread for the whole process; a new schedule for the same path
    pushes its deadline back.
    """

    def __init__(self) -> None:
        self._pending: dict[Path, tuple[float, Callable[[], None]]] = {}
        self._changed = threading.Condition()
        self._thread: threading.Thread | None = None
        self._in_flight: set[Path] = set()

    def schedule(self, path: Path, write: Callable[[], None]) -> None:
        with self._changed:
            self._pending[path] = (
                time.monotonic() + _RUNNING_SUMMARY_QUIET_SECONDS,
                write,
            )
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="listing-summary-flusher", daemon=True
                )
                self._thread.start()
            self._changed.notify_all()

    def cancel(self, path: Path) -> None:
        with self._changed:
            self._pending.pop(path, None)

    def flush(self, path: Path) -> None:
        self._drain_matching(lambda candidate: candidate == path)

    def drain(self, root: Path | None = None) -> None:
        """Run every queued write under ``root`` (or all of them when
        ``root`` is None) now, and wait a moment for any running ones, so none
        is cut short by shutdown or process exit; a cache never holds shutdown
        up longer.
        """
        self._drain_matching(
            lambda candidate: root is None or candidate.is_relative_to(root)
        )

    def _drain_matching(self, matches: Callable[[Path], bool]) -> None:
        deadline = time.monotonic() + _DRAIN_WAIT_SECONDS
        flushed: set[Path] = set()
        while True:
            with self._changed:
                while (
                    any(matches(path) for path in self._in_flight)
                    and (remaining := deadline - time.monotonic()) > 0
                ):
                    self._changed.wait(remaining)
                path = next(
                    (
                        candidate
                        for candidate in self._pending
                        if matches(candidate)
                        and candidate not in self._in_flight
                        and candidate not in flushed
                    ),
                    None,
                )
                if path is None:
                    return
                write = self._pending.pop(path)[1]
                self._in_flight.add(path)
                flushed.add(path)
            try:
                _run_summary_write(write)
            finally:
                with self._changed:
                    self._in_flight.discard(path)
                    self._changed.notify_all()

    def _run(self) -> None:
        while True:
            with self._changed:
                while True:
                    idle = [
                        (deadline, path)
                        for path, (deadline, _write) in self._pending.items()
                        if path not in self._in_flight
                    ]
                    if not idle:
                        self._changed.wait()
                        continue
                    next_deadline, path = min(idle, key=lambda item: item[0])
                    wait = next_deadline - time.monotonic()
                    if wait > 0:
                        self._changed.wait(wait)
                        continue
                    write = self._pending.pop(path)[1]
                    self._in_flight.add(path)
                    break
            try:
                _run_summary_write(write)
            finally:
                with self._changed:
                    self._in_flight.discard(path)
                    self._changed.notify_all()


def _run_summary_write(write: Callable[[], None]) -> None:
    try:
        write()
    except Exception:
        logger.debug("Could not write a listing summary", exc_info=True)


_quiet_flusher = _QuietFlusher()
atexit.register(_quiet_flusher.drain)


def _keep_swept(
    cache: SessionCatalogCache,
    seen: Collection[str],
    kept: dict[str, SessionCatalogEntryV1],
    closed: dict[str, SessionCatalogEntryV1],
) -> None:
    # Sweeps through one cache run one at a time, but lookups insert while
    # this one prunes, so iterate this sweep's own set.
    pointers = cache.pointers
    cache.pointers = {
        session_id: digest
        for session_id in seen
        if (digest := pointers.get(session_id)) is not None
    }
    unloadable = cache.unloadable
    cache.unloadable = {
        session_id: failure
        for session_id in seen
        if (failure := unloadable.get(session_id)) is not None
    }
    cache.recorded = kept
    # Kept entries are taken once: the sweep used them, or the session moved
    # on or is gone.
    for session_id, entry in closed.items():
        if cache.closed.get(session_id) is entry:
            del cache.closed[session_id]


def _is_real_dir(item: os.DirEntry[str]) -> bool:
    # A directory removed while the store is listed is no session to list;
    # any other failure is left to the session's own check, which reports it.
    try:
        return item.is_dir(follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _never_saved_since(session_path: str, cutoff: float) -> bool:
    """Whether the folder has no pointer, holds only files a host writes
    before a first save, and neither it nor any of them changed after
    ``cutoff``.
    """
    if os.path.lexists(os.path.join(session_path, "CURRENT")):
        return False
    if os.lstat(session_path).st_mtime > cutoff:
        return False
    with os.scandir(session_path) as listing:
        for item in listing:
            if not item.is_file(follow_symlinks=False):
                return False
            if (
                item.name not in _PRE_SAVE_FILES
                and _PRE_SAVE_LEFTOVER.fullmatch(item.name) is None
            ):
                return False
            if item.stat(follow_symlinks=False).st_mtime > cutoff:
                return False
    return True


def _held_key(held: HeldGeneration) -> SessionCatalogKeyV1:
    return SessionCatalogKeyV1(
        current_sha256=held.current_sha256,
        journal_path=held.journal_path,
        journal_size=held.journal_size,
        journal_mtime_ns=str(held.journal_mtime_ns),
    )


def _replace_summary(path: Path, body: bytes) -> None:
    # One plain attempt, on the writing thread of every append: no fsync, no
    # write-through and no retry. A summary that is missing, behind or torn
    # only costs a listing the load it falls back to.
    temporary = path.with_name(f".{path.name}.{os.urandom(8).hex()}.tmp")
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NO_FOLLOW, 0o600
    )
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(body)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _summary_body(entry: SessionCatalogEntryV1) -> bytes:
    return _ListingSummaryV1(entry=entry).model_dump_json(by_alias=True).encode()


def _summary_entry(
    session_id: str, session_path: str, key: SessionCatalogKeyV1 | None
) -> SessionCatalogEntryV1 | None:
    """The entry the session's summary file holds, when it was written for
    ``key``, the session's current key, or for any key when ``key`` is None;
    None to load the store instead.
    """
    try:
        # Non-blocking, so a FIFO in its place cannot stall the listing.
        descriptor = os.open(
            os.path.join(session_path, _SUMMARY_FILENAME),
            os.O_RDONLY | _NO_FOLLOW | getattr(os, "O_NONBLOCK", 0),
        )
        with os.fdopen(descriptor, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return None
            body = file.read(_SUMMARY_MAX_BYTES + 1)
        if len(body) > _SUMMARY_MAX_BYTES:
            return None
        entry = _ListingSummaryV1.model_validate_json(body).entry
    except Exception:
        return None
    if entry.session_id != session_id or (key is not None and entry.key != key):
        return None
    return entry


def _caused_by_io(exc: BaseException) -> bool:
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, OSError):
            return True
        cause = cause.__cause__ or cause.__context__
    return False


def _entry(
    session_id: str, key: SessionCatalogKeyV1, stored: StoredSession
) -> SessionCatalogEntryV1:
    # Cache the raw preview; liveness is dynamic, so ``list`` settles a
    # mid-turn row per query against the lease rather than baking it in here.
    snapshot = with_session_preview(stored.projection_state.snapshot)
    # Keep the key sampled before the load. If the store advances during
    # this read, the next reconciliation sees a mismatch and refreshes the
    # entry; retrying here could spin for the lifetime of an active turn.
    return SessionCatalogEntryV1(
        session_id=session_id,
        key=key,
        session=snapshot.session,
        metadata=stored.runtime_state.session_metadata,
        identity=stored.runtime_state.identity,
        import_provenance=stored.runtime_state.import_provenance,
    )


__all__ = [
    "LiveStoredSession",
    "SessionCatalogCache",
    "SessionCatalogEntryV1",
    "SessionCatalogKeyV1",
    "SharedReadStores",
    "UnifiedSessionCatalog",
    "shared_session_catalog_cache",
]
