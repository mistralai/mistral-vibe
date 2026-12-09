"""Listing, resuming and continuing Sessions of both runtimes after a restart.

Each Session is saved by its own app server, and each check runs in a new one,
as a new Vibe process would.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
import json
from pathlib import Path
from typing import Any

import httpx
from mistralai.vibe.harness.app_server.session.models import Session as CatalogSession
import pytest
import respx

from mistralai_vibe_local_harness.vibe import (
    HarnessSessionNotFoundError,
    UnifiedHarnessSessionBackendHost,
)
from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    read_session,
    refused,
    stop_session,
    until_idle,
)
from vibe.app_server._model import ProtocolModel
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime_host_port import sessions_dir
from vibe.app_server._target_runtime import TargetRuntimeHost
from vibe.app_server._target_session_store import TargetSessionStore
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    ProtocolErrorCode,
    SessionArchiveParams,
    SessionArchiveResponse,
    SessionContinueParams,
    SessionContinueResponse,
    SessionListParams,
    SessionListResponse,
    SessionOptions,
    SessionReadParams,
    SessionRelocateParams,
    SessionRelocateResponse,
    SessionResumeParams,
    SessionResumeResponse,
    SessionStartParams,
    SessionStartResponse,
    SessionTitleUpdateParams,
    TurnStartParams,
)
from vibe.core.trusted_folders import trusted_folders_manager

pytestmark = [
    pytest.mark.one_path,
    pytest.mark.usefixtures("backend_contract_persistent_config", "model"),
]

_OPT_IN = "VIBE_EXPERIMENTAL_TARGET_RUNTIME"


@pytest.fixture
def model(
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
) -> None:
    target_model.mock(
        side_effect=lambda _request: backend_contract_mistral_response("Done")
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


async def _saved(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    *,
    target: bool,
    terminal_key: str | None = None,
) -> str:
    """A Session one app server saved on the local or the target runtime."""
    if target:
        monkeypatch.setenv(_OPT_IN, "true")
    async with _client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(cwd), terminal_key=terminal_key)
                ),
            )
        )
        session_id = started.state.session.id
        await _run_turn(client, session_id, "persist me")
        await stop_session(client, session_id)
    monkeypatch.delenv(_OPT_IN, raising=False)
    return session_id


async def _started(
    client: AppServerClient, cwd: Path, title: str
) -> SessionStartResponse:
    return SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(cwd)), title=title),
        )
    )


async def _listing(client: AppServerClient, **params: object) -> SessionListResponse:
    return SessionListResponse.model_validate(
        await client.request("session/list", SessionListParams.model_validate(params))
    )


async def _listed(client: AppServerClient, **params: object) -> list[str]:
    return [session.id for session in (await _listing(client, **params)).items]


async def _continued(
    client: AppServerClient, cwd: Path, *, terminal_key: str | None = None
) -> str:
    continued = SessionContinueResponse.model_validate(
        await client.request(
            "session/continue",
            SessionContinueParams(
                agent_config=AgentConfig(cwd=str(cwd), terminal_key=terminal_key)
            ),
        )
    )
    return continued.state.session.id


async def _resumed(client: AppServerClient, session_id: str) -> SessionResumeResponse:
    return SessionResumeResponse.model_validate(
        await client.request(
            "session/resume", SessionResumeParams(session_id=session_id)
        )
    )


async def _archive(
    client: AppServerClient, session_id: str, archived: bool = True
) -> SessionArchiveResponse:
    return SessionArchiveResponse.model_validate(
        await client.request(
            "session/archive",
            SessionArchiveParams(session_id=session_id, archived=archived),
        )
    )


async def _texts(client: AppServerClient, session_id: str) -> list[str]:
    read = await read_session(client, session_id)
    return [
        block.text
        for entry in read.state.history or []
        for block in getattr(entry, "content", None) or []
        if isinstance(block, TextContentBlock)
    ]


def _meta(tmp_path: Path, session_id: str) -> dict[str, Any]:
    return json.loads(
        (tmp_path / "sessions" / "unified" / session_id / "meta.json").read_text()
    )


async def _target_catalog(tmp_path: Path) -> list[CatalogSession]:
    """The target runtime's own catalog, archived Sessions too."""
    root = str(tmp_path / "sessions")
    store = TargetSessionStore(TargetRuntimeHost(root), sessions_dir(root))
    try:
        return await store.catalog()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_a_target_session_is_listed_previewed_and_resumed_with_its_history(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, cwd: Path
) -> None:
    """The picker's flow, in an app server that did not create the Session."""
    # Prepare
    local = await _saved(monkeypatch, process_services, cwd, target=False)
    target = await _saved(monkeypatch, process_services, cwd, target=True)

    # Do
    async with _client(process_services) as client:
        listing = await _listing(client, include_archived=True)
        previewed = await _texts(client, target)
        resumed = await _resumed(client, target)
        await _run_turn(client, target, "again")
        continued_history = await _texts(client, target)

    # Assert
    assert [session.id for session in listing.items] == [target, local]
    row = listing.items[0]
    assert (row.cwd, row.harness, row.status.type) == (
        str(cwd.resolve()),
        "unified",
        "idle",
    )
    assert previewed == ["persist me", "Done"]
    assert resumed.state.session.id == target
    assert continued_history == ["persist me", "Done", "again", "Done"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [True, False], ids=["target", "local"])
async def test_a_closed_session_is_previewed_when_its_folder_config_is_broken(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    target: bool,
) -> None:
    """A preview reads the saved history only: the folder's config, which a
    resume loads, does not matter to it, on either runtime.
    """
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=target)
    (cwd / ".vibe").mkdir()
    (cwd / ".vibe" / "config.toml").write_text("not = [valid toml\n")
    trusted_folders_manager.trust_for_session(cwd)

    # Do
    try:
        async with _client(process_services) as client:
            previewed = await _texts(client, session_id)
    finally:
        trusted_folders_manager.revoke_session_trust(cwd)

    # Assert
    assert previewed == ["persist me", "Done"]


async def _saved_started(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    *,
    target: bool,
) -> tuple[str, str]:
    """A Session saved by the one that started it, and the starter's id."""
    starter = await _saved(monkeypatch, process_services, cwd, target=target)
    if target:
        monkeypatch.setenv(_OPT_IN, "true")
    async with _client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(cwd)),
                    started_by_session_id=starter,
                ),
            )
        )
        child = started.state.session.id
        await _run_turn(client, child, "do the task")
        await stop_session(client, child)
    monkeypatch.delenv(_OPT_IN, raising=False)
    return starter, child


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_a_stored_session_keeps_the_session_that_started_it(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    target: bool,
) -> None:
    """Read and listed from an app server that did not open it, as after the
    session was released: a client nests it under its starter by this link.
    """
    # Prepare
    starter, child = await _saved_started(
        monkeypatch, process_services, cwd, target=target
    )

    # Do
    async with _client(process_services) as client:
        read = await read_session(client, child)
        listed = {
            session.id: session.started_by_session_id
            for session in (await _listing(client)).items
        }

    # Assert
    assert read.state.session.started_by_session_id == starter
    assert listed[child] == starter


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_a_resumed_session_keeps_the_session_that_started_it(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    target: bool,
) -> None:
    # Prepare
    starter, child = await _saved_started(
        monkeypatch, process_services, cwd, target=target
    )
    if target:
        monkeypatch.setenv(_OPT_IN, "true")

    # Do
    async with _client(process_services) as client:
        resumed = await _resumed(client, child)

    # Assert
    assert resumed.state.session.started_by_session_id == starter


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_a_closed_session_moved_to_another_folder_keeps_the_session_that_started_it(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    tmp_path: Path,
    target: bool,
) -> None:
    # Prepare
    starter, child = await _saved_started(
        monkeypatch, process_services, cwd, target=target
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    # Do
    async with _client(process_services) as client:
        moved = SessionRelocateResponse.model_validate(
            await client.request(
                "session/relocate",
                SessionRelocateParams(session_id=child, cwd=str(elsewhere)),
            )
        )

    # Assert
    assert moved.state.session.started_by_session_id == starter


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_a_detached_start_is_not_nested_under_the_session_that_started_it(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    target: bool,
) -> None:
    # Prepare
    starter = await _saved(monkeypatch, process_services, cwd, target=target)
    if target:
        monkeypatch.setenv(_OPT_IN, "true")
    async with _client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(cwd)),
                    spawned_by_session_id=starter,
                ),
            )
        )
        child = started.state.session.id
        await _run_turn(client, child, "do the task")
        await stop_session(client, child)
    monkeypatch.delenv(_OPT_IN, raising=False)

    # Do
    async with _client(process_services) as client:
        read = await read_session(client, child)
        listed = {
            session.id: session.started_by_session_id
            for session in (await _listing(client)).items
        }

    # Assert
    assert read.state.session.spawned_by_session_id == starter
    assert read.state.session.started_by_session_id is None
    assert listed[child] is None


@pytest.mark.asyncio
async def test_a_target_session_running_a_turn_here_is_listed_running(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As a local one is, though the target's catalog has no Turn state."""
    # Prepare
    target = await _saved(monkeypatch, process_services, cwd, target=True)
    started, release = asyncio.Event(), asyncio.Event()
    target_model.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "held", started=started, release=release
            )
        ]
    )
    monkeypatch.setenv(_OPT_IN, "true")

    # Do
    async with _client(process_services) as client:
        await _resumed(client, target)
        await client.request(
            "turn/start",
            TurnStartParams(session_id=target, message=[TextContentBlock(text="run")]),
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=10)
            (running,) = (await _listing(client)).items
        finally:
            release.set()
        await until_idle(client, target)
        (idle,) = (await _listing(client)).items

    # Assert
    assert (running.status.type, idle.status.type) == ("running", "idle")


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [None, "tty-a"], ids=["newer", "terminals"])
async def test_continue_opens_the_target_session(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    terminal: str | None,
) -> None:
    """The newer one, or the terminal's own over a newer local one."""
    # Prepare
    if terminal is None:
        await _saved(monkeypatch, process_services, cwd, target=False)
    target = await _saved(
        monkeypatch, process_services, cwd, target=True, terminal_key=terminal
    )
    if terminal is not None:
        await _saved(
            monkeypatch, process_services, cwd, target=False, terminal_key="tty-b"
        )

    # Do
    async with _client(process_services) as client:
        continued = await _continued(client, cwd, terminal_key=terminal)

    # Assert
    assert continued == target


@pytest.mark.asyncio
async def test_the_folder_filter_keeps_sessions_of_both_runtimes_in_that_folder(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    # Prepare
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    local = await _saved(monkeypatch, process_services, cwd, target=False)
    target = await _saved(monkeypatch, process_services, cwd, target=True)
    other_target = await _saved(monkeypatch, process_services, elsewhere, target=True)

    # Do
    async with _client(process_services) as client:
        in_cwd = await _listed(client, cwd=str(cwd))
        in_both = await _listed(client, cwds=[str(cwd), str(elsewhere)])
        in_elsewhere = await _listed(client, cwd=str(elsewhere))

    # Assert
    assert in_cwd == [target, local]
    assert in_both == [other_target, target, local]
    assert in_elsewhere == [other_target]


@pytest.mark.asyncio
async def test_the_local_runtimes_own_listing_leaves_target_sessions_out(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    """As a build without target Sessions: not listed, not resumed, not touched."""
    # Prepare
    local = await _saved(monkeypatch, process_services, cwd, target=False)
    target = await _saved(monkeypatch, process_services, cwd, target=True)
    folder = tmp_path / "sessions" / "unified" / target
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    host = UnifiedHarnessSessionBackendHost(tmp_path / "sessions")

    # Do
    try:
        listing = await host.list(limit=50)
        with pytest.raises(HarnessSessionNotFoundError):
            await host.resume(target, history_limit=1)
    finally:
        await host.shutdown()

    # Assert
    assert [item.session.id for item in listing.items] == [local]
    after = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    assert after == before


@pytest.mark.asyncio
async def test_a_session_both_runtimes_list_is_listed_once(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, cwd: Path
) -> None:
    """A build before 3.1.4 may open a target Session on the local runtime,
    which then lists it too.
    """
    # Prepare
    local = await _saved(monkeypatch, process_services, cwd, target=False)
    target = await _saved(monkeypatch, process_services, cwd, target=True)
    list_sessions = TargetRuntimeHost.list_sessions

    async def also_local(host: TargetRuntimeHost) -> list[Any]:
        listed = await list_sessions(host)
        copies = [
            replace(item, session=item.session.model_copy(update={"id": local}))
            for item in listed
        ]
        return [*listed, *copies]

    monkeypatch.setattr(TargetRuntimeHost, "list_sessions", also_local)

    # Do
    async with _client(process_services) as client:
        listed = await _listed(client)

    # Assert
    assert listed == [target, local]


@pytest.mark.asyncio
async def test_a_listed_target_session_is_renamed_and_archived_in_its_catalog(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    # Prepare
    local = await _saved(monkeypatch, process_services, cwd, target=False)
    target = await _saved(monkeypatch, process_services, cwd, target=True)

    # Do
    async with _client(process_services) as client:
        assert target in await _listed(client)
        await client.request(
            "session/rename",
            SessionTitleUpdateParams(session_id=target, title=" Renamed "),
        )
        await _archive(client, target)
    async with _client(process_services) as client:
        unarchived = await _listed(client)
    (catalog,) = await _target_catalog(tmp_path)

    # Assert
    assert (catalog.id, catalog.title) == (target, "Renamed")
    assert catalog.archived_at is not None
    assert unarchived == [local]
    assert _meta(tmp_path, target)["title_source"] == "manual"


_CLOSED_CHANGES = [
    pytest.param(
        "session/rename",
        lambda sid: SessionTitleUpdateParams(session_id=sid, title="Renamed"),
        id="rename",
    ),
    pytest.param(
        "session/archive",
        lambda sid: SessionArchiveParams(session_id=sid, archived=True),
        id="archive",
    ),
    pytest.param(
        "session/read", lambda sid: SessionReadParams(session_id=sid), id="read"
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "params"), _CLOSED_CHANGES)
async def test_another_app_server_resumes_a_target_session_changed_closed_at_once(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    method: str,
    params: Callable[[str], ProtocolModel],
) -> None:
    """The first app server must not keep the Session it loaded for the change."""
    # Prepare
    target = await _saved(monkeypatch, process_services, cwd, target=True)

    # Do
    async with _client(process_services) as first:
        await first.request(method, params(target))
        async with _client(process_services) as second:
            resumed = await _resumed(second, target)

    # Assert
    assert resumed.state.session.id == target


@pytest.mark.asyncio
async def test_a_new_target_session_titled_and_archived_before_its_first_turn(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    """Desktop's new chat: the runtime has no Session before the first Turn,
    so its catalog gets the title and the archive with that Turn.
    """
    # Prepare
    monkeypatch.setenv(_OPT_IN, "true")

    # Do
    async with _client(process_services) as client:
        started = await _started(client, cwd, "Chosen")
        session_id = started.state.session.id
        archived = await _archive(client, session_id)
        await _run_turn(client, session_id, "persist me")
        await stop_session(client, session_id)
    monkeypatch.delenv(_OPT_IN)
    async with _client(process_services) as client:
        unarchived = await _listed(client)
        listing = await _listing(client, include_archived=True)
    (catalog,) = await _target_catalog(tmp_path)

    # Assert
    assert started.state.session.title == "Chosen"
    assert archived.archived_at is not None
    assert unarchived == []
    assert [
        (row.id, row.title, row.archived_at is not None) for row in listing.items
    ] == [(session_id, "Chosen", True)]
    assert (catalog.title, catalog.archived_at is not None) == ("Chosen", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [True, False], ids=["target", "local"])
async def test_a_session_resumes_from_the_short_id_the_cli_prints(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
    target: bool,
) -> None:
    """`vibe --resume <last 8 characters>`, the ID the exit and /clear hints print."""
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=target)
    folder = tmp_path / "sessions" / "unified" / session_id

    # Do
    async with _client(process_services) as client:
        resumed = await _resumed(client, session_id[-8:])
        await _run_turn(client, session_id, "again")
        history = await _texts(client, session_id)

    # Assert
    assert resumed.state.session.id == session_id
    assert history == ["persist me", "Done", "again", "Done"]
    assert _meta(tmp_path, session_id)["runtime"] == ("target" if target else "local")
    if target:
        assert not (folder / "CURRENT").exists()
        assert "again" in (folder / "target" / "session.json").read_text()


@pytest.mark.asyncio
async def test_a_short_id_of_a_local_and_a_target_session_is_refused_as_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    """As one of two local Sessions is: neither runtime is picked over the other."""
    # Prepare
    target = await _saved(monkeypatch, process_services, cwd, target=True)
    local = await _saved(monkeypatch, process_services, cwd, target=False)
    unified = tmp_path / "sessions" / "unified"
    # A local Session whose ID ends as the target's does.
    (unified / local).rename(unified / f"{local[:-8]}{target[-8:]}")

    # Do
    async with _client(process_services) as client:
        error = await refused(_resumed(client, target[-8:]))

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert error.message == f"Unified session ID is ambiguous: {target[-8:]}"


@pytest.mark.asyncio
async def test_a_short_id_resolves_in_the_store_of_the_resumed_folder(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    """A project whose config names its own store resumes from it, even when
    a Session of the default store ends with the same 8 characters.
    """
    # Prepare
    project_store = tmp_path / "project-sessions"
    (cwd / ".vibe").mkdir()
    (cwd / ".vibe" / "config.toml").write_text(
        f'[session_logging]\nenabled = true\nsave_dir = "{project_store}"\n'
    )
    other = tmp_path / "other"
    other.mkdir()
    trusted_folders_manager.trust_for_session(cwd)
    try:
        session_id = await _saved(monkeypatch, process_services, cwd, target=True)
        default = await _saved(monkeypatch, process_services, other, target=False)
        unified = tmp_path / "sessions" / "unified"
        # A default-store Session whose ID ends as the project's does.
        (unified / default).rename(unified / f"{default[:-8]}{session_id[-8:]}")

        # Do
        async with _client(process_services) as client:
            resumed = SessionResumeResponse.model_validate(
                await client.request(
                    "session/resume",
                    SessionResumeParams(
                        session_id=session_id[-8:],
                        agent_config=AgentConfig(cwd=str(cwd)),
                    ),
                )
            )
    finally:
        trusted_folders_manager.revoke_session_trust(cwd)

    # Assert
    assert (project_store / "unified" / session_id).is_dir()
    assert resumed.state.session.id == session_id
