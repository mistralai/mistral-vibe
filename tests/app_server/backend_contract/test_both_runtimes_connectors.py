"""What the model is told about connectors that cannot be used, on both runtimes."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    stop_session,
    until_idle,
    wait_for_background_integrations,
)
from tests.constants import CONNECTORS_BOOTSTRAP_PATH, MISTRAL_BASE_URL
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    SessionOptions,
    SessionResumeParams,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
)

pytestmark = [
    pytest.mark.one_path,
    pytest.mark.usefixtures(
        "backend_contract_persistent_config", "model", "connectors_enabled"
    ),
]

_OPT_IN = "VIBE_EXPERIMENTAL_TARGET_RUNTIME"


def _connector(
    connector_id: str, *, ready: bool = True, auth_action: str = "none"
) -> dict[str, object]:
    return {
        "id": connector_id,
        "name": connector_id,
        "protocol": "mcp",
        "status": {"is_ready": ready},
        **({"auth_action": {"type": auth_action}} if auth_action != "none" else {}),
        "tools": [
            {
                "name": "search",
                "description": f"search through {connector_id}",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ],
    }


@pytest.fixture
def model(
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
) -> None:
    target_model.mock(
        side_effect=lambda _request: backend_contract_mistral_response("Done")
    )


@pytest.fixture(autouse=True)
def catalog(respx_mock: respx.MockRouter, target_model: respx.Route) -> None:
    connectors = [
        _connector("ready-one"),
        *(
            _connector(f"signed-out-{n}", ready=False, auth_action="oauth")
            for n in range(3)
        ),
        *(_connector(f"unavailable-{n}", ready=False) for n in range(2)),
    ]
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": connectors})
    )


@pytest.fixture
def cwd(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    return project


@asynccontextmanager
async def _client(process_services: ProcessServices) -> AsyncIterator[AppServerClient]:
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


async def _run_turn(client: AppServerClient, session_id: str, text: str) -> None:
    await client.request(
        "turn/start",
        TurnStartParams(session_id=session_id, message=[TextContentBlock(text=text)]),
    )
    await until_idle(client, session_id)


async def _started(client: AppServerClient, cwd: Path) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start", SessionStartParams(agent_config=AgentConfig(cwd=str(cwd)))
        )
    )
    return started.state.session.id


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_connectors_that_cannot_be_used_add_nothing_to_the_conversation(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    target_model: respx.Route,
    tmp_path: Path,
    cwd: Path,
    target: bool,
) -> None:
    """*Prepare*: A catalog of one connected connector, three not signed in and two
        unavailable.
    *Do*: Start a Session and run a Turn, then resume it twice and run a Turn each time.
    *Assert*: No model request and nothing the Session saved mentions a connector that
        cannot be used, on either runtime, and the connected one is still offered.
    """
    # Prepare
    if target:
        monkeypatch.setenv(_OPT_IN, "true")
    async with _client(process_services) as client:
        warm = await _started(client, cwd)
        await wait_for_background_integrations()
        await stop_session(client, warm)

    # Do
    async with _client(process_services) as client:
        session_id = await _started(client, cwd)
        await wait_for_background_integrations()
        await _run_turn(client, session_id, "first")
        await stop_session(client, session_id)
    for text in ("second", "third"):
        async with _client(process_services) as client:
            await client.request(
                "session/resume", SessionResumeParams(session_id=session_id)
            )
            await wait_for_background_integrations()
            await _run_turn(client, session_id, text)
            await stop_session(client, session_id)

    # Assert
    requests = [call.request.content.decode() for call in target_model.calls]
    assert len(requests) == 3
    for request in requests:
        assert "signed-out" not in request
        assert "unavailable-" not in request
        assert "ready_one" in request
    saved = "\n".join(
        file.read_text(encoding="utf-8", errors="replace")
        for file in (tmp_path / "sessions" / "unified" / session_id).rglob("*")
        if file.is_file()
    )
    assert "signed-out" not in saved
    assert "unavailable-" not in saved
