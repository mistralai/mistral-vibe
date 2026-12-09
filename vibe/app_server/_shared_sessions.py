"""The sessions open in the shared app server, as hello ``status`` and
``stop`` report them (``_shared_hello``): each session a channel holds, then
each one parked with no channel.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import TYPE_CHECKING, Final, Protocol

from vibe.app_server._served_session_peers import live_peer_status
from vibe.app_server._shared_hello import SharedSession
from vibe.app_server._turns_in_flight import (
    OpenRoot,
    facts_of_read,
    held_turn_state,
    open_roots,
)
from vibe.app_server.protocol import PeerSessionStatus, SessionReadParams
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from vibe.app_server._open_sessions import OwnedChannel, ParkedSession
    from vibe.app_server._session_backend_port import SessionBackend
    from vibe.app_server.models import PublicSessionState

# How long a session's read may take. The reads run at once, so ``status``
# and ``stop`` answer within about this, after the access checks, even when a
# session does not answer (the bound the protocol reference gives clients).
_READ_S: Final = 2.0


class OpenRoots(Protocol):
    """Where the sessions open in the process are: ``OpenSessions``."""

    def channels(self) -> tuple[OwnedChannel, ...]: ...

    def parked_sessions(self) -> Mapping[str, ParkedSession]: ...


async def read_open_sessions(sessions: OpenRoots) -> list[SharedSession]:
    found: dict[str, OpenRoot] = {}
    for open_root in open_roots(sessions.channels(), sessions.parked_sessions()):
        found.setdefault(open_root.session_id, open_root)
    return list(
        await asyncio.gather(
            *(_read(each.root, each.holder == "client") for each in found.values())
        )
    )


async def _read(root: SessionBackend, held: bool) -> SharedSession:
    try:
        async with asyncio.timeout(_READ_S):
            read = await root.read(
                SessionReadParams(session_id=root.session_id, history=None, turns=None)
            )
    except Exception:
        logger.warning("Could not read session %s", root.session_id, exc_info=True)
        # Unread is not idle: a stop without force must not end it unasked.
        return SharedSession(
            id=root.session_id, title=None, cwd=None, state="working", held=held
        )
    session = read.state.session
    return SharedSession(
        id=session.id,
        title=session.title or session.preview or None,
        cwd=session.cwd,
        state=_state(root, read.state),
        held=held,
    )


def _state(root: SessionBackend, state: PublicSessionState) -> PeerSessionStatus:
    """As the session tools list it, except that a session whose turn is not
    over is busy whatever its listed status, so a stop without force must not
    end it: as ``session/turnsInFlight/read`` tells its turn
    (``held_turn_state``), with ``working`` for a turn that runs.
    """
    match held_turn_state(facts_of_read(root, state)):
        case "waiting_for_user":
            return "waiting_for_user"
        case "running" | "subagent_running":
            return "working"
        case None:
            return live_peer_status(state)


__all__ = ["OpenRoots", "read_open_sessions"]
