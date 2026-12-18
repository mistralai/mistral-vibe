"""A fork of a closed target Session takes its source's folder from the target runtime."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import until_idle
from vibe.app_server import _unified_harness_backend_adapter
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    SessionForkParams,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
)
from vibe.app_server.transport import memory_transport_pair

pytestmark = pytest.mark.one_path

_ACCOUNT = {"organizationId": "org-1", "workspaceId": "ws-1", "userId": "u-1"}


@pytest.fixture(autouse=True)
def _opted_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")


@asynccontextmanager
async def _desktop(process_services: ProcessServices) -> AsyncIterator[AppServerClient]:
    """A Desktop connection signed in to one account, of a new app server."""
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    try:
        await client.start()
        await client.request(
            "initialize",
            {
                "clientInfo": {
                    "name": "desktop",
                    "version": "1",
                    "entrypoint": "desktop",
                },
                "capabilities": {},
                "account": _ACCOUNT,
            },
        )
        await client.notify("initialized")
        yield client
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("backend_contract_persistent_config")
async def test_a_fork_of_a_closed_session_checks_its_options_in_the_source_s_folder(
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session Desktop started in a folder, closed after a
        Turn, with the options it opened with saved.
    *Do*: Fork it from a new app server, naming nothing.
    *Assert*: The fork checks those options in the source's folder, which only
        the target runtime's host knows.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    async with _desktop(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        source_id = started.state.session.id
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=source_id, message=[TextContentBlock(text="hi")]
            ),
        )
        await until_idle(client, source_id)
        # As a local Session saves them; a target Session saves none yet.
        (
            tmp_path / "sessions" / "unified" / source_id / "open_options.json"
        ).write_text(
            json.dumps({
                "owner": {"entrypoint": "desktop", "account": _ACCOUNT},
                "options": {"trust_workspace": False},
                "cwd": str(workspace.resolve()),
            })
        )
    checked: list[Path | None] = []
    admissible = _unified_harness_backend_adapter.admissible_open_options

    def checking(options: Any, cwd: Path | None, *args: Any, **kwargs: Any) -> Any:
        checked.append(cwd)
        return admissible(options, cwd, *args, **kwargs)

    monkeypatch.setattr(
        _unified_harness_backend_adapter, "admissible_open_options", checking
    )

    # Do
    async with _desktop(process_services) as client:
        await client.request(
            "session/fork", SessionForkParams(source_session_id=source_id)
        )

    # Assert
    assert checked == [workspace.resolve()]
