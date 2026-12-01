"""The app server's own files in a Session folder, through its public routes.

``meta.json`` and ``tool-calls.jsonl`` belong to the app server (ADR 0006,
ADR 0020); these tests drive rename, pin, fork and delete as a client does and
read the files the store left behind.
"""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import shutil
from typing import Any

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
    refused,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_data_store import SessionDataStore
from vibe.app_server.models import PublicEffectEntry
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ProtocolErrorCode,
    SessionOptions,
    SessionPinParams,
    SessionPinResponse,
)
from vibe.app_server.session import AppServerSession

pytestmark = pytest.mark.both_paths


def _session_dir(tmp_path: Path, session_id: str) -> Path:
    return tmp_path / "sessions" / "unified" / session_id


def _meta(tmp_path: Path, session_id: str) -> dict[str, Any]:
    return json.loads(
        (_session_dir(tmp_path, session_id) / "meta.json").read_text(encoding="utf-8")
    )


def _add_to_meta(tmp_path: Path, session_id: str, **fields: Any) -> None:
    path = _session_dir(tmp_path, session_id) / "meta.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**raw, **fields}), encoding="utf-8")


async def _saved_session(
    session: AppServerSession,
    route: respx.Route,
    response: Callable[..., httpx.Response],
) -> str:
    route.mock(return_value=response("Saved"))
    _ = [event async for event in session.act("save me", client_message_id="user-1")]
    return session.session_id


async def _pin(connection: BackendContractConnection, session_id: str) -> None:
    SessionPinResponse.model_validate(
        await connection.client.request(
            "session/pin", SessionPinParams(session_id=session_id, pinned=True)
        )
    )


@pytest.mark.asyncio
async def test_a_field_a_newer_build_wrote_survives_rename_and_pin(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    session_id = await _saved_session(
        backend_contract_persistent_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    await backend_contract_persistent_session.close()
    _add_to_meta(tmp_path, session_id, future_field={"from": "a newer build"})

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        await connection.host.rename_session(session_id, "My title")
        await _pin(connection, session_id)
    finally:
        await connection.host.close()

    meta = _meta(tmp_path, session_id)
    assert meta["future_field"] == {"from": "a newer build"}
    assert meta["title"] == "My title"
    assert meta["title_source"] == "manual"
    assert meta["pinned_at"] is not None


@pytest.mark.asyncio
async def test_a_broken_meta_json_is_set_aside_and_the_session_stays_usable(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    session_id = await _saved_session(
        backend_contract_persistent_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    await backend_contract_persistent_session.close()
    meta_path = _session_dir(tmp_path, session_id) / "meta.json"
    meta_path.write_text('{"session_id": "cut short', encoding="utf-8")

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        await _pin(connection, session_id)
    finally:
        await connection.host.close()

    [set_aside] = meta_path.parent.glob("meta.json.unreadable-*")
    assert set_aside.read_text(encoding="utf-8") == '{"session_id": "cut short'
    assert _meta(tmp_path, session_id)["pinned_at"] is not None


@pytest.mark.asyncio
async def test_an_automatic_title_does_not_mark_the_session_renamed(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    tmp_path: Path,
) -> None:
    session_id = await _saved_session(
        backend_contract_persistent_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    await backend_contract_persistent_session.close()

    assert _meta(tmp_path, session_id)["title_source"] == "auto"


@pytest.mark.asyncio
async def test_a_fork_takes_no_record_of_a_tool_call_its_history_dropped(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    tmp_path: Path,
) -> None:
    # The local runtime's fork rebuilds its history from messages alone, so the
    # fork holds no tool call and takes none of the source's records; the
    # source keeps all of them. The copy of a record a fork keeps is proven on
    # the store, until a runtime's fork keeps tool calls.
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "call-kept",
                        "index": 0,
                        "function": {"name": "todo", "arguments": '{"action": "read"}'},
                    }
                ],
            ),
            backend_contract_mistral_response("Read the list."),
            backend_contract_mistral_response("Second answer"),
        ]
    )
    _ = [event async for event in session.act("first", client_message_id="user-1")]
    _ = [event async for event in session.act("second", client_message_id="user-2")]
    [effect] = [
        entry for entry in session.history if isinstance(entry, PublicEffectEntry)
    ]
    store = SessionDataStore(_session_dir(tmp_path, session.session_id))
    await store.append_tool_call(
        session.session_id,
        effect.tool_call_id or effect.id,
        {"approval": {"decision": "approve"}},
    )

    fork = await session.resources.sessions.fork("user-2", attach=False)

    fork_store = SessionDataStore(_session_dir(tmp_path, fork.state.session.id))
    assert not any(
        isinstance(entry, PublicEffectEntry) for entry in fork.state.history or []
    )
    assert fork_store.read_tool_calls() == {}
    assert len(store.read_tool_calls()) == 1


@pytest.mark.asyncio
async def test_a_rename_stays_manual_through_later_writes(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    tmp_path: Path,
) -> None:
    session = backend_contract_persistent_session
    session_id = await _saved_session(
        session, backend_contract_mistral_api, backend_contract_mistral_response
    )

    await session.resources.sessions.rename("Chosen title")
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Again")
    )
    _ = [event async for event in session.act("again", client_message_id="user-2")]
    await session.close()

    meta = _meta(tmp_path, session_id)
    assert meta["title"] == "Chosen title"
    assert meta["title_source"] == "manual"


@pytest.mark.asyncio
async def test_a_file_written_before_title_source_was_owned_takes_the_runtimes_value(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    session = backend_contract_persistent_session
    session_id = await _saved_session(
        session, backend_contract_mistral_api, backend_contract_mistral_response
    )
    await session.resources.sessions.rename("Chosen title")
    await session.close()
    meta_path = _session_dir(tmp_path, session_id) / "meta.json"
    raw = json.loads(meta_path.read_text(encoding="utf-8"))
    del raw["title_source"]
    meta_path.write_text(json.dumps(raw), encoding="utf-8")

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        await _pin(connection, session_id)
    finally:
        await connection.host.close()

    assert _meta(tmp_path, session_id)["title_source"] == "manual"


@pytest.mark.asyncio
async def test_delete_removes_the_app_servers_files(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    session_id = await _saved_session(
        backend_contract_persistent_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    await backend_contract_persistent_session.close()
    store = SessionDataStore(_session_dir(tmp_path, session_id))
    await store.append_tool_call(session_id, "call", {"approval": {"decision": "deny"}})

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        await connection.host.delete_session(session_id)
    finally:
        await connection.host.close()

    assert not store.metadata_path.exists()
    assert not store.tool_calls_path.exists()


@pytest.mark.asyncio
async def test_a_pin_of_a_session_on_a_runtime_this_build_cannot_open_is_refused(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    session_id = await _saved_session(
        backend_contract_persistent_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    await backend_contract_persistent_session.close()
    _add_to_meta(
        tmp_path,
        session_id,
        runtime="a-runtime-from-a-newer-build",
        project={"kind": "a-kind-from-a-newer-build", "id": "p"},
    )

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        error = await refused(_pin(connection, session_id))
    finally:
        await connection.host.close()

    # The file is unchanged, unreadable fields included.
    meta = _meta(tmp_path, session_id)
    assert error.code is ProtocolErrorCode.NOT_IMPLEMENTED
    assert meta["runtime"] == "a-runtime-from-a-newer-build"
    assert meta["project"] == {"kind": "a-kind-from-a-newer-build", "id": "p"}
    assert meta.get("pinned_at") is None


@pytest.mark.asyncio
async def test_a_pin_made_elsewhere_survives_the_open_sessions_next_save(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    tmp_path: Path,
) -> None:
    session = backend_contract_persistent_session
    session_id = await _saved_session(
        session, backend_contract_mistral_api, backend_contract_mistral_response
    )
    # As another writer of the folder would, while this session stays open.
    await SessionDataStore(_session_dir(tmp_path, session_id)).update_metadata(
        lambda current: (
            current.model_copy(update={"pinned_at": "2026-11-23T11:00:00+00:00"})
            if current is not None
            else None
        )
    )

    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Again")
    )
    _ = [event async for event in session.act("again", client_message_id="user-2")]
    await session.close()

    meta = _meta(tmp_path, session_id)
    assert meta["pinned_at"] == "2026-11-23T11:00:00+00:00"
    assert meta["bumped_at"] is not None


@pytest.mark.asyncio
async def test_a_closed_rename_that_cannot_record_its_source_fails(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    process_services: ProcessServices,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = await _saved_session(
        backend_contract_persistent_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    await backend_contract_persistent_session.close()

    async def failing_update(
        store: SessionDataStore, transform: Any, *, derived: Any = ()
    ) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(SessionDataStore, "update_metadata", failing_update)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        with pytest.raises(AppServerResponseError, match="Rename it again"):
            await connection.host.rename_session(session_id, "Chosen title")
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_delete_removes_files_the_runtime_no_longer_knows(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    session_id = await _saved_session(
        backend_contract_persistent_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    await backend_contract_persistent_session.close()
    session_dir = _session_dir(tmp_path, session_id)
    store = SessionDataStore(session_dir)
    await store.append_tool_call(session_id, "call", {"approval": {"decision": "deny"}})
    # As a runtime that lost the session, or a crash mid-delete, leaves it.
    for path in session_dir.iterdir():
        if path.name in {"meta.json", "tool-calls.jsonl"}:
            continue
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        await connection.host.delete_session(session_id)
    finally:
        await connection.host.close()

    assert not store.metadata_path.exists()
    assert not store.tool_calls_path.exists()


@pytest.mark.asyncio
async def test_a_project_this_build_cannot_read_survives_the_open_sessions_saves(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    session_id = await _saved_session(
        backend_contract_persistent_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    await backend_contract_persistent_session.close()
    newer_project = {"kind": "a-kind-from-a-newer-build", "id": "p"}
    _add_to_meta(tmp_path, session_id, project=newer_project)

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        # A listing may stamp an unstamped session; then a reopen and a turn save.
        await connection.host.list_sessions()
        resumed = await connection.host.resume_session(session_id)
        backend_contract_mistral_api.mock(
            return_value=backend_contract_mistral_response("Again")
        )
        _ = [event async for event in resumed.act("again", client_message_id="u2")]
        await resumed.close()
    except BaseException:
        await connection.host.close()
        raise

    assert _meta(tmp_path, session_id)["project"] == newer_project


@pytest.mark.asyncio
async def test_delete_keeps_files_of_a_session_another_runtime_owns(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    session_id = await _saved_session(
        backend_contract_persistent_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    await backend_contract_persistent_session.close()
    session_dir = _session_dir(tmp_path, session_id)
    _add_to_meta(tmp_path, session_id, runtime="a-runtime-from-a-newer-build")
    for path in session_dir.iterdir():
        if path.name == "meta.json":
            continue
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        with pytest.raises(AppServerResponseError):
            await connection.host.delete_session(session_id)
    finally:
        await connection.host.close()

    assert _meta(tmp_path, session_id)["runtime"] == "a-runtime-from-a-newer-build"


@pytest.mark.asyncio
async def test_session_folder_keeps_constant_file_count_across_open_pin_rename_close(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    session_id = await _saved_session(
        backend_contract_persistent_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    await backend_contract_persistent_session.close()
    session_dir = _session_dir(tmp_path, session_id)
    before = sorted(path.name for path in session_dir.iterdir())
    assert "meta.json" in before
    assert not any(name.endswith(".lock") for name in before)

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        await _pin(connection, session_id)
        await connection.host.rename_session(session_id, "Renamed")
        resumed = await connection.host.resume_session(session_id)
        await resumed.close()
    finally:
        await connection.host.close()

    after = sorted(path.name for path in session_dir.iterdir())
    assert after == before
    assert not any(name.endswith(".lock") for name in after)
