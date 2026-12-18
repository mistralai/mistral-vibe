from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx

from tests.app_server.backend_contract.conftest import connect_backend_contract_host
from vibe.app_server import _pull_request_cache as cache_module
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.protocol import (
    ArtifactCreatedParams,
    ClientCapabilities,
    SessionOptions,
)
from vibe.app_server.session import AppServerSession
from vibe.core.git.forge_sync import ForgeSyncError

pytestmark = [pytest.mark.both_paths, pytest.mark.asyncio]

_URL = "https://github.com/mistralai/vibe/pull/5"
_COMMAND = f"gh() {{ echo {_URL}; }}; gh pr create --fill"


def _run_typescript(
    respond: Callable[..., httpx.Response], call: str
) -> httpx.Response:
    return respond(
        "",
        tool_calls=[
            {
                "id": "call_1",
                "index": 0,
                "function": {
                    "name": "run_typescript",
                    "arguments": json.dumps({
                        "code": f"async function main() {{ return {call}; }}"
                    }),
                },
            }
        ],
    )


@dataclass
class _Created:
    params: list[ArtifactCreatedParams] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)


@pytest.fixture(autouse=True)
def _no_provider_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise ForgeSyncError("no provider read in tests")

    monkeypatch.setattr(cache_module, "find_cli_binary", lambda name: name)
    monkeypatch.setattr(cache_module, "read_github_checks", fail)
    monkeypatch.setattr(cache_module, "read_github_pull_requests", fail)


@pytest_asyncio.fixture
async def opened(
    started_by: str,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
    opened_backends: list[Any],
) -> AsyncIterator[tuple[AppServerSession, _Created]]:
    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content).get("messages", [])
        if any(message.get("role") == "tool" for message in messages):
            return backend_contract_mistral_response("Done.")
        if started_by == "subagent" and "Start it for me" not in json.dumps(messages):
            return _run_typescript(
                backend_contract_mistral_response,
                "tools.agents.spawn({name: 'helper', instructions: 'Do as asked.', "
                "message: 'Start it for me'})",
            )
        return _run_typescript(
            backend_contract_mistral_response,
            f"tools.process.start({{command: {json.dumps(_COMMAND)}}})",
        )

    backend_contract_mistral_api.mock(side_effect=respond)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    created = _Created()
    dispatch = connection.client._dispatch

    async def record(message: dict[str, Any]) -> None:
        if message.get("method") == "artifacts/created":
            created.params.append(
                ArtifactCreatedParams.model_validate(message["params"])
            )
            created.changed.set()
        await dispatch(message)

    connection.client._dispatch = record  # type: ignore[method-assign]
    session = await connection.host.open_session()
    try:
        yield session, created
    finally:
        await session.close()
        await connection.host.close()


@pytest.mark.parametrize("started_by", ["agent", "subagent"])
async def test_a_pr_a_background_command_opens_is_the_sessions(
    opened: tuple[AppServerSession, _Created],
) -> None:
    session, created = opened

    _ = [event async for event in session.act("open the PR in the background")]
    async with asyncio.timeout(15):
        while not created.params:
            await created.changed.wait()
            created.changed.clear()

    assert [
        (params.artifact.external_url, params.session_id) for params in created.params
    ] == [(_URL, session.session_id)]
