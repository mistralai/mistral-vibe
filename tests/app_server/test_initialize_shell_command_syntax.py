from __future__ import annotations

import pytest

from vibe.app_server import server as server_module
from vibe.app_server._connection_protocol import InitializeResponse
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import ClientCapabilities, ClientInfo
from vibe.app_server.transport import memory_transport_pair


@pytest.mark.asyncio
@pytest.mark.parametrize(("posix", "syntax"), [(True, "posix"), (False, "cmd")])
async def test_initialize_names_the_quoting_syntax_of_the_shell_command_shell(
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    posix: bool,
    syntax: str,
) -> None:
    monkeypatch.setattr(server_module, "uses_posix_shell", lambda: posix)
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        response = await client.initialize(
            ClientInfo(name="vibe-rs", version="1"), ClientCapabilities()
        )

        assert response.shell_command_syntax == syntax
    finally:
        await client.close()


def test_an_older_server_initialize_without_the_shell_syntax_still_parses() -> None:
    response = InitializeResponse.model_validate({
        "serverInfo": {"name": "vibe-app-server", "version": "3.1.0"}
    })

    assert response.shell_command_syntax is None
