from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
import contextlib
import json
from pathlib import Path
import threading
from typing import Any

import httpx
import pytest
import respx

from mistralai_vibe_local_harness.vibe._errors import HarnessSessionBusyError
from mistralai_vibe_local_harness.vibe._session_api_transport import LocalSessionApiHost
from mistralai_vibe_local_harness.vibe._storage import UnifiedSessionStore
from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_data_store import SessionDataStore
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendHostAdapter,
)
from vibe.app_server.models import PublicEffectEntry, SubagentEffectDetail
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ProtocolErrorCode,
    SessionDeleteParams,
    SessionListParams,
    SessionListResponse,
    SessionOptions,
    SessionReadResponse,
    SessionStartParams,
)
from vibe.app_server.server import AppServer

# The delete does not depend on the path a Session opened with: a Session
# opened on either path is deleted through ``catalog/delete``.
pytestmark = pytest.mark.both_paths

_CATALOG_DELETE = "app_server/catalog/delete"


@pytest.fixture
def catalog_requests(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The procedures the app server sends to the local Host's Session API."""
    methods: list[str] = []
    request = LocalSessionApiHost.request

    async def recording(
        self: LocalSessionApiHost, method: str, params: Any, result_type: Any
    ) -> Any:
        methods.append(method)
        return await request(self, method, params, result_type)

    monkeypatch.setattr(LocalSessionApiHost, "request", recording)
    return methods


def _left_behind(root: Path, session_ids: Iterable[str]) -> list[Path]:
    """Every file or folder under ``root`` named after one of ``session_ids``."""
    return sorted(
        path for session_id in session_ids for path in root.rglob(f"*{session_id}*")
    )


def _spawning_model(
    response: Callable[..., httpx.Response],
) -> Callable[[httpx.Request], httpx.Response]:
    """A model whose root spawns one subagent, which answers at once."""

    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content).get("messages", [])
        user_messages = json.dumps([m for m in messages if m.get("role") == "user"])
        if "Investigate the marker" in user_messages:
            return response("Child found the marker.")
        if "call_spawn" in json.dumps(messages):
            return response("Parent started the subagent.")
        return response(
            "",
            tool_calls=[
                {
                    "id": "call_spawn",
                    "index": 0,
                    "function": {
                        "name": "run_typescript",
                        "arguments": json.dumps({
                            "code": (
                                "async function main() { return tools.agents.spawn({"
                                "name: 'researcher', "
                                "instructions: 'Investigate as asked.', "
                                "message: 'Investigate the marker'"
                                "}); }"
                            )
                        }),
                    },
                }
            ],
        )

    return respond


async def _list_ids(connection: BackendContractConnection) -> list[str]:
    listed = SessionListResponse.model_validate(
        await connection.client.request("session/list", SessionListParams())
    )
    return [session.id for session in listed.items]


@pytest.mark.asyncio
async def test_deleting_a_session_removes_its_subagent_and_every_file_of_both(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    catalog_requests: list[str],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A saved Session, still open, whose Turn spawned a subagent.
    *Do*: Delete the subagent's Session, then the root Session.
    *Assert*: Both deletes go through ``catalog/delete``; the subagent's is
        refused as a conflict, and the root's removes both Sessions: no file or
        folder named after either is left, and the list no longer shows the root.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=_spawning_model(backend_contract_mistral_response)
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(workspace), auto_approve=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        root_id = session.session_id
        _ = [event async for event in session.act("Delegate the investigation")]
        effect = next(
            entry
            for entry in session.history
            if isinstance(entry, PublicEffectEntry)
            and isinstance(entry.detail, SubagentEffectDetail)
        )
        assert isinstance(effect.detail, SubagentEffectDetail)
        child_id = effect.detail.child_session_id
        assert child_id is not None
        # Let the subagent's Turn settle.
        await asyncio.sleep(0.2)
        assert _left_behind(tmp_path / "sessions", [root_id])
        assert _left_behind(tmp_path / "sessions", [child_id])

        # Do
        with pytest.raises(AppServerResponseError) as refused:
            await connection.client.request(
                "session/delete", SessionDeleteParams(session_id=child_id)
            )
        await connection.client.request(
            "session/delete", SessionDeleteParams(session_id=root_id)
        )

        # Assert
        assert refused.value.error.code is ProtocolErrorCode.CONFLICT
        assert catalog_requests == [_CATALOG_DELETE, _CATALOG_DELETE]
        assert _left_behind(tmp_path, [root_id, child_id]) == []
        assert root_id not in await _list_ids(connection)
    finally:
        await connection.host.close()
    assert _left_behind(tmp_path, [root_id, child_id]) == []


@pytest.mark.asyncio
async def test_a_sidecar_write_during_a_delete_does_not_recreate_the_session_folder(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A saved Session, still open, whose metadata is written again
        once the Host has removed its files and before ``catalog/delete`` returns.
    *Do*: Delete the Session.
    *Assert*: No file or folder named after the Session is left.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("noted")
    )
    adapters: list[Any] = []
    delete = UnifiedHarnessBackendHostAdapter.delete

    async def capturing_delete(
        self: UnifiedHarnessBackendHostAdapter, params: SessionDeleteParams
    ) -> Any:
        adapters.append(self._adapters[params.session_id])
        return await delete(self, params)

    request = LocalSessionApiHost.request

    async def writing_meanwhile(
        self: LocalSessionApiHost, method: str, params: Any, result_type: Any
    ) -> Any:
        result = await request(self, method, params, result_type)
        if method == _CATALOG_DELETE:
            [adapter] = adapters
            async with adapter._metadata_lock:
                await adapter._store_metadata_locked(adapter._metadata)
        return result

    monkeypatch.setattr(UnifiedHarnessBackendHostAdapter, "delete", capturing_delete)
    monkeypatch.setattr(LocalSessionApiHost, "request", writing_meanwhile)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        _ = [event async for event in session.act("first")]
        assert _left_behind(tmp_path / "sessions", [session.session_id])

        # Do
        await connection.client.request(
            "session/delete", SessionDeleteParams(session_id=session.session_id)
        )

        # Assert
        assert _left_behind(tmp_path, [session.session_id]) == []
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_failed_second_delete_does_not_resume_sidecar_writes_of_the_first(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A saved Session, still open, whose first delete has removed
        its files but not yet returned.
    *Do*: Delete it a second time, which fails as not found, then write its
        metadata and let the first delete return.
    *Assert*: No file or folder named after the Session is left.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("noted")
    )
    adapters: list[Any] = []
    delete = UnifiedHarnessBackendHostAdapter.delete

    async def capturing_delete(
        self: UnifiedHarnessBackendHostAdapter, params: SessionDeleteParams
    ) -> Any:
        adapters.append(self._adapters[params.session_id])
        return await delete(self, params)

    request = LocalSessionApiHost.request
    removed = asyncio.Event()
    release = asyncio.Event()

    async def holding_the_first(
        self: LocalSessionApiHost, method: str, params: Any, result_type: Any
    ) -> Any:
        result = await request(self, method, params, result_type)
        if method == _CATALOG_DELETE and not removed.is_set():
            removed.set()
            await release.wait()
        return result

    monkeypatch.setattr(UnifiedHarnessBackendHostAdapter, "delete", capturing_delete)
    monkeypatch.setattr(LocalSessionApiHost, "request", holding_the_first)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        _ = [event async for event in session.act("first")]
        params = SessionDeleteParams(session_id=session.session_id)
        first = asyncio.create_task(connection.client.request("session/delete", params))
        await removed.wait()

        # Do
        with pytest.raises(AppServerResponseError) as second:
            await connection.client.request("session/delete", params)
        adapter = adapters[0]
        async with adapter._metadata_lock:
            await adapter._store_metadata_locked(adapter._metadata)
        release.set()
        await first

        # Assert
        assert second.value.error.code is ProtocolErrorCode.NOT_FOUND
        assert _left_behind(tmp_path, [session.session_id]) == []
    finally:
        release.set()
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_delete_whose_client_disconnects_still_finishes(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A saved Session, open as the connection's session, with
        plugin data, whose delete is held once the Host has removed its files.
    *Do*: Cancel the delete's request, as a client disconnect does, write the
        Session's metadata, then let the Host's delete return.
    *Assert*: The delete finishes: no file or folder named after the Session
        is left, its plugin data included, and the connection no longer has it.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("noted")
    )
    servers: list[Any] = []
    requests: list[asyncio.Task[Any]] = []
    adapters: list[Any] = []
    delete_now = AppServer._delete_session_now
    host_delete = UnifiedHarnessBackendHostAdapter.delete

    async def capturing_delete_now(self: AppServer, raw_params: dict[str, Any]) -> Any:
        servers.append(self)
        task = asyncio.current_task()
        assert task is not None
        requests.append(task)
        return await delete_now(self, raw_params)

    async def capturing_host_delete(
        self: UnifiedHarnessBackendHostAdapter, params: SessionDeleteParams
    ) -> Any:
        adapters.append(self._adapters[params.session_id])
        return await host_delete(self, params)

    request = LocalSessionApiHost.request
    removed = asyncio.Event()
    release = asyncio.Event()

    async def holding(
        self: LocalSessionApiHost, method: str, params: Any, result_type: Any
    ) -> Any:
        result = await request(self, method, params, result_type)
        if method == _CATALOG_DELETE:
            removed.set()
            await release.wait()
        return result

    monkeypatch.setattr(AppServer, "_delete_session_now", capturing_delete_now)
    monkeypatch.setattr(
        UnifiedHarnessBackendHostAdapter, "delete", capturing_host_delete
    )
    monkeypatch.setattr(LocalSessionApiHost, "request", holding)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        _ = [event async for event in session.act("first")]
        plugin_data = tmp_path.resolve() / "sessions" / "plugins" / "data"
        (plugin_data / session.session_id).mkdir(parents=True, exist_ok=True)
        params = SessionDeleteParams(session_id=session.session_id)
        sent = asyncio.create_task(connection.client.request("session/delete", params))
        await removed.wait()
        [server] = servers
        [adapter] = adapters

        # Do
        requests[0].cancel()
        async with adapter._metadata_lock:
            await adapter._store_metadata_locked(adapter._metadata)
        release.set()
        await asyncio.wait(tuple(server._backend_deletes))

        # Assert
        assert _left_behind(tmp_path, [session.session_id]) == []
        assert server._root is None
        sent.cancel()
    finally:
        release.set()
        await connection.host.close()


class _DeleteProbe:
    """Holds or fails the Host's ``catalog/delete`` and records who sent it."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        fail: BaseException | None,
        fail_after_removal: bool = False,
    ):
        self.servers: list[AppServer] = []
        self.requests: list[asyncio.Task[Any]] = []
        self.adapters: list[Any] = []
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        delete_now = AppServer._delete_session_now
        host_delete = UnifiedHarnessBackendHostAdapter.delete
        request = LocalSessionApiHost.request

        async def capturing_delete_now(
            server: AppServer, raw_params: dict[str, Any]
        ) -> Any:
            self.servers.append(server)
            task = asyncio.current_task()
            assert task is not None
            self.requests.append(task)
            return await delete_now(server, raw_params)

        async def capturing_host_delete(
            host: UnifiedHarnessBackendHostAdapter, params: SessionDeleteParams
        ) -> Any:
            self.adapters.append(host._adapters[params.session_id])
            return await host_delete(host, params)

        async def held(
            host: LocalSessionApiHost, method: str, params: Any, result_type: Any
        ) -> Any:
            if (
                method == _CATALOG_DELETE
                and fail is not None
                and not fail_after_removal
            ):
                self.reached.set()
                raise fail
            result = await request(host, method, params, result_type)
            if method == _CATALOG_DELETE and fail is not None:
                self.reached.set()
                raise fail
            if method == _CATALOG_DELETE:
                self.reached.set()
                await self.release.wait()
            return result

        monkeypatch.setattr(AppServer, "_delete_session_now", capturing_delete_now)
        monkeypatch.setattr(
            UnifiedHarnessBackendHostAdapter, "delete", capturing_host_delete
        )
        monkeypatch.setattr(LocalSessionApiHost, "request", held)


async def _saved_open_session(
    process_services: ProcessServices,
) -> tuple[BackendContractConnection, Any]:
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    _ = [event async for event in session.act("first")]
    return connection, session


@pytest.mark.asyncio
async def test_a_close_right_after_a_disconnected_delete_waits_for_it(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A saved Session, open, whose delete is held once the Host has
        removed its files.
    *Do*: Cancel the delete's request, then close the app server at once while
        the delete is still held, and let it go shortly after.
    *Assert*: The close waits for the delete: no file or folder named after the
        Session is left.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("noted")
    )
    probe = _DeleteProbe(monkeypatch, fail=None)
    connection, session = await _saved_open_session(process_services)
    try:
        params = SessionDeleteParams(session_id=session.session_id)
        sent = asyncio.create_task(connection.client.request("session/delete", params))
        await probe.reached.wait()

        [server] = probe.servers

        # Do
        probe.requests[0].cancel()
        asyncio.get_running_loop().call_later(0.2, probe.release.set)
        await server.close()

        # Assert
        assert _left_behind(tmp_path, [session.session_id]) == []
        sent.cancel()
    finally:
        probe.release.set()
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_close_cancels_a_delete_still_running_after_its_wait(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_services: ProcessServices,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: A saved Session, open, with plugin data, whose Host delete is
        held inside the removal of its folder, and a close that waits a tenth of
        a second for deletes.
    *Do*: Cancel the delete's request, close the app server, and let the
        removal finish shortly after the close has cancelled the delete.
    *Assert*: The close cancels the delete and waits for it, and nothing named
        after the Session is left: the close's shutdown writes nothing back.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("noted")
    )
    monkeypatch.setattr("vibe.app_server.server._DELETE_DRAIN_SECONDS", 0.1)
    probe = _DeleteProbe(monkeypatch, fail=None)
    probe.release.set()
    removing = threading.Event()
    may_remove = threading.Event()
    remove = UnifiedSessionStore.delete

    def held_removal(store: UnifiedSessionStore) -> None:
        removing.set()
        may_remove.wait(10)
        remove(store)

    monkeypatch.setattr(UnifiedSessionStore, "delete", held_removal)
    connection, session = await _saved_open_session(process_services)
    try:
        plugin_data = tmp_path.resolve() / "sessions" / "plugins" / "data"
        (plugin_data / session.session_id).mkdir(parents=True, exist_ok=True)
        params = SessionDeleteParams(session_id=session.session_id)
        sent = asyncio.create_task(connection.client.request("session/delete", params))
        assert await asyncio.to_thread(removing.wait, 10)
        [server] = probe.servers
        [deleting] = server._backend_deletes

        # Do
        probe.requests[0].cancel()
        asyncio.get_running_loop().call_later(0.5, may_remove.set)
        with caplog.at_level("INFO", logger="vibe"):
            async with asyncio.timeout(10):
                await server.close()

        # Assert
        assert deleting.cancelled()
        assert not server._backend_deletes
        assert _left_behind(tmp_path, [session.session_id]) == []
        delete_lines = [
            record
            for record in caplog.records
            if record.getMessage().startswith("Session delete")
        ]
        assert [(record.levelname, record.getMessage()) for record in delete_lines] == [
            (
                "INFO",
                f"Session delete cancelled: session_id={session.session_id} removed=True",
            )
        ]
        sent.cancel()
    finally:
        may_remove.set()
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_metadata_write_past_its_check_lands_before_the_delete(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A saved Session, open, and a metadata write that holds the
        metadata lock and has already passed its persistence check.
    *Do*: Start deleting the Session, let the write land, then let go of the lock.
    *Assert*: The delete starts only after the write: nothing named after the
        Session is left.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("noted")
    )
    probe = _DeleteProbe(monkeypatch, fail=None)
    probe.release.set()
    connection, session = await _saved_open_session(process_services)
    try:
        params = SessionDeleteParams(session_id=session.session_id)
        adapter: Any = None
        lock_acquired = asyncio.Event()
        delete_with_probe = UnifiedHarnessBackendHostAdapter.delete

        async def wait_for_lock(
            host: UnifiedHarnessBackendHostAdapter, p: SessionDeleteParams
        ) -> Any:
            probe.adapters.append(host._adapters[p.session_id])
            await lock_acquired.wait()
            return await delete_with_probe(host, p)

        monkeypatch.setattr(UnifiedHarnessBackendHostAdapter, "delete", wait_for_lock)
        async with contextlib.AsyncExitStack() as held:
            sent = asyncio.create_task(
                connection.client.request("session/delete", params)
            )
            while not probe.adapters:
                await asyncio.sleep(0)
            adapter = probe.adapters[0]
            await held.enter_async_context(adapter._metadata_lock)
            lock_acquired.set()

            # Do
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(0.5):
                    await probe.reached.wait()
            await SessionDataStore(adapter._session_dir()).write_metadata(
                adapter._metadata, base=None
            )
        await sent

        # Assert
        assert _left_behind(tmp_path, [session.session_id]) == []
    finally:
        await connection.host.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [OSError("disk gone"), asyncio.CancelledError()], ids=repr
)
async def test_a_delete_cut_off_after_the_removal_keeps_the_session_unwritten(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_services: ProcessServices,
    failure: BaseException,
) -> None:
    """*Prepare*: A saved Session, open, whose Host delete removes its files and
        then fails, as a delete cancelled by a close can.
    *Do*: Delete the Session, then save its metadata.
    *Assert*: Nothing is written back: no file or folder named after the Session.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("noted")
    )
    probe = _DeleteProbe(monkeypatch, fail=failure, fail_after_removal=True)
    connection, session = await _saved_open_session(process_services)
    try:
        params = SessionDeleteParams(session_id=session.session_id)
        sent = asyncio.create_task(connection.client.request("session/delete", params))
        await probe.reached.wait()
        [server] = probe.servers
        await asyncio.wait(tuple(server._backend_deletes))
        [adapter] = probe.adapters

        # Do
        async with adapter._metadata_lock:
            await adapter._store_metadata_locked(adapter._metadata)

        # Assert
        assert not (tmp_path / "sessions" / "unified" / session.session_id).exists()
        sent.cancel()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_refused_delete_of_a_never_saved_session_keeps_its_plugin_data(
    backend_contract_persistent_config: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Session open but never saved, so with no folder yet, with
        plugin data, whose Host delete is refused.
    *Do*: Delete the Session.
    *Assert*: The refusal reaches the client, and the plugin data is kept: a
        folder that was never there was not removed by the Host.
    """
    # Prepare
    probe = _DeleteProbe(monkeypatch, fail=OSError("refused"))
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        assert not (tmp_path / "sessions" / "unified" / session.session_id).exists()
        plugin_data = (
            tmp_path.resolve() / "sessions" / "plugins" / "data" / session.session_id
        )
        plugin_data.mkdir(parents=True, exist_ok=True)

        # Do
        with pytest.raises(AppServerResponseError):
            await connection.client.request(
                "session/delete", SessionDeleteParams(session_id=session.session_id)
            )

        # Assert
        assert probe.reached.is_set()
        assert plugin_data.is_dir()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_delete_refused_after_its_client_left_logs_only_the_refusal(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: A saved Session, open, whose Host delete waits, then refuses
        it as held by another process.
    *Do*: Cancel the delete's request, as a client disconnect does, then let
        the Host refuse.
    *Assert*: The only delete log line is the adapter's refusal, at INFO: a
        refusal is not logged again as a failed delete task.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("noted")
    )
    probe = _DeleteProbe(monkeypatch, fail=None)

    async def refusing(
        host: LocalSessionApiHost, method: str, params: Any, result_type: Any
    ) -> Any:
        probe.reached.set()
        await probe.release.wait()
        raise HarnessSessionBusyError(params.session_id)

    monkeypatch.setattr(LocalSessionApiHost, "request", refusing)
    connection, session = await _saved_open_session(process_services)
    try:
        params = SessionDeleteParams(session_id=session.session_id)
        sent = asyncio.create_task(connection.client.request("session/delete", params))
        await probe.reached.wait()
        [server] = probe.servers

        # Do
        with caplog.at_level("INFO", logger="vibe"):
            probe.requests[0].cancel()
            probe.release.set()
            await asyncio.wait(tuple(server._backend_deletes))

        # Assert
        delete_lines = [
            (record.levelname, record.getMessage())
            for record in caplog.records
            if record.getMessage().startswith("Session delete")
        ]
        assert len(delete_lines) == 1
        level, message = delete_lines[0]
        assert level == "INFO"
        assert message.startswith(
            f"Session delete refused: session_id={session.session_id} code="
        )
        sent.cancel()
    finally:
        probe.release.set()
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_disconnected_delete_keeps_a_session_opened_meanwhile(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A saved Session, open, whose delete is held once the Host has
        removed its files.
    *Do*: Cancel the delete's request, open another Session on the connection,
        then let the delete finish.
    *Assert*: The connection keeps the new Session.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("noted")
    )
    probe = _DeleteProbe(monkeypatch, fail=None)
    connection, session = await _saved_open_session(process_services)
    try:
        params = SessionDeleteParams(session_id=session.session_id)
        sent = asyncio.create_task(connection.client.request("session/delete", params))
        await probe.reached.wait()
        [server] = probe.servers

        # Do
        probe.requests[0].cancel()
        other = SessionReadResponse.model_validate(
            await connection.client.request("session/start", SessionStartParams())
        )
        probe.release.set()
        await asyncio.wait(tuple(server._backend_deletes))

        # Assert
        assert server._root is not None
        assert server._root.session_id == other.state.session.id
        sent.cancel()
    finally:
        probe.release.set()
        await connection.host.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [OSError("disk gone"), asyncio.CancelledError()], ids=repr
)
async def test_a_failed_delete_lets_the_session_save_again(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    failure: BaseException,
) -> None:
    """*Prepare*: A saved Session, open, whose Host delete fails before it
        removes anything.
    *Do*: Delete the Session, then save its metadata.
    *Assert*: The metadata is written again: the failed delete resumed its writes.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("noted")
    )
    probe = _DeleteProbe(monkeypatch, fail=failure)
    connection, session = await _saved_open_session(process_services)
    try:
        params = SessionDeleteParams(session_id=session.session_id)
        sent = asyncio.create_task(connection.client.request("session/delete", params))
        await probe.reached.wait()
        [server] = probe.servers
        await asyncio.wait(tuple(server._backend_deletes))
        [adapter] = probe.adapters
        meta = adapter._session_dir() / "meta.json"
        meta.unlink()

        # Do
        async with adapter._metadata_lock:
            await adapter._store_metadata_locked(adapter._metadata)

        # Assert
        assert meta.exists()
        sent.cancel()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_session_list_walk_does_not_return_a_session_deleted_meanwhile(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Two saved Sessions, and the first page of a one-per-page walk.
    *Do*: Delete the Session the next page would show, then continue the walk.
    *Assert*: The walk does not return the deleted Session.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("noted")
    )
    for prompt in ("first", "second"):
        writer = await connect_backend_contract_host(
            session_options=SessionOptions(),
            capabilities=ClientCapabilities(),
            process_services=process_services,
        )
        session = await writer.host.open_session()
        _ = [event async for event in session.act(prompt)]
        await session.close()
        await writer.host.close()
    client = backend_contract_persistent_connection.client
    first_page = SessionListResponse.model_validate(
        await client.request("session/list", SessionListParams(limit=1))
    )
    assert first_page.next_cursor is not None
    [shown] = first_page.items
    [deleted] = [
        session_id
        for session_id in await _list_ids(backend_contract_persistent_connection)
        if session_id != shown.id
    ]

    # Do
    await client.request("session/delete", SessionDeleteParams(session_id=deleted))
    next_page = SessionListResponse.model_validate(
        await client.request(
            "session/list", SessionListParams(cursor=first_page.next_cursor, limit=1)
        )
    )

    # Assert
    assert [session.id for session in next_page.items] == []


@pytest.mark.asyncio
async def test_deleting_an_unknown_session_is_not_found(
    backend_contract_persistent_connection: BackendContractConnection,
    catalog_requests: list[str],
) -> None:
    """*Prepare*: An app server that stores no Session.
    *Do*: Delete a Session ID neither store knows.
    *Assert*: The delete goes through ``catalog/delete`` and fails as not found.
    """
    # Do
    with pytest.raises(AppServerResponseError) as missing:
        await backend_contract_persistent_connection.client.request(
            "session/delete",
            SessionDeleteParams(session_id="00000000-0000-0000-0000-000000000000"),
        )

    # Assert
    assert missing.value.error.code is ProtocolErrorCode.NOT_FOUND
    assert catalog_requests == [_CATALOG_DELETE]
