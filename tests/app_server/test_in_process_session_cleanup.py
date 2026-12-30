from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
import tomllib
from typing import Any

import pytest
import tomli_w

from mistralai_vibe_local_harness.vibe import HarnessSessionBusyError
from mistralai_vibe_local_harness.vibe._storage import SessionLease
from vibe.app_server import session as session_module
from vibe.app_server._execution import log_failure
from vibe.app_server._runtime import (
    ClientDescriptor,
    HarnessProcess,
    LocalHarnessOptions,
    create_harness_server,
)
from vibe.app_server._unified_harness_backend_adapter import (
    OpenedSession,
    UnifiedHarnessBackendAdapter,
    UnifiedHarnessBackendHostAdapter,
)
from vibe.app_server.client import AppServerClient, AppServerConnectionClosed
from vibe.app_server.host import AppServerHost
from vibe.app_server.local import LocalHarnessHost
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ClientInfo,
    SessionOptions,
    SessionStartParams,
)
from vibe.app_server.session import AppServerSession
from vibe.app_server.transport import memory_transport_pair


@pytest.fixture
def session_save_dir(
    config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "false")
    save_dir = tmp_path / "logs"
    config_file = config_dir / "config.toml"
    raw = tomllib.loads(config_file.read_text(encoding="utf-8"))
    raw["session_logging"] = {"enabled": True, "save_dir": str(save_dir)}
    config_file.write_text(tomli_w.dumps(raw), encoding="utf-8")
    return save_dir


def _local_options(cwd: Path) -> LocalHarnessOptions:
    return LocalHarnessOptions(
        client=ClientDescriptor(
            info=ClientInfo(name="test", version="0.1.0", entrypoint="cli"),
            capabilities=ClientCapabilities(),
        ),
        session_options=SessionOptions(cwd=str(cwd)),
    )


def _assert_lease_released(save_dir: Path, session_id: str) -> None:
    lease = SessionLease(save_dir, session_id)
    lease.acquire()
    lease.release()


def _assert_lease_busy(save_dir: Path, session_id: str) -> None:
    with pytest.raises(HarnessSessionBusyError):
        SessionLease(save_dir, session_id).acquire()


@pytest.mark.asyncio
async def test_local_harness_start_closes_server_on_read_bootstrap_failure(
    tmp_path: Path, session_save_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = LocalHarnessHost()
    opened_ids: list[str] = []

    async def fail_bootstrap(_client: AppServerClient, state: Any) -> Any:
        opened_ids.append(state.session.id)
        _assert_lease_busy(session_save_dir, state.session.id)
        raise RuntimeError("bootstrap read failed")

    monkeypatch.setattr(session_module, "_read_bootstrap", fail_bootstrap)

    try:
        with pytest.raises(RuntimeError, match="bootstrap read failed"):
            await host.start(_local_options(tmp_path))

        assert len(opened_ids) == 1
        assert all(server._shutdown_complete for server in list(host._servers))
        _assert_lease_released(session_save_dir, opened_ids[0])
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_local_harness_start_closes_server_on_ensure_attached_failure(
    tmp_path: Path, session_save_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = LocalHarnessHost()
    opened_ids: list[str] = []

    async def fail_attach(self: AppServerSession) -> AppServerClient:
        opened_ids.append(self.session_id)
        _assert_lease_busy(session_save_dir, self.session_id)
        raise RuntimeError("attach failed")

    monkeypatch.setattr(AppServerSession, "_ensure_attached", fail_attach)

    try:
        with pytest.raises(RuntimeError, match="attach failed"):
            await host.start(_local_options(tmp_path))

        assert len(opened_ids) == 1
        assert all(server._shutdown_complete for server in list(host._servers))
        _assert_lease_released(session_save_dir, opened_ids[0])
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_session_close_closes_in_process_server_when_session_stop_fails(
    tmp_path: Path, session_save_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = LocalHarnessHost()
    try:
        session = await host.start(_local_options(tmp_path))
        session_id = session.session_id
        servers = list(host._servers)
        assert len(servers) == 1
        _assert_lease_busy(session_save_dir, session_id)

        client = session._connection.current
        assert client is not None
        original_request = client.request

        async def fail_stop(method: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
            if method == "session/stop":
                raise RuntimeError("session/stop exploded")
            return await original_request(method, *args, **kwargs)

        monkeypatch.setattr(client, "request", fail_stop)

        await session.close()

        assert session._connection.current is None
        assert servers[0]._shutdown_complete
        _assert_lease_released(session_save_dir, session_id)
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_in_process_disconnect_remains_detach_only_and_closes_when_stop_exits_early(
    tmp_path: Path, session_save_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = LocalHarnessHost()
    process = HarnessProcess(services=host.services, shared=True)
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    info = ClientInfo(name="test", version="0.1.0", entrypoint="cli")
    client = AppServerClient(client_transport, run_peer=harness.serve)
    try:
        await client.initialize(info, ClientCapabilities())
        await client.notify("initialized")
        started = await client.request(
            "session/start", {"agentConfig": {"cwd": str(tmp_path)}}
        )
        session_id = started["state"]["session"]["id"]
        _assert_lease_busy(session_save_dir, session_id)

        # Ordinary client disconnect must only detach so reconnect works.
        await client.close()
        assert not harness._server._closed
        assert not harness._server._shutdown_complete
        _assert_lease_busy(session_save_dir, session_id)

        reconnected = harness.connect_client()
        original_close_root = harness._server._close_root
        close_root_calls = 0

        async def counted_close_root() -> None:
            nonlocal close_root_calls
            close_root_calls += 1
            await original_close_root()

        stop_task: asyncio.Task[dict[str, Any]] | None = None
        try:
            await reconnected.initialize(info, ClientCapabilities())
            await reconnected.notify("initialized")
            await reconnected.request(
                "session/resume",
                {"sessionId": session_id, "agentConfig": {"cwd": str(tmp_path)}},
            )

            # Simulate session/stop setting _closed = True and failing before
            # _close_root() / _after_response runs AppServer.close(), while the
            # error reply fails on the dropping connection.
            stop_exited = asyncio.Event()

            async def stop_sets_closed_before_disconnect() -> None:
                harness._server._closed = True
                raise RuntimeError("session/stop interrupted before close")

            async def fail_send_error(*_args: Any, **_kwargs: Any) -> None:
                stop_exited.set()
                raise ConnectionResetError("client disconnected during session/stop")

            monkeypatch.setattr(harness._server, "_close_root", counted_close_root)
            monkeypatch.setattr(
                harness._server,
                "_close_attached_runtime",
                stop_sets_closed_before_disconnect,
            )
            monkeypatch.setattr(harness._server, "_send_error", fail_send_error)

            stop_task = asyncio.create_task(
                reconnected.request("session/stop", {"sessionId": session_id})
            )
            await stop_exited.wait()
            await asyncio.sleep(0)
            assert harness._server._closed
            assert not harness._server._shutdown_complete
            assert close_root_calls == 0
            _assert_lease_busy(session_save_dir, session_id)
        finally:
            await reconnected.close()
            if stop_task is not None:
                with contextlib.suppress(
                    AppServerResponseError,
                    AppServerConnectionClosed,
                    asyncio.CancelledError,
                ):
                    await stop_task

        # serve_connection's finally ran AppServer.close() once and released the lease.
        assert close_root_calls == 1
        assert harness._server._shutdown_complete
        assert harness._server._root is None
        _assert_lease_released(session_save_dir, session_id)

        # Subsequent close() is a single-flight no-op.
        await harness.close()
        assert close_root_calls == 1
    finally:
        await harness.close()
        await process.close()
        await host.close()


@pytest.mark.asyncio
async def test_rollback_failed_open_closes_local_session_when_adapter_raises(
    tmp_path: Path, session_save_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = LocalHarnessHost()
    process = HarnessProcess(services=host.services, shared=True)
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    backend_host = harness._server._session_backend_host
    assert isinstance(backend_host, UnifiedHarnessBackendHostAdapter)
    opened_ids: list[str] = []

    async def fail_adapter(opened: OpenedSession, *_args: Any, **_kwargs: Any) -> Any:
        assert opened.host.runtime_type == "local"
        opened_ids.append(opened.session.session_id)
        _assert_lease_busy(session_save_dir, opened.session.session_id)
        raise RuntimeError("adapter construction failed")

    monkeypatch.setattr(backend_host, "_adapter", fail_adapter)

    try:
        await client.initialize(
            ClientInfo(name="test", version="0.1.0", entrypoint="cli"),
            ClientCapabilities(),
        )
        await client.notify("initialized")
        with pytest.raises(RuntimeError, match="adapter construction failed"):
            await backend_host.start(
                SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
            )

        assert len(opened_ids) == 1
        _assert_lease_released(session_save_dir, opened_ids[0])
    finally:
        await client.close()
        await harness.close()
        await process.close()
        await host.close()


@pytest.mark.asyncio
async def test_rollback_failed_open_closes_local_session_when_shutdown_raises(
    tmp_path: Path, session_save_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = LocalHarnessHost()
    process = HarnessProcess(services=host.services, shared=True)
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    backend_host = harness._server._session_backend_host
    assert isinstance(backend_host, UnifiedHarnessBackendHostAdapter)
    opened_ids: list[str] = []

    async def fail_prepare(
        backend: UnifiedHarnessBackendAdapter, restore: Any, *_args: Any, **_kwargs: Any
    ) -> None:
        restore.close()
        assert backend.runtime_host.runtime_type == "local"
        opened_ids.append(backend.session_id)
        _assert_lease_busy(session_save_dir, backend.session_id)
        raise RuntimeError("prepare backend failed")

    async def fail_shutdown(self: UnifiedHarnessBackendAdapter) -> None:
        del self
        raise RuntimeError("shutdown raised before closing runtime")

    monkeypatch.setattr(backend_host, "_prepare_opened_backend", fail_prepare)
    monkeypatch.setattr(UnifiedHarnessBackendAdapter, "shutdown", fail_shutdown)

    try:
        await client.initialize(
            ClientInfo(name="test", version="0.1.0", entrypoint="cli"),
            ClientCapabilities(),
        )
        await client.notify("initialized")
        with pytest.raises(RuntimeError, match="prepare backend failed"):
            await backend_host.start(
                SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
            )

        assert len(opened_ids) == 1
        _assert_lease_released(session_save_dir, opened_ids[0])
    finally:
        await client.close()
        await harness.close()
        await process.close()
        await host.close()


@pytest.mark.asyncio
async def test_concurrent_app_server_close_coalesces_without_reentering_adapter_shutdown(
    tmp_path: Path, session_save_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = LocalHarnessHost()
    process = HarnessProcess(services=host.services, shared=True)
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    info = ClientInfo(name="test", version="0.1.0", entrypoint="cli")
    client = AppServerClient(client_transport, run_peer=harness.serve)
    try:
        await client.initialize(info, ClientCapabilities())
        await client.notify("initialized")
        started = await client.request(
            "session/start", {"agentConfig": {"cwd": str(tmp_path)}}
        )
        session_id = started["state"]["session"]["id"]
        _assert_lease_busy(session_save_dir, session_id)
        await client.close()

        backend_host = harness._server._session_backend_host
        assert isinstance(backend_host, UnifiedHarnessBackendHostAdapter)
        adapter = backend_host._adapters[session_id]
        assert isinstance(adapter, UnifiedHarnessBackendAdapter)

        original_host_shutdown = backend_host.shutdown
        original_adapter_shutdown = adapter.shutdown
        host_shutdown_calls = 0
        adapter_shutdown_calls = 0
        active_adapter_shutdowns = 0
        max_concurrent_adapter_shutdowns = 0
        adapter_entered = asyncio.Event()
        release_adapter = asyncio.Event()

        async def gated_host_shutdown() -> None:
            nonlocal host_shutdown_calls
            host_shutdown_calls += 1
            await original_host_shutdown()

        async def gated_adapter_shutdown(*args: Any, **kwargs: Any) -> None:
            nonlocal adapter_shutdown_calls
            nonlocal active_adapter_shutdowns
            nonlocal max_concurrent_adapter_shutdowns
            adapter_shutdown_calls += 1
            active_adapter_shutdowns += 1
            max_concurrent_adapter_shutdowns = max(
                max_concurrent_adapter_shutdowns, active_adapter_shutdowns
            )
            adapter_entered.set()
            try:
                await release_adapter.wait()
                await original_adapter_shutdown(*args, **kwargs)
            finally:
                active_adapter_shutdowns -= 1

        monkeypatch.setattr(backend_host, "shutdown", gated_host_shutdown)
        monkeypatch.setattr(adapter, "shutdown", gated_adapter_shutdown)

        first_close = asyncio.create_task(harness.close())
        await adapter_entered.wait()

        second_close = asyncio.create_task(harness.close())
        await asyncio.sleep(0)
        assert not second_close.done()
        assert host_shutdown_calls == 1
        assert adapter_shutdown_calls == 1
        assert max_concurrent_adapter_shutdowns == 1

        release_adapter.set()
        await asyncio.gather(first_close, second_close)

        assert host_shutdown_calls == 1
        assert adapter_shutdown_calls == 1
        assert max_concurrent_adapter_shutdowns == 1
        assert harness._server._shutdown_complete
        assert harness._server._root is None
        _assert_lease_released(session_save_dir, session_id)

        # Calling close() again is a single-flight no-op.
        await harness.close()
        assert host_shutdown_calls == 1
        assert adapter_shutdown_calls == 1
    finally:
        await harness.close()
        await process.close()
        await host.close()


@pytest.mark.asyncio
async def test_failed_app_server_close_is_single_flight_and_does_not_reenter_shutdown(
    tmp_path: Path, session_save_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = LocalHarnessHost()
    process = HarnessProcess(services=host.services, shared=True)
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    info = ClientInfo(name="test", version="0.1.0", entrypoint="cli")
    client = AppServerClient(client_transport, run_peer=harness.serve)
    backend_host = harness._server._session_backend_host
    assert isinstance(backend_host, UnifiedHarnessBackendHostAdapter)
    original_host_shutdown = backend_host.shutdown
    try:
        await client.initialize(info, ClientCapabilities())
        await client.notify("initialized")
        started = await client.request(
            "session/start", {"agentConfig": {"cwd": str(tmp_path)}}
        )
        session_id = started["state"]["session"]["id"]
        _assert_lease_busy(session_save_dir, session_id)
        await client.close()

        host_shutdown_calls = 0

        async def fail_host_shutdown() -> None:
            nonlocal host_shutdown_calls
            host_shutdown_calls += 1
            raise RuntimeError("shutdown boom")

        monkeypatch.setattr(backend_host, "shutdown", fail_host_shutdown)

        with pytest.raises(RuntimeError, match="shutdown boom"):
            await harness.close()

        assert host_shutdown_calls == 1
        assert harness._server._closed
        assert harness._server._shutdown_complete
        assert harness._server._root is None

        # A second close() does not re-enter one-shot local host shutdown.
        await harness.close()
        assert host_shutdown_calls == 1
    finally:
        await original_host_shutdown()
        await harness.close()
        await process.close()
        await host.close()


@pytest.mark.asyncio
async def test_base_exception_group_during_open_cleanup_preserves_original_error(
    tmp_path: Path,
    session_save_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    host = LocalHarnessHost()
    cleanup_calls = 0

    def _shutdown_group() -> BaseExceptionGroup[BaseException]:
        return BaseExceptionGroup(
            "App server shutdown failed",
            [asyncio.CancelledError(), RuntimeError("cleanup boom")],
        )

    async def fail_bootstrap(_client: AppServerClient, _state: Any) -> Any:
        raise ValueError("bootstrap read failed")

    async def fail_close_server(self: Any) -> None:
        nonlocal cleanup_calls
        cleanup_calls += 1
        raise _shutdown_group()

    monkeypatch.setattr(session_module, "_read_bootstrap", fail_bootstrap)
    monkeypatch.setattr(
        "vibe.app_server._runtime.HarnessServer.close", fail_close_server
    )

    try:
        with (
            caplog.at_level(logging.WARNING, logger="vibe"),
            pytest.raises(ValueError, match="bootstrap read failed"),
        ):
            await host.start(_local_options(tmp_path))

        assert cleanup_calls >= 1
        assert any(
            "Could not close" in record.getMessage() for record in caplog.records
        )
    finally:
        monkeypatch.undo()
        await host.close()


@pytest.mark.asyncio
async def test_base_exception_group_during_connect_and_start_cleanup_preserves_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _shutdown_group() -> BaseExceptionGroup[BaseException]:
        return BaseExceptionGroup(
            "App server shutdown failed",
            [asyncio.CancelledError(), RuntimeError("cleanup boom")],
        )

    # 1. AppServerHost.connect() cleanup failure must not mask initialize error.
    client_transport, server_transport = memory_transport_pair()
    client = AppServerClient(client_transport)

    async def fail_initialize(*_args: Any, **_kwargs: Any) -> Any:
        raise ValueError("initialize failed")

    async def fail_close_server() -> None:
        raise _shutdown_group()

    monkeypatch.setattr(client, "initialize", fail_initialize)
    try:
        with (
            caplog.at_level(logging.WARNING, logger="vibe"),
            pytest.raises(ValueError, match="initialize failed"),
        ):
            await AppServerHost.connect(
                client,
                client_info=ClientInfo(name="test", version="0.1.0", entrypoint="cli"),
                capabilities=ClientCapabilities(),
                close_server=fail_close_server,
            )
    finally:
        await server_transport.close()

    # 2. AppServerSession.start() cleanup failure must not mask open_session error.
    class _FakeHost:
        async def open_session(self) -> AppServerSession:
            raise ValueError("open_session failed")

        async def close(self) -> None:
            raise _shutdown_group()

    async def fake_connect(*_args: Any, **_kwargs: Any) -> Any:
        return _FakeHost()

    monkeypatch.setattr(AppServerHost, "connect", classmethod(fake_connect))
    with pytest.raises(ValueError, match="open_session failed"):
        await AppServerSession.start(
            client,
            client_info=ClientInfo(name="test", version="0.1.0", entrypoint="cli"),
            capabilities=ClientCapabilities(),
        )

    assert any("Could not close" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_log_failure_swallows_non_fatal_groups_and_propagates_interrupt_exit_cancel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _NonFatalBaseError(BaseException):
        pass

    async def _raise(exc: BaseException) -> None:
        raise exc

    with caplog.at_level(logging.WARNING, logger="vibe"):
        # Non-fatal BaseExceptionGroup (ExceptionGroup) is logged and swallowed.
        caplog.clear()
        await log_failure(
            _raise(BaseExceptionGroup("shutdown", [RuntimeError("boom")])),
            "shut down cleanly",
        )
        assert any(
            "Could not shut down cleanly" in record.getMessage()
            for record in caplog.records
        )

        # BaseExceptionGroup with only non-fatal BaseExceptions is also logged and swallowed.
        caplog.clear()
        await log_failure(
            _raise(
                BaseExceptionGroup(
                    "shutdown", [_NonFatalBaseError("weird"), RuntimeError("boom")]
                )
            ),
            "shut down non-fatal base",
        )
        assert any(
            "Could not shut down non-fatal base" in record.getMessage()
            for record in caplog.records
        )

        # Direct KeyboardInterrupt, SystemExit, and CancelledError propagate untouched.
        for fatal in (KeyboardInterrupt(), SystemExit(2), asyncio.CancelledError()):
            caplog.clear()
            with pytest.raises(type(fatal)):
                await log_failure(_raise(fatal), "direct fatal")
            assert not caplog.records

        # BaseExceptionGroup containing KeyboardInterrupt logs the non-fatal part and propagates.
        caplog.clear()
        with pytest.raises(KeyboardInterrupt):
            await log_failure(
                _raise(
                    BaseExceptionGroup(
                        "shutdown", [KeyboardInterrupt(), RuntimeError("cleanup boom")]
                    )
                ),
                "interrupt during cleanup",
            )
        assert any(
            "Could not interrupt during cleanup" in record.getMessage()
            for record in caplog.records
        )

        # BaseExceptionGroup containing SystemExit logs the non-fatal part and propagates.
        caplog.clear()
        with pytest.raises(SystemExit) as exit_info:
            await log_failure(
                _raise(
                    BaseExceptionGroup(
                        "shutdown", [SystemExit(3), RuntimeError("cleanup boom")]
                    )
                ),
                "exit during cleanup",
            )
        assert exit_info.value.code == 3
        assert any(
            "Could not exit during cleanup" in record.getMessage()
            for record in caplog.records
        )

        # BaseExceptionGroup containing CancelledError logs the non-fatal part and propagates.
        caplog.clear()
        with pytest.raises(asyncio.CancelledError):
            await log_failure(
                _raise(
                    BaseExceptionGroup(
                        "shutdown",
                        [asyncio.CancelledError(), RuntimeError("cleanup boom")],
                    )
                ),
                "cancel during cleanup",
            )
        assert any(
            "Could not cancel during cleanup" in record.getMessage()
            for record in caplog.records
        )

        # BaseExceptionGroup with multiple fatal exceptions propagates the fatal subgroup.
        caplog.clear()
        with pytest.raises(BaseExceptionGroup) as group_info:
            await log_failure(
                _raise(
                    BaseExceptionGroup(
                        "shutdown",
                        [
                            KeyboardInterrupt(),
                            SystemExit(4),
                            RuntimeError("cleanup boom"),
                        ],
                    )
                ),
                "multiple fatal during cleanup",
            )
        assert [type(exc) for exc in group_info.value.exceptions] == [
            KeyboardInterrupt,
            SystemExit,
        ]
        assert any(
            "Could not multiple fatal during cleanup" in record.getMessage()
            for record in caplog.records
        )
