"""A session whose channel closes during a turn or manual compaction stays parked
in the process's ``OpenSessions``, and a ``session/resume`` on another channel of
the process attaches to it. One the server reopened itself after a restart
also stays parked while it has scheduled loops, until a client opens it.

A session runs on its channel's ``ChannelRuntime`` (host, link, catalogs) and
reaches its client only through the link. Attaching swaps the two channels'
runtimes and repoints the link, so the live session moves as a whole; the
attaching channel's own, unused host goes to the closed channel and is shut
down.

On the shared server it is how a connection takes a background session back.
A connection that holds an idle session lets it go first, as a resume that
replaces it does, keeping its host: the channel's host stays registered
whichever way the attach ends.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import os
from typing import TYPE_CHECKING, Any

from vibe.app_server import _left_turns
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._execution import cancel_tasks
from vibe.app_server._platform_credential_lenders import AccountKey, account_key
from vibe.app_server._scheduled_loop_registry import (
    LoopHandoffProbe,
    keeps_open_for_loops,
)
from vibe.app_server._session_backend_port import (
    SessionBackend,
    SessionBackendActiveWork,
    SessionBackendClientWidening,
    SessionBackendCompactionWork,
    SessionBackendError,
    SessionBackendHostClientLoss,
    SessionBackendLeftTurnEnd,
    SessionBackendParkedWork,
    SessionBackendScheduledWork,
    SessionBackendTreeTurnWork,
    SessionBackendTurnEndActions,
    SessionBackendTurnFacts,
    SessionBackendTurnWork,
    waits_for_user,
)
from vibe.app_server.models import BlockedSessionStatus, RunningSessionStatus
from vibe.app_server.protocol import (
    ClientCapabilities,
    ProtocolErrorCode,
    SessionReadParams,
    SessionReadResponse,
    SessionResumeParams,
    TurnInterruptParams,
)

if TYPE_CHECKING:
    from vibe.app_server._open_sessions import OpenSessions, ParkedSession
    from vibe.app_server.server import AppServer

logger = logging.getLogger(__name__)

_INTERRUPT_SETTLE_S = 5.0
_INTERRUPT_POLL_S = 0.05


class ParkedChannel:
    """``server_resumed``: the server reopened the session itself, so its
    scheduled loops and its subagents' turns keep it running too. A client that
    closes its channel wants the session closed once its own turn ends (Desktop
    closes one to delete or archive it).
    ``stops_waiting_for_user``: a turn that waits for an approval or a
    question stops it, as ``session/stop`` would, the turn saved as running:
    on the shared server no connection may answer a session no client holds.
    So does a session that cannot tell without a read whether it waits.
    """

    def __init__(
        self,
        server: AppServer,
        *,
        server_resumed: bool,
        loop_handoff: LoopHandoffProbe | Callable[[], bool] | bool = False,
        stops_waiting_for_user: bool = False,
    ) -> None:
        self.server = server
        self.server_resumed = server_resumed
        self._loop_handoff = loop_handoff
        self._stops_waiting_for_user = stops_waiting_for_user
        # With ``server_resumed``, once the turn it was parked for ended, turns its
        # loops start are the loops' work, not that turn carrying on.
        self._turn_over = not _has_turn_work(server._root)

    def keeps_running(self) -> bool:
        root = self.server._root
        if self._stops_waiting_for_user and _may_wait_for_user(root):
            return False
        handoff = (
            self._loop_handoff.available_now
            if isinstance(self._loop_handoff, LoopHandoffProbe)
            else self._loop_handoff
        )
        return (
            self.runs_turn()
            or _compacting(root)
            or _keeps_open_for_turn_end_actions(root)
            or (
                self.server_resumed
                and (
                    _has_tree_turn_work(root)
                    or _has_tree_active_work(root)
                    or _has_parked_work(root)
                    or keeps_open_for_loops(root, loop_handoff_available=handoff)
                )
            )
        )

    def runs_turn(self) -> bool:
        """Latches: the parked-for turn is over once its work is seen gone or a
        loop's turn seen running. The park watcher asks on every poll, so the
        latch follows the session even when no one else asks.
        """
        root = self.server._root
        if not self.server_resumed:
            return _has_turn_work(root)
        if not _has_turn_work(root) or _runs_loop_turn(root):
            self._turn_over = True
        return not self._turn_over

    def ended_left_turn(self) -> bool:
        root = self.server._root
        return isinstance(root, SessionBackendLeftTurnEnd) and root.ended_left_turn

    async def stop(self) -> None:
        if isinstance(self._loop_handoff, LoopHandoffProbe):
            await self._loop_handoff.stop()
        if self.server._cuts is not None:
            await self.server._cuts.stopping(self.server._root, parked=True)
        await self.server._close_root()

    def owner(self) -> tuple[str, str, str, str] | None:
        return self.server._activity_owner()

    def root(self) -> SessionBackend | None:
        return self.server._root

    async def answer_held(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any],
        *,
        owner: tuple[str, str, str, str] | None = None,
    ) -> dict[str, Any] | None:
        return await self.server.answer_held(session_id, method, params, owner=owner)


def _may_wait_for_user(root: SessionBackend | None) -> bool:
    """From the session's memory, with no read. A backend that tells its turn
    only by a read may wait unseen, so it counts as waiting: a target runtime
    session, which a resume opens with its saved runtime, is not kept running
    in the background.
    """
    facts = root.turn_facts() if isinstance(root, SessionBackendTurnFacts) else None
    return facts is None or waits_for_user(facts)


def _compacting(root: SessionBackend | None) -> bool:
    return isinstance(root, SessionBackendCompactionWork) and root.compacting


def _has_turn_work(root: SessionBackend | None) -> bool:
    return isinstance(root, SessionBackendTurnWork) and root.has_turn_work


def _keeps_open_for_turn_end_actions(root: SessionBackend | None) -> bool:
    return (
        isinstance(root, SessionBackendTurnEndActions)
        and root.keeps_open_for_turn_end_actions()
    )


def _has_tree_turn_work(root: SessionBackend | None) -> bool:
    """Its own turn work, or a subagent's, even one a resume has yet to reopen.
    Keeps the session running but is no turn of its own a stop could interrupt.
    """
    if isinstance(root, SessionBackendTreeTurnWork):
        return root.has_tree_turn_work
    return _has_turn_work(root)


def _has_tree_active_work(root: SessionBackend | None) -> bool:
    return isinstance(root, SessionBackendActiveWork) and root.has_tree_active_work


def _has_parked_work(root: SessionBackend | None) -> bool:
    return isinstance(root, SessionBackendParkedWork) and (
        root.has_active_goal or root.has_owed_reply
    )


def _runs_loop_turn(root: SessionBackend | None) -> bool:
    return isinstance(root, SessionBackendScheduledWork) and root.runs_loop_turn


async def close_parked_for_delete(open_sessions: OpenSessions, session_id: str) -> None:
    """Close a session parked only for its loops or subagents. Leave a root
    turn (including one started by a loop) or manual compaction running.
    """
    await open_sessions.stop_parked(
        session_id,
        unless=lambda parked: (
            not isinstance(parked, ParkedChannel)
            or _has_turn_work(parked.root())
            or _compacting(parked.root())
        ),
    )


async def park_running_session(
    server: AppServer,
    open_sessions: OpenSessions,
    *,
    loop_handoff: LoopHandoffProbe | Callable[[], bool] | bool = False,
) -> bool:
    root = server._root
    if root is None:
        return False
    parked = ParkedChannel(
        server,
        server_resumed=server._left_turn_session == root.session_id,
        loop_handoff=loop_handoff,
        stops_waiting_for_user=open_sessions.enforces_ownership,
    )
    if not parked.keeps_running():
        return False
    if (cuts := open_sessions.cuts) is not None and parked.runs_turn():
        # Publish before another channel can take it back and clear the record.
        await cuts.keep(root)
        if cuts.drain is not None or not parked.keeps_running():
            # The turn may have finished during the write, before the park
            # watcher could take responsibility for its cleanup.
            if not _has_tree_turn_work(root):
                await cuts.remove(root)
            return False
    open_sessions.park(root.session_id, parked)
    return True


def _account(server: AppServer) -> AccountKey | None:
    account = server._client_account
    return None if account is None else account_key(account)


def _still_busy(session_id: str) -> RequestFailure:
    # As the store answers a session another holder has open. Every holder
    # here is a channel of this process, which the answer names.
    return RequestFailure(
        ProtocolErrorCode.CONFLICT,
        f"Session is already open: {session_id}",
        {
            "harnessCode": "session_busy",
            "details": {"session_id": session_id, "process_id": os.getpid()},
        },
    )


async def _settled(
    server: AppServer, open_sessions: OpenSessions, session_id: str
) -> ParkedSession | None:
    """The process's own resume of it, a stop or another attach in flight
    settles first: the session is then parked again, attached elsewhere
    (busy), or stopped (opened from the store). The waits share the deadline
    the process's own resume has, so a resume that overruns it fails busy.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _left_turns.RESUME_TIMEOUT_S
    try:
        async with asyncio.timeout_at(deadline):
            while True:
                if (
                    open_sessions.resuming(session_id)
                    and server._left_turn_session != session_id
                ):
                    await open_sessions.wait_resumed(session_id)
                    continue
                if (parked := open_sessions.parked(session_id)) is not None:
                    return parked
                if not open_sessions.settling(session_id):
                    return None
                await open_sessions.wait_stopped(session_id)
    except TimeoutError:
        raise _still_busy(session_id) from None


async def attach_parked(
    server: AppServer, open_sessions: OpenSessions, params: SessionResumeParams
) -> SessionReadResponse | None:
    """The parked session attached to ``server``; None when no closed channel
    left it running, or when it ran only for its loops and ``server`` declares
    other client tools: it is then closed, for the resume to open from its
    store. The session runs on as it is, its client tools and plugins as it
    opened with them until it closes: only the history page,
    ``interruptLeftTurn`` and the roots of the resume's ``agentConfig``
    apply. A client tool ``server`` did
    not declare fails as a tool error when called.
    """
    session_id = params.session_id
    while True:
        parked = await _settled(server, open_sessions, session_id)
        if parked is None or not isinstance(parked, ParkedChannel):
            return None
        holder = parked.server
        root = holder._root
        if root is None:
            return None
        # Checked while it is still parked: a refused attach must leave it so,
        # hence before an idle loop session is closed for other client tools.
        _check_channel(server, holder)
        if _declares_other_client_tools(server, holder) and await _closed_if_idle(
            open_sessions, session_id, parked
        ):
            continue
        await _check_attach(server, root, params)
        # Another attach, or the process's own resume, may have taken it
        # during the checks: look again.
        if open_sessions.parked(session_id) is parked and (
            not open_sessions.resuming(session_id)
            or server._left_turn_session == session_id
        ):
            open_sessions.take_parked(session_id)
            break
    try:
        await _let_go_of_own_session(server)
        await _take_over(server, holder, root, params)
    except BaseException:
        open_sessions.park(params.session_id, parked)
        raise
    watches_artifacts = server._unsubscribe_artifacts is not None
    server._stop_artifact_subscription()
    _swap_runtime(server, holder)
    holder._root = None
    try:
        response = await server._activate_lifecycle_backend(
            "session/resume", root, params.history_limit
        )
    except BaseException:
        await _rollback_attach_parked(
            server,
            holder,
            root,
            open_sessions,
            params.session_id,
            parked,
            watches_artifacts=watches_artifacts,
        )
        raise
    open_sessions.attached(params.session_id)
    if isinstance(server._session_backend_host, SessionBackendHostClientLoss):
        server._session_backend_host.mark_client_reconnected()
    if watches_artifacts:
        server._subscribe_artifacts()
    if isinstance(parked._loop_handoff, LoopHandoffProbe):
        await parked._loop_handoff.stop()
    try:
        if (host := holder._runtime.session_backend_host_if_ready()) is not None:
            await host.shutdown()
    except Exception:
        logger.warning("Could not shut down an unused session host", exc_info=True)
    return response


async def _rollback_attach_parked(
    server: AppServer,
    holder: AppServer,
    root: SessionBackend,
    open_sessions: OpenSessions,
    session_id: str,
    parked: ParkedSession,
    *,
    watches_artifacts: bool,
) -> None:
    backend_events = server._backend_event_task
    server._backend_event_task = None
    server._backend_event_backend = None
    if backend_events is not None:
        await cancel_tasks([backend_events], label="unattached session events")
    server._event_replay.discard_root(root.session_id)
    server._root = None
    _swap_runtime(server, holder)
    holder._root = root
    open_sessions.park(session_id, parked)
    if watches_artifacts:
        server._subscribe_artifacts()


async def _take_over(
    server: AppServer,
    holder: AppServer,
    root: SessionBackend,
    params: SessionResumeParams,
) -> None:
    await holder._held_requests_drained.wait()
    # Widen first: a failed widening must leave the turn running. A later
    # failure keeps the widening, in memory only, until the session closes.
    if isinstance(root, SessionBackendClientWidening):
        await root.widen_for_client(params.agent_config)
    if params.interrupt_left_turn:
        await interrupt_running_turn(root)
        # What the interrupt left open must be answerable here too.
        await server._validate_open_callback_capabilities("session/resume", root)


async def interrupt_running_turn(root: SessionBackend) -> None:
    """End the running turn, and wait a bounded time for it to settle, so the
    attach that follows shows it ended.
    """
    state = await root.read(
        SessionReadParams(session_id=root.session_id, history=None, turns=None)
    )
    status = state.state.session.status
    if not isinstance(status, RunningSessionStatus | BlockedSessionStatus):
        return
    try:
        result = await root.interrupt_turn(
            TurnInterruptParams(
                session_id=root.session_id, expected_turn_id=status.active_turn_id
            )
        )
    except SessionBackendError as exc:
        # The turn may have ended while the session attached; any other
        # failure fails the attach, which parks the session again.
        if exc.code not in {ProtocolErrorCode.STALE_TURN, ProtocolErrorCode.CONFLICT}:
            raise
        logger.info("The turn of session %s ended first", root.session_id)
        return
    if result.after_response is not None:
        result.after_response()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _INTERRUPT_SETTLE_S
    # Only the interrupted turn: a follow-up queued behind it may run on.
    while await _active_turn(root) == status.active_turn_id:
        if loop.time() >= deadline:
            logger.warning("The interrupted turn of %s did not settle", root.session_id)
            return
        await asyncio.sleep(_INTERRUPT_POLL_S)


async def _active_turn(root: SessionBackend) -> str | None:
    state = await root.read(
        SessionReadParams(session_id=root.session_id, history=None, turns=None)
    )
    status = state.state.session.status
    if isinstance(status, RunningSessionStatus | BlockedSessionStatus):
        return status.active_turn_id
    return None


def _check_channel(server: AppServer, holder: AppServer) -> None:
    if server._root is not None and not server._enforces_ownership():
        raise RequestFailure(
            ProtocolErrorCode.CONFLICT,
            "Resume a session that runs with no connection on a connection of its own",
        )
    _check_own_session_idle(server)
    if _account(holder) != _account(server):
        raise RequestFailure(
            ProtocolErrorCode.CONFLICT,
            "The session runs for another account than this connection's",
        )


def _check_own_session_idle(server: AppServer) -> None:
    """On the shared server, a connection takes a background session back
    over the session it holds only when that one is idle, with no request
    that starts or feeds a turn in flight on the channel: it is let go then.
    """
    own = server._root
    # Taking over shuts down the old host. A delete of this root still needs it.
    if own is not None and (
        _busy(own) or server.turn_requests_in_flight or server._deleting_attached_root()
    ):
        raise RequestFailure(
            ProtocolErrorCode.CONFLICT,
            f"Session {own.session_id}, which this connection holds, is busy: "
            "take the other session back once it is idle",
        )


def _busy(root: SessionBackend) -> bool:
    """A turn (its own or a subagent's), a compaction or turn-end actions."""
    return (
        _has_tree_turn_work(root)
        or _compacting(root)
        or _keeps_open_for_turn_end_actions(root)
    )


async def _let_go_of_own_session(server: AppServer) -> None:
    """Once the background session is taken for the attach: the connection's
    own session, checked idle again, since a turn may have started during
    the checks, then stopped as a resume that replaces it does, with no
    await in between. If the attach fails after that, the connection holds
    no session.
    """
    if server._root is None:
        return
    _check_own_session_idle(server)
    await server._let_go_of_root()


async def _check_attach(
    server: AppServer, root: SessionBackend, params: SessionResumeParams
) -> None:
    if not params.interrupt_left_turn:
        await server._validate_open_callback_capabilities("session/resume", root)


def _declares_other_client_tools(server: AppServer, holder: AppServer) -> bool:
    return _client_tools(holder._client_capabilities) != _client_tools(
        server._client_capabilities
    )


async def _closed_if_idle(
    open_sessions: OpenSessions, session_id: str, parked: ParkedChannel
) -> bool:
    """A session kept open only for its loops, between their turns, runs
    nothing another client declaration could break: closed, a resume opens it
    from its store as its own client declares.
    """
    if not _idle_for_loops(parked):
        return False
    await open_sessions.stop_parked(
        session_id,
        unless=lambda current: current is not parked or not _idle_for_loops(current),
    )
    return open_sessions.parked(session_id) is not parked


def _idle_for_loops(parked: ParkedSession) -> bool:
    root = parked.root()
    return (
        isinstance(parked, ParkedChannel)
        and parked.server_resumed
        and not _compacting(root)
        and not _has_tree_turn_work(root)
        and not _has_tree_active_work(root)
        and not _has_parked_work(root)
    )


def _swap_runtime(server: AppServer, other: AppServer) -> None:
    server._runtime, other._runtime = other._runtime, server._runtime
    server._runtime.link.server = server
    other._runtime.link.server = other


def _client_tools(
    capabilities: ClientCapabilities,
) -> tuple[list[str], list[str], list[str]]:
    return (
        sorted(capabilities.client_tools),
        sorted(plugin.model_dump_json() for plugin in capabilities.agent_plugins),
        sorted(tool.model_dump_json() for tool in capabilities.client_tool_definitions),
    )


__all__ = [
    "ParkedChannel",
    "attach_parked",
    "interrupt_running_turn",
    "park_running_session",
]
