from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.models import PublicMessageEntry
from vibe.app_server.protocol import (
    ClientCapabilities,
    SessionForkParams,
    SessionForkResponse,
    SessionOptions,
)
from vibe.app_server.session import AppServerSession
from vibe.core.types import SessionMetadata

PR_KEY = "github.com/mistralai/vibe/pull/123"


async def _dismiss_a_pull_request(
    session: AppServerSession,
    backend: Any,
    mistral_api: respx.Route,
    mistral_response: Callable[[str], httpx.Response],
) -> None:
    mistral_api.mock(return_value=mistral_response("stored"))
    _ = [
        event
        async for event in session.act(
            "persist the session", client_message_id="user-1"
        )
    ]
    [artifact] = await backend._artifact_service.on_shell_effect(
        "gh pr create --title 'Fix login'", f"https://{PR_KEY}\n", "", "completed"
    )
    await backend._artifact_service.dismiss(
        artifact.id,
        had_auto_fix=False,
        had_archive_on_merge=False,
        had_auto_merge=False,
    )


def _dismissed_keys(backend: Any) -> list[tuple[str, str]]:
    return [
        (artifact.session_id, artifact.external_key)
        for artifact in backend._artifact_service.list_dismissed()
    ]


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_clear_history_keeps_the_pull_request_dismissed(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    opened_backends: list[Any],
) -> None:
    await _dismiss_a_pull_request(
        backend_contract_persistent_session,
        opened_backends[0],
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )

    await backend_contract_persistent_session.clear_history()

    replacement = opened_backends[-1]
    assert replacement.session_id != opened_backends[0].session_id
    assert _dismissed_keys(replacement) == [(replacement.session_id, PR_KEY)]


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_a_fork_keeps_the_pull_request_dismissed(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    opened_backends: list[Any],
) -> None:
    await _dismiss_a_pull_request(
        backend_contract_persistent_session,
        opened_backends[0],
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )

    await backend_contract_persistent_session.resources.sessions.fork()

    fork = opened_backends[-1]
    assert fork.session_id != opened_backends[0].session_id
    assert _dismissed_keys(fork) == [(fork.session_id, PR_KEY)]


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_a_rewind_into_a_new_session_keeps_the_pull_request_dismissed(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    opened_backends: list[Any],
) -> None:
    await _dismiss_a_pull_request(
        backend_contract_persistent_session,
        opened_backends[0],
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    _ = [
        event
        async for event in backend_contract_persistent_session.act(
            "rewind here", client_message_id="user-2"
        )
    ]
    [prompt] = [
        entry.id
        for entry in backend_contract_persistent_session.history
        if isinstance(entry, PublicMessageEntry) and entry.text == "rewind here"
    ]

    await backend_contract_persistent_session.resources.sessions.rewind(
        prompt, restore_files=False, inplace=False
    )

    rewound = opened_backends[-1]
    assert rewound.session_id != opened_backends[0].session_id
    assert _dismissed_keys(rewound) == [(rewound.session_id, PR_KEY)]


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_a_fork_of_a_closed_session_keeps_the_pull_request_dismissed(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    backend_contract_persistent_session: AppServerSession,
    opened_backends: list[Any],
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    source_id = backend_contract_persistent_session.session_id
    await _dismiss_a_pull_request(
        backend_contract_persistent_session,
        opened_backends[0],
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    await backend_contract_persistent_session.close()
    await backend_contract_persistent_connection.host.close()

    forking = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        fork = SessionForkResponse.model_validate(
            await forking.client.request(
                "session/fork", SessionForkParams(source_session_id=source_id)
            )
        )
    finally:
        await forking.host.close()
    fork_id = fork.state.session.id
    saved = SessionMetadata.model_validate_json(
        (tmp_path / "sessions" / "unified" / fork_id / "meta.json").read_text()
    )

    assert [
        (artifact.session_id, artifact.external_key)
        for artifact in saved.dismissed_artifacts
    ] == [(fork_id, PR_KEY)]
