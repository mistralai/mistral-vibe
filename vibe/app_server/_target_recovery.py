"""Crash-recovery attempt tracking and interrupted-Turn scanning for target Sessions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Sequence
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

from mistralai_vibe_local_harness.vibe import _recovery_attempts as attempts
from mistralai_vibe_local_harness.vibe._session_owner import read_owner
from mistralai_vibe_local_harness.vibe._storage import session_is_live
from vibe.app_server._execution import run_to_the_end
from vibe.app_server._runtime_host_port import TARGET_JOURNAL
from vibe.app_server._target_tail_reads import load_reopen_state
from vibe.observability.logging import logger
from vibe.utils.io import FileSignature, file_signature


def _summary_is_idle_leaf(journal: Path, session_id: str) -> bool:
    try:
        snap = local_store.saved_snapshot_stat(journal)
        if snap is None or journal.stat().st_mtime_ns >= snap.st_mtime_ns:
            return False
    except OSError:
        return False
    s = local_store.load_fresh_summary(journal, session_id, snap)
    return s is not None and s.session.status != "running" and s.has_children is False


class TargetRecoveryTracker:
    def __init__(self, sessions: Path, *, local_live: Callable[[], set[str]]) -> None:
        self._sessions = sessions
        self._local_live = local_live
        self._tracked: dict[str, tuple[str, str]] = {}
        self._pending_resets: set[asyncio.Task[None]] = set()
        self._cached: tuple[str, FileSignature, RuntimeSessionState] | None = None

    def _root(self, member_id: str) -> Path:
        return self._sessions / member_id / "target"

    def forget(self, root_id: str | None = None) -> list[str]:
        if self._cached is not None and root_id in {None, self._cached[0]}:
            self._cached = None
        members = [m for m, (r, _) in self._tracked.items() if root_id in {None, r}]
        for m in members:
            del self._tracked[m]
        return members

    async def load_journal_state(
        self, journal: Path, member_id: str
    ) -> RuntimeSessionState | None:
        sig = await asyncio.to_thread(file_signature, journal)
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
            ((m, t) for m, t in left if attempts.recovery_exhausted(self._root(m), t)),
            None,
        )

    def _reset_members(self, member_ids: Iterable[str]) -> None:
        for m in member_ids:
            attempts.reset_recovery_attempts(self._root(m))

    async def prepare_reopen(
        self,
        session_id: str,
        *,
        resident: bool,
        interrupt_left_turn: bool,
        interrupt_unrecoverable_left_turn: bool,
    ) -> tuple[bool, list[tuple[str, str]]]:
        if resident or not (left := await self.saved_left_turns(session_id)):
            return interrupt_left_turn, []
        if interrupt_left_turn or (
            interrupt_unrecoverable_left_turn
            and await asyncio.to_thread(self._exhausted, left) is not None
        ):
            return True, left
        await self._drain_resets()
        counted: list[None] = []
        journal = self._sessions / session_id / TARGET_JOURNAL

        def _count() -> None:
            lock = local_store.FileSessionLock(journal)
            try:
                if lock.acquire():
                    for m, t in left:
                        attempts.count_recovery_attempt(self._root(m), t)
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
        for member_id in pending:
            journal = self._sessions / member_id / TARGET_JOURNAL
            if (
                (hit := self._cached) is not None
                and hit[0] == member_id
                and await asyncio.to_thread(file_signature, journal) == hit[1]
            ):
                self._cached, state = None, hit[2]
            else:
                try:
                    if (state := await load_reopen_state(journal, member_id)) is None:
                        continue
                except (OSError, SessionControlPlaneError):
                    continue
            if member_id == session_id and state.parent_session_id is not None:
                return []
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
        return left

    async def interrupted_catalog(
        self, catalog: Sequence[models.Session], owner: JsonValue
    ) -> list[models.Session]:
        live, root = self._local_live(), self._sessions.parent
        result: list[models.Session] = []
        for s in await asyncio.to_thread(
            lambda: [
                c
                for c in catalog
                if owner is not None
                and c.id not in live
                and ((f := self._sessions / c.id) / "owner.json").is_file()
                and read_owner(f) == owner
                and not _summary_is_idle_leaf(f / TARGET_JOURNAL, c.id)
                and not session_is_live(root, c.id)
            ]
        ):
            if s.id not in self._local_live() and (
                left := await self.saved_left_turns(s.id)
            ):
                if (ex := await asyncio.to_thread(self._exhausted, left)) is None:
                    result.append(s)
                else:
                    logger.warning(
                        "Not offering a turn whose recovery keeps failing for resume",
                        extra={"session_id": ex[0], "turn_id": ex[1]},
                    )
        return result
