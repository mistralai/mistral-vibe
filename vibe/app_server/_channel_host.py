"""The channels of a process that serves many clients, whatever carries them.

A ``ChannelHost`` builds the server of each channel on the process's
``ProcessServices``, and the process's own channels (left turns, scheduled
loops, session-to-session requests). ``serve_multiplexed`` gives it the
channels of one stdio stream; ``serve`` takes a channel from any other
``JsonRpcTransport``. Both serve a channel through ``multiplex.serve_channel``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import logging
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self

from vibe.app_server._connection_protocol import InitializeParams, TransportKind
from vibe.app_server._left_turns import (
    LeftKind,
    LeftTurnAction,
    list_on_own_channel,
    request_on_own_channel,
    resume_on_own_channel,
)
from vibe.app_server._runtime import (
    HarnessProcess,
    HarnessServer,
    create_harness_server,
)
from vibe.app_server._scheduled_loop_registry import (
    LoopWakeResult,
    close_background_services_first,
    fire_loop_on_own_channel,
)
from vibe.app_server.multiplex import serve_channel
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.git.repo import prewarm_git_python
from vibe.core.trusted_folders import trusted_folders_manager

if TYPE_CHECKING:
    from vibe.app_server._process_services import ProcessServices
    from vibe.app_server.multiplex import ChannelOpen, ChannelServer
    from vibe.app_server.transport import JsonRpcTransport

logger = logging.getLogger(__name__)

# How long serving waits for GitPython's first import (``git version``).
_GIT_IMPORT_WAIT_SECONDS = 5.0


class ChannelHost:
    """What a process serves its channels with: one per process, open for as
    long as it serves.

    While open, it answers the other app-server processes. Closing it ends
    serving: it stops answering them, then stops the background resumes and
    loop wakes, then the parked sessions, all held by ``ProcessServices``.
    """

    def __init__(
        self,
        services: ProcessServices,
        *,
        additional_builtin_plugin_roots: Sequence[Path],
        transport_kind: TransportKind = "stdio",
        park_on_client_loss: bool = True,
    ) -> None:
        """``transport_kind``: what carries the clients' channels, the
        multiplexed stdio stream or the shared server's local socket.
        ``park_on_client_loss``: whether a session still running when the
        client channel of :meth:`serve` closes keeps running, parked, rather
        than stop as ``session/stop`` would. Under the ownership rule it is
        where each connection's keep-running switch starts, which its client
        sets with ``session/clientLoss/update``. The process's own channels
        always park theirs.
        """
        self._services = services
        self._additional_builtin_plugin_roots = additional_builtin_plugin_roots
        self._transport_kind: TransportKind = transport_kind
        self._park_on_client_loss = park_on_client_loss

    async def __aenter__(self) -> Self:
        # Before any channel: GitPython's first import writes the process
        # environment, which no command a session starts may inherit. A git
        # that hangs delays serving by the warm-up's wait at most, and never
        # the exit; until it ends, commands inherit GitPython's
        # ``GIT_PYTHON_GIT_EXECUTABLE``, which names the git it pins anyway.
        async with asyncio.TaskGroup() as group:
            group.create_task(prewarm_git_python(_GIT_IMPORT_WAIT_SECONDS))
            group.create_task(self._start_peers())
        return self

    async def _start_peers(self) -> None:
        try:
            await self._services.turns_in_flight_peers.start()
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling() == 0:
                # Cancelled from inside the start, not by whoever serves: the
                # task group ends the start silently, so say so here.
                logger.error("Could not answer other app-server processes: cancelled")
            raise
        except Exception:
            # The other processes then miss this one's turns: say so loudly.
            logger.error("Could not answer other app-server processes", exc_info=True)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        services = self._services
        # Before the sessions it reads stop.
        await services.turns_in_flight_peers.close()
        await close_background_services_first(
            services.left_turns,
            services.scheduled_loops,
            services.open_sessions,
            slots=services.resume_slots,
        )

    async def serve(
        self,
        channel: JsonRpcTransport,
        *,
        channel_id: str,
        client_pid: int | None = None,
    ) -> str | None:
        """Serve one client's channel until it ends, then close it. Its logs
        carry ``channel_id``; ``client_pid`` is the client's process, when the
        transport tells it. Returns the redacted message of the failure that
        ended it, if any. Run it as the channel's own task: it sets the
        channel's log tags for the rest of that task.
        """

        async def create_client_channel(
            channel: JsonRpcTransport, options: ChannelOpen | None
        ) -> ChannelServer:
            return await self.create_channel(
                channel,
                options,
                park_on_close=self._park_on_client_loss,
                client_pid=client_pid,
            )

        return await serve_channel(
            create_client_channel, channel, channel_id=channel_id
        )

    async def create_channel(
        self,
        channel: JsonRpcTransport,
        options: ChannelOpen | None,
        left_turn_session: str | None = None,
        *,
        park_on_close: bool = True,
        client_pid: int | None = None,
    ) -> ChannelServer:
        """The server of one channel: a ``vibe run-server`` run when
        ``options`` name one, else a client's or the process's own.
        ``park_on_close``: whether a session still running when the channel
        closes keeps running, parked.
        """
        services = self._services
        if options is not None:
            from vibe.app_server._run_channel import RunChannelServer

            return RunChannelServer(
                channel,
                options,
                services=services,
                additional_builtin_plugin_roots=self._additional_builtin_plugin_roots,
            )
        harness_files = HarnessFilesManager(
            sources=("user", "project"),
            trust_store=trusted_folders_manager.for_session(),
        )
        process = HarnessProcess(
            harness_files,
            services=services,
            additional_builtin_plugin_roots=self._additional_builtin_plugin_roots,
        )
        return await create_harness_server(
            channel,
            transport_kind=self._transport_kind,
            process=process,
            open_sessions=services.open_sessions,
            left_turns=services.left_turns,
            scheduled_loops=services.scheduled_loops,
            # The shared server resumes no left turn, its own or another
            # process's: no connection lends it a channel. The only turns it
            # runs with no holder are its background sessions'.
            open_left_turn_channel=None
            if services.open_sessions.enforces_ownership
            else self._open_left_turn_channel,
            open_loop_channel=self._open_loop_session_channel,
            list_on_own_channel=self._list_left_on_own_channel,
            request_on_own_channel=self._request_on_own_session_channel,
            left_turn_session=left_turn_session,
            warm_connectors=True,
            park_on_close=park_on_close,
            client_pid=client_pid,
        )

    async def _create_own_channel(
        self, channel: JsonRpcTransport, session_id: str
    ) -> HarnessServer:
        server = await self.create_channel(channel, None, session_id)
        assert isinstance(server, HarnessServer)
        return server

    async def _serve_own_channel(
        self, channel: JsonRpcTransport, session_id: str
    ) -> None:
        server = await self._create_own_channel(channel, session_id)
        await server.serve()

    async def _serve_listing_channel(self, channel: JsonRpcTransport) -> None:
        server = await self.create_channel(channel, None)
        await server.serve()

    async def _list_left_on_own_channel(
        self, params: InitializeParams, kind: LeftKind
    ) -> list[str]:
        return await list_on_own_channel(self._serve_listing_channel, params, kind)

    async def _open_left_turn_channel(
        self, params: InitializeParams, session_id: str, left_turn: LeftTurnAction
    ) -> None:
        await resume_on_own_channel(
            self._serve_own_channel, params, session_id, left_turn
        )

    async def _open_loop_session_channel(
        self,
        params: InitializeParams,
        session_id: str,
        *,
        interrupt_left_turn: bool = False,
    ) -> LoopWakeResult:
        return await fire_loop_on_own_channel(
            self._create_own_channel,
            params,
            session_id,
            interrupt_left_turn=interrupt_left_turn,
        )

    async def _request_on_own_session_channel(
        self,
        params: InitializeParams,
        session_id: str,
        method: str,
        request_params: dict[str, Any],
    ) -> dict[str, Any]:
        return await request_on_own_channel(
            self._serve_own_channel, params, session_id, method, request_params
        )


__all__ = ["ChannelHost"]
