"""The shared app server's listener: real server processes on a socket in a
temporary Vibe home, and the listener in process.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
import contextlib
import functools
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from typing import Any, cast

import pytest

from tests.app_server._shared_servers import (
    IN_PROCESS_BUILD,
    READY_TIMEOUT_S,
    EchoHost,
    SharedServers,
    connect_when_listening,
    hello_line,
    listening_setup,
    lock_is_free,
    no_sessions,
    read_line,
    short_vibe_home,
    this_program,
)
from tests.e2e.common import write_e2e_config
from tests.e2e.mock_server import (
    ChatCompletionsRequestPayload,
    ChunkFactory,
    StreamingMockServer,
)
from vibe._experimental_harness import ExperimentalHarnessUnavailableError
from vibe.app_server import _shared_server, _shared_serving
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._peer_process import FileId
from vibe.app_server._released_session_gc import runs_a_turn
from vibe.app_server._run_dir import (
    RunDirRejected,
    SharedEndpoint,
    boot_id,
    current_rendezvous_key,
    machine_id,
)
from vibe.app_server._shared_access import (
    AccessChecks,
    CheckThreads,
    SharedPeerChecks,
    check_wait_s,
)
from vibe.app_server._shared_exit_report import SharedExitReport
from vibe.app_server._shared_hello import (
    HelloGreeter,
    HelloIntent,
    HelloPeer,
    NotAllowedReason,
)
from vibe.app_server._shared_server import (
    EXIT_LOST_ELECTION,
    EXIT_REFUSED,
    MISSED_SELF_CHECKS,
    REPLACE_STUCK_ENV,
    SELF_CHECK_ENV,
    SELF_CHECK_INTERVAL_S,
    InstallWatch,
    SharedListener,
    SharedServerRefused,
    SharedServerSetup,
    SharedServerTimings,
    bind_listener,
    prune_stderr_logs,
    refuse_another_users_vibe_home,
    take_lifetime_lock,
)
from vibe.app_server._shared_serving import SharedListenerServer
from vibe.app_server._shared_watchdog import (
    EXIT_LOOP_STUCK,
    leave_stuck_report,
    stuck_reports_dir,
)
from vibe.app_server._termination import TERMINATION_DEADLINE_S
from vibe.app_server._turns_in_flight_peers import APP_SERVERS
from vibe.app_server.stdio import parse_arguments
from vibe.app_server.transport import JsonRpcTransport
from vibe.core import build_id
from vibe.core.build_id import current_build_id, release_build_id
from vibe.core.platform_auth._api_key import api_key_principal
from vibe.core.session.session_lease import held_session_ids
from vibe.observability import held_reports

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX shared server"),
    pytest.mark.timeout(120),
    # The real platform: peer credentials and the boot id differ per OS.
    pytest.mark.usefixtures("host_platform"),
]

_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"clientInfo": {"name": "test", "version": "0"}, "capabilities": {}},
}
# A process that connects as a CLI would, says hello and asks to initialize,
# then writes down the hello's answer, what followed it, and the server's
# private variables it inherited: ``probe.py <socket> <build> <output>``.
_PROBE = """
import json, os, socket, sys

socket_path, build, output = sys.argv[1:]
seen = {
    "env": sorted(
        name
        for name in os.environ
        if name.upper().startswith(("VIBE_APP_SERVER_", "VIBE_SHARED_"))
    )
}
client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
client.settimeout(30)
client.connect(socket_path)
hello = {"vibeHello": 1, "build": build, "intent": "connect", "clientPid": os.getpid()}
initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
client.sendall(
    json.dumps(hello).encode() + b"\\n" + json.dumps(initialize).encode() + b"\\n"
)
received = b""
try:
    while chunk := client.recv(65536):
        received += chunk
except ConnectionError:
    pass
answer, _, after = received.partition(b"\\n")
seen["answer"] = json.loads(answer) if answer else None
seen["after"] = after.decode()
with open(output + ".tmp", "w") as file:
    json.dump(seen, file)
os.replace(output + ".tmp", output)
"""
_REFUSED_AS_STARTED_BY_A_SESSION = {
    "vibeHello": 1,
    "ok": False,
    "error": "not_allowed",
    "reason": "started_by_a_session",
}


@functools.cache
def _this_build() -> str:
    build = current_build_id()
    assert build is not None
    return build


@pytest.fixture(scope="module")
def build() -> str:
    return _this_build()


@pytest.fixture
def vibe_home() -> Iterator[Path]:
    with short_vibe_home() as home:
        yield home


@pytest.fixture
def servers(vibe_home: Path, build: str) -> Iterator[SharedServers]:
    started = SharedServers(vibe_home, build)
    try:
        yield started
    finally:
        started.stop_all()


def _connect(path: Path, *, timeout_s: float = READY_TIMEOUT_S) -> socket.socket:
    """A connection whose hello ``connect`` the server accepted."""
    build = current_build_id()
    assert build is not None
    client = connect_when_listening(path, timeout_s=timeout_s)
    client.sendall(hello_line(build, "connect"))
    answer = read_line(client)
    assert answer is not None, "the server closed the connection without a hello"
    assert answer["ok"] is True, answer
    return client


def _initialize(path: Path, *, timeout_s: float = READY_TIMEOUT_S) -> dict[str, Any]:
    """Connect once the server listens, initialize, and hang up."""
    with _connect(path, timeout_s=timeout_s) as client:
        client.sendall(json.dumps(_INITIALIZE).encode() + b"\n")
        response = read_line(client)
    assert response is not None, "the server closed the connection without answering"
    return response


class _Client:
    """One initialized connection to a real server, asked in turn."""

    def __init__(self, path: Path) -> None:
        self._socket = _connect(path)
        self._lines = self._socket.makefile("rb")
        self._next_id = 0
        self.call("initialize", _INITIALIZE["params"])
        self._socket.sendall(b'{"jsonrpc":"2.0","method":"initialized","params":{}}\n')

    def answer(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """The response frame: its result or its error."""
        self._next_id += 1
        request_id = self._next_id
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        self._socket.sendall(json.dumps({**message, "params": params}).encode() + b"\n")
        while True:
            frame = json.loads(self._lines.readline())
            if frame.get("id") == request_id and "method" not in frame:
                return frame

    def call(self, method: str, params: dict[str, Any]) -> Any:
        frame = self.answer(method, params)
        assert "error" not in frame, frame
        return frame["result"]

    def start(self, cwd: Path) -> str:
        started = self.call("session/start", {"agentConfig": {"cwd": str(cwd)}})
        return started["state"]["session"]["id"]

    def close(self) -> None:
        self._lines.close()
        self._socket.close()


def _run_in_a_session(path: Path, cwd: Path, command: str) -> None:
    """Start a session in ``cwd`` and have it run ``command``."""
    client = _Client(path)
    try:
        session_id = client.start(cwd)
        client.call(
            "session/shellCommand", {"sessionId": session_id, "command": command}
        )
    finally:
        client.close()


class _CliClient:
    """One connection that said hello and initialized, as a CLI's."""

    def __init__(self, path: Path) -> None:
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.settimeout(READY_TIMEOUT_S)
        self._sock.connect(os.fspath(path))
        self._buffer = b""
        self._ids = 0
        self._sock.sendall(hello_line(_this_build(), "connect"))
        assert json.loads(self._read_line())["ok"] is True
        self.call("initialize", _INITIALIZE["params"])
        self._sock.sendall(b'{"jsonrpc":"2.0","method":"initialized","params":{}}\n')

    def __enter__(self) -> _CliClient:
        return self

    def __exit__(self, *_: object) -> None:
        self._sock.close()

    def call(self, method: str, params: dict[str, Any]) -> Any:
        self._ids += 1
        message = {"jsonrpc": "2.0", "id": self._ids, "method": method}
        self._sock.sendall(json.dumps({**message, "params": params}).encode() + b"\n")
        while True:
            frame = json.loads(self._read_line())
            if frame.get("id") == self._ids and "method" not in frame:
                assert "error" not in frame, frame
                return frame["result"]

    def start_session(self, cwd: Path, **agent_config: str) -> str:
        started = self.call(
            "session/start", {"agentConfig": {"cwd": str(cwd), **agent_config}}
        )
        return started["state"]["session"]["id"]

    def read_until(self, done: Callable[[], bool], *, timeout_s: float) -> None:
        """Read what the server sends, so that it never waits on this
        client, until ``done``.
        """
        deadline = time.monotonic() + timeout_s
        self._sock.settimeout(0.1)
        try:
            while not done():
                assert time.monotonic() < deadline, "timed out"
                with contextlib.suppress(TimeoutError):
                    chunk = self._sock.recv(65536)
                    assert chunk, "the server closed the connection"
                    self._buffer += chunk
        finally:
            self._sock.settimeout(READY_TIMEOUT_S)

    def _read_line(self) -> bytes:
        while b"\n" not in self._buffer:
            chunk = self._sock.recv(65536)
            assert chunk, "the server closed the connection"
            self._buffer += chunk
        line, self._buffer = self._buffer.split(b"\n", 1)
        return line


def _assert_serves(path: Path) -> None:
    response = _initialize(path)
    assert response["result"]["serverInfo"]["name"] == "vibe-app-server"


def _wait_first_exit(
    processes: list[subprocess.Popen[bytes]], *, timeout_s: float
) -> subprocess.Popen[bytes]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for process in processes:
            if process.poll() is not None:
                return process
        time.sleep(0.05)
    raise AssertionError("no server exited")


def _stop(process: subprocess.Popen[bytes]) -> int:
    process.send_signal(signal.SIGTERM)
    return process.wait(timeout=30)


def _stale_socket(path: Path) -> None:
    """A socket file nothing listens on, as a crashed server leaves."""
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(os.fspath(path))
    stale.close()


def test_two_concurrent_starters_end_on_one_server(servers: SharedServers) -> None:
    fast_loss = {"VIBE_SHARED_APP_SERVER_LOCK_WAIT_MS": "1000"}
    first = servers.start(env=fast_loss)
    second = servers.start(env=fast_loss)

    loser = _wait_first_exit([first, second], timeout_s=READY_TIMEOUT_S)
    winner = second if loser is first else first

    assert loser.returncode == EXIT_LOST_ELECTION, servers.stderr_log(loser)
    # A loser leaves no log behind: its exit code says it all.
    assert servers.stderr_log(loser) == ""
    _assert_serves(servers.endpoint.socket)
    assert winner.poll() is None
    assert _stop(winner) == 0
    assert not servers.endpoint.socket.exists()
    assert lock_is_free(servers.endpoint.lock)


def test_a_second_server_never_removes_a_live_socket(servers: SharedServers) -> None:
    serving = servers.start()
    _assert_serves(servers.endpoint.socket)
    inode = servers.endpoint.socket.stat().st_ino

    late = servers.start(env={"VIBE_SHARED_APP_SERVER_LOCK_WAIT_MS": "300"})

    assert late.wait(timeout=READY_TIMEOUT_S) == EXIT_LOST_ELECTION
    assert servers.endpoint.socket.stat().st_ino == inode
    _assert_serves(servers.endpoint.socket)
    assert serving.poll() is None


def test_a_stale_socket_is_replaced_by_the_lock_holder(servers: SharedServers) -> None:
    servers.run_dir.mkdir(mode=0o700)
    _stale_socket(servers.endpoint.socket)
    with pytest.raises(ConnectionRefusedError):
        _initialize(servers.endpoint.socket, timeout_s=0)

    servers.start()

    _assert_serves(servers.endpoint.socket)
    assert oct(servers.endpoint.socket.stat().st_mode & 0o777) == oct(0o600)


def test_the_server_detaches_and_runs_in_its_empty_folder(
    servers: SharedServers,
) -> None:
    serving = servers.start()
    _assert_serves(servers.endpoint.socket)

    if sys.platform.startswith("linux"):
        assert os.readlink(f"/proc/{serving.pid}/cwd") == os.path.realpath(
            servers.run_dir / "cwd"
        )
    assert os.getsid(serving.pid) == serving.pid
    assert servers.endpoint.server_cwd.stat().st_mode & 0o777 == 0o500
    log = servers.vibe_home / "logs" / "app-server"
    assert [path.name for path in log.iterdir()] == [
        f"{servers.build}-{serving.pid}.stderr.log"
    ]


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="root owns every folder"
)
def test_a_run_dir_of_another_user_is_refused(servers: SharedServers) -> None:
    refused = servers.start(run_dir=Path("/usr"))

    assert refused.wait(timeout=READY_TIMEOUT_S) == EXIT_REFUSED
    assert "/usr belongs to uid 0" in servers.stderr_log(refused)


def test_a_loose_run_dir_is_refused_not_fixed(servers: SharedServers) -> None:
    servers.run_dir.mkdir()
    servers.run_dir.chmod(0o755)
    logs = servers.vibe_home / "logs" / "app-server"
    logs.mkdir(parents=True)
    for _ in range(6):
        (logs / f"old-{_exited_pid()}.stderr.log").write_text("")

    refused = servers.start()

    assert refused.wait(timeout=READY_TIMEOUT_S) == EXIT_REFUSED
    assert "has mode 755" in servers.stderr_log(refused)
    assert servers.run_dir.stat().st_mode & 0o777 == 0o755
    assert list(servers.run_dir.iterdir()) == []
    # A refused server prunes too, and keeps its own log for the client.
    assert len(list(logs.iterdir())) == 5


def test_a_process_group_leader_outside_its_own_session_is_refused(
    servers: SharedServers,
) -> None:
    """Started in a new process group without ``setsid``, it cannot leave the
    starter's session, so a terminal could still signal it.
    """
    refused = servers.start(process_group=0)

    assert refused.wait(timeout=READY_TIMEOUT_S) == EXIT_REFUSED
    assert "session of its own" in servers.stderr_log(refused)
    assert not servers.run_dir.exists()


def test_a_server_started_with_setsid_serves(servers: SharedServers) -> None:
    serving = servers.start(start_new_session=True)

    _assert_serves(servers.endpoint.socket)
    assert os.getsid(serving.pid) == serving.pid


def test_commands_the_server_starts_get_default_sigint_and_sighup(
    servers: SharedServers,
) -> None:
    """The server ignores both, with handlers that reset on exec: a command
    must still stop on Ctrl-C and on a hang-up.
    """
    servers.start()
    _assert_serves(servers.endpoint.socket)
    work = servers.vibe_home / "work"
    work.mkdir()
    seen = servers.vibe_home / "signals.txt"
    probe = (
        "import signal; print(signal.getsignal(signal.SIGINT) is "
        "signal.default_int_handler, signal.getsignal(signal.SIGHUP) == signal.SIG_DFL)"
    )

    _run_in_a_session(
        servers.endpoint.socket, work, f"{sys.executable} -c '{probe}' > {seen}"
    )

    deadline = time.monotonic() + READY_TIMEOUT_S
    while not (seen.exists() and seen.read_text()):
        assert time.monotonic() < deadline, "the command never ran"
        time.sleep(0.1)
    assert seen.read_text().split() == ["True", "True"]


def _bash_tool_call(command: str) -> ChunkFactory:
    """A model that runs ``command`` with the bash tool, then stops."""

    def chunks(
        request_index: int, _payload: ChatCompletionsRequestPayload
    ) -> list[dict[str, object]]:
        usage = {"prompt_tokens": 3, "completion_tokens": 4}
        if request_index == 0:
            call = StreamingMockServer.build_tool_call_delta(
                call_id="call_probe",
                tool_name="bash",
                arguments=json.dumps({"command": command}),
            )
            return [
                StreamingMockServer.build_chunk(
                    created=1, delta=call, finish_reason=None
                ),
                StreamingMockServer.build_chunk(
                    created=2, delta={}, finish_reason="tool_calls", usage=usage
                ),
            ]
        return [
            StreamingMockServer.build_chunk(
                created=3,
                delta={"role": "assistant", "content": "Done."},
                finish_reason=None,
            ),
            StreamingMockServer.build_chunk(
                created=4, delta={}, finish_reason="stop", usage=usage
            ),
        ]

    return chunks


def _probe_command(servers: SharedServers, output: Path) -> str:
    probe = servers.vibe_home / "probe.py"
    probe.write_text(_PROBE)
    return shlex.join([
        sys.executable,
        str(probe),
        str(servers.endpoint.socket),
        servers.build,
        str(output),
    ])


def _wait_for(path: Path, client: _CliClient) -> dict[str, Any]:
    client.read_until(lambda: path.exists(), timeout_s=READY_TIMEOUT_S)
    return json.loads(path.read_text())


def test_a_bash_tool_command_cannot_use_the_server(servers: SharedServers) -> None:
    """The agent's own command (B1): refused as started by a session, with
    nothing served after the refusal, and none of the server's private
    variables inherited.
    """
    seen = servers.vibe_home / "probe.json"
    model = StreamingMockServer(
        chunk_factory=_bash_tool_call(_probe_command(servers, seen))
    )
    model.start()
    try:
        write_e2e_config(servers.vibe_home, model.api_base)
        servers.start(
            env={
                "MISTRAL_API_KEY": "fake-key",
                "VIBE_TEST_DISABLE_AUTO_TITLE": "1",
                "VIBE_TEST_DISABLE_MODEL_PROBE": "1",
                "VIBE_APP_SERVER_BIN": "/nowhere/vibe-app-server",
            }
        )
        _assert_serves(servers.endpoint.socket)
        work = servers.vibe_home / "work"
        work.mkdir()
        with _CliClient(servers.endpoint.socket) as client:
            session_id = client.start_session(work, approvalPolicy="auto-approve")
            client.call(
                "turn/start",
                {
                    "sessionId": session_id,
                    "message": [{"type": "text", "text": "Run the probe."}],
                },
            )
            probed = _wait_for(seen, client)
    finally:
        model.stop()

    assert probed == {
        "env": [],
        "answer": _REFUSED_AS_STARTED_BY_A_SESSION,
        "after": "",
    }


def test_a_manual_shell_command_cannot_use_the_server(servers: SharedServers) -> None:
    """A ``!`` command runs in the server's process tree too. It sees no
    private variable, not even one the Vibe home's ``.env`` gave the server
    once it had removed its own.
    """
    seen = servers.vibe_home / "probe.json"
    (servers.vibe_home / ".env").write_text("VIBE_APP_SERVER_FROM_DOTENV=1\n")
    servers.start()
    _assert_serves(servers.endpoint.socket)
    work = servers.vibe_home / "work"
    work.mkdir()

    _run_in_a_session(servers.endpoint.socket, work, _probe_command(servers, seen))

    assert json.loads(seen.read_text()) == {
        "env": [],
        "answer": _REFUSED_AS_STARTED_BY_A_SESSION,
        "after": "",
    }


def test_the_private_variables_are_gone_before_the_build_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The build check runs git, whose processes inherit the environment:
    the private variables leave it first, once read.
    """
    environ = {
        **os.environ,
        "VIBE_APP_SERVER_BIN": "/x/vibe-app-server",
        "VIBE_SHARED_APP_SERVER_SELF_CHECK_MS": "200",
    }
    monkeypatch.setattr(os, "environ", environ)
    monkeypatch.setattr(_shared_server, "detach_from_terminal", lambda: None)
    seen: list[list[str]] = []

    def build_id_seeing_the_environment() -> str:
        seen.append([
            name
            for name in os.environ
            if name.startswith(("VIBE_APP_SERVER_", "VIBE_SHARED_"))
        ])
        return "0.0.0+r.000000000000"

    monkeypatch.setattr(build_id, "current_build_id", build_id_seeing_the_environment)

    with pytest.raises(SharedServerRefused, match="Build mismatch"):
        _shared_server._prepare_detached(  # pyright: ignore[reportPrivateUsage]
            build=_this_build(),
            run_dir=tmp_path / "run",
            vibe_home=tmp_path,
            timings=SharedServerTimings(),
        )

    assert seen == [[]]


def test_the_server_refuses_a_write_from_a_connection_not_holding_the_session(
    servers: SharedServers,
) -> None:
    servers.start()
    _assert_serves(servers.endpoint.socket)
    work = servers.vibe_home / "work"
    work.mkdir()
    holder = _Client(servers.endpoint.socket)
    other = _Client(servers.endpoint.socket)
    try:
        session_id = holder.start(work)

        refused = other.answer(
            "session/shellCommand", {"sessionId": session_id, "command": "true"}
        )

        assert refused["error"]["code"] == "conflict", refused
        assert refused["error"]["data"]["reason"] == "held_by_another_connection"
        assert set(refused["error"]["data"]["holder"]) == {
            "clientPid",
            "executable",
            "terminal",
        }
    finally:
        holder.close()
        other.close()


def test_another_build_stops_before_it_binds(servers: SharedServers) -> None:
    refused = servers.start(build="0.0.0+r.000000000000")

    assert refused.wait(timeout=READY_TIMEOUT_S) == EXIT_REFUSED
    assert "Build mismatch" in servers.stderr_log(refused)
    assert not servers.run_dir.exists()


def test_a_replaced_socket_file_stops_the_server_and_stays(
    servers: SharedServers,
) -> None:
    serving = servers.start(env={"VIBE_SHARED_APP_SERVER_SELF_CHECK_MS": "200"})
    _assert_serves(servers.endpoint.socket)

    servers.endpoint.socket.unlink()
    _stale_socket(servers.endpoint.socket)
    replacement = servers.endpoint.socket.stat().st_ino

    assert serving.wait(timeout=30) == 0
    assert servers.endpoint.socket.stat().st_ino == replacement
    assert lock_is_free(servers.endpoint.lock)


def test_the_shared_flags_go_together() -> None:
    with pytest.raises(SystemExit):
        parse_arguments(["--shared", "--build", "1"])
    with pytest.raises(SystemExit):
        parse_arguments(["--run-dir", "/tmp/x"])
    with pytest.raises(SystemExit):
        parse_arguments(["--shared", "--multiplex", "--build", "1", "--run-dir", "/x"])

    args = parse_arguments(["--shared", "--build", "1", "--run-dir", "/tmp/x"])

    assert args.shared
    assert args.build == "1"


def _rust_const(path: Path, pattern: str) -> str:
    match = re.search(pattern, path.read_text(encoding="utf-8"))
    assert match, f"{pattern!r} not found in {path}"
    return match.group(1)


def test_the_self_check_and_replace_stuck_constants_match_the_rust_heartbeat() -> None:
    root = (
        Path(__file__).resolve().parents[2]
        / "vibe"
        / "cli-rust"
        / "src"
        / "shared_server"
    )
    heartbeat = root / "heartbeat.rs"
    spawn = root / "spawn.rs"

    interval_s = _rust_const(
        heartbeat, r"SELF_CHECK_INTERVAL:\s*Duration\s*=\s*Duration::from_secs\((\d+)\)"
    )
    missed = _rust_const(heartbeat, r"MISSED_SELF_CHECKS:\s*u32\s*=\s*(\d+)")
    self_check_env = _rust_const(heartbeat, r'SELF_CHECK_ENV:\s*&str\s*=\s*"([^"]+)"')
    replace_stuck_env = _rust_const(spawn, r'REPLACE_STUCK_ENV:\s*&str\s*=\s*"([^"]+)"')

    assert float(interval_s) == SELF_CHECK_INTERVAL_S
    assert int(missed) == MISSED_SELF_CHECKS
    assert self_check_env == SELF_CHECK_ENV
    assert replace_stuck_env == REPLACE_STUCK_ENV


@pytest.fixture
def in_process_setup(vibe_home: Path) -> Iterator[SharedServerSetup]:
    with listening_setup(vibe_home, IN_PROCESS_BUILD) as setup:
        yield setup


async def _ask(path: Path, message: dict[str, Any]) -> dict[str, Any] | None:
    """The server's answer after a hello ``connect``; None when it closes the
    connection unanswered, which Linux reports as a reset when the sent line
    was never read.
    """
    reader, writer = await asyncio.open_unix_connection(os.fspath(path))
    try:
        writer.write(hello_line(IN_PROCESS_BUILD, "connect"))
        writer.write(json.dumps(message).encode() + b"\n")
        await writer.drain()
        hello = await asyncio.wait_for(reader.readline(), 10)
        if not hello:
            return None
        assert json.loads(hello)["ok"] is True, hello
        line = await asyncio.wait_for(reader.readline(), 10)
    except ConnectionError:
        return None
    finally:
        writer.close()
    return json.loads(line) if line else None


async def _say_hello(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Have the server accept this connection's hello ``connect``."""
    writer.write(hello_line(IN_PROCESS_BUILD, "connect"))
    await writer.drain()
    assert json.loads(await asyncio.wait_for(reader.readline(), 10))["ok"] is True


@pytest.mark.asyncio
async def test_each_connection_is_its_own_channel_until_stop(
    in_process_setup: SharedServerSetup,
) -> None:
    host = EchoHost()
    listener = SharedListenerServer(
        host, in_process_setup, self_check_interval_s=60, sessions=no_sessions
    )
    serving = asyncio.create_task(listener.serve())
    path = in_process_setup.endpoint.socket
    # Already listening: the server accepts it once it serves.
    first_reader, first_writer = await asyncio.open_unix_connection(os.fspath(path))
    try:
        first_writer.write(hello_line(IN_PROCESS_BUILD, "connect"))
        hello = json.loads(await asyncio.wait_for(first_reader.readline(), 10))
        assert hello["ok"] is True
        second = await _ask(path, {"n": 2})
        first_writer.write(b'{"n": 1}\n')
        first = json.loads(await asyncio.wait_for(first_reader.readline(), 10))

        assert first == {"channel": "1", "echo": {"n": 1}}
        assert second == {"channel": "2", "echo": {"n": 2}}
        # Stopping ends the connected channel's input, while it is still open.
        listener.stop()
        await asyncio.wait_for(serving, 10)
        assert sorted(host.ended) == ["1", "2"]
        assert not path.exists()
    finally:
        first_writer.close()


@pytest.mark.asyncio
async def test_a_peer_of_another_user_gets_no_answer(
    in_process_setup: SharedServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_shared_server, "peer_uid", lambda _sock: os.geteuid() + 1)
    host = EchoHost()
    listener = SharedListenerServer(
        host, in_process_setup, self_check_interval_s=60, sessions=no_sessions
    )
    serving = asyncio.create_task(listener.serve())
    await asyncio.sleep(0)

    answer = await _ask(in_process_setup.endpoint.socket, {"n": 1})

    assert answer is None
    assert host.channel_ids == []
    listener.stop()
    await asyncio.wait_for(serving, 10)


async def _hello_answer(path: Path, hello: bytes) -> dict[str, Any] | None:
    """The server's answer to ``hello``, None without one. Asserts that
    nothing is served after an answer that is not ``ok``.
    """
    reader, writer = await asyncio.open_unix_connection(os.fspath(path))
    try:
        writer.write(hello)
        await writer.drain()
        try:
            answer = await asyncio.wait_for(reader.readline(), 10)
        except ConnectionError:
            return None
        with contextlib.suppress(ConnectionError):
            writer.write(json.dumps(_INITIALIZE).encode() + b"\n")
            await writer.drain()
            assert await asyncio.wait_for(reader.read(), 10) == b""
    finally:
        writer.close()
    return json.loads(answer) if answer else None


@pytest.mark.asyncio
async def test_a_process_the_server_started_is_refused_and_not_served(
    in_process_setup: SharedServerSetup,
) -> None:
    """This test process stands for the server, and its child for a command
    a session runs.
    """
    host = EchoHost()
    access = AccessChecks(server_pid=os.getpid(), cli=FileId.of(this_program()))
    listener = SharedListenerServer(
        host,
        in_process_setup,
        self_check_interval_s=60,
        sessions=no_sessions,
        peer_checks=SharedPeerChecks(access),
    )
    serving = asyncio.create_task(listener.serve())
    probe = in_process_setup.endpoint.run_dir / "probe.py"
    probe.write_text(_PROBE)
    seen = in_process_setup.endpoint.run_dir / "probe.json"

    command = await asyncio.create_subprocess_exec(
        sys.executable, probe, in_process_setup.endpoint.socket, IN_PROCESS_BUILD, seen
    )

    assert await asyncio.wait_for(command.wait(), 30) == 0
    probed = json.loads(seen.read_text())
    assert probed["answer"] == _REFUSED_AS_STARTED_BY_A_SESSION
    assert probed["after"] == ""
    assert host.channel_ids == []
    listener.stop()
    await asyncio.wait_for(serving, 10)


@pytest.mark.asyncio
async def test_connect_from_another_program_is_refused(
    in_process_setup: SharedServerSetup,
) -> None:
    host = EchoHost()
    # This build's CLI is another file than this test's interpreter.
    access = AccessChecks(server_pid=_exited_pid(), cli=FileId.of("/bin/sleep"))
    listener = SharedListenerServer(
        host,
        in_process_setup,
        self_check_interval_s=60,
        sessions=no_sessions,
        peer_checks=SharedPeerChecks(access),
    )
    serving = asyncio.create_task(listener.serve())

    answer = await _hello_answer(
        in_process_setup.endpoint.socket, hello_line(IN_PROCESS_BUILD, "connect")
    )

    assert answer == {
        "vibeHello": 1,
        "ok": False,
        "error": "not_allowed",
        "reason": "not_vibe_cli",
    }
    assert host.channel_ids == []
    listener.stop()
    await asyncio.wait_for(serving, 10)


@pytest.mark.asyncio
async def test_a_burst_of_connects_is_checked_in_turn_not_refused(
    in_process_setup: SharedServerSetup,
) -> None:
    """Many CLIs started at once, as a tmux layout does: more peers than
    check threads, each check holding its thread a while. Every one is
    checked in turn and served; none falls back to a private server.
    """

    class _Slow(AccessChecks):
        __slots__ = ()

        def before_hello(self, pid: int) -> NotAllowedReason | None:
            time.sleep(0.05)
            return None

        def for_intent(self, pid: int, intent: HelloIntent) -> NotAllowedReason | None:
            time.sleep(0.05)
            return None

    host = EchoHost()
    access = _Slow(server_pid=_exited_pid(), cli=FileId.of(this_program()))
    listener = SharedListenerServer(
        host,
        in_process_setup,
        self_check_interval_s=60,
        sessions=no_sessions,
        peer_checks=SharedPeerChecks(access),
    )
    serving = asyncio.create_task(listener.serve())
    path = in_process_setup.endpoint.socket
    try:
        answers = await asyncio.gather(*(_ask(path, {"n": n}) for n in range(16)))

        assert sorted(answer["echo"]["n"] for answer in answers if answer) == list(
            range(16)
        )
    finally:
        listener.stop()
        await asyncio.wait_for(serving, 10)


@pytest.mark.asyncio
async def test_a_hung_check_refuses_its_peer_and_holds_its_thread_only(
    in_process_setup: SharedServerSetup,
) -> None:
    """A check that does not end within the hello timeout refuses its peer
    as ``check_timed_out``; while it holds every check thread, the next peer
    waits for one, then is refused as ``overloaded``, which says nothing
    about who it is. Once the read ends, peers are checked again.
    """
    release = threading.Event()

    class _Hanging(AccessChecks):
        __slots__ = ()

        def before_hello(self, pid: int) -> NotAllowedReason | None:
            release.wait()
            return super().before_hello(pid)

    host = EchoHost()
    access = _Hanging(server_pid=_exited_pid(), cli=FileId.of(this_program()))
    listener = SharedListenerServer(
        host,
        in_process_setup,
        self_check_interval_s=60,
        sessions=no_sessions,
        peer_checks=SharedPeerChecks(access, CheckThreads(limit=1, wait_s=0.1)),
        hello_timeout_s=0.5,
    )
    serving = asyncio.create_task(listener.serve())
    path = in_process_setup.endpoint.socket
    try:
        hung = await _hello_answer(path, hello_line(IN_PROCESS_BUILD, "connect"))
        busy = await _hello_answer(path, hello_line(IN_PROCESS_BUILD, "connect"))
        assert hung == {"vibeHello": 1, "ok": False, "error": "check_timed_out"}
        assert busy == {"vibeHello": 1, "ok": False, "error": "overloaded"}
        assert host.channel_ids == []
    finally:
        release.set()

    deadline = time.monotonic() + 10
    while any(t.name == "shared-peer-check" for t in threading.enumerate()):
        assert time.monotonic() < deadline, "the check thread never ended"
        await asyncio.sleep(0.05)
    assert await _ask(path, {"n": 1}) == {"channel": "1", "echo": {"n": 1}}
    listener.stop()
    await asyncio.wait_for(serving, 10)


def test_checks_that_wait_past_the_hello_timeout_are_rejected(
    in_process_setup: SharedServerSetup,
) -> None:
    """A peer that waited that long would be refused as ``check_timed_out``
    rather than ``overloaded``.
    """
    access = AccessChecks(server_pid=_exited_pid(), cli=FileId.of(this_program()))

    with pytest.raises(ValueError, match="not less than the 0.5s hello timeout"):
        SharedListenerServer(
            EchoHost(),
            in_process_setup,
            self_check_interval_s=60,
            sessions=no_sessions,
            peer_checks=SharedPeerChecks(access, CheckThreads(wait_s=0.5)),
            hello_timeout_s=0.5,
        )


def _exited_pid() -> int:
    process = subprocess.Popen(["true"])
    process.wait()
    return process.pid


def test_pruning_keeps_running_servers_logs_and_the_newest_others(
    tmp_path: Path,
) -> None:
    def log(name: str, age_s: int) -> Path:
        path = tmp_path / name
        path.write_text("")
        when = time.time() - age_s
        os.utime(path, (when, when))
        return path

    # Oldest of all, but its server still runs.
    running = log(f"b-{os.getpid()}.stderr.log", age_s=1000)
    exited = [log(f"b-{_exited_pid()}.stderr.log", age_s=100 - i) for i in range(6)]
    own = log("b-1.stderr.log", age_s=0)

    prune_stderr_logs(tmp_path, keep=own)

    left = set(tmp_path.iterdir())
    assert running in left
    assert own in left
    # Five in all besides running servers: this one and the four newest.
    assert [path in left for path in exited] == [False, False, True, True, True, True]


def test_another_users_vibe_home_is_refused_before_anything_is_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``sudo vibe`` keeps ``HOME`` on macOS: nothing root-owned may land there."""
    vibe_home = tmp_path / "home"
    refuse_another_users_vibe_home(vibe_home)  # Missing: created as this user.
    vibe_home.mkdir()
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)

    with pytest.raises(SharedServerRefused, match="belongs to uid") as refused:
        refuse_another_users_vibe_home(vibe_home)
    assert refused.value.exit_code == EXIT_REFUSED
    assert list(vibe_home.iterdir()) == []


@pytest.mark.asyncio
async def test_a_replaced_socket_file_winds_down_with_the_deadline_armed(
    in_process_setup: SharedServerSetup,
) -> None:
    wind_downs: list[str] = []
    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=0.05,
        sessions=no_sessions,
        on_wind_down=lambda: wind_downs.append("armed"),
    )
    serving = asyncio.create_task(listener.serve())
    await asyncio.sleep(0)

    in_process_setup.endpoint.socket.unlink()
    _stale_socket(in_process_setup.endpoint.socket)

    await asyncio.wait_for(serving, 10)
    assert wind_downs == ["armed"]
    assert listener.exit_reason == "socket_replaced"


@pytest.mark.asyncio
async def test_a_gone_socket_file_is_bound_again_while_the_lock_is_ours(
    in_process_setup: SharedServerSetup,
) -> None:
    host = EchoHost()
    listener = SharedListenerServer(
        host, in_process_setup, self_check_interval_s=0.05, sessions=no_sessions
    )
    serving = asyncio.create_task(listener.serve())
    path = in_process_setup.endpoint.socket
    first = path.stat().st_ino

    path.unlink()
    while not path.exists():
        await asyncio.sleep(0.05)

    assert path.stat().st_ino != first
    assert path.stat().st_mode & 0o777 == 0o600
    assert await _ask(path, {"n": 1}) == {"channel": "1", "echo": {"n": 1}}
    assert not serving.done()
    listener.stop()
    await asyncio.wait_for(serving, 10)


@pytest.mark.asyncio
async def test_a_gone_socket_file_is_not_bound_again_in_a_loosened_run_dir(
    in_process_setup: SharedServerSetup,
) -> None:
    listener = SharedListenerServer(
        EchoHost(), in_process_setup, self_check_interval_s=0.05, sessions=no_sessions
    )
    serving = asyncio.create_task(listener.serve())
    await asyncio.sleep(0)

    in_process_setup.endpoint.socket.unlink()
    in_process_setup.endpoint.run_dir.chmod(0o755)

    await asyncio.wait_for(serving, 10)
    assert not in_process_setup.endpoint.socket.exists()
    assert listener.exit_reason == "socket_lost"


def test_an_idle_server_exits_once_its_linger_is_over(servers: SharedServers) -> None:
    serving = servers.start(env={"VIBE_SHARED_APP_SERVER_LINGER_MS": "1000"})
    _assert_serves(servers.endpoint.socket)

    assert serving.wait(timeout=30) == 0
    assert not servers.endpoint.socket.exists()
    assert lock_is_free(servers.endpoint.lock)


# Loaded by the server through ``PYTHONPATH``: SIGUSR2 blocks its main
# thread, so its event loop, as a stuck read or a deadlock would.
_BLOCK_ON_SIGUSR2 = """
import signal, time
signal.signal(signal.SIGUSR2, lambda *_: time.sleep(3600))
"""


def _until(condition: Callable[[], bool], what: str, *, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting until {what}"
        time.sleep(0.1)


def test_a_server_with_a_blocked_loop_ends_itself_and_frees_its_sessions(
    servers: SharedServers,
) -> None:
    site = servers.vibe_home / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(_BLOCK_ON_SIGUSR2)
    python_path = os.pathsep.join(
        filter(None, (str(site), os.environ.get("PYTHONPATH")))
    )
    # The account a server leaves its report under, and sends those under.
    api_key = "watchdog-test-key"
    (servers.vibe_home / ".env").write_text(f"MISTRAL_API_KEY={api_key}\n")
    reports = stuck_reports_dir(
        servers.vibe_home, servers.build, api_key_principal(api_key)
    )
    leave_stuck_report(reports, _stuck_report())
    [earlier] = held_reports.held_files(reports)
    stuck = servers.start(
        env={
            "PYTHONPATH": python_path,
            # Each check credits two 1 s beats at most: a loaded host must
            # starve the loop through four checks in a row to end it early.
            "VIBE_SHARED_APP_SERVER_WATCHDOG_MS": "8000",
            "MISTRAL_API_KEY": api_key,
        }
    )
    _assert_serves(servers.endpoint.socket)
    # Released once the server knows its account: it then knows where to
    # leave its own report.
    _until(lambda: not _files(reports), "the earlier report is sent", timeout_s=30)
    work = servers.vibe_home / "work"
    work.mkdir()
    holder = _Client(servers.endpoint.socket)
    session_id = holder.start(work)
    holder.call("session/shellCommand", {"sessionId": session_id, "command": "true"})
    sessions = servers.vibe_home / "logs" / "session"
    assert session_id in held_session_ids(sessions)

    stuck.send_signal(signal.SIGUSR2)

    assert stuck.wait(timeout=30) == EXIT_LOOP_STUCK
    holder.close()
    log = servers.stderr_log(stuck)
    assert "event loop has been blocked" in log
    assert "sitecustomize.py" in log
    assert lock_is_free(servers.endpoint.lock)
    assert session_id not in held_session_ids(sessions)
    [left] = held_reports.held_files(reports)
    assert left != earlier
    assert json.loads(left.read_text())["reason"] == "loop_stuck"

    servers.start(env={"MISTRAL_API_KEY": api_key})
    _assert_serves(servers.endpoint.socket)
    resumer = _Client(servers.endpoint.socket)
    try:
        resumed = resumer.call("session/resume", {"sessionId": session_id})
    finally:
        resumer.close()
    assert resumed["state"]["session"]["id"] == session_id
    _until(lambda: not _files(reports), "the report is sent", timeout_s=30)


def _stuck_report() -> SharedExitReport:
    return SharedExitReport(
        reason="loop_stuck",
        uptime_s=1,
        peak_clients=1,
        peak_sessions=1,
        peak_working_sessions=0,
        sessions_created=1,
        rss_mib_at_exit=1,
        footprint_mib_at_exit=1,
        loop_lag_p50_ms=0.0,
        loop_lag_p99_ms=0.0,
        loop_lag_max_ms=0.0,
        slow_callback_count=0,
        peak_rss_mib=None,
        loop_lag_sample_count=0,
        loop_lag_histogram_ms={},
    )


def _files(directory: Path) -> list[Path]:
    """Held, being sent or being written."""
    return list(directory.iterdir())


def test_the_registration_names_the_shared_server(servers: SharedServers) -> None:
    servers.start()
    _assert_serves(servers.endpoint.socket)
    registry = servers.vibe_home / APP_SERVERS

    [entry] = [json.loads(path.read_text()) for path in registry.glob("*.json")]

    assert entry["role"] == "cli-shared"
    assert entry["build"] == servers.build
    assert entry["endpoint"] == os.fspath(servers.endpoint.socket)
    assert entry["machineId"] == machine_id()
    assert entry["bootId"] == boot_id()
    assert entry["host"] == socket.gethostname()
    assert abs(entry["startedAt"] - time.time() * 1000) < 120_000


def test_only_its_user_may_read_the_shared_servers_token(
    servers: SharedServers,
) -> None:
    """Another local user who read it could use the 127.0.0.1 port it guards."""
    registry = servers.vibe_home / APP_SERVERS
    # As a build before this one left it: a plain mkdir under a 022 umask.
    registry.mkdir(parents=True)
    registry.chmod(0o755)
    servers.start()
    _assert_serves(servers.endpoint.socket)

    [registration] = registry.glob("*.json")

    assert stat.S_IMODE(registration.stat().st_mode) == 0o600
    assert stat.S_IMODE(registry.stat().st_mode) == 0o700


@pytest.mark.asyncio
async def test_an_idle_listener_stops_after_its_linger(
    in_process_setup: SharedServerSetup,
) -> None:
    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=60,
        linger_s=0.2,
        sessions=no_sessions,
    )
    started = time.monotonic()

    await asyncio.wait_for(listener.serve(), 10)

    assert time.monotonic() - started >= 0.2
    assert not in_process_setup.endpoint.socket.exists()
    assert listener.exit_reason == "idle"
    assert listener.peak_clients == 0


@pytest.mark.asyncio
async def test_a_connected_client_keeps_it_up_and_its_leaving_starts_the_linger(
    in_process_setup: SharedServerSetup,
) -> None:
    host = EchoHost()
    listener = SharedListenerServer(
        host,
        in_process_setup,
        self_check_interval_s=60,
        linger_s=0.3,
        sessions=no_sessions,
    )
    serving = asyncio.create_task(listener.serve())
    reader, writer = await asyncio.open_unix_connection(
        os.fspath(in_process_setup.endpoint.socket)
    )
    try:
        await _say_hello(reader, writer)
        writer.write(b'{"n": 1}\n')
        await asyncio.wait_for(reader.readline(), 10)
        assert listener.clients == 1

        await asyncio.sleep(0.6)
        assert not serving.done()
    finally:
        writer.close()

    await asyncio.wait_for(serving, 10)
    assert host.ended == ["1"]
    assert listener.peak_clients == 1


@pytest.mark.asyncio
async def test_status_hellos_during_the_linger_do_not_extend_it(
    in_process_setup: SharedServerSetup,
) -> None:
    # As a tmux status line or a prompt asking ``vibe status`` every few
    # seconds: no hello is a client, so none restarts the countdown.
    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=60,
        linger_s=0.5,
        sessions=no_sessions,
    )
    path = in_process_setup.endpoint.socket
    started = time.monotonic()
    serving = asyncio.create_task(listener.serve())
    answered = 0
    while not serving.done() and time.monotonic() - started < 3:
        try:
            reader, writer = await asyncio.open_unix_connection(os.fspath(path))
        except OSError:
            # The idle exit removed the socket file.
            await asyncio.sleep(0.05)
            continue
        try:
            writer.write(hello_line(IN_PROCESS_BUILD, "status"))
            await writer.drain()
            if await asyncio.wait_for(reader.readline(), 10):
                answered += 1
        except OSError:
            pass
        finally:
            writer.close()
        await asyncio.sleep(0.2)

    await asyncio.wait_for(serving, 10)
    assert answered >= 2
    assert time.monotonic() - started < 1.5
    assert listener.exit_reason == "idle"
    assert listener.peak_clients == 0


@pytest.mark.asyncio
async def test_a_session_running_a_turn_keeps_it_up(
    in_process_setup: SharedServerSetup,
) -> None:
    running = [True]
    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=60,
        linger_s=0.1,
        runs_turn=lambda: running[0],
        sessions=no_sessions,
    )
    serving = asyncio.create_task(listener.serve())

    await asyncio.sleep(0.5)
    assert not serving.done()
    running[0] = False

    await asyncio.wait_for(serving, 10)


@pytest.mark.asyncio
async def test_a_client_queued_at_the_idle_exit_is_served_and_keeps_it_up(
    in_process_setup: SharedServerSetup,
) -> None:
    path = in_process_setup.endpoint.socket
    queued: list[socket.socket] = []

    def queue_a_client() -> bool:
        # Asked as the server finds itself idle: the client connects while
        # the loop cannot accept it, so it waits in the socket's queue.
        if not queued:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(os.fspath(path))
            queued.append(client)
        return False

    host = EchoHost()
    listener = SharedListenerServer(
        host,
        in_process_setup,
        self_check_interval_s=60,
        linger_s=0,
        runs_turn=queue_a_client,
        sessions=no_sessions,
    )
    serving = asyncio.create_task(listener.serve())
    while not queued:
        await asyncio.sleep(0.01)
    reader, writer = await asyncio.open_unix_connection(sock=queued[0])
    try:
        await _say_hello(reader, writer)
        writer.write(b'{"n": 1}\n')
        await writer.drain()
        answer = json.loads(await asyncio.wait_for(reader.readline(), 10))

        assert answer == {"channel": "1", "echo": {"n": 1}}
        await _bound_again(in_process_setup)
        assert await _ask(path, {"n": 2}) == {"channel": "2", "echo": {"n": 2}}
        assert not serving.done()
    finally:
        writer.close()

    await asyncio.wait_for(serving, 10)
    assert not path.exists()


async def _bound_again(setup: SharedServerSetup) -> None:
    """Once the idle exit accepted a client's ``connect``, the server binds
    its socket again for the next clients.
    """
    deadline = time.monotonic() + 10
    while not setup.endpoint_is_ours():
        assert time.monotonic() < deadline, "the socket was not bound again"
        await asyncio.sleep(0.01)


def _queue_a_client_at_each_exit(
    listener: SharedListenerServer,
    setup: SharedServerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> list[socket.socket]:
    """The clients that connect as each idle exit starts, just before the
    socket file goes: the loop cannot accept them, so they wait in the queue.
    """
    queued: list[socket.socket] = []
    remove_endpoint = listener._remove_endpoint

    def a_client_queues() -> None:
        # Not as the server stops: the socket file is already gone.
        if setup.endpoint_is_ours():
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(os.fspath(setup.endpoint.socket))
            queued.append(client)
        remove_endpoint()

    monkeypatch.setattr(listener, "_remove_endpoint", a_client_queues)
    return queued


@pytest.mark.asyncio
async def test_a_status_asked_at_the_idle_exit_is_answered_and_lets_it_stop(
    in_process_setup: SharedServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Said after the settle: the exit waits for the hello, and only a
    # ``connect`` it accepted would keep the server up.
    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=60,
        linger_s=0.2,
        sessions=no_sessions,
    )
    queued = _queue_a_client_at_each_exit(listener, in_process_setup, monkeypatch)
    serving = asyncio.create_task(listener.serve())
    while not queued:
        await asyncio.sleep(0.01)
    reader, writer = await asyncio.open_unix_connection(sock=queued[0])
    try:
        await asyncio.sleep(0.2)
        writer.write(hello_line(IN_PROCESS_BUILD, "status"))
        await writer.drain()
        status = json.loads(await asyncio.wait_for(reader.readline(), 10))
    finally:
        writer.close()

    await asyncio.wait_for(serving, 10)
    assert status["ok"] is True, status
    assert listener.exit_reason == "idle"
    assert listener.peak_clients == 0
    # Not bound again for a second linger.
    assert len(queued) == 1


@pytest.mark.asyncio
async def test_a_client_silent_at_the_idle_exit_lets_it_stop_after_the_hello_timeout(
    in_process_setup: SharedServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=60,
        linger_s=0,
        sessions=no_sessions,
        hello_timeout_s=0.3,
    )
    queued = _queue_a_client_at_each_exit(listener, in_process_setup, monkeypatch)
    started = time.monotonic()
    try:
        await asyncio.wait_for(listener.serve(), 10)
    finally:
        for client in queued:
            client.close()

    assert time.monotonic() - started >= 0.3
    assert listener.exit_reason == "idle"
    assert len(queued) == 1


@pytest.mark.asyncio
async def test_a_connect_still_in_its_checks_at_the_idle_exit_keeps_it_up(
    in_process_setup: SharedServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each access check may take up to a hello timeout, a check thread's
    wait included: a ``connect`` queued at the idle exit whose two checks
    together take longer than one hello timeout is still answered ``ok``
    and served, not dropped as the server stops.
    """

    class _Slow(AccessChecks):
        __slots__ = ()

        def before_hello(self, pid: int) -> NotAllowedReason | None:
            time.sleep(0.6)
            return None

        def for_intent(self, pid: int, intent: HelloIntent) -> NotAllowedReason | None:
            time.sleep(0.6)
            return None

    access = _Slow(server_pid=_exited_pid(), cli=FileId.of(this_program()))
    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=60,
        linger_s=0,
        sessions=no_sessions,
        peer_checks=SharedPeerChecks(access, CheckThreads(wait_s=0.1)),
        hello_timeout_s=1.0,
    )
    queued = _queue_a_client_at_each_exit(listener, in_process_setup, monkeypatch)
    serving = asyncio.create_task(listener.serve())
    while not queued:
        await asyncio.sleep(0.01)
    reader, writer = await asyncio.open_unix_connection(sock=queued[0])
    try:
        await _say_hello(reader, writer)
        writer.write(b'{"n": 1}\n')
        await writer.drain()
        answer = json.loads(await asyncio.wait_for(reader.readline(), 10))

        assert answer == {"channel": "1", "echo": {"n": 1}}
        assert not serving.done()
        await _bound_again(in_process_setup)
    finally:
        writer.close()

    # Its leaving starts a second linger; that exit's client says nothing.
    await asyncio.wait_for(serving, 20)
    for client in queued:
        client.close()
    assert listener.exit_reason == "idle"
    assert listener.peak_clients == 1


class _Allowed(AccessChecks):
    __slots__ = ()

    def before_hello(self, pid: int) -> NotAllowedReason | None:
        return None

    def for_intent(self, pid: int, intent: HelloIntent) -> NotAllowedReason | None:
        return None


class _WatchedThreads(CheckThreads):
    """Check threads that note when each check asks for one."""

    def __init__(self, limit: int, *, wait_s: float) -> None:
        super().__init__(limit, wait_s=wait_s)
        self.asked: list[float] = []

    async def run[T](self, read: Callable[[], T]) -> T:
        self.asked.append(time.monotonic())
        return await super().run(read)


@pytest.mark.asyncio
async def test_a_connect_waiting_for_a_check_thread_at_the_idle_exit_keeps_it_up(
    in_process_setup: SharedServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``connect`` queued at the idle exit whose first check waits for a
    check thread almost as long as a check may wait for one is still answered
    ``ok`` and served, not dropped as the server stops.
    """
    hello_timeout_s = 2.0
    threads = _WatchedThreads(1, wait_s=check_wait_s(hello_timeout_s))
    access = _Allowed(server_pid=_exited_pid(), cli=FileId.of(this_program()))
    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=60,
        linger_s=0,
        sessions=no_sessions,
        peer_checks=SharedPeerChecks(access, threads),
        hello_timeout_s=hello_timeout_s,
    )
    queued = _queue_a_client_at_each_exit(listener, in_process_setup, monkeypatch)
    # Holds the only check thread until the queued connect has waited for it
    # most of the time a check may wait.
    released = threading.Event()
    holder = asyncio.create_task(threads.run(released.wait))
    serving = asyncio.create_task(listener.serve())
    try:
        while len(threads.asked) < 2:
            assert not serving.done()
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.75 * threads.wait_s)
        released.set()
        reader, writer = await asyncio.open_unix_connection(sock=queued[0])
        try:
            await _say_hello(reader, writer)
            writer.write(b'{"n": 1}\n')
            await writer.drain()
            answer = json.loads(await asyncio.wait_for(reader.readline(), 10))

            assert answer == {"channel": "1", "echo": {"n": 1}}
            assert not serving.done()
            await _bound_again(in_process_setup)
        finally:
            writer.close()
    finally:
        released.set()
        await holder

    # Its leaving starts a second linger; that exit's client says nothing.
    await asyncio.wait_for(serving, 20)
    for client in queued:
        client.close()
    assert listener.exit_reason == "idle"
    assert listener.peak_clients == 1


@pytest.mark.asyncio
async def test_a_connect_said_after_the_settle_at_the_idle_exit_keeps_it_up(
    in_process_setup: SharedServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=60,
        linger_s=0.2,
        sessions=no_sessions,
        # The second exit's client says nothing.
        hello_timeout_s=0.3,
    )
    queued = _queue_a_client_at_each_exit(listener, in_process_setup, monkeypatch)
    serving = asyncio.create_task(listener.serve())
    while not queued:
        await asyncio.sleep(0.01)
    reader, writer = await asyncio.open_unix_connection(sock=queued[0])
    try:
        await asyncio.sleep(0.2)
        await _say_hello(reader, writer)
        writer.write(b'{"n": 1}\n')
        await writer.drain()
        answer = json.loads(await asyncio.wait_for(reader.readline(), 10))

        assert answer == {"channel": "1", "echo": {"n": 1}}
        assert not serving.done()
        await _bound_again(in_process_setup)
    finally:
        writer.close()

    await asyncio.wait_for(serving, 10)
    queued[-1].close()
    assert listener.exit_reason == "idle"
    # Its leaving started a second linger, then an exit with no client.
    assert len(queued) == 2


@pytest.mark.asyncio
async def test_a_turn_started_during_the_idle_exit_keeps_it_up(
    in_process_setup: SharedServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A left turn or a loop on the server's own channel may start after the
    # linger ended, while the exit takes its queue.
    running = [False]
    exits: list[None] = []
    accept_queued = _shared_server._accept_queued

    def a_turn_starts(sock: socket.socket) -> list[socket.socket]:
        if not exits:
            running[0] = True
        exits.append(None)
        return accept_queued(sock)

    monkeypatch.setattr(_shared_server, "_accept_queued", a_turn_starts)
    path = in_process_setup.endpoint.socket
    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=60,
        linger_s=0,
        runs_turn=lambda: running[0],
        sessions=no_sessions,
    )
    serving = asyncio.create_task(listener.serve())
    while not running[0]:
        await asyncio.sleep(0.01)

    await asyncio.sleep(0.3)
    assert not serving.done()
    # Bound again for the next clients.
    assert in_process_setup.endpoint_is_ours()
    assert await _ask(path, {"n": 1}) == {"channel": "1", "echo": {"n": 1}}
    running[0] = False

    await asyncio.wait_for(serving, 10)
    assert listener.exit_reason == "idle"
    assert len(exits) == 2


@pytest.mark.asyncio
async def test_the_self_check_leaves_the_endpoint_to_the_idle_exit(
    in_process_setup: SharedServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Self-checks fall inside the idle exit's window between removing the
    # socket and binding it again: none may bind it meanwhile.
    monkeypatch.setattr(_shared_serving, "_ACCEPTED_SETTLE_S", 0.3)
    path = in_process_setup.endpoint.socket
    queued: list[socket.socket] = []

    def queue_a_client() -> bool:
        if not queued:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(os.fspath(path))
            queued.append(client)
        return False

    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=0.05,
        linger_s=0,
        runs_turn=queue_a_client,
        sessions=no_sessions,
    )
    serving = asyncio.create_task(listener.serve())
    while not queued:
        await asyncio.sleep(0.01)
    reader, writer = await asyncio.open_unix_connection(sock=queued[0])
    try:
        await _say_hello(reader, writer)
        writer.write(b'{"n": 1}\n')
        await writer.drain()
        answer = json.loads(await asyncio.wait_for(reader.readline(), 10))

        assert answer == {"channel": "1", "echo": {"n": 1}}
        await asyncio.sleep(0.2)
        assert not serving.done()
        await _bound_again(in_process_setup)
        assert await _ask(path, {"n": 2}) == {"channel": "2", "echo": {"n": 2}}
    finally:
        writer.close()

    await asyncio.wait_for(serving, 10)
    assert listener.exit_reason == "idle"


@pytest.mark.asyncio
async def test_the_idle_exit_leaves_an_endpoint_a_self_check_lost(
    in_process_setup: SharedServerSetup,
) -> None:
    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=60,
        linger_s=0,
        sessions=no_sessions,
    )
    # As a self-check that held the endpoint lock leaves it.
    listener._lose_endpoint("its lock file is gone or replaced", "lock_lost")

    assert not await listener._served_queued_connections()
    # Neither removed nor bound again by the idle exit.
    assert in_process_setup.endpoint.socket.exists()


class _TurnRoot:
    def __init__(self, *, working: bool) -> None:
        self.has_turn_work = working


class _HeldChannel:
    def __init__(self, root: object) -> None:
        self._root = root

    def held_root(self) -> object:
        return self._root


class _OpenSessionsWithChannels:
    def __init__(self, *roots: object) -> None:
        self._channels = [_HeldChannel(root) for root in roots]

    def channels(self) -> list[_HeldChannel]:
        return self._channels

    def parked_sessions(self) -> dict[str, object]:
        return {}


def test_a_turn_on_a_channel_keeps_the_server_up() -> None:
    # Such as the server's own channel, running a left turn.
    idle = _OpenSessionsWithChannels(_TurnRoot(working=False), None)
    working = _OpenSessionsWithChannels(
        _TurnRoot(working=False), _TurnRoot(working=True)
    )

    assert not runs_a_turn(cast(OpenSessions, idle))
    assert runs_a_turn(cast(OpenSessions, working))


async def _status_answer(path: Path) -> dict[str, Any] | None:
    """The ``status`` answer; None when nothing listens at ``path``."""
    try:
        return await _hello_answer(path, hello_line(IN_PROCESS_BUILD, "status"))
    except (FileNotFoundError, ConnectionRefusedError):
        return None


async def _draining_status(path: Path) -> dict[str, Any]:
    """The first ``status`` answer that says the server drains."""
    async with asyncio.timeout(10):
        while True:
            status = await _status_answer(path)
            if status is not None and "draining" in status:
                return status
            await asyncio.sleep(0.05)


class _CountedChecks:
    """Lets every peer through, and records the intents it checked."""

    def __init__(self) -> None:
        self.intents: list[HelloIntent] = []

    async def before_hello(self, peer: HelloPeer) -> NotAllowedReason | None:
        return None

    async def for_intent(
        self, peer: HelloPeer, intent: HelloIntent
    ) -> NotAllowedReason | None:
        self.intents.append(intent)
        return None


@pytest.mark.asyncio
async def test_an_install_change_stops_taking_clients_and_stops_once_idle(
    in_process_setup: SharedServerSetup,
) -> None:
    path = in_process_setup.endpoint.socket
    changed = [False]
    host = EchoHost()
    checks = _CountedChecks()
    listener = SharedListenerServer(
        host,
        in_process_setup,
        self_check_interval_s=0.05,
        install_changed=lambda: changed[0],
        sessions=no_sessions,
        peer_checks=checks,
    )
    serving = asyncio.create_task(listener.serve())
    reader, writer = await asyncio.open_unix_connection(os.fspath(path))
    try:
        await _say_hello(reader, writer)
        status = await _status_answer(path)
        assert status is not None
        assert "draining" not in status
        changed[0] = True

        # It still answers ``status``, which says why it drains.
        status = await _draining_status(path)
        assert status["ok"] is True
        assert status["draining"] == "install_changed"
        assert status["clients"] == 1
        # A new ``connect`` is closed unanswered, without an intent check.
        checks.intents.clear()
        assert await _ask(path, {"n": 2}) is None
        assert checks.intents == []
        # Its connected client is still served.
        writer.write(b'{"n": 1}\n')
        await writer.drain()
        answer = json.loads(await asyncio.wait_for(reader.readline(), 10))
        assert answer == {"channel": "1", "echo": {"n": 1}}
        assert not serving.done()
    finally:
        writer.close()

    await asyncio.wait_for(serving, 10)
    assert listener.exit_reason == "install_changed"
    assert host.channel_ids == ["1"]
    assert not path.exists()


@pytest.mark.asyncio
async def test_a_server_draining_after_an_install_change_takes_a_stop(
    in_process_setup: SharedServerSetup,
) -> None:
    path = in_process_setup.endpoint.socket
    host = EchoHost()
    changed = asyncio.Event()
    listener = SharedListenerServer(
        host,
        in_process_setup,
        self_check_interval_s=0.05,
        install_changed=changed.is_set,
        sessions=no_sessions,
    )
    serving = asyncio.create_task(listener.serve())
    reader, writer = await asyncio.open_unix_connection(os.fspath(path))
    try:
        await _say_hello(reader, writer)
        changed.set()
        await _draining_status(path)

        stopped = await _hello_answer(path, hello_line(IN_PROCESS_BUILD, "stop"))

        assert stopped == {"vibeHello": 1, "ok": True, "stopping": True, "sessions": []}
        await asyncio.wait_for(serving, 10)
    finally:
        writer.close()
    assert host.ended == ["1"]
    assert not path.exists()


@pytest.mark.asyncio
async def test_a_server_draining_after_an_install_change_keeps_its_endpoint(
    in_process_setup: SharedServerSetup,
) -> None:
    """The self-checks go on while it drains: they touch its files so that a
    cleaner keeps them, restore a removed socket, and close the listener once
    the lock file is gone.
    """
    endpoint = in_process_setup.endpoint
    path = endpoint.socket
    changed = asyncio.Event()
    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=0.05,
        install_changed=changed.is_set,
        sessions=no_sessions,
    )
    serving = asyncio.create_task(listener.serve())
    reader, writer = await asyncio.open_unix_connection(os.fspath(path))
    try:
        await _say_hello(reader, writer)
        changed.set()
        await _draining_status(path)
        paths = (path, endpoint.lock, endpoint.run_dir)
        for touched in paths:
            os.utime(touched, (1, 1), follow_symlinks=False)
        async with asyncio.timeout(10):
            while any(
                min(os.lstat(p).st_atime, os.lstat(p).st_mtime) < 2 for p in paths
            ):
                await asyncio.sleep(0.05)

        path.unlink()
        assert (await _draining_status(path))["draining"] == "install_changed"

        endpoint.lock.unlink()
        async with asyncio.timeout(10):
            while await _status_answer(path) is not None:
                await asyncio.sleep(0.05)
        assert not serving.done()
    finally:
        writer.close()
    await asyncio.wait_for(serving, 10)
    assert listener.exit_reason == "lock_lost"


@pytest.mark.asyncio
async def test_hellos_during_a_drain_after_an_install_change_let_it_stop(
    in_process_setup: SharedServerSetup,
) -> None:
    # As a tmux status line asking ``vibe status`` while the last client leaves.
    path = in_process_setup.endpoint.socket
    changed = asyncio.Event()
    listener = SharedListenerServer(
        EchoHost(),
        in_process_setup,
        self_check_interval_s=0.05,
        install_changed=changed.is_set,
        sessions=no_sessions,
    )
    serving = asyncio.create_task(listener.serve())
    reader, writer = await asyncio.open_unix_connection(os.fspath(path))
    await _say_hello(reader, writer)
    changed.set()
    await _draining_status(path)

    async def keep_asking() -> None:
        while True:
            await _status_answer(path)
            await _ask(path, {"n": 1})
            await asyncio.sleep(0.02)

    asking = asyncio.create_task(keep_asking())
    try:
        writer.close()
        await asyncio.wait_for(serving, 5)
    finally:
        asking.cancel()
        with contextlib.suppress(asyncio.CancelledError, OSError):
            await asking
    assert listener.exit_reason == "install_changed"


@pytest.mark.asyncio
async def test_each_self_check_touches_the_socket_lock_and_run_dir(
    in_process_setup: SharedServerSetup,
) -> None:
    endpoint = in_process_setup.endpoint
    paths = (endpoint.socket, endpoint.lock, endpoint.run_dir)
    for path in paths:
        os.utime(path, (1, 1), follow_symlinks=False)
    listener = SharedListenerServer(
        EchoHost(), in_process_setup, self_check_interval_s=0.05, sessions=no_sessions
    )
    serving = asyncio.create_task(listener.serve())
    try:
        async with asyncio.timeout(10):
            while any(
                min(os.lstat(path).st_atime, os.lstat(path).st_mtime) < 2
                for path in paths
            ):
                await asyncio.sleep(0.05)
        # Still the socket it bound.
        assert in_process_setup.endpoint_is_ours()
    finally:
        listener.stop()
        await asyncio.wait_for(serving, 10)


class _EndpointWatchingHost(EchoHost):
    """Records, as each channel ends, whether the socket file is still there."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = path
        self.socket_left: list[bool] = []

    async def serve(
        self,
        channel: JsonRpcTransport,
        *,
        channel_id: str,
        client_pid: int | None = None,
    ) -> None:
        await super().serve(channel, channel_id=channel_id, client_pid=client_pid)
        self.socket_left.append(self._path.exists())


@pytest.mark.asyncio
async def test_stopping_removes_the_socket_before_the_channels_end(
    in_process_setup: SharedServerSetup,
) -> None:
    path = in_process_setup.endpoint.socket
    host = _EndpointWatchingHost(path)
    listener = SharedListenerServer(
        host, in_process_setup, self_check_interval_s=60, sessions=no_sessions
    )
    serving = asyncio.create_task(listener.serve())
    reader, writer = await asyncio.open_unix_connection(os.fspath(path))
    try:
        await _say_hello(reader, writer)
        writer.write(b'{"n": 1}\n')
        await asyncio.wait_for(reader.readline(), 10)

        listener.stop()
        await asyncio.wait_for(serving, 10)
    finally:
        writer.close()

    assert host.socket_left == [False]
    assert listener.exit_reason == "stop"


def _install_record(record: Path, content: bytes) -> None:
    """As an installer writes it: a new file moved in place. One rewritten in
    place with the same size within one mtime tick looks unchanged.
    """
    staged = record.with_name("RECORD.new")
    staged.write_bytes(content)
    os.replace(staged, record)


def test_the_install_watch_sees_a_replaced_or_removed_record(tmp_path: Path) -> None:
    record = tmp_path / "RECORD"
    record.write_bytes(b"vibe/__init__.py,sha256=a,1\n")
    build = release_build_id("1.0.0", record.read_bytes())
    watch = InstallWatch(build, "1.0.0", record)

    assert not watch.changed()
    # Rewritten with the same files: the same install.
    _install_record(record, b"vibe/__init__.py,sha256=a,1\n")
    assert not watch.changed()
    _install_record(record, b"vibe/__init__.py,sha256=b,1\n")
    assert watch.changed()
    record.unlink()
    assert watch.changed()


def test_the_install_watch_never_fires_for_a_source_checkout() -> None:
    assert not InstallWatch("1.0.0+dev.000000000000", "1.0.0", None).changed()


def test_a_new_server_waits_longer_than_an_idle_exit_holds_the_lock() -> None:
    """Once its endpoint is gone, an idle exit waits for the hellos still under
    way, then winds down, all the while holding the lock: a server a client
    starts meanwhile is still waiting for the lock when it is let go, rather
    than lose an election no other server runs and have its client start
    another.
    """
    greeter = HelloGreeter(
        build=IN_PROCESS_BUILD,
        sessions=no_sessions,
        clients=lambda: 0,
        stop=lambda: None,
    )
    # The hellos, then the wind-down, past whose deadline the process exits.
    exit_hold_s = (
        greeter.longest_s + _shared_serving._ACCEPTED_SETTLE_S + TERMINATION_DEADLINE_S
    )

    # Time to notice the lock is free, on a loaded machine.
    assert SharedServerTimings().lock_wait_s - exit_hold_s >= 1


def test_the_timings_are_read_once_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIBE_SHARED_APP_SERVER_LINGER_MS", "1500")
    monkeypatch.setenv("VIBE_SHARED_APP_SERVER_SELF_CHECK_MS", "not a number")
    monkeypatch.delenv("VIBE_SHARED_APP_SERVER_LOCK_WAIT_MS", raising=False)

    timings = SharedServerTimings.from_env()
    # The server's private variables leave its environment once read.
    monkeypatch.delenv("VIBE_SHARED_APP_SERVER_LINGER_MS")

    assert timings == SharedServerTimings(linger_s=1.5)


@pytest.mark.asyncio
async def test_a_runtime_that_cannot_load_gives_up_the_socket_and_lock(
    vibe_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable() -> None:
        raise ExperimentalHarnessUnavailableError("no runtime")

    monkeypatch.setattr(_shared_serving, "require_experimental_harness", unavailable)
    run_dir = vibe_home / "run"
    run_dir.mkdir(mode=0o700)
    endpoint = SharedEndpoint(run_dir, "k")
    setup = SharedServerSetup(
        endpoint,
        "b",
        take_lifetime_lock(endpoint.lock, wait_s=0),
        bind_listener(endpoint),
    )
    try:
        with pytest.raises(ExperimentalHarnessUnavailableError):
            await _shared_serving.serve_shared(setup)

        assert not endpoint.socket.exists()
        os.close(take_lifetime_lock(endpoint.lock, wait_s=0))
    finally:
        setup.listener.sock.close()


def test_the_exit_report_is_skipped_near_the_wind_down_deadline() -> None:
    now = time.monotonic()

    assert _shared_serving._time_left_to_report([])
    assert _shared_serving._time_left_to_report([now])
    assert not _shared_serving._time_left_to_report([now - 8.0])


def _wait_for_a_new_socket(path: Path, old_inode: int) -> None:
    deadline = time.monotonic() + READY_TIMEOUT_S
    while time.monotonic() < deadline:
        with contextlib.suppress(FileNotFoundError):
            if path.stat().st_ino != old_inode:
                return
        time.sleep(0.05)
    raise AssertionError("no new server bound the socket")


def test_a_server_whose_lock_stays_keeps_serving_through_its_self_checks(
    servers: SharedServers,
) -> None:
    serving = servers.start(env={"VIBE_SHARED_APP_SERVER_SELF_CHECK_MS": "200"})
    _assert_serves(servers.endpoint.socket)
    inode = servers.endpoint.socket.stat().st_ino

    time.sleep(1.5)

    assert serving.poll() is None
    assert servers.endpoint.socket.stat().st_ino == inode
    _assert_serves(servers.endpoint.socket)


def test_a_retired_server_keeps_its_session_and_its_replacement_refuses_it(
    servers: SharedServers,
) -> None:
    retired = servers.start(env={"VIBE_SHARED_APP_SERVER_SELF_CHECK_MS": "200"})
    _assert_serves(servers.endpoint.socket)
    work = servers.vibe_home / "work"
    work.mkdir()
    holder = _Client(servers.endpoint.socket)
    try:
        session_id = holder.start(work)
        holder.call(
            "session/shellCommand", {"sessionId": session_id, "command": "true"}
        )
        old_socket = servers.endpoint.socket.stat().st_ino
        stuck_lock = servers.endpoint.lock.stat().st_ino
        retired.send_signal(signal.SIGSTOP)
        try:
            _age(servers.endpoint.socket)
            replacement = servers.start(env=_REPLACE_STUCK)
            _wait_for_a_new_socket(servers.endpoint.socket, old_socket)
            assert servers.endpoint.lock.stat().st_ino != stuck_lock
            while_stuck = _resume_elsewhere(servers.endpoint.socket, session_id)
        finally:
            retired.send_signal(signal.SIGCONT)

        _assert_held_by(while_stuck, retired.pid)
        holder.call(
            "session/shellCommand", {"sessionId": session_id, "command": "true"}
        )
        after_resume = _resume_elsewhere(servers.endpoint.socket, session_id)
        _assert_held_by(after_resume, retired.pid)
        assert retired.poll() is None
    finally:
        holder.close()

    assert retired.wait(timeout=30) == 0
    resumed = _resume_elsewhere(servers.endpoint.socket, session_id)
    assert "error" not in resumed, resumed
    assert replacement.poll() is None


def _resume_elsewhere(path: Path, session_id: str) -> dict[str, Any]:
    client = _Client(path)
    try:
        return client.answer("session/resume", {"sessionId": session_id})
    finally:
        client.close()


def _assert_held_by(refused: dict[str, Any], pid: int) -> None:
    assert refused["error"]["code"] == "conflict", refused
    assert refused["error"]["data"]["harnessCode"] == "session_busy", refused
    assert refused["error"]["data"]["details"]["process_id"] == pid, refused


_REPLACE_STUCK = {_shared_server.REPLACE_STUCK_ENV: "120000"}


def _age(path: Path) -> None:
    old = time.time() - 600
    os.utime(path, (old, old), follow_symlinks=False)


def test_a_replacement_its_checks_refuse_leaves_the_stuck_server_its_lock(
    servers: SharedServers,
) -> None:
    stuck = servers.start()
    _assert_serves(servers.endpoint.socket)
    lock = servers.endpoint.lock.stat().st_ino
    stuck.send_signal(signal.SIGSTOP)
    try:
        _age(servers.endpoint.socket)
        servers.run_dir.chmod(0o755)
        refused = servers.start(env=_REPLACE_STUCK)
        assert refused.wait(timeout=READY_TIMEOUT_S) == EXIT_REFUSED
        assert "has mode 755" in servers.stderr_log(refused)
        assert servers.endpoint.lock.stat().st_ino == lock
    finally:
        servers.run_dir.chmod(0o700)
        stuck.send_signal(signal.SIGCONT)
    _assert_serves(servers.endpoint.socket)
    assert stuck.poll() is None


def test_a_bind_failure_once_the_stuck_server_was_retired_is_retried_not_refused(
    servers: SharedServers,
) -> None:
    """The sibling of the test above: here the check that fails (binding the
    socket) only runs once the replacement already retired the stuck
    server's lock, so the key is unlocked exactly as after a lost election.
    The CLI must retry, not show a reason and fall back to a private server
    while nothing heals the key.
    """
    stuck = servers.start()
    _assert_serves(servers.endpoint.socket)
    lock = servers.endpoint.lock.stat().st_ino
    stuck.send_signal(signal.SIGSTOP)
    try:
        servers.endpoint.socket.unlink()
        servers.endpoint.socket.mkdir()
        _age(servers.endpoint.socket)
        refused = servers.start(env=_REPLACE_STUCK)
        assert refused.wait(timeout=READY_TIMEOUT_S) == EXIT_LOST_ELECTION
        # Unlike a plain lock race, this one already retired a holder: its
        # reason stays in its log instead of vanishing with the rest of it.
        assert "is a directory" in servers.stderr_log(refused)
        assert servers.endpoint.lock.stat().st_ino != lock
        assert lock_is_free(servers.endpoint.lock)
    finally:
        servers.endpoint.socket.rmdir()
        stuck.send_signal(signal.SIGCONT)
    assert stuck.poll() is None


@pytest.mark.parametrize("failure_point", ["cwd", "bind"])
@pytest.mark.parametrize("retired", [True, False])
def test_a_post_lock_failure_is_retryable_only_once_a_stuck_server_was_retired(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, retired: bool, failure_point: str
) -> None:
    """``_prepare_detached`` takes the lock before it changes its working
    directory and binds its socket (the module's docstring, steps 5-7): a
    failure there leaves the key unlocked exactly as a lost election does,
    but only once a retirement already freed that key should the CLI treat
    it that way instead of a plain refusal.
    """
    monkeypatch.setattr(_shared_server, "detach_from_terminal", lambda: None)
    monkeypatch.setattr(_shared_server, "retire_stuck_server", lambda *a, **k: retired)
    if failure_point == "cwd":

        def _cwd_refuses(endpoint: SharedEndpoint) -> Path:
            raise RunDirRejected("refused for the test")

        monkeypatch.setattr(_shared_server, "prepare_server_cwd", _cwd_refuses)
    else:

        def _bind_refuses(endpoint: SharedEndpoint) -> SharedListener:
            raise SharedServerRefused(f"Could not bind {endpoint.socket}: refused")

        monkeypatch.setattr(_shared_server, "bind_listener", _bind_refuses)

    build = _this_build()
    run_dir = tmp_path / "run"
    original_cwd = os.getcwd()
    try:
        with pytest.raises(SharedServerRefused) as excinfo:
            _shared_server._prepare_detached(  # pyright: ignore[reportPrivateUsage]
                build=build,
                run_dir=run_dir,
                vibe_home=tmp_path,
                timings=SharedServerTimings(replace_stuck_after_s=0.0),
            )
    finally:
        os.chdir(original_cwd)

    assert excinfo.value.exit_code == (EXIT_LOST_ELECTION if retired else EXIT_REFUSED)
    # Either way the reason stays worth keeping: only a plain lock race, which
    # never reaches this point, leaves no log behind.
    assert excinfo.value.keep_log is True
    lock_path = run_dir / f"{current_rendezvous_key(build, tmp_path)}.lock"
    assert lock_is_free(lock_path)


def test_a_stuck_holder_is_retired_only_when_its_socket_is_old_and_its_lock_held(
    vibe_home: Path,
) -> None:
    run_dir = vibe_home / "run"
    run_dir.mkdir(mode=0o700)
    endpoint = SharedEndpoint(run_dir, "k")
    assert len(os.fsencode(endpoint.socket)) < _SUN_PATH_MAX
    holder = take_lifetime_lock(endpoint.lock, wait_s=0)
    try:
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(os.fspath(endpoint.socket))
        stale.close()
        retire = functools.partial(
            _shared_server.retire_stuck_server, endpoint, stuck_after_s=120
        )

        assert not retire()
        _age(endpoint.socket)
        os.close(holder)
        holder = -1
        assert not retire()
        assert endpoint.lock.exists()
        holder = take_lifetime_lock(endpoint.lock, wait_s=0)
        assert retire()
        assert not endpoint.lock.exists()
        endpoint.socket.unlink()
        assert not retire()
    finally:
        if holder >= 0:
            os.close(holder)


_SUN_PATH_MAX = 104


def test_socket_paths_under_the_short_vibe_home_fit_the_macos_sun_path_limit(
    vibe_home: Path, build: str
) -> None:
    for key in ("k", current_rendezvous_key(build, vibe_home)):
        socket_path = SharedEndpoint(vibe_home / "run", key).socket
        assert len(os.fsencode(socket_path)) < _SUN_PATH_MAX, socket_path


def test_a_lock_waiter_takes_a_new_lock_file_once_its_holder_is_retired(
    tmp_path: Path,
) -> None:
    lock = tmp_path / "k.lock"
    holder = take_lifetime_lock(lock, wait_s=0)
    retired = os.fstat(holder).st_ino
    taken: list[int] = []
    waiter = threading.Thread(
        target=lambda: taken.append(take_lifetime_lock(lock, wait_s=20))
    )
    try:
        waiter.start()
        time.sleep(0.3)
        assert not taken
        started = time.monotonic()
        lock.unlink()
        waiter.join(timeout=5)

        assert taken, "the waiter still waits on the retired file"
        assert time.monotonic() - started < 2
        assert os.fstat(taken[0]).st_ino == lock.stat().st_ino != retired
    finally:
        os.close(holder)
        waiter.join(timeout=25)
        for fd in taken:
            os.close(fd)
