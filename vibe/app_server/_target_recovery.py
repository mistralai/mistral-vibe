"""Crash-recovery attempt tracking and interrupted-Turn scanning for target Sessions.

The attempt count and the owner stamp are the files the local runtime keeps
beside a Session's store (``_recovery_attempts``, ``_session_owner`` in
``mistralai_vibe_local_harness.vibe``), in the same format.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
import json
from pathlib import Path

from mistralai.vibe.harness.app_server.session import local_store, models
from mistralai.vibe.harness.runtime import observability
from mistralai.vibe.harness.runtime.agents.control_plane import SessionControlPlaneError
from mistralai.vibe.harness.runtime.agents.models import (
    FailedChild,
    IdleChild,
    RunningChild,
)
from mistralai.vibe.harness.runtime.session.state import RuntimeSessionState
from pydantic import JsonValue

from vibe.app_server._execution import run_to_the_end
from vibe.app_server._runtime_host_port import TARGET_JOURNAL
from vibe.app_server._target_tail_reads import load_reopen_state
from vibe.core.session.session_lease import held_session_ids
from vibe.observability.logging import logger
from vibe.utils.io import FileSignature, atomic_write_bytes, file_signature

# A Turn whose recovery itself kills the process would otherwise be offered
# for resume on every launch: a recovery counts one before it drives anything.
MAX_RECOVERY_ATTEMPTS = 2
_ATTEMPTS_FILE = "recovery-attempts.json"
_OWNER_FILE = "owner.json"


def _recovery_attempts(session_root: Path, turn_id: str) -> int:
    path = session_root / _ATTEMPTS_FILE
    try:
        document = json.loads(path.read_bytes())
    except FileNotFoundError:
        return 0
    except (OSError, ValueError):
        logger.warning("Unreadable recovery attempt count", exc_info=True)
        return 0
    if not isinstance(document, dict) or document.get("turnId") != turn_id:
        return 0
    attempts = document.get("attempts")
    return attempts if isinstance(attempts, int) and attempts > 0 else 0


def recovery_exhausted(session_root: Path, turn_id: str) -> bool:
    """Whether the Turn's recovery was started too often to offer it again."""
    return _recovery_attempts(session_root, turn_id) >= MAX_RECOVERY_ATTEMPTS


def _count_recovery_attempt(session_root: Path, turn_id: str) -> None:
    """Count one, durably since the recovery that follows may kill the
    process, or log why not: the count must never stop a recovery.
    """
    attempts = _recovery_attempts(session_root, turn_id) + 1
    try:
        atomic_write_bytes(
            session_root / _ATTEMPTS_FILE,
            json.dumps({"turnId": turn_id, "attempts": attempts}).encode(),
        )
    except OSError:
        logger.warning("Could not count a recovery attempt", exc_info=True)


def _reset_recovery_attempts(session_root: Path) -> None:
    try:
        (session_root / _ATTEMPTS_FILE).unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not reset the recovery attempt count", exc_info=True)


def read_owner(session_folder: Path) -> JsonValue:
    """The client that last opened the Session, None when never stamped."""
    try:
        return json.loads((session_folder / _OWNER_FILE).read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("Unreadable session owner", exc_info=True)
        return None


def write_owner(session_folder: Path, owner: JsonValue) -> None:
    """Stamp ``owner``, or log why not: a stamp must never stop an open. A None
    owner removes the stamp, so no client is offered the Session's turns.
    """
    try:
        if read_owner(session_folder) == owner:
            return
        if owner is None:
            (session_folder / _OWNER_FILE).unlink(missing_ok=True)
            return
        atomic_write_bytes(
            session_folder / _OWNER_FILE, json.dumps(owner, sort_keys=True).encode()
        )
    except OSError:
        logger.warning("Could not stamp a session's owner", exc_info=True)


def _summary_is_idle_leaf(journal: Path, session_id: str) -> bool:
    snap = local_store.saved_snapshot_stat(journal)
    if snap is None:
        return False
    s = local_store.load_fresh_summary(journal, session_id, snap)
    return s is not None and s.session.status != "running" and s.has_children is False


class TargetRecoveryTracker:
    def __init__(self, sessions: Path, *, local_live: Callable[[], set[str]]) -> None:
        self._sessions = sessions
        self._local_live = local_live
        self._tracked: dict[str, tuple[str, str]] = {}
        self._saved_client_hooks: dict[str, bool] = {}
        self._pending_resets: set[asyncio.Task[None]] = set()
        self._cached: tuple[str, FileSignature, RuntimeSessionState] | None = None

    def has_saved_client_hooks(self, session_id: str) -> bool:
        return self._saved_client_hooks.get(session_id, False)

    def _root(self, member_id: str) -> Path:
        return self._sessions / member_id / "target"

    def _drop_cached(self, root_id: str | None = None) -> None:
        if self._cached is not None and root_id in {None, self._cached[0]}:
            self._cached = None

    def forget(self, root_id: str | None = None) -> list[str]:
        self._drop_cached(root_id)
        members = [m for m, (r, _) in self._tracked.items() if root_id in {None, r}]
        for m in members:
            del self._tracked[m]
        return members

    async def load_journal_state(
        self, journal: Path, member_id: str
    ) -> RuntimeSessionState | None:
        sig = await asyncio.to_thread(file_signature, journal)
        if (hit := self._cached) is not None and hit[0] == member_id:
            if sig is not None and sig == hit[1]:
                return hit[2]
            self._cached = None
        state = await load_reopen_state(journal, member_id)
        if state is not None and sig is not None:
            self._cached = (member_id, sig, state)
        return state

    async def _drain_resets(self) -> None:
        while self._pending_resets:
            done, _ = await asyncio.wait(list(self._pending_resets))
            self._pending_resets.difference_update(done)

    def _exhausted(self, left: Sequence[tuple[str, str]]) -> tuple[str, str] | None:
        return next(
            ((m, t) for m, t in left if recovery_exhausted(self._root(m), t)), None
        )

    async def is_exhausted(self, left: Sequence[tuple[str, str]]) -> bool:
        return await asyncio.to_thread(self._exhausted, left) is not None

    def _reset_members(self, member_ids: Iterable[str]) -> None:
        for m in member_ids:
            _reset_recovery_attempts(self._root(m))

    async def prepare_reopen(
        self,
        session_id: str,
        *,
        resident: bool,
        interrupt_left_turn: bool,
        interrupt_unrecoverable_left_turn: bool,
        before_count: Callable[[bool, list[tuple[str, str]]], Awaitable[None]]
        | None = None,
    ) -> tuple[bool, list[tuple[str, str]]]:
        left = [] if resident else await self.saved_left_turns(session_id)
        self._drop_cached(session_id)
        if not left:
            if before_count is not None:
                await before_count(interrupt_left_turn, [])
            return interrupt_left_turn, []
        if interrupt_left_turn or (
            interrupt_unrecoverable_left_turn and await self.is_exhausted(left)
        ):
            if before_count is not None:
                await before_count(True, left)
            return True, left
        if before_count is not None:
            await before_count(False, left)
        await self._drain_resets()
        counted: list[None] = []
        journal = self._sessions / session_id / TARGET_JOURNAL

        def _count() -> None:
            lock = local_store.FileSessionLock(journal)
            try:
                if lock.acquire():
                    for m, t in left:
                        _count_recovery_attempt(self._root(m), t)
                    counted.append(None)
            except OSError:
                return
            finally:
                lock.release()

        await run_to_the_end(asyncio.to_thread(_count))
        if counted:
            self.forget(session_id)
            self._tracked.update((m, (session_id, t)) for m, t in left)
        return False, left

    async def reset(
        self, root_id: str | None = None, *, member_ids: Iterable[str] | None = None
    ) -> None:
        if root_id is None:
            self._saved_client_hooks.clear()
        else:
            self._saved_client_hooks.pop(root_id, None)
        await self._drain_resets()
        if targets := self.forget(root_id) if member_ids is None else list(member_ids):
            await run_to_the_end(asyncio.to_thread(self._reset_members, targets))

    def emit(self, event: observability.ObservabilityEvent) -> None:
        if (
            isinstance(event, observability.AgentOperationFinished)
            and (tracked := self._tracked.get(sid := event.session_id)) is not None
            and tracked[1] == event.turn_id
        ):
            del self._tracked[sid]
            task = asyncio.create_task(asyncio.to_thread(self._reset_members, (sid,)))
            self._pending_resets.add(task)
            task.add_done_callback(self._pending_resets.discard)

    async def saved_left_turns(self, session_id: str) -> list[tuple[str, str]]:
        pending, seen, left = [session_id], {session_id}, list[tuple[str, str]]()
        has_client_hooks = False
        for member_id in pending:
            journal = self._sessions / member_id / TARGET_JOURNAL
            try:
                state = (
                    await self.load_journal_state(journal, member_id)
                    if member_id == session_id
                    else await load_reopen_state(journal, member_id)
                )
            except (OSError, SessionControlPlaneError):
                continue
            if state is None:
                continue
            if member_id == session_id and state.parent_session_id is not None:
                self._saved_client_hooks.pop(session_id, None)
                return []
            if any(
                binding.id.startswith("client:")
                for binding in state.config.capabilities.hook_bindings
            ):
                has_client_hooks = True
            active, done = state.event_producer.active_turn, state.terminal_turns
            if active is not None:
                left.append((member_id, active.turn_id))
            elif t := next((x for x in state.turns_to_drive if x not in done), None):
                left.append((member_id, t))
            unsettled = {
                m.child_name
                for aid, m in state.pending_child_messages.items()
                if state.pending_agent_mutations.get(aid) == "send_command"
            }
            for name, c in state.children.items():
                if (
                    isinstance(c, RunningChild)
                    or (isinstance(c, IdleChild | FailedChild) and name in unsettled)
                ) and (s := str(c.session_id)) not in seen:
                    seen.add(s)
                    pending.append(s)
        self._saved_client_hooks[session_id] = has_client_hooks
        return left

    async def interrupted_catalog(
        self, catalog: Sequence[models.Session], owner: JsonValue
    ) -> list[tuple[models.Session, str]]:
        live, root = self._local_live(), self._sessions.parent
        candidates = await asyncio.to_thread(
            lambda: [
                c
                for c in catalog
                if owner is not None
                and c.id not in live
                and ((f := self._sessions / c.id) / _OWNER_FILE).is_file()
                and read_owner(f) == owner
                and (
                    c.status == "running"
                    or not _summary_is_idle_leaf(f / TARGET_JOURNAL, c.id)
                )
            ]
        )
        with_left: list[tuple[models.Session, list[tuple[str, str]]]] = []
        for s in candidates:
            if s.id not in self._local_live() and (
                left := await self.saved_left_turns(s.id)
            ):
                with_left.append((s, left))
        if not with_left:
            return []
        held = await asyncio.to_thread(
            held_session_ids, root, only=[s.id for s, _ in with_left]
        )
        result: list[tuple[models.Session, str]] = []
        for s, left in with_left:
            if s.id in held or s.id in self._local_live():
                continue
            if (ex := await asyncio.to_thread(self._exhausted, left)) is None:
                result.append((s, left[0][1]))
            else:
                logger.warning(
                    "Not offering a turn whose recovery keeps failing for resume",
                    extra={"session_id": ex[0], "turn_id": ex[1]},
                )
        return result
