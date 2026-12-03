"""Process-level timer registry for scheduled loops.

Instead of holding every idle session with ``scheduled-loops.json`` open in
RAM, the app-server process holding an owner's persistent ``LoopSchedulerClaim``
keeps only ``(next_fire_at, session_id)`` entries in a min-heap. When a loop
comes due, the registry opens the session on an internal channel (reusing saved
``open_options.json``), fires the due loop, and closes the channel so the
session parks while the turn runs and unloads again once idle if its next run
is further out than ``LOOP_KEEP_WARM_THRESHOLD_S``.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
import heapq
import itertools
import json
import logging
import os
from pathlib import Path
import time
from typing import IO, TYPE_CHECKING, Any, Literal, Protocol

from vibe.app_server import _left_turns
from vibe.app_server._connection_protocol import InitializeParams
from vibe.app_server._left_turns import (
    RESUME_TIMEOUT_S,
    LenderOf,
    ListLeft,
    LoopReopenOutcome,
    LoopReopenReport,
    LoopReopenReporting,
    Owner,
    ProcessSessions,
    ResumeSlots,
    _answer_server_requests,
    _is_busy,
    _overdue_fired,
)
from vibe.app_server._left_turns_claim import is_locked, owner_name, take_lock
from vibe.app_server._session_backend_port import (
    SESSION_NOT_FOUND,
    SessionBackend,
    SessionBackendLoopScheduling,
    SessionBackendScheduledWork,
)
from vibe.app_server._unified_scheduled_loops import (
    SCHEDULED_LOOPS_FILE,
    load_stored_loops,
    stored_loops_path,
    unified_session_dir,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolErrorCode,
    SessionResumeParams,
)
from vibe.app_server.transport import JsonRpcTransport, memory_transport_pair
from vibe.core.session.session_lease import held_session_ids
from vibe.utils.io import atomic_write_bytes

if TYPE_CHECKING:
    from vibe.app_server._open_sessions import OpenSessions

logger = logging.getLogger(__name__)

LOOP_KEEP_WARM_THRESHOLD_S = 120.0

_CONCURRENCY = 4
_LOOP_PRIORITY = 1
_CLAIM_RETRY_S = 2.0
_RECONCILE_INTERVAL_S = 60.0
_REMOTE_CLAIM_PROBE_S = 5.0
_MAX_SLEEP_S = 60.0
_BUSY_BACKOFF_S = 15.0
_FAILURE_BACKOFF_S = 30.0
_CLAIMS = Path("active") / "loop-scheduler"

# Sessions only unload when their next loop is past LOOP_KEEP_WARM_THRESHOLD_S,
# so a cross-process claim holder reconciling every _RECONCILE_INTERVAL_S picks
# up disk changes before any unloaded loop can come due without peer IPC.
if _RECONCILE_INTERVAL_S >= LOOP_KEEP_WARM_THRESHOLD_S:
    raise RuntimeError(
        "_RECONCILE_INTERVAL_S must stay below LOOP_KEEP_WARM_THRESHOLD_S"
    )


@dataclass(frozen=True, slots=True)
class LoopWakeResult:
    outcome: Literal["fired", "carried_on_turn", "ended_turn", "idle"]


class LoopChannelServer(Protocol):
    async def serve(self) -> None: ...

    async def wake_due_scheduled_loop(self) -> LoopWakeResult: ...


class OpenLoopChannel(Protocol):
    async def __call__(
        self,
        params: InitializeParams,
        session_id: str,
        *,
        interrupt_left_turn: bool = False,
    ) -> LoopWakeResult: ...


type OpenLoopSession = Callable[[str], Awaitable[LoopWakeResult]]


def keeps_open_for_loops(
    root: SessionBackend | None, *, loop_handoff_available: Callable[[], bool] | bool
) -> bool:
    if not (isinstance(root, SessionBackendScheduledWork) and root.has_scheduled_loops):
        return False
    handoff = (
        loop_handoff_available()
        if callable(loop_handoff_available)
        else loop_handoff_available
    )
    if not handoff or not isinstance(root, SessionBackendLoopScheduling):
        return True
    if root.has_child_scheduled_loops:
        return True
    return root.next_root_loop_due_in() <= LOOP_KEEP_WARM_THRESHOLD_S


class LoopHandoffProbe:
    """Shared check for whether any process schedules loops for an owner."""

    def __init__(
        self,
        registry: ScheduledLoopRegistry | None,
        owner: Callable[[], Owner | None] | Owner | None,
        storage_root: Callable[[], Awaitable[Path | None]] | None = None,
        *,
        remote_probe_interval_s: float = _REMOTE_CLAIM_PROBE_S,
    ) -> None:
        self._registry = registry
        self._owner = owner
        self._storage_root = storage_root
        self._remote_probe_interval_s = remote_probe_interval_s
        self._cached_owner: Owner | None = None
        self._remote_claimed = False
        self._last_remote_probe = -remote_probe_interval_s
        self._probe_task: asyncio.Task[bool] | None = None

    def _current_owner(self) -> Owner | None:
        owner = self._owner() if callable(self._owner) else self._owner
        if owner != self._cached_owner:
            self._cached_owner = owner
            self._remote_claimed = False
            self._last_remote_probe = -self._remote_probe_interval_s
        return owner

    def available_now(self) -> bool:
        owner = self._current_owner()
        if owner is None or self._registry is None:
            return False
        if self._registry.manages_owner(owner):
            return True
        if self._storage_root is None:
            return False
        now = time.monotonic()
        if (
            self._probe_task is None or self._probe_task.done()
        ) and now - self._last_remote_probe >= self._remote_probe_interval_s:
            self._last_remote_probe = now
            with suppress(RuntimeError):
                self._probe_task = asyncio.create_task(self._refresh_remote(owner))
        return self._remote_claimed

    async def check(self) -> bool:
        owner = self._current_owner()
        if owner is None or self._registry is None:
            return False
        if self._registry.manages_owner(owner):
            return True
        return await self._refresh_remote(owner)

    async def _refresh_remote(self, owner: Owner) -> bool:
        if self._storage_root is None:
            self._remote_claimed = False
            return False
        self._last_remote_probe = time.monotonic()
        try:
            root = await self._storage_root()
            claimed = (
                await asyncio.to_thread(has_loop_scheduler_claim, root, owner)
                if root is not None
                else False
            )
        except Exception:
            logger.warning("Could not check remote loop-scheduler claim", exc_info=True)
            return self._remote_claimed
        if self._current_owner() == owner:
            self._remote_claimed = claimed
        return claimed

    async def stop(self) -> None:
        task, self._probe_task = self._probe_task, None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


class LoopClaim(Protocol):
    async def acquire(self) -> bool: ...

    async def release(self) -> None: ...


class AlwaysLoopClaim:
    async def acquire(self) -> bool:
        return True

    async def release(self) -> None:
        return None


class LoopSchedulerClaim:
    def __init__(
        self, owner: Owner, storage_root: Callable[[], Awaitable[Path]]
    ) -> None:
        self._storage_root = storage_root
        self._name = owner_name(owner)
        self._root: Path | None = None
        self._file: IO[bytes] | None = None

    async def acquire(self) -> bool:
        if self._file is not None:
            return True
        if self._root is None:
            self._root = await self._storage_root()
        self._file = await asyncio.to_thread(take_lock, self._lock_path(self._root))
        if self._file is None:
            return False
        try:
            await asyncio.to_thread(
                atomic_write_bytes,
                self._diagnostic_path(self._root),
                json.dumps({"process_id": os.getpid()}).encode(),
            )
        except OSError:
            logger.warning(
                "Could not write loop-scheduler claim metadata", exc_info=True
            )
        return True

    async def release(self) -> None:
        file, self._file = self._file, None
        if file is not None:
            await asyncio.to_thread(file.close)

    def _lock_path(self, root: Path) -> Path:
        return root / _CLAIMS / f"{self._name}.lock"

    def _diagnostic_path(self, root: Path) -> Path:
        return root / _CLAIMS / f"{self._name}.lock.json"


def has_loop_scheduler_claim(storage_root: Path, owner: Owner) -> bool:
    return is_locked(storage_root / _CLAIMS / f"{owner_name(owner)}.lock")


def owner_document(owner: Owner) -> dict[str, Any]:
    entrypoint, organization_id, workspace_id, user_id = owner
    return {
        "entrypoint": entrypoint,
        "account": {
            "organizationId": organization_id,
            "workspaceId": workspace_id,
            "userId": user_id,
        },
    }


async def fire_loop_on_own_channel(
    create: Callable[[JsonRpcTransport, str], Awaitable[LoopChannelServer]],
    params: InitializeParams,
    session_id: str,
    *,
    interrupt_left_turn: bool = False,
) -> LoopWakeResult:
    """Resume ``session_id`` on an internal channel, start one due loop before
    closing the channel, and let ``ParkedChannel`` keep it alive only while a
    turn runs or the next loop is within ``LOOP_KEEP_WARM_THRESHOLD_S``.
    """
    client_side, server_side = memory_transport_pair()
    created: list[LoopChannelServer] = []

    async def peer() -> None:
        server = await create(server_side, session_id)
        created.append(server)
        await server.serve()

    client = AppServerClient(client_side, run_peer=peer)
    answering = asyncio.create_task(_answer_server_requests(client))
    try:
        await client.request("initialize", params)
        await client.notify("initialized", {})
        await client.request(
            "session/resume",
            SessionResumeParams(
                session_id=session_id,
                interrupt_left_turn=interrupt_left_turn,
                interrupt_unrecoverable_left_turn=not interrupt_left_turn,
            ),
        )
        if created:
            return await created[0].wake_due_scheduled_loop()
        return LoopWakeResult(outcome="idle")
    finally:
        answering.cancel()
        await client.close()


@dataclass(frozen=True, slots=True)
class _DiskSessionState:
    status: Literal["ready", "gone", "leased", "unreadable"]
    loops: dict[str, float] = field(default_factory=dict)


def _inspect_session_on_disk(
    storage_root: Path, session_id: str, expected_owner: dict[str, Any]
) -> _DiskSessionState:
    loops_path = stored_loops_path(storage_root, session_id)
    if not loops_path.is_file():
        return _DiskSessionState(status="gone")
    try:
        loops = load_stored_loops(loops_path)
    except Exception:
        session_dir = unified_session_dir(storage_root, session_id)
        if not _matches_owner(session_dir, expected_owner) or _is_archived(session_dir):
            return _DiskSessionState(status="gone")
        logger.warning("Unreadable scheduled loops for %s", session_id, exc_info=True)
        return _DiskSessionState(status="unreadable")
    if not loops:
        return _DiskSessionState(status="gone")
    session_dir = unified_session_dir(storage_root, session_id)
    if not _matches_owner(session_dir, expected_owner) or _is_archived(session_dir):
        return _DiskSessionState(status="gone")
    status: Literal["leased", "ready"] = (
        "leased"
        if session_id in held_session_ids(storage_root, only=[session_id])
        else "ready"
    )
    return _DiskSessionState(
        status=status, loops={loop.id: loop.next_fire_at for loop in loops}
    )


def _is_archived(session_dir: Path) -> bool:
    try:
        data = json.loads((session_dir / "meta.json").read_bytes())
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("archived_at") is not None


def _matches_owner(session_dir: Path, expected_owner: dict[str, Any]) -> bool:
    try:
        owner = json.loads((session_dir / "owner.json").read_bytes())
    except (OSError, ValueError):
        return False
    if not isinstance(owner, dict):
        return False
    account = owner.get("account")
    expected_account = expected_owner.get("account")
    if not isinstance(account, dict) or not isinstance(expected_account, dict):
        return False
    return owner.get("entrypoint") == expected_owner.get("entrypoint") and all(
        account.get(key) == value for key, value in expected_account.items()
    )


def _stat_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return -1


def _read_session_mtime(root: Path, session_id: str) -> tuple[int, int, int] | None:
    session_dir = unified_session_dir(root, session_id)
    loops_mtime = _stat_mtime_ns(session_dir / SCHEDULED_LOOPS_FILE)
    if loops_mtime < 0:
        return None
    return (
        loops_mtime,
        _stat_mtime_ns(session_dir / "meta.json"),
        _stat_mtime_ns(session_dir / "owner.json"),
    )


def _scan_loop_mtimes(storage_root: Path) -> dict[str, tuple[int, int, int]]:
    unified = storage_root / "unified"
    try:
        with os.scandir(unified) as entries:
            dirs = [entry for entry in entries if entry.is_dir()]
    except OSError:
        return {}
    result: dict[str, tuple[int, int, int]] = {}
    for entry in dirs:
        session_dir = Path(entry.path)
        loops_mtime = _stat_mtime_ns(session_dir / SCHEDULED_LOOPS_FILE)
        if loops_mtime < 0:
            continue
        result[entry.name] = (
            loops_mtime,
            _stat_mtime_ns(session_dir / "meta.json"),
            _stat_mtime_ns(session_dir / "owner.json"),
        )
    return result


@dataclass
class _SessionEntry:
    session_id: str
    next_fire_at: float
    loops: dict[str, float]
    order: int = 0
    backoff_until: float = 0.0
    firing: asyncio.Task[None] | None = None

    @property
    def effective_fire_at(self) -> float:
        return max(self.next_fire_at, self.backoff_until)


@dataclass
class _StartupBatch:
    reporting: LoopReopenReporting
    is_takeover: bool
    started_at: float = field(default_factory=time.monotonic)
    session_count: int = 0
    outcomes: dict[str, LoopReopenOutcome] = field(default_factory=dict)
    overdue: dict[str, tuple[frozenset[str], float]] = field(default_factory=dict)
    tasks: list[asyncio.Task[None]] = field(default_factory=list)


@dataclass
class _OwnerLoops:
    owner: Owner
    expected_owner: dict[str, Any]
    list_loops: ListLeft
    open_and_fire: OpenLoopSession
    sessions: ProcessSessions
    lender: LenderOf
    claim: LoopClaim
    storage_root: Callable[[], Awaitable[Path]] | None = None
    resolved_root: Path | None = None
    loop_reopens: LoopReopenReporting | None = None
    on_carried_on_turn: Callable[[str], Awaitable[None]] | None = None
    claimed: bool = False
    entries: dict[str, _SessionEntry] = field(default_factory=dict)
    mtimes: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    deferred_until: dict[str, float] = field(default_factory=dict)
    syncing: set[str] = field(default_factory=set)
    resync: set[str] = field(default_factory=set)
    discover_task: asyncio.Task[None] | None = None
    takeover_task: asyncio.Task[None] | None = None


class ScheduledLoopRegistry:
    def __init__(
        self,
        *,
        slots: ResumeSlots | None = None,
        left_turns: _left_turns.LeftTurns | None = None,
        concurrency: int | None = None,
        startup_grace_s: float | None = None,
        reconcile_interval_s: float | None = None,
        busy_backoff_s: float | None = None,
        failure_backoff_s: float | None = None,
    ) -> None:
        self._owners: dict[Owner, _OwnerLoops] = {}
        self._left_turns = left_turns
        self._heap: list[tuple[float, int, Owner, str]] = []
        self._seq = itertools.count()
        self._wake = asyncio.Event()
        self._timer_task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False
        self._startup_grace_s = startup_grace_s
        self._reconcile_interval_s = (
            _RECONCILE_INTERVAL_S
            if reconcile_interval_s is None
            else reconcile_interval_s
        )
        self._busy_backoff_s = (
            _BUSY_BACKOFF_S if busy_backoff_s is None else busy_backoff_s
        )
        self._failure_backoff_s = (
            _FAILURE_BACKOFF_S if failure_backoff_s is None else failure_backoff_s
        )
        self._owns_slots = slots is None
        limit = _CONCURRENCY if concurrency is None else concurrency
        self._slots = (
            ResumeSlots(limit, lambda: _left_turns.LAUNCH_STAGGER_S)
            if slots is None
            else slots
        )

    def manages_owner(self, owner: Owner) -> bool:
        state = self._owners.get(owner)
        return state is not None and state.claimed

    def tracked_sessions(self, owner: Owner) -> set[str]:
        state = self._owners.get(owner)
        return set(state.entries) if state is not None else set()

    def register_owner(
        self,
        owner: Owner,
        *,
        list_loops: ListLeft,
        open_and_fire: OpenLoopSession,
        sessions: ProcessSessions,
        lender: LenderOf,
        storage_root: Callable[[], Awaitable[Path]] | None = None,
        claim: LoopClaim | None = None,
        ready: asyncio.Event | None = None,
        loop_reopens: LoopReopenReporting | None = None,
        on_carried_on_turn: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        if self._closed:
            return
        existing = self._owners.get(owner)
        if existing is not None:
            existing.list_loops = list_loops
            existing.open_and_fire = open_and_fire
            existing.sessions = sessions
            existing.lender = lender
            if storage_root is not None:
                existing.storage_root = storage_root
            if loop_reopens is not None:
                existing.loop_reopens = loop_reopens
            if on_carried_on_turn is not None:
                existing.on_carried_on_turn = on_carried_on_turn
            if existing.claimed:
                self._wake.set()
            return
        state = _OwnerLoops(
            owner=owner,
            expected_owner=owner_document(owner),
            list_loops=list_loops,
            open_and_fire=open_and_fire,
            sessions=sessions,
            lender=lender,
            claim=AlwaysLoopClaim() if claim is None else claim,
            storage_root=storage_root,
            loop_reopens=loop_reopens,
            on_carried_on_turn=on_carried_on_turn,
        )
        self._owners[owner] = state
        state.discover_task = self._spawn(self._discover_owner(state, ready))

    def notify_session_changed(
        self,
        owner: Owner,
        session_id: str | None = None,
        *,
        defer_until: float | None = None,
    ) -> None:
        if self._closed:
            return
        state = self._owners.get(owner)
        if state is None or not state.claimed:
            return
        if session_id is None:
            self._spawn(self._reconcile_owner(state))
        else:
            if defer_until is not None:
                state.deferred_until[session_id] = max(
                    state.deferred_until.get(session_id, 0.0), defer_until
                )
            else:
                state.deferred_until.pop(session_id, None)
            self._spawn(self._sync_session(state, session_id))

    def _grace_s(self) -> float:
        return (
            _left_turns.STARTUP_GRACE_S
            if self._startup_grace_s is None
            else self._startup_grace_s
        )

    async def _wait_startup_grace(self, ready: asyncio.Event | None) -> None:
        ready_fired = False
        if ready is not None:
            if ready.is_set():
                ready_fired = True
            else:
                with suppress(TimeoutError):
                    await asyncio.wait_for(ready.wait(), _left_turns.LISTING_GRACE_S)
                    ready_fired = True
        grace = self._grace_s()
        if (ready is None or ready_fired) and grace > 0 and not self._closed:
            await asyncio.sleep(grace)

    async def _discover_owner(
        self, state: _OwnerLoops, ready: asyncio.Event | None
    ) -> None:
        await self._wait_startup_grace(ready)
        if self._closed or self._owners.get(state.owner) is not state:
            return
        try:
            claimed = await state.claim.acquire()
        except Exception:
            logger.warning("Could not acquire loop-scheduler claim", exc_info=True)
            claimed = False
        if not claimed:
            state.takeover_task = self._spawn(self._take_over(state))
            return
        if self._closed or self._owners.get(state.owner) is not state:
            await self._release_claim(state)
            return
        state.claimed = True
        await self._index_all(state, is_takeover=False)

    async def _take_over(self, state: _OwnerLoops) -> None:
        try:
            while not self._closed and self._owners.get(state.owner) is state:
                await asyncio.sleep(_CLAIM_RETRY_S)
                try:
                    if await state.claim.acquire():
                        break
                except Exception:
                    logger.warning(
                        "Could not acquire loop-scheduler claim on retry", exc_info=True
                    )
            else:
                return
        except asyncio.CancelledError:
            await asyncio.shield(self._release_claim(state))
            raise
        if self._closed or self._owners.get(state.owner) is not state:
            await self._release_claim(state)
            return
        state.claimed = True
        await self._index_all(state, is_takeover=True)

    async def _ensure_storage_root(self, state: _OwnerLoops) -> Path | None:
        if state.resolved_root is None and state.storage_root is not None:
            try:
                state.resolved_root = await state.storage_root()
            except Exception:
                logger.warning(
                    "Could not resolve storage root for scheduled loops", exc_info=True
                )
                return None
        return state.resolved_root

    async def _read_loops(
        self, state: _OwnerLoops, session_id: str
    ) -> tuple[Literal["ok", "gone", "unreadable"], dict[str, float]]:
        root = await self._ensure_storage_root(state)
        if root is not None:
            inspected = await asyncio.to_thread(
                _inspect_session_on_disk, root, session_id, state.expected_owner
            )
            if inspected.status == "gone":
                return "gone", {}
            if inspected.status == "unreadable":
                return "unreadable", {}
            return "ok", inspected.loops
        if state.loop_reopens is not None and state.loop_reopens.loops_of is not None:
            try:
                loops = await state.loop_reopens.loops_of(session_id)
                return ("ok", loops) if loops else ("gone", {})
            except Exception:
                logger.warning("Could not read loops for %s", session_id, exc_info=True)
                return "unreadable", {}
        return "gone", {}

    async def _index_all(self, state: _OwnerLoops, *, is_takeover: bool) -> None:
        if not is_takeover and self._left_turns is not None:
            listed = self._left_turns.listed_event(state.owner)
            if listed is not None and not listed.is_set():
                with suppress(TimeoutError):
                    await asyncio.wait_for(listed.wait(), RESUME_TIMEOUT_S)
        try:
            session_ids = await asyncio.wait_for(state.list_loops(), RESUME_TIMEOUT_S)
        except Exception:
            logger.warning(
                "Could not list sessions with scheduled loops", exc_info=True
            )
            session_ids = []
        root = await self._ensure_storage_root(state)
        now = time.time()
        batch: _StartupBatch | None = (
            _StartupBatch(reporting=state.loop_reopens, is_takeover=is_takeover)
            if state.loop_reopens is not None
            else None
        )
        for order, session_id in enumerate(session_ids):
            status, loops = await self._read_loops(state, session_id)
            if status == "unreadable":
                continue
            if root is not None:
                await self._record_mtime(state, root, session_id)
            if status != "ok":
                continue
            next_at = min(loops.values())
            entry = self._upsert_entry(state, session_id, loops, next_at, order=order)
            if self._left_turns is not None and self._left_turns.has_entry(
                state.owner, session_id
            ):
                if next_at <= now:
                    entry.backoff_until = now + self._busy_backoff_s
                    self._push(state.owner, entry)
                continue
            if next_at <= now and entry.firing is None:
                if batch is not None:
                    due_ids = frozenset(
                        loop_id for loop_id, fire_at in loops.items() if fire_at <= now
                    )
                    if due_ids:
                        batch.overdue[session_id] = (due_ids, now)
                    batch.session_count += 1
                entry.firing = self._spawn(
                    self._fire_session(state, session_id, entry, startup_batch=batch)
                )
                if batch is not None:
                    batch.tasks.append(entry.firing)
        if batch is not None and batch.tasks:
            self._spawn(self._report_startup_batch(batch))
        self._ensure_timer()
        self._wake.set()

    async def _record_mtime(
        self, state: _OwnerLoops, root: Path, session_id: str
    ) -> None:
        mtime = await asyncio.to_thread(_read_session_mtime, root, session_id)
        if mtime is not None:
            state.mtimes[session_id] = mtime
        else:
            state.mtimes.pop(session_id, None)

    async def _sync_session(self, state: _OwnerLoops, session_id: str) -> None:
        if not state.claimed or self._closed:
            return
        if session_id in state.syncing:
            state.resync.add(session_id)
            return
        state.syncing.add(session_id)
        try:
            while state.claimed and not self._closed:
                state.resync.discard(session_id)
                await self._sync_session_once(state, session_id)
                if session_id not in state.resync:
                    return
        finally:
            state.syncing.discard(session_id)
            state.resync.discard(session_id)

    async def _sync_session_once(self, state: _OwnerLoops, session_id: str) -> None:
        status, loops = await self._read_loops(state, session_id)
        if status == "unreadable":
            return
        root = await self._ensure_storage_root(state)
        if root is not None:
            await self._record_mtime(state, root, session_id)
        if status == "gone":
            state.deferred_until.pop(session_id, None)
            state.entries.pop(session_id, None)
            self._wake.set()
            return
        self._upsert_entry(state, session_id, loops, min(loops.values()))
        self._ensure_timer()
        self._wake.set()

    async def _reconcile_all(self) -> None:
        for state in tuple(self._owners.values()):
            if state.claimed and not self._closed:
                try:
                    await self._reconcile_owner(state)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning(
                        "Could not reconcile scheduled loops for owner", exc_info=True
                    )

    async def _reconcile_owner(self, state: _OwnerLoops) -> None:
        root = await self._ensure_storage_root(state)
        if root is None:
            return
        current_mtimes = await asyncio.to_thread(_scan_loop_mtimes, root)
        previous_mtimes = state.mtimes
        state.mtimes = current_mtimes
        removed = set(previous_mtimes) - set(current_mtimes)
        for session_id in removed:
            state.deferred_until.pop(session_id, None)
            state.entries.pop(session_id, None)
        changed = [
            session_id
            for session_id, mtime in current_mtimes.items()
            if previous_mtimes.get(session_id) != mtime
        ]
        changed_any = bool(removed)
        for session_id in changed:
            if self._closed:
                return
            prev_mtime = previous_mtimes.get(session_id)
            if (
                prev_mtime is not None
                and prev_mtime[0] != current_mtimes[session_id][0]
            ):
                state.deferred_until.pop(session_id, None)
            status, loops = await self._read_loops(state, session_id)
            if status == "unreadable":
                state.mtimes.pop(session_id, None)
                continue
            if status == "gone":
                state.deferred_until.pop(session_id, None)
                if state.entries.pop(session_id, None) is not None:
                    changed_any = True
                continue
            deferred = state.deferred_until.get(session_id, 0.0)
            next_at = min(loops.values())
            entry = state.entries.get(session_id)
            if entry is None:
                self._upsert_entry(state, session_id, loops, next_at)
                changed_any = True
            else:
                if entry.loops != loops:
                    entry.backoff_until = deferred
                elif deferred > entry.backoff_until:
                    entry.backoff_until = deferred
                entry.loops = loops
                entry.next_fire_at = next_at
                if entry.firing is None:
                    self._push(state.owner, entry)
                changed_any = True
        if changed_any:
            self._ensure_timer()
            self._wake.set()

    def _upsert_entry(
        self,
        state: _OwnerLoops,
        session_id: str,
        loops: dict[str, float],
        next_fire_at: float,
        *,
        order: int = 0,
    ) -> _SessionEntry:
        deferred = state.deferred_until.get(session_id, 0.0)
        entry = state.entries.get(session_id)
        if entry is None:
            entry = _SessionEntry(
                session_id=session_id,
                next_fire_at=next_fire_at,
                loops=loops,
                order=order,
                backoff_until=deferred,
            )
            state.entries[session_id] = entry
            self._push(state.owner, entry)
        else:
            entry.loops = loops
            entry.next_fire_at = next_fire_at
            entry.backoff_until = deferred
            if entry.firing is None:
                self._push(state.owner, entry)
        return entry

    def _push(self, owner: Owner, entry: _SessionEntry) -> None:
        heapq.heappush(
            self._heap,
            (entry.effective_fire_at, next(self._seq), owner, entry.session_id),
        )
        total = sum(len(s.entries) for s in self._owners.values())
        if len(self._heap) > 2 * total + 64:
            self._compact_heap()

    def _compact_heap(self) -> None:
        fresh: list[tuple[float, int, Owner, str]] = []
        for owner, state in self._owners.items():
            if not state.claimed:
                continue
            for entry in state.entries.values():
                if entry.firing is None:
                    fresh.append((
                        entry.effective_fire_at,
                        next(self._seq),
                        owner,
                        entry.session_id,
                    ))
        heapq.heapify(fresh)
        self._heap = fresh

    def _ensure_timer(self) -> None:
        if self._closed:
            return
        if self._timer_task is None or self._timer_task.done():
            self._timer_task = asyncio.create_task(
                self._run_timer(), name="vibe-scheduled-loop-registry"
            )

    async def _run_timer(self) -> None:
        last_reconcile = time.monotonic()
        while not self._closed:
            try:
                self._wake.clear()
                self._dispatch_due(time.time())
                now_mono = time.monotonic()
                if now_mono - last_reconcile >= self._reconcile_interval_s:
                    last_reconcile = now_mono
                    await self._reconcile_all()
                    self._dispatch_due(time.time())
                next_at = self._peek_next_fire_at()
                sleep_s = min(self._reconcile_interval_s, _MAX_SLEEP_S)
                if next_at is not None:
                    sleep_s = min(sleep_s, max(0.0, next_at - time.time()))
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=sleep_s)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Scheduled loop timer tick failed", exc_info=True)
                await asyncio.sleep(self._failure_backoff_s)

    def _peek_next_fire_at(self) -> float | None:
        while self._heap:
            fire_at, _seq, owner, session_id = self._heap[0]
            state = self._owners.get(owner)
            entry = state.entries.get(session_id) if state is not None else None
            if (
                state is None
                or not state.claimed
                or entry is None
                or entry.firing is not None
                or entry.effective_fire_at != fire_at
            ):
                heapq.heappop(self._heap)
                continue
            return fire_at
        return None

    def _dispatch_due(self, now: float) -> None:
        while self._heap:
            fire_at, _seq, owner, session_id = self._heap[0]
            state = self._owners.get(owner)
            entry = state.entries.get(session_id) if state is not None else None
            if (
                state is None
                or not state.claimed
                or entry is None
                or entry.firing is not None
                or entry.effective_fire_at != fire_at
            ):
                heapq.heappop(self._heap)
                continue
            if fire_at > now:
                return
            heapq.heappop(self._heap)
            entry.firing = self._spawn(self._fire_session(state, session_id, entry))

    async def _wait_for_lender(
        self, state: _OwnerLoops, session_id: str, entry: _SessionEntry
    ) -> bool:
        while not self._closed and state.entries.get(session_id) is entry:
            changed = state.lender.changed()
            if state.lender.availability() == "durable":
                changed.cancel()
                return True
            try:
                await changed
            finally:
                changed.cancel()
        return False

    @asynccontextmanager
    async def _acquire_slot(
        self, state: _OwnerLoops, *, order: int
    ) -> AsyncIterator[Callable[[], None]]:
        watching = True
        changed: asyncio.Future[None] | None = None

        def watch() -> None:
            nonlocal changed
            if not watching:
                return
            changed = state.lender.changed()
            changed.add_done_callback(on_change)

        def on_change(done: asyncio.Future[None]) -> None:
            if done.cancelled() or not watching:
                return
            if state.lender.availability() != "durable":
                self._slots.wake_now()
            watch()

        watch()
        try:
            async with self._slots.acquire(
                priority=_LOOP_PRIORITY,
                order=order,
                bypass_stagger=lambda: (
                    self._closed or state.lender.availability() != "durable"
                ),
            ) as skip_stagger:
                watching = False
                if changed is not None:
                    changed.cancel()
                yield skip_stagger
        finally:
            watching = False
            if changed is not None:
                changed.cancel()

    async def _fire_session(
        self,
        state: _OwnerLoops,
        session_id: str,
        entry: _SessionEntry,
        *,
        startup_batch: _StartupBatch | None = None,
    ) -> None:
        try:
            while not self._closed and state.entries.get(session_id) is entry:
                if not await self._wait_for_lender(state, session_id, entry):
                    return
                async with self._acquire_slot(state, order=entry.order) as skip_stagger:
                    if self._closed or state.entries.get(session_id) is not entry:
                        skip_stagger()
                        return
                    if state.lender.availability() != "durable":
                        skip_stagger()
                        continue
                    await self._fire_holding_slot(
                        state,
                        session_id,
                        entry,
                        skip_stagger=skip_stagger,
                        startup_batch=startup_batch,
                    )
                    return
        finally:
            if entry.firing is asyncio.current_task():
                entry.firing = None
            if not self._closed and state.entries.get(session_id) is entry:
                self._push(state.owner, entry)
                self._wake.set()

    async def _fire_holding_slot(
        self,
        state: _OwnerLoops,
        session_id: str,
        entry: _SessionEntry,
        *,
        skip_stagger: Callable[[], None],
        startup_batch: _StartupBatch | None,
    ) -> None:
        outcome = await self._prefire_check(
            state, session_id, entry, skip_stagger=skip_stagger
        )
        if outcome is not None:
            if startup_batch is not None:
                if outcome == "deferred":
                    startup_batch.session_count = max(
                        0, startup_batch.session_count - 1
                    )
                    startup_batch.overdue.pop(session_id, None)
                else:
                    startup_batch.outcomes[session_id] = outcome
            return
        wake_outcome = await self._open_and_fire_session(
            state, session_id, entry, skip_stagger=skip_stagger
        )
        if startup_batch is not None and wake_outcome is not None:
            startup_batch.outcomes[session_id] = wake_outcome

    async def _prefire_check(
        self,
        state: _OwnerLoops,
        session_id: str,
        entry: _SessionEntry,
        *,
        skip_stagger: Callable[[], None],
    ) -> LoopReopenOutcome | Literal["deferred"] | None:
        sessions = state.sessions
        if self._left_turns is not None and self._left_turns.has_pending_entry(
            state.owner, session_id
        ):
            entry.backoff_until = time.time() + self._busy_backoff_s
            skip_stagger()
            return "deferred"
        deferred = state.deferred_until.get(session_id, 0.0)
        if deferred > time.time():
            entry.backoff_until = max(entry.backoff_until, deferred)
            skip_stagger()
            return "deferred"
        if sessions.held_open(session_id) or sessions.parked(session_id) is not None:
            entry.backoff_until = time.time() + self._busy_backoff_s
            skip_stagger()
            return "already_open"
        root = await self._ensure_storage_root(state)
        if root is None:
            return None
        disk = await asyncio.to_thread(
            _inspect_session_on_disk, root, session_id, state.expected_owner
        )
        outcome: LoopReopenOutcome | Literal["deferred"] | None = None
        if disk.status == "gone":
            state.deferred_until.pop(session_id, None)
            state.entries.pop(session_id, None)
            outcome = "deleted"
        elif disk.status == "unreadable":
            entry.backoff_until = time.time() + self._failure_backoff_s
            outcome = "failed"
        else:
            next_at = min(disk.loops.values())
            entry.loops = disk.loops
            entry.next_fire_at = next_at
            deferred = state.deferred_until.get(session_id, 0.0)
            if deferred > time.time():
                entry.backoff_until = max(entry.backoff_until, deferred)
                outcome = "deferred"
            elif disk.status == "leased":
                entry.backoff_until = time.time() + self._busy_backoff_s
                outcome = "running_elsewhere"
            elif next_at > time.time():
                entry.backoff_until = 0.0
                outcome = "deferred"
        if outcome is not None:
            skip_stagger()
        return outcome

    async def _open_and_fire_session(
        self,
        state: _OwnerLoops,
        session_id: str,
        entry: _SessionEntry,
        *,
        skip_stagger: Callable[[], None],
    ) -> LoopReopenOutcome | None:
        sessions = state.sessions
        deadline = asyncio.get_running_loop().time() + RESUME_TIMEOUT_S
        try:
            async with asyncio.timeout_at(deadline):
                claim = await sessions.begin_resume(session_id)
        except TimeoutError:
            logger.warning("Timed out waiting to open loop session %s", session_id)
            entry.backoff_until = time.time() + self._failure_backoff_s
            return "failed"

        if sessions.held_open(session_id) or sessions.parked(session_id) is not None:
            sessions.end_resume(session_id, claim)
            entry.backoff_until = time.time() + self._busy_backoff_s
            skip_stagger()
            return "already_open"

        try:
            async with asyncio.timeout_at(deadline):
                result = await state.open_and_fire(session_id)
        except AppServerResponseError as exc:
            return self._handle_refused(state, session_id, entry, exc)
        except Exception:
            logger.warning(
                "Could not fire scheduled loop for session %s",
                session_id,
                exc_info=True,
            )
            entry.backoff_until = time.time() + self._failure_backoff_s
            return "failed"
        finally:
            sessions.end_resume(session_id, claim)

        if result.outcome == "carried_on_turn" and state.on_carried_on_turn is not None:
            await state.on_carried_on_turn(session_id)
        await self._refresh_after_fire(state, session_id, entry, result)
        return _wake_to_reopen_outcome(result)

    async def _refresh_after_fire(
        self,
        state: _OwnerLoops,
        session_id: str,
        entry: _SessionEntry,
        result: LoopWakeResult,
    ) -> None:
        status, refreshed = await self._read_loops(state, session_id)
        if status == "gone":
            state.entries.pop(session_id, None)
            return
        if status == "unreadable":
            entry.backoff_until = time.time() + self._failure_backoff_s
            return
        next_at = min(refreshed.values())
        if result.outcome == "idle" and next_at <= time.time():
            root = await self._ensure_storage_root(state)
            if root is not None:
                await self._record_mtime(state, root, session_id)
            state.entries.pop(session_id, None)
            return
        entry.loops = refreshed
        entry.next_fire_at = next_at
        entry.backoff_until = (
            time.time() + self._busy_backoff_s if next_at <= time.time() else 0.0
        )

    def _handle_refused(
        self,
        state: _OwnerLoops,
        session_id: str,
        entry: _SessionEntry,
        exc: AppServerResponseError,
    ) -> LoopReopenOutcome:
        data = exc.error.data
        if (
            exc.error.code == ProtocolErrorCode.NOT_FOUND
            and isinstance(data, dict)
            and data.get("harnessCode") == SESSION_NOT_FOUND
        ):
            logger.info("Scheduled loop session %s is gone", session_id)
            state.entries.pop(session_id, None)
            return "deleted"
        if _is_busy(exc):
            logger.info("Scheduled loop session %s runs elsewhere", session_id)
            entry.backoff_until = time.time() + self._busy_backoff_s
            return "running_elsewhere"
        logger.warning(
            "Could not fire scheduled loop for session %s", session_id, exc_info=exc
        )
        entry.backoff_until = time.time() + self._failure_backoff_s
        return "failed"

    async def _report_startup_batch(self, batch: _StartupBatch) -> None:
        await asyncio.wait(batch.tasks)
        if batch.session_count == 0:
            return
        duration_ms = int((time.monotonic() - batch.started_at) * 1000)
        overdue = {
            session_id: due
            for session_id, due in batch.overdue.items()
            if batch.outcomes.get(session_id) in {"reopened", "ended_turn"}
        }
        fired, gone, timed_out = await _overdue_fired(batch.reporting.loops_of, overdue)
        counts = Counter(batch.outcomes.values())
        report = LoopReopenReport(
            is_takeover=batch.is_takeover,
            session_count=batch.session_count,
            reopened_count=counts["reopened"],
            carried_on_turn_count=counts["carried_on_turn"],
            ended_turn_count=counts["ended_turn"],
            already_open_count=counts["already_open"],
            deleted_count=counts["deleted"],
            running_elsewhere_count=counts["running_elsewhere"],
            stopped_count=counts["stopped"],
            failed_count=counts["failed"],
            unsettled_count=batch.session_count - len(batch.outcomes),
            overdue_count=len(overdue) - gone,
            overdue_fired_count=fired,
            is_timed_out=timed_out,
            duration_ms=duration_ms,
        )
        try:
            await batch.reporting.report(report)
        except Exception:
            logger.warning("Could not report startup loop wakes", exc_info=True)

    def _spawn(self, work: Awaitable[None]) -> asyncio.Task[None]:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def stop_firing(self) -> None:
        self._closed = True
        self._wake.set()
        if self._owns_slots:
            self._slots.close()
        timer, self._timer_task = self._timer_task, None
        if timer is not None:
            timer.cancel()
        for task in tuple(self._tasks):
            task.cancel()
        tasks: list[asyncio.Task[None]] = list(self._tasks)
        if timer is not None:
            tasks.append(timer)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        await self.stop_firing()
        for state in self._owners.values():
            await self._release_claim(state)

    async def _release_claim(self, state: _OwnerLoops) -> None:
        state.claimed = False
        try:
            await state.claim.release()
        except Exception:
            logger.warning("Could not release loop-scheduler claim", exc_info=True)


def _wake_to_reopen_outcome(result: LoopWakeResult) -> LoopReopenOutcome:
    match result.outcome:
        case "carried_on_turn":
            return "carried_on_turn"
        case "ended_turn":
            return "ended_turn"
        case "fired" | "idle":
            return "reopened"


async def close_background_services_first(
    left_turns: _left_turns.LeftTurns,
    scheduled_loops: ScheduledLoopRegistry,
    open_sessions: OpenSessions,
    *,
    slots: ResumeSlots | None = None,
) -> None:
    """Stop background resumes and loop wakes before shutting down parked
    sessions, then release owner claims last so takeover processes see free
    session leases.
    """
    if slots is not None:
        slots.close()
    await asyncio.gather(left_turns.stop_resuming(), scheduled_loops.stop_firing())
    await open_sessions.close()
    await asyncio.gather(left_turns.close(), scheduled_loops.close())


__all__ = [
    "LOOP_KEEP_WARM_THRESHOLD_S",
    "AlwaysLoopClaim",
    "LoopChannelServer",
    "LoopClaim",
    "LoopHandoffProbe",
    "LoopSchedulerClaim",
    "LoopWakeResult",
    "OpenLoopChannel",
    "OpenLoopSession",
    "ScheduledLoopRegistry",
    "close_background_services_first",
    "fire_loop_on_own_channel",
    "has_loop_scheduler_claim",
    "keeps_open_for_loops",
    "owner_document",
]
