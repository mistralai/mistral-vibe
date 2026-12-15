"""How a session's peer tools reach other sessions wherever they are held
(``PeerRouting`` of ``_served_session_peers``): the channels of this process,
another multiplexed process holding the session's lease, the store, or a
channel of the process's own that opens the session.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import time
from typing import Any, Final

from mistralai_vibe_local_harness.vibe._storage import sweep_session_leases
from vibe.app_server._cleared_sessions import followed_clears, stored_earlier_ids
from vibe.app_server._left_turns import RESUME_TIMEOUT_S, Owner
from vibe.app_server._local_projects import LocalProject, LocalProjectStore
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._served_session_peers import PeerAnswerLost, PeerHeldElsewhere
from vibe.app_server._session_ownership import held_by_another_process, is_write
from vibe.app_server._session_peers import SessionPeerError
from vibe.app_server._turns_in_flight_peers import (
    ProcessAnswerLost,
    ProcessUnreachable,
    TurnsInFlightPeers,
)
from vibe.app_server.protocol import (
    LocalProjectCloudOwner,
    SessionListParams,
    SessionListResponse,
)

logger = logging.getLogger(__name__)

# One sweep of the leases answers for every session a listing reads.
_LEASE_SWEEP_REUSE_S: Final = 1.0
# The resume claim's own limit, which a client resume waits behind; it is all
# a send other than the tool's, such as a reply or a waiting notice, has.
_OPEN_TIMEOUT_S: Final = RESUME_TIMEOUT_S

type Request = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
type SessionRequest = Callable[
    [str, str, dict[str, Any]], Awaitable[dict[str, Any] | None]
]
type OpenRequest = Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(slots=True)
class ChannelPeerRouting:
    caller_session_id: str
    owner: LocalProjectCloudOwner | None
    list_sessions: Callable[[SessionListParams], Awaitable[SessionListResponse]]
    # The caller's own channel, for a request about the caller itself.
    held_by_caller: SessionRequest
    stored_request: Request
    storage_root: Callable[[], Awaitable[Path]] | None
    open_sessions: OpenSessions | None
    # Opens the session on a channel of the process's own; None where this
    # process cannot.
    open_request: OpenRequest | None
    process_peers: TurnsInFlightPeers | None
    caller_owner: Owner | None = None
    # Keeps a message with a session nobody can open; None where the host
    # cannot.
    leave_message: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None
    # One sweep at a time, shared by the checks a listing runs at once.
    _holders: tuple[float, asyncio.Task[dict[str, int | None]]] | None = field(
        default=None
    )
    _storage: str | None = field(default=None)

    def account(self) -> LocalProjectCloudOwner | None:
        return self.owner

    def projects(self) -> Sequence[LocalProject]:
        return LocalProjectStore().list_projects()

    async def list(self, params: SessionListParams) -> SessionListResponse:
        return await self.list_sessions(params)

    async def successors_of(self, session_ids: Sequence[str]) -> dict[str, list[str]]:
        open_sessions = self.open_sessions
        if open_sessions is None:
            return {session_id: [session_id] for session_id in session_ids}
        if self._storage is None and self.storage_root is not None:
            self._storage = str(await self.storage_root())
        storage = self._storage
        open_ids = open_sessions.open_session_ids()

        def follow(session_id: str) -> list[str]:
            chain = (
                followed_clears(storage, session_id, open_ids.__contains__)
                if storage is not None
                else [session_id]
            )
            # A /clear before `cleared_into` was written: only an open
            # session still knows the ids it had.
            holding = open_ids.get(chain[-1])
            if holding is not None and holding != chain[-1]:
                chain.append(holding)
            return chain

        chains = await asyncio.to_thread(
            lambda: [follow(session_id) for session_id in session_ids]
        )
        return dict(zip(session_ids, chains, strict=True))

    async def changed(self, session_id: str) -> None:
        if self._storage is None and self.storage_root is not None:
            try:
                self._storage = str(await self.storage_root())
            except Exception:
                logger.warning(
                    "Could not read the earlier ids of %s", session_id, exc_info=True
                )
        await publish_stored_change(self.open_sessions, self._storage, session_id)

    async def held(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        return await answer_held_session(
            session_id,
            method,
            params,
            open_sessions=self.open_sessions,
            process_peers=self.process_peers,
            lease_holder=self._lease_holder,
            owner=self.caller_owner,
            held_by_caller=self.held_by_caller,
        )

    async def stored(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return await self.stored_request(method, params)

    async def leave(self, session_id: str, enqueue: dict[str, Any]) -> bool:
        if self.leave_message is None:
            return False
        await self.leave_message(session_id, enqueue)
        return True

    async def open_and_request(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Under the process's resume claim on the session, as a loop reopen
        opens one: a client opening it meanwhile waits, then attaches to it.
        None when this process cannot open sessions itself.
        """
        sessions = self.open_sessions
        if sessions is None or self.open_request is None:
            return None
        claim = await sessions.begin_resume(session_id)
        try:
            answered = await sessions.answer_held(
                session_id, method, params, claimed=claim, owner=self.caller_owner
            )
            if answered is not None:
                return answered
            try:
                async with asyncio.timeout(_OPEN_TIMEOUT_S):
                    return await self.open_request(session_id, method, params)
            except TimeoutError as exc:
                raise SessionPeerError(
                    "That session did not open in time, so the request may or "
                    "may not have reached it.",
                    outcome_unknown=True,
                ) from exc
        finally:
            sessions.end_resume(session_id, claim)

    async def _lease_holder(self, session_id: str) -> tuple[bool, int | None]:
        if self.storage_root is None:
            return False, None
        now = time.monotonic()
        holders = self._holders
        if holders is None or _spent(holders, now):
            holders = (now, asyncio.ensure_future(self._sweep(self.storage_root)))
            self._holders = holders
        # A cancelled check leaves the sweep to the others.
        swept = await asyncio.shield(holders[1])
        if session_id not in swept:
            return False, None
        return True, swept[session_id]

    @staticmethod
    async def _sweep(
        storage_root: Callable[[], Awaitable[Path]],
    ) -> dict[str, int | None]:
        return await asyncio.to_thread(sweep_session_leases, await storage_root())


async def publish_stored_change(
    open_sessions: OpenSessions | None, storage_root: str | None, session_id: str
) -> None:
    if open_sessions is None:
        return
    stored: list[str] = []
    if storage_root is not None:
        try:
            stored = await asyncio.to_thread(
                stored_earlier_ids, storage_root, session_id
            )
        except Exception:
            logger.warning(
                "Could not read the earlier ids of %s", session_id, exc_info=True
            )
    held = [
        earlier
        for earlier, now in open_sessions.open_session_ids().items()
        if now == session_id and earlier != session_id
    ]
    earlier_ids = [*stored, *(e for e in held if e not in stored)]
    open_sessions.stored_changes.publish(session_id, earlier_ids)


async def held_lease_holder(
    storage_root: Path, session_id: str
) -> tuple[bool, int | None]:
    swept = await asyncio.to_thread(sweep_session_leases, storage_root)
    if session_id not in swept:
        return False, None
    return True, swept[session_id]


async def answer_held_session(
    session_id: str,
    method: str,
    params: dict[str, Any],
    *,
    open_sessions: OpenSessions | None,
    process_peers: TurnsInFlightPeers | None,
    lease_holder: Callable[[str], Awaitable[tuple[bool, int | None]]],
    owner: Owner | None = None,
    held_by_caller: SessionRequest | None = None,
) -> dict[str, Any] | None:
    answered = (
        await held_by_caller(session_id, method, params)
        if held_by_caller is not None
        else None
    )
    if answered is None and open_sessions is not None:
        answered = await open_sessions.answer_held(
            session_id, method, params, owner=owner
        )
    if answered is not None:
        return answered
    is_held, holder = await lease_holder(session_id)
    if not is_held:
        return None
    if holder == os.getpid():
        if open_sessions is not None:
            return await open_sessions.answer_held(
                session_id, method, params, owner=owner
            )
        return None
    if holder is None or process_peers is None:
        raise PeerHeldElsewhere(holder)
    if (
        open_sessions is not None
        and open_sessions.enforces_ownership
        and is_write(method, params)
    ):
        # The shared server forwards only reads and holder-routed metadata
        # changes to another process.
        raise held_by_another_process(session_id)
    try:
        return await process_peers.answer_held(
            holder, session_id, method, params, owner=owner
        )
    except ProcessUnreachable as exc:
        raise PeerHeldElsewhere(exc.process_id) from exc
    except ProcessAnswerLost as exc:
        raise PeerAnswerLost(exc.process_id) from exc


def _spent(holders: tuple[float, asyncio.Task[Any]], now: float) -> bool:
    """A sweep still running is shared; a finished one is reused for a while,
    unless it failed.
    """
    started, sweep = holders
    if not sweep.done():
        return False
    if sweep.cancelled() or sweep.exception() is not None:
        return True
    return now - started > _LEASE_SWEEP_REUSE_S


__all__ = [
    "ChannelPeerRouting",
    "answer_held_session",
    "held_lease_holder",
    "publish_stored_change",
]
