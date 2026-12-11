from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any, ClassVar

import pytest

from scripts.perf import sessions, socket_client
from scripts.perf.client import NoAnswer
from scripts.perf.launch import Launcher, Variant

BUILD = "1.0.0+dev.0123456789ab"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the shared server is a Unix socket here"
)


class _Process:
    """A server process that stays up until the test says otherwise."""

    def __init__(self) -> None:
        self.returncode: int | None = None
        self.pid = os.getpid()

    async def wait(self) -> int:
        self.returncode = 0
        return 0


class _FakeSharedServer:
    """Answers hellos with ``hello_answer``; then echoes each request's method as its result,
    sends one notification after ``initialize``, and records what every connection sent.
    """

    def __init__(
        self, *, hello_answer: dict[str, Any] | None = None, hello_delay: float = 0
    ) -> None:
        self.hello_answer = hello_answer or {"vibeHello": 1, "ok": True, "pid": 4242}
        self.hello_delay = hello_delay
        self.hellos: list[dict[str, Any]] = []
        self.received: list[list[dict[str, Any]]] = []
        self.ended: list[int] = []
        self.in_hello = 0
        self.most_in_hello = 0
        self.hold_answers = False

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.in_hello += 1
        self.most_in_hello = max(self.most_in_hello, self.in_hello)
        self.hellos.append(json.loads(await reader.readline()))
        await asyncio.sleep(self.hello_delay)
        self.in_hello -= 1
        writer.write(json.dumps(self.hello_answer).encode() + b"\n")
        await writer.drain()
        if self.hello_answer.get("ok") is not True:
            writer.close()
            return
        index = len(self.received)
        self.received.append([])
        async for line in reader:
            message = json.loads(line)
            self.received[index].append(message)
            if "id" not in message or self.hold_answers:
                continue
            answer = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": {"echo": message["method"]},
            }
            writer.write(json.dumps(answer).encode() + b"\n")
            if message["method"] == "initialize":
                note = {
                    "jsonrpc": "2.0",
                    "method": "session/ping",
                    "params": {"n": index},
                }
                writer.write(json.dumps(note).encode() + b"\n")
            await writer.drain()
        self.ended.append(index)
        writer.close()


@contextlib.asynccontextmanager
async def _serving(
    fake: _FakeSharedServer,
) -> AsyncIterator[tuple[socket_client.SocketAppServer, Path]]:
    # Short, under /tmp: a socket path must fit in 104 bytes on macOS.
    run_dir = Path(tempfile.mkdtemp(prefix="vsbt-", dir="/tmp"))
    path = run_dir / "k.sock"
    listener = await asyncio.start_unix_server(fake.handle, path=os.fspath(path))
    server = socket_client.SocketAppServer(
        tag="t",
        command=[],
        env={},
        cwd=run_dir,
        stderr_path=run_dir / "err",
        initialize_params={"environment": {"vars": {"A": "1"}, "cwd": "/repo"}},
        build=BUILD,
        run_dir=run_dir,
    )
    server.process = _Process()  # type: ignore[assignment]
    server.socket_path = path
    try:
        yield server, run_dir
    finally:
        listener.close()
        shutil.rmtree(run_dir, ignore_errors=True)


async def _until(condition: Any) -> None:
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the condition never held")


@pytest.mark.asyncio
async def test_each_channel_is_a_connection_that_says_hello_then_speaks_plain_json_rpc() -> (
    None
):
    fake = _FakeSharedServer()
    async with _serving(fake) as (server, _):
        seen: list[tuple[str, str, dict[str, Any]]] = []
        server.on_notification.append(lambda c, m, p: seen.append((c, m, p)))
        first, second = server.new_channel(), server.new_channel()

        await server.initialize(first)
        await server.initialize(second)
        result = await server.request(second, "session/list", {})

        assert [h["intent"] for h in fake.hellos] == ["connect", "connect"]
        assert all(
            h["build"] == BUILD and h["clientPid"] == os.getpid() for h in fake.hellos
        )
        initialize = fake.received[0][0]
        assert initialize["method"] == "initialize"
        assert initialize["params"]["environment"] == {
            "vars": {"A": "1"},
            "cwd": "/repo",
        }
        assert fake.received[0][1] == {
            "jsonrpc": "2.0",
            "method": "initialized",
            "params": {},
        }
        assert "channelId" not in initialize
        assert result == {"echo": "session/list"}
        await _until(lambda: len(seen) == 2)
        assert sorted((c, p["n"]) for c, _, p in seen) == [(first, 0), (second, 1)]
        assert server.server_pid == 4242


@pytest.mark.asyncio
async def test_closing_a_channel_closes_only_its_connection() -> None:
    fake = _FakeSharedServer()
    async with _serving(fake) as (server, _):
        first, second = server.new_channel(), server.new_channel()
        await server.initialize(first)
        await server.initialize(second)

        await server.close_channel(first)

        await _until(lambda: fake.ended == [0])
        assert await server.request(second, "session/list", {}) == {
            "echo": "session/list"
        }
        with pytest.raises(NoAnswer):
            await server.request(first, "session/list", {}, timeout=5)


@pytest.mark.asyncio
async def test_a_refused_hello_fails_the_channel_with_the_server_s_reason() -> None:
    refusal = {
        "vibeHello": 1,
        "ok": False,
        "error": "not_allowed",
        "reason": "not_vibe_cli",
    }
    async with _serving(_FakeSharedServer(hello_answer=refusal)) as (server, _):
        with pytest.raises(socket_client.HelloRefused, match="not_vibe_cli"):
            await server.initialize(server.new_channel())


@pytest.mark.asyncio
async def test_hellos_go_one_at_a_time_so_a_burst_never_finds_the_checks_busy() -> None:
    fake = _FakeSharedServer(hello_delay=0.05)
    async with _serving(fake) as (server, _):
        await asyncio.gather(
            *(server.initialize(server.new_channel()) for _ in range(6))
        )

        assert len(fake.hellos) == 6
        assert fake.most_in_hello == 1


@pytest.mark.asyncio
async def test_a_connection_the_server_drops_fails_its_pending_requests_only() -> None:
    fake = _FakeSharedServer()
    async with _serving(fake) as (server, _):
        first, second = server.new_channel(), server.new_channel()
        await server.initialize(first)
        await server.initialize(second)
        fake.hold_answers = True
        pending = asyncio.create_task(
            server.request(first, "turn/start", {}, timeout=30)
        )
        await _until(lambda: len(fake.received[0]) == 3)

        await server.close_channel(first)

        with pytest.raises(NoAnswer):
            await pending
        fake.hold_answers = False
        assert await server.request(second, "session/list", {}) == {
            "echo": "session/list"
        }


@pytest.mark.asyncio
async def test_stop_closes_every_connection_and_removes_the_run_dir() -> None:
    fake = _FakeSharedServer()
    async with _serving(fake) as (server, run_dir):
        (run_dir / "cwd").mkdir(mode=0o500)
        for _ in range(3):
            await server.initialize(server.new_channel())

        await server.stop(grace=1, close_first=True)

        await _until(lambda: sorted(fake.ended) == [0, 1, 2])
        assert not run_dir.exists()


@pytest.mark.usefixtures("host_platform")
def test_the_bench_names_the_program_it_runs_as_the_server_s_test_cli() -> None:
    assert socket_client.this_program().samefile(sys.executable)


def test_the_shared_transport_refuses_more_than_one_process() -> None:
    with pytest.raises(ValueError, match="--processes must be 1"):
        sessions.SessionsSpec(transport="shared-socket", processes=2)


@pytest.mark.asyncio
async def test_the_shared_transport_refuses_the_target_runtime(tmp_path: Path) -> None:
    launcher = Launcher(Variant(".", "target"), tmp_path, "0" * 40)

    with pytest.raises(ValueError, match="local runtime"):
        await sessions.shared_socket(
            launcher, tmp_path / "home", tmp_path, tmp_path / "err"
        )


@dataclass(frozen=True)
class _StubLauncher(Launcher):
    """A variant whose environment carries the server's private variables, with a fixed build."""

    fixed_build: str = BUILD

    def env(
        self,
        home: Path,
        *,
        probe_dir: Path | None = None,
        probe_path: Path | None = None,
        extra: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        env = super().env(home, extra=extra)
        env.update({
            "VIBE_APP_SERVER_BUILD": "private",
            "VIBE_SHARED_APP_SERVER_LINGER_MS": "1",
        })
        return env

    def build_id(self, env: Mapping[str, str]) -> str:
        return self.fixed_build


class _RecordedServer:
    """Stands in for ``SocketAppServer``: records how the transport builds it."""

    made: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, **fields: Any) -> None:
        _RecordedServer.made.append(fields)

    async def start(self) -> None:
        return None

    async def initialize(
        self, channel: str, *, timeout: float = 300.0
    ) -> dict[str, Any]:
        return {}


@pytest.mark.asyncio
@pytest.mark.usefixtures("host_platform")
async def test_the_shared_transport_sends_the_environment_without_the_server_s_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _RecordedServer.made = []
    monkeypatch.setattr(sessions, "SocketAppServer", _RecordedServer)
    launcher = _StubLauncher(Variant(str(tmp_path)), tmp_path, "0" * 40)

    await sessions.shared_socket(
        launcher, tmp_path / "home", tmp_path, tmp_path / "err"
    )

    [fields] = _RecordedServer.made
    run_dir: Path = fields["run_dir"]
    shutil.rmtree(run_dir, ignore_errors=True)
    assert fields["env"][socket_client.TEST_CLI_ENV] == str(
        socket_client.this_program()
    )
    environment = fields["initialize_params"]["environment"]
    assert environment["cwd"] == str(tmp_path)
    sent = environment["vars"]
    assert not [k for k in sent if k.startswith(("VIBE_SHARED_", "VIBE_APP_SERVER_"))]
    assert sent["VIBE_TEST_DISABLE_KEYRING"] == "1"
    assert sent["PERF_FAKE_API_KEY"] == "perf"
    assert fields["command"][-5:] == [
        "--shared",
        "--build",
        BUILD,
        "--run-dir",
        str(run_dir),
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("host_platform")
async def test_a_release_build_is_refused_before_any_process_or_run_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _RecordedServer.made = []
    monkeypatch.setattr(sessions, "SocketAppServer", _RecordedServer)

    def no_run_dir(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("a run dir was made")

    monkeypatch.setattr(sessions.tempfile, "mkdtemp", no_run_dir)
    launcher = _StubLauncher(
        Variant(str(tmp_path)), tmp_path, "0" * 40, fixed_build="1.0.0+r.0123456789ab"
    )

    with pytest.raises(ValueError, match="source checkout"):
        await sessions.shared_socket(
            launcher, tmp_path / "home", tmp_path, tmp_path / "err"
        )

    assert _RecordedServer.made == []
