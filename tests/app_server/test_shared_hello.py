"""Hello v1 on the shared app server: real server processes on a socket in a
temporary Vibe home, started as a CLI starts them, and the listener in
process.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
import contextlib
import functools
import json
import logging
import os
from pathlib import Path
import socket
import sys
import threading
import time
from typing import Any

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
)
from vibe.app_server import _shared_server
from vibe.app_server._shared_access import CheckThreadsBusy
from vibe.app_server._shared_hello import (
    BadHello,
    ChecksOverloaded,
    HelloIntent,
    HelloPeer,
    NotAllowedReason,
    SharedSession,
    parse_hello,
)
from vibe.app_server._shared_server import SharedServerSetup
from vibe.app_server._shared_serving import SharedListenerServer
from vibe.app_server._socket_transport import peer_uid
from vibe.core.build_id import current_build_id

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX shared server"),
    pytest.mark.timeout(120),
    # The real platform: peer credentials and the boot id differ per OS.
    pytest.mark.usefixtures("host_platform"),
]

_OTHER_BUILD = "0.0.0+r.000000000000"
_CLIENT_INFO = {"clientInfo": {"name": "test", "version": "0"}, "capabilities": {}}
# A model whose provider accepts the connection and never answers: a turn
# keeps working until it is stopped, and no request leaves the machine.
_HANGING_MODEL_CONFIG = """
active_model = "hanging-model"
include_project_context = false
[experiments]
enable = false
[telemetry]
enable = false
[[providers]]
name = "hanging"
api_base = "http://127.0.0.1:{port}/v1"
api_key_env_var = "TEST_HANGING_API_KEY"
api_style = "openai"
[[models]]
name = "hanging-model"
provider = "hanging"
alias = "hanging-model"
thinking = "off"
"""


@pytest.fixture(scope="module")
def build() -> str:
    build = current_build_id()
    assert build is not None
    return build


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


def _read_to_end(client: socket.socket) -> bytes:
    rest = b""
    while True:
        try:
            chunk = client.recv(65536)
        except ConnectionResetError:
            return rest
        if not chunk:
            return rest
        rest += chunk


def _hello(path: Path, build: str, intent: str, **fields: Any) -> dict[str, Any]:
    """The answer to a hello the server answers last: it closes the
    connection after it.
    """
    with connect_when_listening(path) as client:
        client.sendall(hello_line(build, intent, **fields))
        answer = read_line(client)
        rest = _read_to_end(client)
    assert answer is not None, "the server closed the connection without answering"
    assert rest == b"", rest
    return answer


class _Client:
    """A CLI's connection: hello ``connect``, then JSON-RPC."""

    def __init__(self, path: Path, build: str) -> None:
        self.sock = connect_when_listening(path)
        self.sock.sendall(hello_line(build, "connect"))
        self.hello = read_line(self.sock)
        self._lines = self.sock.makefile("rb")
        self._next_id = 0

    def call(self, method: str, params: dict[str, Any]) -> Any:
        self._next_id += 1
        request_id = self._next_id
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        self.sock.sendall(json.dumps({**message, "params": params}).encode() + b"\n")
        while True:
            frame = json.loads(self._lines.readline())
            if frame.get("id") == request_id and "method" not in frame:
                assert "error" not in frame, frame
                return frame["result"]

    def start_session(self, cwd: Path) -> str:
        self.call("initialize", _CLIENT_INFO)
        self.sock.sendall(b'{"jsonrpc":"2.0","method":"initialized","params":{}}\n')
        started = self.call("session/start", {"agentConfig": {"cwd": str(cwd)}})
        return started["state"]["session"]["id"]

    def read_until_closed(self) -> None:
        """Read whatever the server sends until it ends the stream; a server
        that never does fails the test through the socket's timeout.
        """
        try:
            while self._lines.readline():
                pass
        except ConnectionResetError:
            pass

    def close(self) -> None:
        self._lines.close()
        self.sock.close()


@contextlib.contextmanager
def _connected(path: Path, build: str) -> Iterator[_Client]:
    client = _Client(path, build)
    try:
        yield client
    finally:
        client.close()


def _status_when(
    path: Path,
    done: Callable[[dict[str, Any]], bool],
    *,
    timeout_s: float = READY_TIMEOUT_S,
) -> dict[str, Any]:
    """Hello ``status``, asked until ``done`` holds for the answer."""
    deadline = time.monotonic() + timeout_s
    while True:
        status = _hello(path, _OTHER_BUILD, "status")
        if done(status):
            return status
        assert time.monotonic() < deadline, status
        time.sleep(0.2)


@contextlib.contextmanager
def _hanging_provider() -> Iterator[int]:
    """A port that takes connections into its backlog and never answers."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        yield listener.getsockname()[1]


def test_connect_of_this_build_is_answered_then_served(servers: SharedServers) -> None:
    server = servers.start()

    with _connected(servers.endpoint.socket, servers.build) as client:
        initialized = client.call("initialize", _CLIENT_INFO)

    assert client.hello == {
        "vibeHello": 1,
        "ok": True,
        "build": servers.build,
        "pid": server.pid,
    }
    assert initialized["serverInfo"]["name"] == "vibe-app-server"


def test_connect_of_another_build_is_refused_and_the_server_keeps_serving(
    servers: SharedServers,
) -> None:
    server = servers.start()
    with _connected(servers.endpoint.socket, servers.build):
        pass

    refused = _hello(servers.endpoint.socket, _OTHER_BUILD, "connect")

    assert refused == {
        "vibeHello": 1,
        "ok": False,
        "error": "build_mismatch",
        "build": servers.build,
    }
    with _connected(servers.endpoint.socket, servers.build) as client:
        assert client.hello is not None
        assert client.hello["ok"] is True
    assert server.poll() is None


def test_status_lists_the_open_sessions_to_any_build_then_stop_drains(
    servers: SharedServers,
) -> None:
    server = servers.start()
    work = servers.vibe_home / "work"
    work.mkdir()

    with _connected(servers.endpoint.socket, servers.build) as client:
        session_id = client.start_session(work)
        status = _hello(servers.endpoint.socket, _OTHER_BUILD, "status")

    assert status["vibeHello"] == 1
    assert status["ok"] is True
    assert status["build"] == servers.build
    assert status["pid"] == server.pid
    assert isinstance(status["startedAt"], int)
    # The CLI's connection; not the one asking for the status.
    assert status["clients"] == 1
    [session] = status["sessions"]
    assert set(session) == {"id", "title", "cwd", "state", "held"}
    assert session["id"] == session_id
    assert Path(session["cwd"]).resolve() == work.resolve()
    assert session["state"] == "idle"
    assert session["held"] is True

    # The CLI is gone: its session is stopped, as today.
    _status_when(
        servers.endpoint.socket,
        lambda answer: answer["clients"] == 0 and answer["sessions"] == [],
    )
    stopping = _hello(servers.endpoint.socket, _OTHER_BUILD, "stop")

    assert stopping == {"vibeHello": 1, "ok": True, "stopping": True, "sessions": []}
    assert server.wait(timeout=30) == 0
    assert not servers.endpoint.socket.exists()
    assert lock_is_free(servers.endpoint.lock)


def test_stop_needs_force_while_a_session_works(servers: SharedServers) -> None:
    work = servers.vibe_home / "work"
    work.mkdir()
    with _hanging_provider() as port:
        (servers.vibe_home / "config.toml").write_text(
            _HANGING_MODEL_CONFIG.format(port=port)
        )
        server = servers.start(env={"TEST_HANGING_API_KEY": "test"})
        with _connected(servers.endpoint.socket, servers.build) as client:
            session_id = client.start_session(work)
            client.call(
                "turn/start",
                {"sessionId": session_id, "message": [{"type": "text", "text": "hi"}]},
            )
            _status_when(
                servers.endpoint.socket,
                lambda answer: [s["state"] for s in answer["sessions"]] == ["working"],
            )

            busy = _hello(servers.endpoint.socket, _OTHER_BUILD, "stop")

            assert busy["ok"] is False
            assert busy["error"] == "busy"
            assert [(s["id"], s["state"], s["held"]) for s in busy["sessions"]] == [
                (session_id, "working", True)
            ]
            assert server.poll() is None

            stopping = _hello(servers.endpoint.socket, _OTHER_BUILD, "stop", force=True)

            assert stopping["ok"] is True
            assert stopping["stopping"] is True
            assert [s["id"] for s in stopping["sessions"]] == [session_id]
            # As closing the CLI: its session stops, and the server drains.
            client.read_until_closed()
            assert server.wait(timeout=30) == 0
    assert not servers.endpoint.socket.exists()
    assert lock_is_free(servers.endpoint.lock)


# The listener in process.


class _Refusing:
    """Refuses as the peer-process checks would."""

    def __init__(
        self,
        *,
        before_hello: NotAllowedReason | None = None,
        intents: dict[HelloIntent, NotAllowedReason] | None = None,
    ) -> None:
        self._before_hello: NotAllowedReason | None = before_hello
        self._intents: dict[HelloIntent, NotAllowedReason] = intents or {}

    async def before_hello(self, peer: HelloPeer) -> NotAllowedReason | None:
        _assert_is_this_process(peer)
        return self._before_hello

    async def for_intent(
        self, peer: HelloPeer, intent: HelloIntent
    ) -> NotAllowedReason | None:
        _assert_is_this_process(peer)
        return self._intents.get(intent)


def _assert_is_this_process(peer: HelloPeer) -> None:
    """The checks get the pid and the connection itself, whose credentials
    are this test's.
    """
    assert peer.pid == os.getpid()
    assert peer.sock is not None
    assert peer_uid(peer.sock) == os.geteuid()


@pytest.fixture
def in_process_setup(vibe_home: Path) -> Iterator[SharedServerSetup]:
    with listening_setup(vibe_home, IN_PROCESS_BUILD) as setup:
        yield setup


async def _exchange(path: Path, *lines: bytes) -> list[dict[str, Any]]:
    """Every line the server sends for ``lines``, until it closes the
    connection or sends nothing more for a moment.
    """
    reader, writer = await asyncio.open_unix_connection(os.fspath(path))
    try:
        writer.write(b"".join(lines))
        await writer.drain()
        answers: list[dict[str, Any]] = []
        while True:
            try:
                line = await asyncio.wait_for(reader.readline(), 2)
            except TimeoutError:
                return answers
            if not line:
                return answers
            answers.append(json.loads(line))
    finally:
        writer.close()


@contextlib.asynccontextmanager
async def _listening(
    setup: SharedServerSetup,
    host: EchoHost,
    *,
    sessions: Callable[[], Awaitable[list[SharedSession]]] = no_sessions,
    **options: Any,
) -> AsyncIterator[asyncio.Task[None]]:
    listener = SharedListenerServer(
        host, setup, self_check_interval_s=60, sessions=sessions, **options
    )
    serving = asyncio.create_task(listener.serve())
    try:
        yield serving
    finally:
        listener.stop()
        await asyncio.wait_for(serving, 10)


@pytest.mark.asyncio
async def test_a_first_line_that_is_no_hello_is_answered_and_closed(
    in_process_setup: SharedServerSetup,
) -> None:
    host = EchoHost()
    path = in_process_setup.endpoint.socket
    async with _listening(in_process_setup, host):
        rpc = await _exchange(path, b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n')
        text = await _exchange(path, b"hello\n")
        intent = await _exchange(path, hello_line(IN_PROCESS_BUILD, "attach"))
        wrong_type = await _exchange(
            path, b'{"vibeHello":true,"build":"b","intent":"connect"}\n'
        )

    assert rpc == [
        {
            "vibeHello": 1,
            "ok": False,
            "error": "bad_hello",
            "message": "The first line is not a hello",
        }
    ]
    assert [answer["error"] for answer in text + intent + wrong_type] == [
        "bad_hello"
    ] * 3
    assert "'attach'" in intent[0]["message"]
    assert "vibeHello" in wrong_type[0]["message"]
    assert host.channel_ids == []


@pytest.mark.asyncio
async def test_a_first_line_too_long_to_be_a_hello_is_answered_and_closed(
    in_process_setup: SharedServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The socket setup sizes the reader of each connection.
    monkeypatch.setattr(_shared_server, "MAX_LINE_BYTES", 1024)
    host = EchoHost()
    async with _listening(in_process_setup, host):
        answers = await _exchange(
            in_process_setup.endpoint.socket, b'{"vibeHello":1,' + b" " * 4096 + b"}\n"
        )

    assert answers == [
        {
            "vibeHello": 1,
            "ok": False,
            "error": "bad_hello",
            "message": "The first line is too long",
        }
    ]
    assert host.channel_ids == []


@pytest.mark.asyncio
async def test_a_newer_clients_hello_is_understood(
    in_process_setup: SharedServerSetup,
) -> None:
    host = EchoHost()
    newer = hello_line(
        IN_PROCESS_BUILD, "connect", vibeHello=2, terminal={"name": "kitty"}
    )
    async with _listening(in_process_setup, host):
        answers = await _exchange(
            in_process_setup.endpoint.socket, newer, b'{"n": 1}\n'
        )

    assert answers == [
        {"vibeHello": 1, "ok": True, "build": IN_PROCESS_BUILD, "pid": os.getpid()},
        {"channel": "1", "echo": {"n": 1}},
    ]


@pytest.mark.asyncio
async def test_a_connection_that_says_nothing_is_closed_after_the_hello_timeout(
    in_process_setup: SharedServerSetup,
) -> None:
    host = EchoHost()
    async with _listening(in_process_setup, host, hello_timeout_s=0.1):
        reader, writer = await asyncio.open_unix_connection(
            os.fspath(in_process_setup.endpoint.socket)
        )
        try:
            ended = await asyncio.wait_for(reader.read(), 10)
        finally:
            writer.close()

    assert ended == b""
    assert host.channel_ids == []


@pytest.mark.asyncio
async def test_a_peer_refused_before_its_hello_is_told_why(
    in_process_setup: SharedServerSetup,
) -> None:
    host = EchoHost()
    checks = _Refusing(before_hello="started_by_a_session")
    async with _listening(in_process_setup, host, peer_checks=checks):
        answers = await _exchange(
            in_process_setup.endpoint.socket,
            hello_line(IN_PROCESS_BUILD, "connect"),
            b'{"n": 1}\n',
        )

    assert answers == [
        {
            "vibeHello": 1,
            "ok": False,
            "error": "not_allowed",
            "reason": "started_by_a_session",
        }
    ]
    assert host.channel_ids == []


@pytest.mark.asyncio
async def test_a_peer_refused_for_its_intent_may_still_ask_another(
    in_process_setup: SharedServerSetup,
) -> None:
    host = EchoHost()
    checks = _Refusing(intents={"connect": "not_vibe_cli"})
    path = in_process_setup.endpoint.socket
    async with _listening(in_process_setup, host, peer_checks=checks):
        connect = await _exchange(path, hello_line(IN_PROCESS_BUILD, "connect"))
        status = await _exchange(path, hello_line(_OTHER_BUILD, "status"))

    assert connect == [
        {"vibeHello": 1, "ok": False, "error": "not_allowed", "reason": "not_vibe_cli"}
    ]
    assert status[0]["ok"] is True
    assert host.channel_ids == []


class _BrokenChecks:
    """Peer checks that raise, or never end, before the hello or for its
    intent.
    """

    def __init__(self, *, when: str, how: str) -> None:
        self._when = when
        self._how = how

    async def _fail(self) -> NotAllowedReason | None:
        if self._how == "raises":
            raise OSError("the process tree cannot be read")
        if self._how == "overloaded":
            raise ChecksOverloaded("no check thread came free")
        await asyncio.sleep(3600)
        return None

    async def before_hello(self, peer: HelloPeer) -> NotAllowedReason | None:
        return await self._fail() if self._when == "before_hello" else None

    async def for_intent(
        self, peer: HelloPeer, intent: HelloIntent
    ) -> NotAllowedReason | None:
        return await self._fail() if self._when == "for_intent" else None


@pytest.mark.parametrize("when", ["before_hello", "for_intent"])
@pytest.mark.asyncio
async def test_a_check_that_hangs_refuses_as_check_timed_out(
    in_process_setup: SharedServerSetup, when: str
) -> None:
    """Not a reason about who the peer is: the server could not tell in time."""
    host = EchoHost()
    checks = _BrokenChecks(when=when, how="hangs")
    started = time.monotonic()
    async with _listening(
        in_process_setup, host, peer_checks=checks, hello_timeout_s=0.2
    ):
        answers = await _exchange(
            in_process_setup.endpoint.socket, hello_line(IN_PROCESS_BUILD, "connect")
        )

    assert answers == [{"vibeHello": 1, "ok": False, "error": "check_timed_out"}]
    assert time.monotonic() - started < 5
    assert host.channel_ids == []


class _LateChecks:
    """Checks whose read ends at once on a thread with ``outcome`` (an answer,
    or an error it raises), while a blocking call (a fork, say) holds the event
    loop past the hello timeout.
    """

    def __init__(
        self, *, hold_s: float, outcome: NotAllowedReason | Exception | None
    ) -> None:
        self._hold_s = hold_s
        self._outcome: NotAllowedReason | Exception | None = outcome

    async def before_hello(self, peer: HelloPeer) -> NotAllowedReason | None:
        loop = asyncio.get_running_loop()
        answer: asyncio.Future[NotAllowedReason | None] = loop.create_future()
        outcome = self._outcome
        settle = (
            functools.partial(answer.set_exception, outcome)
            if isinstance(outcome, Exception)
            else functools.partial(answer.set_result, outcome)
        )
        loop.call_soon(time.sleep, self._hold_s)
        # The read ends while the loop is held up.
        threading.Timer(0.05, loop.call_soon_threadsafe, args=(settle,)).start()
        return await answer

    async def for_intent(
        self, peer: HelloPeer, intent: HelloIntent
    ) -> NotAllowedReason | None:
        return None


@pytest.mark.parametrize(
    ("outcome", "answer"),
    [
        (None, {"ok": True}),
        (
            "started_by_a_session",
            {"ok": False, "error": "not_allowed", "reason": "started_by_a_session"},
        ),
        (
            CheckThreadsBusy("no check thread came free"),
            {"ok": False, "error": "overloaded"},
        ),
        (RuntimeError("a bug"), {"ok": False, "error": "check_failed"}),
    ],
    ids=["passes", "refused", "overloaded", "raises"],
)
@pytest.mark.asyncio
async def test_a_check_that_ended_keeps_its_outcome_though_the_loop_was_held_up(
    in_process_setup: SharedServerSetup,
    caplog: pytest.LogCaptureFixture,
    outcome: NotAllowedReason | Exception | None,
    answer: dict[str, Any],
) -> None:
    """The timeout runs first once the loop is free again: the check's
    outcome is kept, a refusal stays a refusal, and nothing is called
    ``check_timed_out``.
    """
    host = EchoHost()
    with caplog.at_level(logging.WARNING, logger="vibe"):
        async with _listening(
            in_process_setup,
            host,
            peer_checks=_LateChecks(hold_s=0.5, outcome=outcome),
            hello_timeout_s=0.2,
        ):
            answers = await _exchange(
                in_process_setup.endpoint.socket,
                hello_line(IN_PROCESS_BUILD, "connect"),
            )

    assert [{k: a[k] for k in answer} for a in answers] == [answer]
    assert "after its 0.2s timeout ran" in caplog.text
    assert "check_timed_out" not in caplog.text


class _LoopHeldAfterCheck:
    """Checks that pass at once, then hold the event loop up while the hello
    line arrives.
    """

    def __init__(self, *, after_s: float, hold_s: float) -> None:
        self._after_s = after_s
        self._hold_s = hold_s

    async def before_hello(self, peer: HelloPeer) -> NotAllowedReason | None:
        asyncio.get_running_loop().call_later(self._after_s, time.sleep, self._hold_s)
        return None

    async def for_intent(
        self, peer: HelloPeer, intent: HelloIntent
    ) -> NotAllowedReason | None:
        return None


def _hello_sent_late(path: Path, after_s: float) -> list[dict[str, Any]]:
    """Connect, send the hello ``after_s`` later, and read the answer lines;
    a client of its own, off the server's event loop.
    """
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(os.fspath(path))
        time.sleep(after_s)
        client.sendall(hello_line(IN_PROCESS_BUILD, "connect"))
        with client.makefile("rb") as lines:
            first = lines.readline()
    return [json.loads(first)] if first else []


@pytest.mark.asyncio
async def test_a_hello_that_arrives_while_the_loop_is_held_up_is_read(
    in_process_setup: SharedServerSetup,
) -> None:
    """The hello read's timeout runs first once the loop is free again: the
    line that arrived meanwhile is still read, not taken for no hello.
    """
    host = EchoHost()
    async with _listening(
        in_process_setup,
        host,
        peer_checks=_LoopHeldAfterCheck(after_s=0.05, hold_s=0.5),
        hello_timeout_s=0.2,
    ):
        answers = await asyncio.to_thread(
            _hello_sent_late, in_process_setup.endpoint.socket, 0.1
        )

    assert [answer["ok"] for answer in answers] == [True]


@pytest.mark.parametrize("when", ["before_hello", "for_intent"])
@pytest.mark.asyncio
async def test_a_check_that_raises_refuses_as_check_failed(
    in_process_setup: SharedServerSetup, when: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A bug in the server, not a reason about who the peer is."""
    host = EchoHost()
    checks = _BrokenChecks(when=when, how="raises")
    with caplog.at_level(logging.WARNING, logger="vibe"):
        async with _listening(in_process_setup, host, peer_checks=checks):
            answers = await _exchange(
                in_process_setup.endpoint.socket,
                hello_line(IN_PROCESS_BUILD, "connect"),
            )

    assert answers == [{"vibeHello": 1, "ok": False, "error": "check_failed"}]
    assert host.channel_ids == []
    # Logged once, as a bug: not again as a refusal.
    [crash] = [r for r in caplog.records if "check_failed" in r.getMessage()]
    assert crash.levelno == logging.ERROR
    assert crash.exc_info is not None


@pytest.mark.parametrize("when", ["before_hello", "for_intent"])
@pytest.mark.asyncio
async def test_a_check_that_cannot_start_in_time_refuses_as_overloaded(
    in_process_setup: SharedServerSetup, when: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Not a reason about who the peer is: the server had too many to check."""
    host = EchoHost()
    checks = _BrokenChecks(when=when, how="overloaded")
    with caplog.at_level(logging.WARNING, logger="vibe"):
        async with _listening(in_process_setup, host, peer_checks=checks):
            answers = await _exchange(
                in_process_setup.endpoint.socket,
                hello_line(IN_PROCESS_BUILD, "connect"),
            )

    assert answers == [{"vibeHello": 1, "ok": False, "error": "overloaded"}]
    assert host.channel_ids == []
    # Logged once, where the cause is known.
    [refusal] = [r for r in caplog.records if "could not check pid" in r.getMessage()]
    assert refusal.levelno == logging.WARNING
    assert not [r for r in caplog.records if "refused" in r.getMessage()]


def _session(session_id: str, state: Any) -> SharedSession:
    return SharedSession(id=session_id, title=None, cwd="/w", state=state, held=True)


_CLOSING_ON_STOP = {
    "jsonrpc": "2.0",
    "method": "server/closing",
    "params": {"reason": "stop"},
}


def _lines(data: bytes) -> list[Any]:
    return [json.loads(line) for line in data.splitlines()]


@pytest.mark.asyncio
async def test_status_counts_connected_clients_and_stop_waits_for_turns(
    in_process_setup: SharedServerSetup,
) -> None:
    sessions = [
        _session("working", "working"),
        _session("idle", "idle"),
        _session("asking", "waiting_for_user"),
    ]

    async def open_sessions() -> list[SharedSession]:
        return sessions

    host = EchoHost()
    path = in_process_setup.endpoint.socket
    async with _listening(in_process_setup, host, sessions=open_sessions) as serving:
        reader, writer = await asyncio.open_unix_connection(os.fspath(path))
        try:
            writer.write(hello_line(IN_PROCESS_BUILD, "connect"))
            assert json.loads(await reader.readline())["ok"] is True
            [status] = await _exchange(path, hello_line(_OTHER_BUILD, "status"))
            [busy] = await _exchange(path, hello_line(_OTHER_BUILD, "stop"))
            assert not serving.done()
            [stopping] = await _exchange(
                path, hello_line(_OTHER_BUILD, "stop", force=True)
            )
            await asyncio.wait_for(serving, 10)
            ended = await asyncio.wait_for(reader.read(), 10)
        finally:
            writer.close()

    assert status["clients"] == 1
    assert [session["id"] for session in status["sessions"]] == [
        "working",
        "idle",
        "asking",
    ]
    assert busy["error"] == "busy"
    assert [session["id"] for session in busy["sessions"]] == ["working", "asking"]
    assert stopping["stopping"] is True
    assert [session["id"] for session in stopping["sessions"]] == ["working", "asking"]
    # The connected client's channel ended with the server, which said why.
    assert _lines(ended) == [_CLOSING_ON_STOP]
    assert host.ended == ["1"]


@pytest.mark.asyncio
async def test_only_an_accepted_connect_counts_as_a_client(
    in_process_setup: SharedServerSetup,
) -> None:
    host = EchoHost()
    checks = _Refusing(intents={"stop": "not_vibe_cli"})
    path = in_process_setup.endpoint.socket

    async def clients() -> int:
        [status] = await _exchange(path, hello_line(_OTHER_BUILD, "status"))
        return status["clients"]

    async with _listening(in_process_setup, host, peer_checks=checks):
        # One still saying nothing, then every answered-and-closed outcome.
        _, silent = await asyncio.open_unix_connection(os.fspath(path))
        try:
            await _exchange(path, b"hello\n")
            await _exchange(path, hello_line(_OTHER_BUILD, "connect"))
            await _exchange(path, hello_line(_OTHER_BUILD, "stop"))
            before = await clients()
            reader, writer = await asyncio.open_unix_connection(os.fspath(path))
            try:
                writer.write(hello_line(IN_PROCESS_BUILD, "connect"))
                assert json.loads(await reader.readline())["ok"] is True
                during = await clients()
            finally:
                writer.close()
        finally:
            silent.close()

    assert (before, during) == (0, 1)
    assert host.channel_ids == ["1"]


@pytest.mark.asyncio
async def test_after_answering_stop_no_new_connection_is_served(
    in_process_setup: SharedServerSetup,
) -> None:
    """The stopper may keep its connection open: the server stops taking
    connections once the answer is out, not once the stopper hangs up.
    """
    host = EchoHost()
    path = in_process_setup.endpoint.socket
    listener = SharedListenerServer(
        host, in_process_setup, self_check_interval_s=60, sessions=no_sessions
    )
    serving = asyncio.create_task(listener.serve())
    stopper_reader, stopper = await asyncio.open_unix_connection(os.fspath(path))
    try:
        stopper.write(hello_line(_OTHER_BUILD, "stop"))
        stopping = json.loads(await asyncio.wait_for(stopper_reader.readline(), 10))
        assert stopping["stopping"] is True
        try:
            late = await _exchange(path, hello_line(IN_PROCESS_BUILD, "connect"))
        except (ConnectionRefusedError, FileNotFoundError):
            late = []
        assert late == []
        assert host.channel_ids == []
    finally:
        stopper.close()
    await asyncio.wait_for(serving, 10)


class _StopsDuringChecks:
    """Stops the listener while it checks a peer's intent, as a ``stop``
    from another client would.
    """

    def __init__(self) -> None:
        self.listener: SharedListenerServer | None = None

    async def before_hello(self, peer: HelloPeer) -> NotAllowedReason | None:
        return None

    async def for_intent(
        self, peer: HelloPeer, intent: HelloIntent
    ) -> NotAllowedReason | None:
        assert self.listener is not None
        self.listener.stop()
        return None


@pytest.mark.asyncio
async def test_a_connect_still_in_its_hello_when_the_server_stops_gets_no_ok(
    in_process_setup: SharedServerSetup,
) -> None:
    host = EchoHost()
    checks = _StopsDuringChecks()
    listener = SharedListenerServer(
        host,
        in_process_setup,
        self_check_interval_s=60,
        sessions=no_sessions,
        peer_checks=checks,
    )
    checks.listener = listener
    serving = asyncio.create_task(listener.serve())
    try:
        answers = await _exchange(
            in_process_setup.endpoint.socket, hello_line(IN_PROCESS_BUILD, "connect")
        )
    finally:
        await asyncio.wait_for(serving, 10)

    assert answers == []
    assert host.channel_ids == []


@pytest.mark.asyncio
async def test_a_connect_sent_with_its_first_request_reads_the_ok_then_the_answer(
    in_process_setup: SharedServerSetup,
) -> None:
    """A smoke test: the request in the same write as the hello is served
    once the ``ok`` is out, and a stop then ends the stream cleanly.
    """
    host = EchoHost()
    listener = SharedListenerServer(
        host, in_process_setup, self_check_interval_s=60, sessions=no_sessions
    )
    serving = asyncio.create_task(listener.serve())
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
    reader, writer = await asyncio.open_unix_connection(
        os.fspath(in_process_setup.endpoint.socket)
    )
    try:
        writer.write(
            hello_line(IN_PROCESS_BUILD, "connect")
            + json.dumps(initialize | {"params": _CLIENT_INFO}).encode()
            + b"\n"
        )
        await writer.drain()
        ok = json.loads(await asyncio.wait_for(reader.readline(), 10))
        echo = json.loads(await asyncio.wait_for(reader.readline(), 10))
        listener.stop()
        rest = await asyncio.wait_for(reader.read(), 10)
    finally:
        writer.close()
        await asyncio.wait_for(serving, 10)

    assert ok["ok"] is True
    assert echo == {"channel": "1", "echo": initialize | {"params": _CLIENT_INFO}}
    assert _lines(rest) == [_CLOSING_ON_STOP]


@pytest.mark.parametrize(
    "line",
    [
        b'{"vibeHello":1,"intent":"status"}',
        b'{"vibeHello":0,"build":"b","intent":"status"}',
        b'{"vibeHello":1,"build":"b","intent":"stop","force":"yes"}',
        b'{"vibeHello":1,"build":"b","intent":"status","clientPid":"42"}',
        b'["vibeHello"]',
        b"\xff",
    ],
)
def test_a_malformed_hello_is_refused(line: bytes) -> None:
    with pytest.raises(BadHello):
        parse_hello(line)


def test_a_hello_ignores_fields_it_does_not_know() -> None:
    hello = parse_hello(
        b'{"vibeHello":3,"build":"b","intent":"stop","force":true,"host":"h"}'
    )

    assert (hello.vibe_hello, hello.build, hello.intent) == (3, "b", "stop")
    assert hello.force is True
    assert hello.client_pid is None
