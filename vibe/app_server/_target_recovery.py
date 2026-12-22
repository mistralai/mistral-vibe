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
import stat
from typing import Literal

from mistralai.vibe.harness.app_server.session import local_saved, local_store, models
from mistralai.vibe.harness.runtime import observability
from mistralai.vibe.harness.runtime.agents.control_plane import SessionControlPlaneError
from mistralai.vibe.harness.runtime.agents.models import (
    FailedChild,
    IdleChild,
    RunningChild,
)
from mistralai.vibe.harness.runtime.hosts.local.journal import JsonFileSessionJournal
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


def _has_saved_journal(journal: Path) -> bool:
    try:
        return stat.S_ISREG(journal.stat().st_mode)
    except FileNotFoundError:
        return False


async def _acquire_file_lock(lock: local_store.FileSessionLock) -> bool:
    """Acquire ``lock`` in a worker thread, draining and releasing it if
    cancelled mid-acquire.
    """
    acquiring = asyncio.ensure_future(asyncio.to_thread(lock.acquire))
    try:
        return await asyncio.shield(acquiring)
    except asyncio.CancelledError:

        async def _settle() -> None:
            results = await asyncio.gather(acquiring, return_exceptions=True)
            if results and results[0] is True:
                await asyncio.to_thread(lock.release)

        await run_to_the_end(_settle())
        raise


UnreadableChildReason = Literal["missing", "corrupt", "in_use", "lock_unreadable"]


class _ChildLockError(Exception):
    reason: Literal["in_use", "lock_unreadable"]

    def __init__(self, reason: Literal["in_use", "lock_unreadable"]) -> None:
        self.reason = reason
        super().__init__(reason)


async def _load_and_verify_running_child_state(
    journal: Path, member_id: str
) -> RuntimeSessionState | None:
    if not await asyncio.to_thread(_has_saved_journal, journal):
        return None
    lock = local_store.FileSessionLock(journal)
    try:
        acquired = await _acquire_file_lock(lock)
    except OSError as exc:
        raise _ChildLockError("lock_unreadable") from exc
    if not acquired:
        raise _ChildLockError("in_use")
    try:
        state = await JsonFileSessionJournal(journal).load()
        if state is None:
            return None
        snapshot = await local_store.load_saved_snapshot(journal, member_id)
        if snapshot is None:
            raise ValueError(
                f"Subagent session '{member_id}' is missing its saved snapshot."
            )
        await asyncio.to_thread(
            local_saved.export_checkpoint_conversation,
            state.config,
            state.core_checkpoint,
        )
        return state
    finally:
        await run_to_the_end(asyncio.to_thread(lock.release))


def _state_has_client_hooks(state: RuntimeSessionState) -> bool:
    if any(
        binding.id.startswith("client:")
        for binding in state.config.capabilities.hook_bindings
    ):
        return True
    if any(
        binding.id.startswith("client:")
        for binding in state.base_config.capabilities.hook_bindings
    ):
        return True
    if any(
        binding.id.startswith("client:")
        for materialization in state.capability_materializations.values()
        for binding in materialization.core_capabilities.hook_bindings
    ):
        return True
    return any(
        hook.name.startswith("client:")
        for definition in state.agent_definitions.values()
        for hook in definition.agent_config.hooks
    )


class TargetRecoveryTracker:
    def __init__(self, sessions: Path, *, local_live: Callable[[], set[str]]) -> None:
        self._sessions = sessions
        self._local_live = local_live
        self._tracked: dict[str, tuple[str, str]] = {}
        self._saved_client_hooks: dict[str, bool] = {}
        self._saved_child_ids: dict[str, tuple[str, ...]] = {}
        self._saved_children_need_hook_check: dict[str, bool] = {}
        self._unreadable_roots: set[str] = set()
        self._unreadable_running_children: dict[
            str, tuple[str, UnreadableChildReason]
        ] = {}
        self._pending_resets: set[asyncio.Task[None]] = set()
        self._cached: tuple[str, FileSignature, RuntimeSessionState] | None = None

    def has_saved_client_hooks(self, session_id: str) -> bool:
        return self._saved_client_hooks.get(session_id, False)

    def has_saved_children(self, session_id: str) -> bool:
        return bool(self._saved_child_ids.get(session_id)) or (
            self._saved_children_need_hook_check.get(session_id, False)
        )

    def saved_child_ids(self, session_id: str) -> tuple[str, ...]:
        return self._saved_child_ids.get(session_id, ())

    def saved_children_need_hook_check(self, session_id: str) -> bool:
        return self._saved_children_need_hook_check.get(session_id, False)

    def has_unreadable_root(self, session_id: str) -> bool:
        return session_id in self._unreadable_roots

    def unreadable_running_child(
        self, session_id: str
    ) -> tuple[str, UnreadableChildReason] | None:
        return self._unreadable_running_children.get(session_id)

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
        if resident:
            self._unreadable_roots.discard(session_id)
            self._unreadable_running_children.pop(session_id, None)
            left = []
        else:
            left = await self.saved_left_turns(
                session_id, verify_child_checkpoints=True
            )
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
        targets = None if member_ids is None else list(member_ids)
        if root_id is None and targets is None:
            self._saved_client_hooks.clear()
            self._saved_child_ids.clear()
            self._saved_children_need_hook_check.clear()
            self._unreadable_roots.clear()
            self._unreadable_running_children.clear()
        elif root_id is not None:
            self._saved_client_hooks.pop(root_id, None)
            self._saved_child_ids.pop(root_id, None)
            self._saved_children_need_hook_check.pop(root_id, None)
            self._unreadable_roots.discard(root_id)
            self._unreadable_running_children.pop(root_id, None)
        await self._drain_resets()
        if resolved := self.forget(root_id) if targets is None else targets:
            await run_to_the_end(asyncio.to_thread(self._reset_members, resolved))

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

    def _record_unreadable_preflight(
        self,
        session_id: str,
        *,
        root_unreadable: bool,
        unreadable_child: tuple[str, UnreadableChildReason] | None,
        verify_child_checkpoints: bool,
    ) -> None:
        if not verify_child_checkpoints:
            return
        if root_unreadable:
            self._unreadable_roots.add(session_id)
        else:
            self._unreadable_roots.discard(session_id)
        if unreadable_child is not None:
            self._unreadable_running_children[session_id] = unreadable_child
        else:
            self._unreadable_running_children.pop(session_id, None)

    async def _load_saved_member_for_left_turns(
        self,
        member_id: str,
        *,
        is_root: bool,
        strict: bool,
        verify_child_checkpoints: bool,
    ) -> tuple[RuntimeSessionState | None, UnreadableChildReason | None]:
        journal = self._sessions / member_id / TARGET_JOURNAL
        try:
            state = (
                await _load_and_verify_running_child_state(journal, member_id)
                if verify_child_checkpoints and not is_root
                else await self.load_journal_state(journal, member_id)
            )
        except _ChildLockError as exc:
            if strict:
                raise
            return None, exc.reason
        except (OSError, SessionControlPlaneError, RuntimeError, ValueError):
            # A cut reader prunes on absence. Never let it mistake
            # an unreadable member for an inspected, settled tree.
            if strict:
                raise
            return None, "corrupt"
        if state is None:
            return None, "missing"
        return state, None

    async def saved_left_turns(
        self,
        session_id: str,
        *,
        strict: bool = False,
        verify_child_checkpoints: bool = False,
    ) -> list[tuple[str, str]]:
        pending, seen, left = [session_id], {session_id}, list[tuple[str, str]]()
        has_client_hooks = False
        root_child_ids: list[str] = []
        root_was_rebound = False
        root_unreadable = False
        unreadable_child: tuple[str, UnreadableChildReason] | None = None
        for member_id in pending:
            is_root = member_id == session_id
            state, unreadable_reason = await self._load_saved_member_for_left_turns(
                member_id,
                is_root=is_root,
                strict=strict,
                verify_child_checkpoints=verify_child_checkpoints,
            )
            if state is None:
                if is_root:
                    if unreadable_reason == "corrupt":
                        root_unreadable = True
                elif unreadable_child is None and unreadable_reason is not None:
                    unreadable_child = (member_id, unreadable_reason)
                continue
            if member_id == session_id and state.parent_session_id is not None:
                self._saved_client_hooks.pop(session_id, None)
                self._saved_child_ids.pop(session_id, None)
                self._saved_children_need_hook_check.pop(session_id, None)
                self._record_unreadable_preflight(
                    session_id,
                    root_unreadable=False,
                    unreadable_child=None,
                    verify_child_checkpoints=verify_child_checkpoints,
                )
                return []
            if _state_has_client_hooks(state):
                has_client_hooks = True
            if member_id == session_id:
                root_was_rebound = (
                    state.next_capability_revision > 1
                    or state.active_capability_revision > 0
                )
                root_child_ids = [
                    str(c.session_id)
                    for c in state.children.values()
                    if isinstance(c, RunningChild | IdleChild | FailedChild)
                ]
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
        self._saved_child_ids[session_id] = tuple(root_child_ids)
        self._saved_children_need_hook_check[session_id] = root_unreadable or (
            bool(root_child_ids) and (has_client_hooks or root_was_rebound)
        )
        self._record_unreadable_preflight(
            session_id,
            root_unreadable=root_unreadable,
            unreadable_child=unreadable_child,
            verify_child_checkpoints=verify_child_checkpoints,
        )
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
