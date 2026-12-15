"""``initialize`` resolves the client's folder on a thread, within a time
limit: a folder that hangs (a stuck network mount) neither holds the server's
stop, nor spoils a retry, nor piles up threads.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator, Mapping
import contextlib
from dataclasses import dataclass
import json
from pathlib import Path
import threading

import pytest

from vibe.app_server import server as server_module
from vibe.app_server._connection_protocol import (
    AgentPlugin,
    ClientCapabilities,
    ClientInfo,
    ClientToolDefinitionParams,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import (
    HarnessProcess,
    HarnessServer,
    create_harness_server,
)
from vibe.app_server._termination import InputEndingTransport
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import AppServerResponseError, ConnectionEnvironment
from vibe.app_server.transport import memory_transport_pair
from vibe.utils.session_environment import SessionEnvironment

_CLIENT = ClientInfo(name="vibe-cli", version="1")


@dataclass
class _Connection:
    client: AppServerClient
    server: HarnessServer
    input: InputEndingTransport
    serving: asyncio.Task[None]


@contextlib.asynccontextmanager
async def _connected(process_services: ProcessServices) -> AsyncIterator[_Connection]:
    """One client connection to its own server, whose input can be ended as a
    stopping server ends it.
    """
    client_transport, server_transport = memory_transport_pair()
    ending = InputEndingTransport(server_transport)
    server = await create_harness_server(
        ending,
        transport_kind="stdio",
        process=HarnessProcess(services=process_services),
    )
    serving = asyncio.create_task(server.serve())
    client = AppServerClient(client_transport)
    await client.start()
    try:
        yield _Connection(client, server, ending, serving)
    finally:
        await client.close()
        await asyncio.wait((serving,), timeout=10)
        if not serving.done():
            serving.cancel()
            await asyncio.wait((serving,))


class _HungFolders:
    """``SessionEnvironment.from_client`` blocks for any folder named
    ``hung*`` until released, like a stuck mount; other folders resolve.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.released = threading.Event()
        self.entered = threading.Event()
        self.left = threading.Event()
        build = SessionEnvironment.from_client

        def from_client(
            variables: Mapping[str, str], cwd: str | Path | None = None
        ) -> SessionEnvironment:
            if cwd is not None and Path(cwd).name.startswith("hung"):
                self.entered.set()
                try:
                    self.released.wait(30)
                finally:
                    self.left.set()
            return build(variables, cwd)

        monkeypatch.setattr(
            SessionEnvironment, "from_client", staticmethod(from_client)
        )


@pytest.fixture
def hung_folders(monkeypatch: pytest.MonkeyPatch) -> Iterator[_HungFolders]:
    hung = _HungFolders(monkeypatch)
    try:
        yield hung
    finally:
        hung.released.set()


def _environment(folder: Path) -> ConnectionEnvironment:
    return ConnectionEnvironment(vars={}, cwd=str(folder))


def _folder(tmp_path: Path, name: str) -> Path:
    folder = tmp_path / name
    folder.mkdir()
    return folder


def _declaring_a_client_tool(tmp_path: Path) -> ClientCapabilities:
    plugin = tmp_path / "browser"
    plugin.mkdir()
    (plugin / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "browser",
            "version": "1.0.0",
            "extensions": {"ai.mistral.vibe": {"schemaVersion": 1}},
        })
    )
    return ClientCapabilities(
        client_tools=["tools/call"],
        agent_plugins=[AgentPlugin(name="browser", root=str(plugin))],
        client_tool_definitions=[
            ClientToolDefinitionParams(
                namespace="browser",
                name="echo",
                description="Echo a value",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
            )
        ],
    )


@pytest.mark.asyncio
async def test_a_stop_while_the_client_folder_resolves_ends_the_connection_at_once(
    process_services: ProcessServices, tmp_path: Path, hung_folders: _HungFolders
) -> None:
    """*Prepare*: A client whose folder hangs, its ``initialize`` waiting.
    *Do*: End the connection's input, as a stopping server does.
    *Assert*: The connection ends at once, while the folder still hangs: the
      stop never waits for the resolve, nor for the process's exit deadline.
    """
    # Prepare
    hung = _folder(tmp_path, "hung-mount")
    async with _connected(process_services) as connection:
        initializing = asyncio.ensure_future(
            connection.client.initialize(_CLIENT, environment=_environment(hung))
        )
        try:
            await asyncio.to_thread(hung_folders.entered.wait, 5)

            # Do
            connection.input.end_input()

            # Assert
            async with asyncio.timeout(2):
                await connection.serving
            assert not hung_folders.left.is_set()
        finally:
            initializing.cancel()
            await asyncio.wait((initializing,))


@pytest.mark.asyncio
async def test_initialize_can_be_sent_again_after_a_folder_that_did_not_resolve(
    process_services: ProcessServices,
    tmp_path: Path,
    hung_folders: _HungFolders,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A client that declares a client tool, started in a folder
      that hangs; the server waits 0.2 s for it.
    *Do*: Initialize, then initialize again from a folder that resolves, with
      the same declaration.
    *Assert*: The first fails on the folder; the second succeeds, with the
      new folder: the failed one left no client tools behind.
    """
    # Prepare
    monkeypatch.setattr(server_module, "_CLIENT_FOLDER_TIMEOUT_SECONDS", 0.2)
    capabilities = _declaring_a_client_tool(tmp_path)
    hung = _folder(tmp_path, "hung-mount")
    healthy = _folder(tmp_path, "project")
    async with _connected(process_services) as connection:
        # Do
        with pytest.raises(AppServerResponseError, match="did not resolve within"):
            await connection.client.initialize(
                _CLIENT, capabilities, environment=_environment(hung)
            )
        await connection.client.initialize(
            _CLIENT, capabilities, environment=_environment(healthy)
        )

        # Assert
        environment = connection.server._server.connection_environment
        assert environment is not None
        assert environment.cwd == healthy.resolve()


@pytest.mark.asyncio
async def test_a_full_count_of_hung_folders_fails_a_new_client_at_once(
    process_services: ProcessServices,
    tmp_path: Path,
    hung_folders: _HungFolders,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Room for one folder resolve at a time; the server waits
      0.2 s for a folder.
    *Do*: A client whose folder hangs initializes and fails; a second client,
      whose folder resolves, initializes while the first folder still hangs;
      then the first folder is released.
    *Assert*: The second client fails at once on the full count, since the
      first thread still runs after its wait gave up; once that thread ends, a
      client connects again.
    """
    # Prepare
    monkeypatch.setattr(server_module, "_CLIENT_FOLDER_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(
        server_module, "_CLIENT_FOLDER_RESOLVERS", threading.BoundedSemaphore(1)
    )
    hung = _folder(tmp_path, "hung-mount")
    healthy = _folder(tmp_path, "project")

    # Do
    async with _connected(process_services) as first:
        with pytest.raises(AppServerResponseError, match="did not resolve within"):
            await first.client.initialize(_CLIENT, environment=_environment(hung))
    async with _connected(process_services) as second:
        with pytest.raises(AppServerResponseError, match="Too many client folders"):
            await second.client.initialize(_CLIENT, environment=_environment(healthy))
    hung_folders.released.set()
    await asyncio.to_thread(hung_folders.left.wait, 5)

    # Assert
    async with _connected(process_services) as third:
        async with asyncio.timeout(5):
            while True:
                try:
                    await third.client.initialize(
                        _CLIENT, environment=_environment(healthy)
                    )
                    break
                except AppServerResponseError as exc:
                    # The thread gives its slot back just after it leaves the
                    # resolve.
                    assert "Too many client folders" in str(exc)
                    await asyncio.sleep(0.02)
