from __future__ import annotations

import argparse
import asyncio
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from threading import Event
import tracemalloc
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from tests.stubs.process_services import fake_process_services
from vibe.app_server import _serving, stdio
from vibe.app_server._agent_socket import AgentSocketMount
from vibe.app_server._process_services import ProcessServices, StartupTiming
from vibe.app_server._runtime import HarnessProcess, HarnessServer
from vibe.app_server.transport import (
    InvalidJsonRpcMessage,
    MemoryJsonRpcTransport,
    StdioJsonRpcTransport,
)


class BlockingWriter:
    def __init__(self, failure: str | None = None) -> None:
        self.output = BytesIO()
        self.started = Event()
        self.release = Event()
        self.failure = failure

    def write(self, data: bytes) -> int:
        self.started.set()
        if not self.release.wait(timeout=2):
            raise TimeoutError("test writer was not released")
        if self.failure == "write":
            raise OSError("write failed")
        return self.output.write(data)

    def flush(self) -> None:
        if self.failure == "flush":
            raise OSError("flush failed")
        self.output.flush()


class CountingWriter(BytesIO):
    def __init__(self) -> None:
        super().__init__()
        self.flush_count = 0

    def flush(self) -> None:
        self.flush_count += 1
        super().flush()


def _stub_stdio_main(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    served: list[object] = []
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    monkeypatch.setattr(
        stdio.asyncio,
        "run",
        lambda coroutine: served.append(coroutine) or coroutine.close(),
    )
    monkeypatch.setattr(
        stdio,
        "parse_arguments",
        lambda _argv: argparse.Namespace(
            plugin_mcp=False,
            experimental_harness=False,
            legacy_harness=False,
            multiplex=False,
            additional_builtin_plugin_roots=[],
            cli_plugins=False,
            agent_socket=None,
            shared=False,
            disable_external_monitoring=False,
            no_target_preload=False,
        ),
    )
    monkeypatch.setattr(
        "vibe.core.config.harness_files.init_harness_files_manager", lambda *_: None
    )
    monkeypatch.setattr("vibe.observability.logging.init_file_logging", lambda _: None)
    monkeypatch.setattr(stdio, "_neutralize_stdout", lambda: None)
    monkeypatch.setattr("setproctitle.setproctitle", lambda _: None)
    monkeypatch.setattr("vibe.core.config.load_dotenv_values", lambda: None)
    monkeypatch.setattr(
        "vibe.core.utils.windows_asyncio.silence_proactor_transport_teardown_warnings",
        lambda: None,
    )
    return served


def test_stdio_main_names_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    titles: list[str] = []
    _stub_stdio_main(monkeypatch)
    monkeypatch.setattr("setproctitle.setproctitle", titles.append)

    stdio.main()

    assert titles == ["vibe-app-server"]


def test_stdio_main_starts_when_naming_the_process_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(_: str) -> None:
        raise OSError("cannot rename")

    served = _stub_stdio_main(monkeypatch)
    monkeypatch.setattr("setproctitle.setproctitle", fail)

    stdio.main()

    assert len(served) == 1


def test_stdio_main_preserves_the_clients_shell_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "/user/bin")
    _stub_stdio_main(monkeypatch)
    stdio.main()
    assert os.environ["PATH"] == "/user/bin"


@pytest.mark.asyncio
@pytest.mark.parametrize("left_behind", [True, False])
async def test_serving_finishes_worktree_reaps_an_earlier_process_left(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, left_behind: bool
) -> None:
    """A reap left by a process that exited mid-cleanup is picked up at
    startup; a process with no managed worktree starts no worker for it, even
    once the claims' lock files exist.
    """
    trash = config_dir / "worktrees" / ".trash"
    trash.mkdir(parents=True)
    claims = config_dir / "worktrees" / ".claims"
    claims.mkdir()
    (claims / ".prune").touch()
    (claims / ".registry").touch()
    if left_behind:
        (trash / "interrupted").mkdir()
    services = fake_process_services()
    sweeps: list[object] = []
    monkeypatch.setattr(services.worktrees, "sweep", lambda **kw: sweeps.append(kw))
    timing_handoffs: list[StartupTiming | None] = []

    def create(
        _cls: type[ProcessServices], *, startup_timing: StartupTiming | None = None
    ) -> ProcessServices:
        timing_handoffs.append(startup_timing)
        return services

    monkeypatch.setattr(ProcessServices, "create", classmethod(create))
    monkeypatch.setattr(
        "vibe.app_server._worktree_housekeeping.STARTUP_SWEEP_DELAY_S", 0.0
    )

    async def serve_briefly(*_args: object, **_kwargs: object) -> None:
        pending = services.worktrees._startup_sweep
        assert pending is not None
        await asyncio.wait_for(pending[1], 2.0)

    monkeypatch.setattr(_serving, "serve_with", serve_briefly)

    await stdio._serve(
        cast(Any, None),
        multiplex=True,
        additional_builtin_plugin_roots=(),
        agent_socket=None,
        tune_gc=False,
        startup_started_at=1.0,
    )

    assert timing_handoffs == [StartupTiming(1.0, "multiplex")]
    assert len(sweeps) == (1 if left_behind else 0)


@pytest.mark.asyncio
async def test_serving_cancels_deferred_worktree_sweep_on_early_exit(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
    trash = config_dir / "worktrees" / ".trash" / "interrupted"
    trash.mkdir(parents=True)
    services = fake_process_services()
    sweeps: list[object] = []
    monkeypatch.setattr(services.worktrees, "sweep", lambda **kw: sweeps.append(kw))
    monkeypatch.setattr(
        ProcessServices, "create", classmethod(lambda _cls, **_kw: services)
    )
    monkeypatch.setattr(
        "vibe.app_server._worktree_housekeeping.STARTUP_SWEEP_DELAY_S", 60.0
    )
    monkeypatch.setattr(_serving, "serve_with", AsyncMock())

    await asyncio.wait_for(
        stdio._serve(
            cast(Any, None),
            multiplex=True,
            additional_builtin_plugin_roots=(),
            agent_socket=None,
            tune_gc=False,
        ),
        2.0,
    )

    assert sweeps == []


@pytest.mark.parametrize("plugin_mcp", [False, True])
@pytest.mark.parametrize("serving_failed", [False, True])
def test_stdio_main_neutralizes_stdout_after_serving(
    monkeypatch: pytest.MonkeyPatch, plugin_mcp: bool, serving_failed: bool
) -> None:
    neutralized = False

    def run(coroutine: Any) -> None:
        coroutine.close()
        if serving_failed:
            raise OSError("stdio disconnected")

    def neutralize_stdout() -> None:
        nonlocal neutralized
        neutralized = True

    _stub_stdio_main(monkeypatch)
    monkeypatch.setattr(
        stdio,
        "parse_arguments",
        lambda _argv: argparse.Namespace(
            plugin_mcp=plugin_mcp,
            multiplex=False,
            additional_builtin_plugin_roots=[],
            cli_plugins=False,
            agent_socket=None,
            shared=False,
            disable_external_monitoring=False,
            no_target_preload=False,
        ),
    )
    monkeypatch.setattr(
        "vibe.core.config.harness_files.init_harness_files_manager", lambda *_: None
    )
    monkeypatch.setattr("vibe.observability.logging.init_file_logging", lambda _: None)
    monkeypatch.setattr(stdio.asyncio, "run", run)
    monkeypatch.setattr(stdio, "_neutralize_stdout", neutralize_stdout)
    monkeypatch.setattr("vibe.core.config.load_dotenv_values", lambda: None)
    monkeypatch.setattr(
        "vibe.core.utils.windows_asyncio.silence_proactor_transport_teardown_warnings",
        lambda: None,
    )

    if serving_failed:
        with pytest.raises(OSError, match="stdio disconnected"):
            stdio.main()
    else:
        stdio.main()

    assert neutralized


@pytest.mark.asyncio
async def test_stdio_server_creates_the_harness_behind_its_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = AsyncMock(spec=HarnessServer)
    factory = AsyncMock(return_value=harness)
    monkeypatch.setattr("vibe.app_server._serving.create_harness_server", factory)
    warmed: list[HarnessProcess] = []
    monkeypatch.setattr(
        HarnessProcess, "start_connector_warm_up", lambda self: warmed.append(self)
    )

    await stdio.serve_stdio(reader=BytesIO(), writer=BytesIO())

    assert warmed == []
    factory.assert_awaited_once()
    call = factory.await_args
    assert call is not None
    args, kwargs = call
    assert isinstance(args[0], StdioJsonRpcTransport)
    assert kwargs["transport_kind"] == "stdio"
    assert isinstance(kwargs["process"], HarnessProcess)
    assert kwargs["warm_connectors"] is True
    harness.serve.assert_awaited_once_with()


def test_stdio_arguments_take_the_hidden_agent_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["vibe-app-server", "--agent-socket", "/tmp/agent.sock"]
    )

    arguments = stdio.parse_arguments()

    assert arguments.agent_socket == Path("/tmp/agent.sock")
    assert arguments.multiplex is False


@pytest.mark.asyncio
async def test_stdio_server_with_an_agent_socket_mounts_it_in_its_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = AsyncMock(spec=HarnessServer)
    factory = AsyncMock(return_value=harness)
    monkeypatch.setattr("vibe.app_server._serving.create_harness_server", factory)
    built: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "vibe.app_server._serving.HarnessProcess", lambda **kwargs: built.append(kwargs)
    )
    mount = AgentSocketMount(Path("/tmp/agent.sock"))

    await stdio.serve_stdio(reader=BytesIO(), writer=BytesIO(), agent_socket=mount)

    ((kwargs),) = built
    assert kwargs["agent_socket"] is mount
    assert kwargs["additional_builtin_plugin_roots"] == ()
    assert isinstance(kwargs["services"], ProcessServices)
    harness.serve.assert_awaited_once_with()


def test_stdio_arguments_collect_every_builtin_plugin_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "vibe-app-server",
            "--additional-builtin-plugin-root",
            "/bundle/plugins",
            "--additional-builtin-plugin-root",
            "/bundle/more-plugins",
        ],
    )

    arguments = stdio.parse_arguments()

    assert arguments.additional_builtin_plugin_roots == [
        Path("/bundle/plugins"),
        Path("/bundle/more-plugins"),
    ]


def test_stdio_arguments_add_the_cli_plugin_root_only_when_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._plugins import packaged_cli_plugin_root

    monkeypatch.setattr(
        sys,
        "argv",
        ["vibe-app-server", "--cli-plugins", "--additional-builtin-plugin-root", "/b"],
    )
    asked = stdio._builtin_plugin_roots(stdio.parse_arguments())
    monkeypatch.setattr(sys, "argv", ["vibe-app-server"])
    default = stdio._builtin_plugin_roots(stdio.parse_arguments())

    assert asked == [packaged_cli_plugin_root(), Path("/b")]
    assert default == []


@pytest.mark.asyncio
async def test_stdio_transport_reads_json_lines() -> None:
    reader = BytesIO(
        b'{"jsonrpc":"2.0","method":"first"}\n{"jsonrpc":"2.0","method":"second"}\n'
    )
    transport = StdioJsonRpcTransport(reader, BytesIO())

    messages = [message async for message in transport.messages()]

    assert [message["method"] for message in messages] == ["first", "second"]
    await transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b"{\n", "Malformed JSON-RPC message"),
        (b"[]\n", "JSON-RPC messages must be objects"),
    ],
)
async def test_stdio_transport_rejects_invalid_messages(raw: bytes, error: str) -> None:
    transport = StdioJsonRpcTransport(BytesIO(raw), BytesIO())

    with pytest.raises(InvalidJsonRpcMessage, match=error):
        await anext(transport.messages())

    await transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "error"),
    [("{", "Malformed JSON-RPC message"), ("[]", "JSON-RPC messages must be objects")],
)
async def test_memory_transport_rejects_invalid_messages(raw: str, error: str) -> None:
    incoming: asyncio.Queue[str | None] = asyncio.Queue()
    outgoing: asyncio.Queue[str | None] = asyncio.Queue()
    transport = MemoryJsonRpcTransport(incoming, outgoing)
    await incoming.put(raw)

    with pytest.raises(InvalidJsonRpcMessage, match=error):
        await anext(transport.messages())

    await transport.close()


@pytest.mark.asyncio
async def test_stdio_transport_uses_one_ordered_writer() -> None:
    output = BytesIO()
    transport = StdioJsonRpcTransport(BytesIO(), output, outbox_size=1)

    await transport.send({"jsonrpc": "2.0", "id": 1, "result": {}})
    notification = asyncio.create_task(
        transport.send({"jsonrpc": "2.0", "method": "turn/started"})
    )
    await notification
    await transport.close()

    messages = [json.loads(line) for line in output.getvalue().splitlines()]
    assert messages == [
        {"jsonrpc": "2.0", "id": 1, "result": {}},
        {"jsonrpc": "2.0", "method": "turn/started"},
    ]


@pytest.mark.asyncio
async def test_stdio_healthy_send_avoids_admission_lock_and_pressure_counters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = BytesIO()
    transport = StdioJsonRpcTransport(BytesIO(), output)
    acquire = AsyncMock(wraps=transport._send_lock.acquire)
    monkeypatch.setattr(transport._send_lock, "acquire", acquire)

    for index in range(16):
        await transport.send({"id": index})
    await transport.close()

    acquire.assert_not_awaited()
    assert transport._high_water_senders == 0
    assert transport._pressure_report is None
    assert transport._max_encoded_line_bytes == len(b'{"id":10}\n')
    assert [json.loads(line)["id"] for line in output.getvalue().splitlines()] == list(
        range(16)
    )


async def _until_set_or_done(signal: asyncio.Event, task: asyncio.Task[Any]) -> None:
    """Return once *signal* is set or *task* has ended, whichever comes first."""
    probe = asyncio.create_task(signal.wait())
    try:
        await asyncio.wait((probe, task), return_when=asyncio.FIRST_COMPLETED)
    finally:
        probe.cancel()
        await asyncio.gather(probe, return_exceptions=True)


@pytest.mark.asyncio
async def test_stdio_fast_path_cannot_overtake_a_waiting_sender(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer = BlockingWriter()
    transport = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=1)
    waiting = asyncio.Event()
    release = asyncio.Event()
    enqueue = transport._enqueue

    async def pause(
        item: bytes | None, task: asyncio.Task[None], **kwargs: Any
    ) -> None:
        if item == b'{"id":2}\n':
            waiting.set()
            await release.wait()
        await enqueue(item, task, **kwargs)

    monkeypatch.setattr(transport, "_enqueue", pause)
    # The writer has taken message 1 out of the outbox, which then has room.
    outbox_get = transport._outbox.get
    drained = asyncio.Event()

    async def take() -> bytes | None:
        item = await outbox_get()
        if item == b'{"id":1}\n':
            drained.set()
        return item

    monkeypatch.setattr(transport._outbox, "get", take)
    # A sender is waiting for the admission lock its predecessor holds.
    lock_acquire = transport._send_lock.acquire
    queued = asyncio.Event()

    async def acquire() -> bool:
        if transport._send_lock.locked():
            queued.set()
        return await lock_acquire()

    monkeypatch.setattr(transport._send_lock, "acquire", acquire)
    pending: list[asyncio.Task[None]] = []
    try:
        await transport.send({"id": 0})
        assert await asyncio.to_thread(writer.started.wait, 1)
        await transport.send({"id": 1})
        pending.append(asyncio.create_task(transport.send({"id": 2})))
        await asyncio.wait_for(waiting.wait(), 1)
        writer.release.set()
        await drained.wait()
        assert transport._outbox.empty()
        pending.append(asyncio.create_task(transport.send({"id": 3})))
        await _until_set_or_done(queued, pending[1])
        assert queued.is_set()
        assert not pending[1].done()
        release.set()
        await asyncio.gather(*pending)
    finally:
        writer.release.set()
        release.set()
        await asyncio.gather(*pending, return_exceptions=True)
        await transport.close()
    assert [
        json.loads(line)["id"] for line in writer.output.getvalue().splitlines()
    ] == [0, 1, 2, 3]


@pytest.mark.asyncio
async def test_stdio_transport_bounds_pending_output() -> None:
    writer = BlockingWriter()
    transport = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=1)

    await transport.send({"id": 1})
    assert await asyncio.to_thread(writer.started.wait, 1)
    await transport.send({"id": 2})
    pending = asyncio.create_task(transport.send({"id": 3}))
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert not pending.done()

    writer.release.set()
    await asyncio.wait_for(pending, timeout=1)
    await asyncio.wait_for(transport.close(), timeout=1)

    messages = [json.loads(line) for line in writer.output.getvalue().splitlines()]
    assert messages == [{"id": 1}, {"id": 2}, {"id": 3}]


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", range(3))
async def test_stdio_transport_bounds_encoding_behind_a_blocked_writer(
    monkeypatch: pytest.MonkeyPatch, repeat: int
) -> None:
    writer = BlockingWriter()
    transport = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=2)
    payload = {"result": "x" * 65536}
    dumps = json.dumps
    encoded = 0

    def record(message: Any, **kwargs: Any) -> str:
        nonlocal encoded
        if message is payload:
            encoded += 1
        return dumps(message, **kwargs)

    monkeypatch.setattr(json, "dumps", record)
    pending: list[asyncio.Task[None]] = []
    try:
        await transport.send(payload)
        assert await asyncio.to_thread(writer.started.wait, 1)
        await transport.send(payload)
        await transport.send(payload)
        pending = [asyncio.create_task(transport.send(payload)) for _ in range(128)]
        # All senders run up to their first suspension before this barrier.
        barrier = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(barrier.set_result, None)
        await barrier
        print(f"repeat={repeat} encoded_lines={encoded} blocked_senders={len(pending)}")
        assert encoded <= 4
    finally:
        writer.release.set()
        await asyncio.gather(*pending)
        await transport.close()
    messages = [json.loads(line) for line in writer.output.getvalue().splitlines()]
    assert messages == [payload] * 131


@pytest.mark.asyncio
async def test_stdio_transport_batches_messages_queued_behind_a_write() -> None:
    writer = BlockingWriter()
    transport = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=8)
    writes: list[bytes] = []
    write = writer.write

    def record(data: bytes) -> int:
        writes.append(data)
        return write(data)

    writer.write = record  # type: ignore[method-assign]
    await transport.send({"id": 1})
    assert await asyncio.to_thread(writer.started.wait, 1)
    for index in range(2, 6):
        await transport.send({"id": index})
    writer.release.set()
    await asyncio.wait_for(transport.close(), timeout=1)

    assert [len(data.splitlines()) for data in writes] == [1, 4]
    messages = [json.loads(line) for line in writer.output.getvalue().splitlines()]
    assert messages == [{"id": index} for index in range(1, 6)]


class SizeOnlyWriter:
    """A stdout that keeps only how many bytes it got, so it holds no message itself."""

    def __init__(self) -> None:
        self.size = 0
        self.started = Event()
        self.release = Event()

    def write(self, data: bytes) -> int:
        self.started.set()
        if not self.release.wait(timeout=2):
            raise TimeoutError("test writer was not released")
        self.size += len(data)
        return len(data)

    def flush(self) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("count", "size"), [(1, 8 * 1024 * 1024), (4, 2 * 1024 * 1024)]
)
async def test_stdio_transport_keeps_no_written_burst_while_idle(
    count: int, size: int
) -> None:
    writer = SizeOnlyWriter()
    transport = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=8)
    await transport.send({"id": 0})
    assert await asyncio.to_thread(writer.started.wait, 1)
    text = "x" * size

    tracemalloc.start()
    try:
        for index in range(count):
            await transport.send({"id": index + 1, "result": text})
        writer.release.set()
        async with asyncio.timeout(5):
            while writer.size < count * size:
                await asyncio.sleep(0.01)
        # The writer lets go once its thread hop returns; a writer that keeps the burst
        # holds it until the next message, so the memory never drops before the deadline.
        deadline = asyncio.get_running_loop().time() + 2
        held, _ = tracemalloc.get_traced_memory()
        while held >= 1024 * 1024 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
            held, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        await transport.close()

    assert held < 1024 * 1024


@pytest.mark.asyncio
async def test_stdio_transport_writes_every_byte_of_a_mixed_burst_in_order() -> None:
    writer = BlockingWriter()
    transport = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=8)
    writes: list[bytes] = []
    write = writer.write

    def record(data: bytes) -> int:
        writes.append(data)
        return write(data)

    writer.write = record  # type: ignore[method-assign]
    sizes = [1, 3 * 1024 * 1024, 2, 2, 512 * 1024, 7, 1024 * 1024, 5]
    messages = [{"id": i, "result": "y" * n} for i, n in enumerate(sizes)]

    await transport.send(messages[0])
    assert await asyncio.to_thread(writer.started.wait, 1)
    for message in messages[1:]:
        await transport.send(message)
    writer.release.set()
    await asyncio.wait_for(transport.close(), timeout=5)

    expected = b"".join(
        json.dumps(message, separators=(",", ":")).encode() + b"\n"
        for message in messages
    )
    assert [len(data.splitlines()) for data in writes] == [1, len(messages) - 1]
    assert writer.output.getvalue() == expected


def test_stdio_transport_rejects_unbounded_outbox() -> None:
    with pytest.raises(ValueError, match="outbox_size must be positive"):
        StdioJsonRpcTransport(BytesIO(), BytesIO(), outbox_size=0)


@pytest.mark.asyncio
async def test_stdio_transport_send_propagates_write_failure_from_full_outbox() -> None:
    writer = BlockingWriter(failure="write")
    transport = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=1)

    await transport.send({"id": 1})
    assert await asyncio.to_thread(writer.started.wait, 1)
    await transport.send({"id": 2})
    pending = asyncio.create_task(transport.send({"id": 3}))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not pending.done()

    writer.release.set()
    with pytest.raises(OSError, match="write failed"):
        await asyncio.wait_for(pending, timeout=1)
    with pytest.raises(OSError, match="write failed"):
        await asyncio.wait_for(transport.close(), timeout=1)


@pytest.mark.asyncio
async def test_stdio_close_propagates_flush_failure_from_full_outbox() -> None:
    writer = BlockingWriter(failure="flush")
    transport = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=1)

    await transport.send({"id": 1})
    assert await asyncio.to_thread(writer.started.wait, 1)
    await transport.send({"id": 2})
    closing = asyncio.create_task(transport.close())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not closing.done()

    writer.release.set()
    with pytest.raises(OSError, match="flush failed"):
        await asyncio.wait_for(closing, timeout=1)


@pytest.mark.asyncio
async def test_blocked_output_keeps_real_dispatch_and_peer_control_progress(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from vibe.app_server._dispatch import DispatchResult
    from vibe.app_server._runtime import create_harness_server
    from vibe.app_server.multiplex import serve_multiplexed
    from vibe.app_server.protocol import EmptyResponse
    from vibe.app_server.server import AppServer, _ClientRequest
    from vibe.app_server.transport import memory_transport_pair

    peer, incoming = memory_transport_pair()
    writer = BlockingWriter()
    writer.release.set()
    output = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=2)
    servers: list[AppServer] = []
    interrupted = asyncio.Event()
    dispatched = 0

    class DuplexTransport:
        send = output.send
        messages = incoming.messages
        close = output.close

    async def factory(channel: Any, _options: Any) -> Any:
        harness = await create_harness_server(
            channel,
            transport_kind="stdio",
            process=HarnessProcess(services=process_services),
        )
        servers.append(harness._server)
        return harness

    async def dispatch(self: AppServer, method: str, _params: Any) -> DispatchResult:
        nonlocal dispatched
        if method == "turn/interrupt":
            interrupted.set()
        dispatched += 1
        return DispatchResult(EmptyResponse())

    monkeypatch.setattr(AppServer, "_dispatch_request", dispatch)
    serving = asyncio.create_task(serve_multiplexed(DuplexTransport(), factory))

    async def send(channel: str, message: dict[str, Any]) -> None:
        await peer.send({"channelId": channel, "message": message})

    try:
        async with asyncio.timeout(2):
            for channel in ("1", "2"):
                await send(
                    channel,
                    {
                        "jsonrpc": "2.0",
                        "id": "initialize",
                        "method": "initialize",
                        "params": {
                            "clientInfo": {"name": "pressure-test", "version": "1"}
                        },
                    },
                )
                while len(writer.output.getvalue().splitlines()) < int(channel):
                    await asyncio.sleep(0.001)
                await send(
                    channel, {"jsonrpc": "2.0", "method": "initialized", "params": {}}
                )
            writer.started.clear()
            writer.release.clear()
            for index in range(64):
                await send(
                    "1",
                    {
                        "jsonrpc": "2.0",
                        "id": index,
                        "method": "projects/list",
                        "params": {},
                    },
                )
            assert await asyncio.to_thread(writer.started.wait, 1)
            while dispatched < 64:
                await asyncio.sleep(0)
            response = asyncio.get_running_loop().create_future()
            servers[1]._client_requests[7] = _ClientRequest(
                method="tools/call", answer=response
            )
            await send("2", {"jsonrpc": "2.0", "id": 7, "result": {"output": "done"}})
            await send(
                "2",
                {
                    "jsonrpc": "2.0",
                    "id": "interrupt",
                    "method": "turn/interrupt",
                    "params": {},
                },
            )
            await asyncio.wait_for(response, 0.5)
            await asyncio.wait_for(interrupted.wait(), 0.5)
            await peer.send({"channelId": "2", "message": None})
            while not servers[1]._shutdown_complete:
                await asyncio.sleep(0)
            assert not writer.release.is_set()
            writer.release.set()
            while output._pending_senders:
                await asyncio.sleep(0)
        await peer.close()
        await asyncio.wait_for(serving, 2)
    finally:
        writer.release.set()
        await peer.close()
        await asyncio.wait_for(serving, 2)
    frames = [json.loads(line) for line in writer.output.getvalue().splitlines()]
    assert [
        frame["message"]["id"]
        for frame in frames
        if frame["channelId"] == "1" and frame["message"] is not None
    ][1:] == list(range(64))
    assert {"channelId": "2", "message": None} in frames
    assert {"channelId": "1", "message": None} in frames


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_active", [True, False])
async def test_stdio_cancel_releases_encoding_admission(cancel_active: bool) -> None:
    writer = BlockingWriter()
    transport = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=1)
    pending: list[asyncio.Task[None]] = []
    try:
        await transport.send({"id": 0})
        assert await asyncio.to_thread(writer.started.wait, 1)
        await transport.send({"id": 1})
        pending = [asyncio.create_task(transport.send({"id": i})) for i in (2, 3, 4)]
        await asyncio.sleep(0)
        cancelled = pending[0 if cancel_active else 1]
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        writer.release.set()
        await asyncio.wait_for(
            asyncio.gather(*(task for task in pending if task is not cancelled)), 1
        )
    finally:
        writer.release.set()
        await asyncio.gather(*pending, return_exceptions=True)
        await transport.close()
    assert [
        json.loads(line)["id"] for line in writer.output.getvalue().splitlines()
    ] == ([0, 1, 3, 4] if cancel_active else [0, 1, 2, 4])
    assert transport._pending_senders == 0
    assert not transport._send_lock.locked()


@pytest.mark.asyncio
async def test_stdio_close_racing_encoding_waiters_flushes_admitted_output() -> None:
    writer = BlockingWriter()
    transport = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=1)
    await transport.send({"id": 0})
    assert await asyncio.to_thread(writer.started.wait, 1)
    await transport.send({"id": 1})
    pending = [asyncio.create_task(transport.send({"id": i})) for i in (2, 3, 4)]
    await asyncio.sleep(0)
    closing = asyncio.create_task(transport.close())
    await asyncio.sleep(0)
    writer.release.set()
    results = await asyncio.wait_for(
        asyncio.gather(*pending, return_exceptions=True), 1
    )
    await asyncio.wait_for(closing, 1)
    assert results[0] is None
    assert all(isinstance(result, RuntimeError) for result in results[1:])
    assert [
        json.loads(line)["id"] for line in writer.output.getvalue().splitlines()
    ] == [0, 1, 2]
    assert transport._pending_senders == 0
    assert transport._pressure_report is None


@pytest.mark.asyncio
async def test_stdio_writer_failure_reaches_all_encoding_waiters() -> None:
    writer = BlockingWriter(failure="write")
    transport = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=1)
    await transport.send({"id": 0})
    assert await asyncio.to_thread(writer.started.wait, 1)
    await transport.send({"id": 1})
    pending = [asyncio.create_task(transport.send({"id": i})) for i in range(2, 66)]
    await asyncio.sleep(0)
    writer.release.set()
    results = await asyncio.wait_for(
        asyncio.gather(*pending, return_exceptions=True), 1
    )
    assert all(isinstance(result, OSError) for result in results)
    with pytest.raises(OSError, match="write failed"):
        await transport.close()
    assert transport._pending_senders == 0
    assert transport._pressure_report is None
    assert not transport._send_lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("level", ["WARNING", "ERROR"])
async def test_stdio_pressure_warning_reaches_configured_rotating_sink_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    import logging

    from vibe.observability import logging as vibe_logging

    test_logger = logging.Logger("pressure-test")
    harness_logger = logging.getLogger("mistralai_vibe_local_harness")
    initial_harness_level = harness_logger.level
    monkeypatch.setenv("LOG_LEVEL", level)
    monkeypatch.setattr(vibe_logging, "logger", test_logger)
    monkeypatch.setattr("vibe.app_server.transport._PRESSURE_WARNING_DELAY_SECONDS", 0)
    log_file = tmp_path / "vibe.log"
    try:
        vibe_logging.init_file_logging(log_file, target_logger=test_logger)
        writer = BlockingWriter()
        transport = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=1)
        pending: list[asyncio.Task[None]] = []
        try:
            await transport.send({"result": "private payload"})
            assert await asyncio.to_thread(writer.started.wait, 1)
            await transport.send({"id": 1})
            pending = [
                asyncio.create_task(transport.send({"id": i})) for i in range(64)
            ]
            await asyncio.sleep(0)
            assert transport._pressure_report is not None
            async with asyncio.timeout(1.5):
                while not transport._pressure_reported:
                    await asyncio.sleep(0.01)
            contents = log_file.read_text()
            assert contents.count("App-server output backpressure") == (
                1 if level == "WARNING" else 0
            )
            assert "private payload" not in contents
            writer.release.set()
            await asyncio.gather(*pending)
            assert log_file.read_text() == contents
        finally:
            writer.release.set()
            await asyncio.gather(*pending, return_exceptions=True)
            await transport.close()
    finally:
        for target in (test_logger, harness_logger):
            for handler in tuple(target.handlers):
                if getattr(handler, "baseFilename", None) == str(log_file):
                    target.removeHandler(handler)
                    handler.close()
        harness_logger.setLevel(initial_harness_level)
    assert harness_logger.level == initial_harness_level
    assert transport._pending_senders == 0
    assert transport._pressure_report is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["setup", "close", "cancel"])
async def test_pressure_sink_failure_restores_shared_logger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import logging

    from vibe.observability import logging as vibe_logging

    harness_logger = logging.getLogger("mistralai_vibe_local_harness")
    initial_level = harness_logger.level
    initial_handlers = tuple(harness_logger.handlers)
    initialize = vibe_logging.init_file_logging
    close = StdioJsonRpcTransport.close

    def failed_setup(*args: Any, **kwargs: Any) -> None:
        initialize(*args, **kwargs)
        raise RuntimeError("setup failed")

    async def failed_close(self: StdioJsonRpcTransport) -> None:
        await close(self)
        if failure == "cancel":
            raise asyncio.CancelledError
        raise RuntimeError("close failed")

    if failure == "setup":
        monkeypatch.setattr(vibe_logging, "init_file_logging", failed_setup)
    else:
        monkeypatch.setattr(StdioJsonRpcTransport, "close", failed_close)
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else RuntimeError):
        await test_stdio_pressure_warning_reaches_configured_rotating_sink_once(
            tmp_path, monkeypatch, "WARNING"
        )
    assert harness_logger.level == initial_level
    assert tuple(harness_logger.handlers) == initial_handlers


@pytest.mark.asyncio
async def test_stdio_healthy_and_transient_output_pressure_are_quiet(
    caplog: pytest.LogCaptureFixture,
) -> None:
    writer = BlockingWriter()
    transport = StdioJsonRpcTransport(BytesIO(), writer, outbox_size=1)
    await transport.send({"id": 0})
    assert await asyncio.to_thread(writer.started.wait, 1)
    await transport.send({"id": 1})
    pending = [asyncio.create_task(transport.send({"id": i})) for i in range(64)]
    await asyncio.sleep(0)
    assert transport._pressure_report is not None
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    assert transport._pressure_report is None
    assert transport._pending_senders == 0
    pending = [asyncio.create_task(transport.send({"id": i})) for i in range(64)]
    await asyncio.sleep(0)
    assert transport._pressure_report is not None
    closing = asyncio.create_task(transport.close())
    await asyncio.sleep(0)
    assert transport._pressure_report is None
    writer.release.set()
    await asyncio.gather(*pending, return_exceptions=True)
    await closing
    assert not transport._pressure_reported
    assert "App-server output backpressure" not in caplog.text


@pytest.mark.asyncio
async def test_stdio_transport_close_is_idempotent() -> None:
    writer = CountingWriter()
    transport = StdioJsonRpcTransport(BytesIO(), writer)
    await transport.send({"id": 1})

    await asyncio.gather(transport.close(), transport.close())
    await transport.close()

    assert writer.flush_count == 1
    assert [json.loads(line) for line in writer.getvalue().splitlines()] == [{"id": 1}]
