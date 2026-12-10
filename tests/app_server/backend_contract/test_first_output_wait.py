"""``api_timeout`` is how long a model call waits for its first output, on both runtimes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
import tomllib

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    read_session,
    until_idle,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
)

pytestmark = pytest.mark.one_path


@pytest.fixture(params=["false", "true"], ids=["local", "target"])
def runtime(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", request.param)
    return request.param


@pytest.mark.asyncio
async def test_a_model_silent_past_api_timeout_fails_the_turn(
    runtime: str,
    tmp_path: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
) -> None:
    # Prepare
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["api_timeout"] = 0.5
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    # The model never sends its first output.
    target_model.mock(
        side_effect=lambda _request: backend_contract_gated_mistral_response(
            "late", started=asyncio.Event(), release=asyncio.Event()
        )
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id

        # Do
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text="hi")]
            ),
        )
        await until_idle(client, session_id)

        # Assert
        latest = (await read_session(client, session_id)).state.latest_turn
    finally:
        await client.close()
    assert latest is not None
    assert latest.status.value == "failed"
    assert latest.error is not None
    assert latest.error.message == "The model produced no output within 0.5 seconds"
