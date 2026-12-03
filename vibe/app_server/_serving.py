"""Serving a process's channels, once its services exist.

Its own module, imported whole before the app server freezes its startup heap
(see ``stdio._serve``), so that everything serving imports is frozen.
"""

from __future__ import annotations

from collections.abc import Sequence
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vibe.app_server._connection_protocol import InitializeParams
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
from vibe.app_server.multiplex import serve_multiplexed
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.trusted_folders import trusted_folders_manager

if TYPE_CHECKING:
    from vibe.app_server._agent_socket import AgentSocketMount
    from vibe.app_server._process_services import ProcessServices
    from vibe.app_server.multiplex import ChannelOpen, ChannelServer
    from vibe.app_server.transport import JsonRpcTransport

logger = logging.getLogger(__name__)


async def serve_with(
    transport: JsonRpcTransport,
    services: ProcessServices,
    *,
    multiplex: bool,
    additional_builtin_plugin_roots: Sequence[Path],
    agent_socket: AgentSocketMount | None,
) -> None:
    if multiplex:

        async def create_channel(
            channel: JsonRpcTransport,
            options: ChannelOpen | None,
            left_turn_session: str | None = None,
        ) -> ChannelServer:
            if options is not None:
                from vibe.app_server._run_channel import RunChannelServer

                return RunChannelServer(
                    channel,
                    options,
                    services=services,
                    additional_builtin_plugin_roots=additional_builtin_plugin_roots,
                )
            harness_files = HarnessFilesManager(
                sources=("user", "project"),
                trust_store=trusted_folders_manager.for_session(),
            )
            process = HarnessProcess(
                harness_files,
                services=services,
                additional_builtin_plugin_roots=additional_builtin_plugin_roots,
            )
            return await create_harness_server(
                channel,
                transport_kind="stdio",
                process=process,
                open_sessions=services.open_sessions,
                left_turns=services.left_turns,
                scheduled_loops=services.scheduled_loops,
                open_left_turn_channel=open_left_turn_channel,
                open_loop_channel=open_loop_session_channel,
                list_on_own_channel=list_left_on_own_channel,
                request_on_own_channel=request_on_own_session_channel,
                left_turn_session=left_turn_session,
                warm_connectors=True,
            )

        async def create_own_channel(
            channel: JsonRpcTransport, session_id: str
        ) -> HarnessServer:
            server = await create_channel(channel, None, session_id)
            assert isinstance(server, HarnessServer)
            return server

        async def serve_own_channel(channel: JsonRpcTransport, session_id: str) -> None:
            server = await create_own_channel(channel, session_id)
            await server.serve()

        async def serve_listing_channel(channel: JsonRpcTransport) -> None:
            server = await create_channel(channel, None)
            await server.serve()

        async def list_left_on_own_channel(
            params: InitializeParams, kind: LeftKind
        ) -> list[str]:
            return await list_on_own_channel(serve_listing_channel, params, kind)

        async def open_left_turn_channel(
            params: InitializeParams, session_id: str, left_turn: LeftTurnAction
        ) -> None:
            await resume_on_own_channel(
                serve_own_channel, params, session_id, left_turn
            )

        async def open_loop_session_channel(
            params: InitializeParams,
            session_id: str,
            *,
            interrupt_left_turn: bool = False,
        ) -> LoopWakeResult:
            return await fire_loop_on_own_channel(
                create_own_channel,
                params,
                session_id,
                interrupt_left_turn=interrupt_left_turn,
            )

        async def request_on_own_session_channel(
            params: InitializeParams,
            session_id: str,
            method: str,
            request_params: dict[str, Any],
        ) -> dict[str, Any]:
            return await request_on_own_channel(
                serve_own_channel, params, session_id, method, request_params
            )

        peers = services.turns_in_flight_peers
        try:
            await peers.start()
        except Exception:
            # The other processes then miss this one's turns: say so loudly.
            logger.error("Could not answer other app-server processes", exc_info=True)
        try:
            await serve_multiplexed(transport, create_channel)
        finally:
            # Before the sessions it reads stop.
            await peers.close()
            await close_background_services_first(
                services.left_turns,
                services.scheduled_loops,
                services.open_sessions,
                slots=services.resume_slots,
            )
        return
    if agent_socket is None:
        process = HarnessProcess(
            services=services,
            additional_builtin_plugin_roots=additional_builtin_plugin_roots,
        )
        harness = await create_harness_server(
            transport, transport_kind="stdio", process=process, warm_connectors=True
        )
    else:
        harness = await create_harness_server(
            transport,
            transport_kind="stdio",
            process=HarnessProcess(
                services=services,
                additional_builtin_plugin_roots=additional_builtin_plugin_roots,
                agent_socket=agent_socket,
            ),
        )
    await harness.serve()
