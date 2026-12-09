"""Serving a process's channels, once its services exist.

Its own module, imported whole before the app server freezes its startup heap
(see ``stdio._serve``), so that everything serving imports is frozen.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from vibe.app_server._channel_host import ChannelHost
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.multiplex import serve_multiplexed

if TYPE_CHECKING:
    from vibe.app_server._agent_socket import AgentSocketMount
    from vibe.app_server._process_services import ProcessServices
    from vibe.app_server.transport import JsonRpcTransport


async def serve_with(
    transport: JsonRpcTransport,
    services: ProcessServices,
    *,
    multiplex: bool,
    additional_builtin_plugin_roots: Sequence[Path],
    agent_socket: AgentSocketMount | None,
) -> None:
    if multiplex:
        async with ChannelHost(
            services, additional_builtin_plugin_roots=additional_builtin_plugin_roots
        ) as host:
            await serve_multiplexed(transport, host.create_channel)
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
