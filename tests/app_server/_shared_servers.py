"""The shared app server in tests: real server processes, each started as a
CLI would in a temporary Vibe home and stopped by its pid, and a listening
socket for a listener run in process.
"""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any

from tests.offline import offline_environment
from vibe.app_server._peer_process import executable
from vibe.app_server._run_dir import SharedEndpoint, current_rendezvous_key
from vibe.app_server._shared_hello import SharedSession
from vibe.app_server._shared_server import (
    TEST_CLI_ENV,
    SharedServerSetup,
    bind_listener,
    take_lifetime_lock,
)
from vibe.app_server.transport import JsonRpcTransport

READY_TIMEOUT_S = 60.0
# The build of the listeners the tests run in process.
IN_PROCESS_BUILD = "b"


async def no_sessions() -> list[SharedSession]:
    """The sessions of a listener run in process: none."""
    return []


def this_program() -> Path:
    """The file this test process runs, as the peer checks see it: not
    always ``sys.executable``, which a macOS framework Python re-executes.
    """
    program = executable(os.getpid())
    assert program is not None
    return program


@contextlib.contextmanager
def short_vibe_home() -> Iterator[Path]:
    # Short, under /tmp: a socket path must fit in 104 bytes on macOS.
    home = Path(tempfile.mkdtemp(prefix="vs-", dir="/tmp"))
    try:
        yield home
    finally:
        for directory, _, _ in os.walk(home):
            with contextlib.suppress(OSError):
                os.chmod(directory, 0o700)
        shutil.rmtree(home, ignore_errors=True)


class SharedServers:
    """The server processes a test starts; each is stopped by its pid."""

    def __init__(self, vibe_home: Path, build: str) -> None:
        self.vibe_home = vibe_home
        self.build = build
        self.run_dir = vibe_home / "run"
        self.endpoint = SharedEndpoint(
            self.run_dir, current_rendezvous_key(build, vibe_home)
        )
        self._started: list[subprocess.Popen[bytes]] = []

    def start(
        self,
        *args: str,
        build: str | None = None,
        run_dir: Path | None = None,
        env: dict[str, str] | None = None,
        process_group: int | None = None,
        start_new_session: bool = False,
        creationflags: int = 0,
    ) -> subprocess.Popen[bytes]:
        user_home = self.vibe_home / "user"
        user_home.mkdir(exist_ok=True)
        environment = offline_environment({
            key: value
            for key, value in os.environ.items()
            if not key.startswith("VIBE_SHARED_")
        })
        environment.update({
            "VIBE_HOME": str(self.vibe_home),
            "HOME": str(user_home),
            "VIBE_TEST_DISABLE_KEYRING": "1",
            # The clients are this test process, not vibe-rs.
            TEST_CLI_ENV: str(this_program()),
            # Up between a test's clients; a test of the idle exit sets less.
            "VIBE_SHARED_APP_SERVER_LINGER_MS": "600000",
            **(env or {}),
        })
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from vibe.app_server.stdio import main; main()",
                "--shared",
                "--build",
                build or self.build,
                "--run-dir",
                str(run_dir or self.run_dir),
                *args,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=environment,
            cwd=user_home,
            process_group=process_group,
            start_new_session=start_new_session,
            creationflags=creationflags,
        )
        self._started.append(process)
        return process

    def stderr_log(self, process: subprocess.Popen[bytes]) -> str:
        logs = list(
            (self.vibe_home / "logs" / "app-server").glob(f"*-{process.pid}.stderr.log")
        )
        return logs[0].read_text() if logs else ""

    def stop_all(self) -> None:
        for process in self._started:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
        for process in self._started:
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if sys.platform == "win32":
            self._end_published_server()

    def _end_published_server(self) -> None:
        """On Windows, a server restarted out of its launcher's job outlives
        the process the test started: end the one its publication names.
        """
        from vibe.app_server._shared_pipe import published_path

        try:
            published = json.loads(
                published_path(self.vibe_home, self.endpoint.key).read_text()
            )
            os.kill(int(published["pid"]), signal.SIGTERM)
        except (OSError, ValueError, KeyError, TypeError):
            pass


@contextlib.contextmanager
def listening_setup(vibe_home: Path, build: str) -> Iterator[SharedServerSetup]:
    """A bound socket and its held lock in ``vibe_home``, for a listener run
    in process.
    """
    run_dir = vibe_home / "run"
    run_dir.mkdir(mode=0o700)
    endpoint = SharedEndpoint(run_dir, "k")
    lock_fd = take_lifetime_lock(endpoint.lock, wait_s=0)
    setup = SharedServerSetup(endpoint, build, lock_fd, bind_listener(endpoint))
    try:
        yield setup
    finally:
        setup.listener.sock.close()
        setup.release_lock()


class EchoHost:
    """Answers each message with its channel id, until the channel ends."""

    def __init__(self) -> None:
        self.channel_ids: list[str] = []
        self.ended: list[str] = []

    async def serve(
        self,
        channel: JsonRpcTransport,
        *,
        channel_id: str,
        client_pid: int | None = None,
    ) -> None:
        self.channel_ids.append(channel_id)
        async for message in channel.messages():
            await channel.send({"channel": channel_id, "echo": message})
        self.ended.append(channel_id)
        await channel.close()


def lock_is_free(path: Path) -> bool:
    import fcntl

    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(fd)
    return True


def hello_line(build: str, intent: str, **fields: Any) -> bytes:
    """A client's hello v1, as one line."""
    hello = {"vibeHello": 1, "build": build, "intent": intent}
    return json.dumps({**hello, "clientPid": os.getpid(), **fields}).encode() + b"\n"


def connect_when_listening(
    path: Path, *, timeout_s: float = READY_TIMEOUT_S
) -> socket.socket:
    """A connection to ``path`` once a server listens there."""
    deadline = time.monotonic() + timeout_s
    while True:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.connect(os.fspath(path))
        except (FileNotFoundError, ConnectionRefusedError):
            client.close()
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)
        else:
            client.settimeout(timeout_s)
            return client


def read_line(client: socket.socket) -> dict[str, Any] | None:
    """The next line the server sends, a byte at a time so that nothing after
    it is consumed; None when the server closes the connection first.
    """
    received = bytearray()
    while not received.endswith(b"\n"):
        try:
            byte = client.recv(1)
        except ConnectionResetError:
            return None
        if not byte:
            return None
        received += byte
    return json.loads(received)


__all__ = [
    "IN_PROCESS_BUILD",
    "READY_TIMEOUT_S",
    "EchoHost",
    "SharedServers",
    "connect_when_listening",
    "hello_line",
    "listening_setup",
    "lock_is_free",
    "no_sessions",
    "read_line",
    "short_vibe_home",
    "this_program",
]
