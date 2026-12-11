"""The shared app server (``vibe-app-server --shared``) driven over its socket, as CLIs use it.

The bench starts the server the way a CLI does: detached in a session of its own, with ``--shared
--build <id> --run-dir <dir>``. Each channel is then a connection of its own to the server's
socket, as each ``vibe`` CLI is: hello v1 (``intent: connect``), then plain JSON-RPC, one message
per line, with no channel envelope. Closing a channel closes its connection, which stops the
sessions it holds. The contract is ADR 0023 and the "Shared app server" section of
``docs/reference/app-server-protocol.md``.

The server takes a ``connect`` only from this build's ``vibe-rs``. A source checkout's server
also takes the program its ``VIBE_SHARED_APP_SERVER_TEST_CLI`` names, as the app server's own
tests do: the bench names itself (``this_program``). A release ignores that variable, so the
transport runs on source checkouts only.

Nothing here imports the app server, as in ``client``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import suppress
import ctypes
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import time
from typing import Any

from scripts.perf.client import AppServer, JsonObject

TEST_CLI_ENV = "VIBE_SHARED_APP_SERVER_TEST_CLI"
HELLO_VERSION = 1
READY_TIMEOUT_S = 120.0
"""How long the server may take to bind its socket after it starts."""
HELLO_TIMEOUT_S = 30.0
"""The server's access checks take up to 5 s each, and it answers within them."""
POLL_S = 0.05
LINE_LIMIT = 512 * 1024 * 1024
_PROC_PIDPATHINFO_MAXSIZE = 4096


class HelloRefused(ConnectionError):
    """The server answered the hello with an error, or not at all."""


def this_program() -> Path:
    """The file this process runs, as the server's peer checks read it.

    Not always ``sys.executable``: a macOS framework Python re-executes another binary.
    """
    if sys.platform == "darwin":
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        libproc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        libproc.proc_pidpath.restype = ctypes.c_int
        path = ctypes.create_string_buffer(_PROC_PIDPATHINFO_MAXSIZE)
        length = libproc.proc_pidpath(os.getpid(), path, _PROC_PIDPATHINFO_MAXSIZE)
        if length > 0:
            return Path(os.fsdecode(path.raw[:length]))
    elif sys.platform.startswith("linux"):
        return Path(os.readlink("/proc/self/exe"))
    return Path(sys.executable).resolve()


def hello_line(build: str) -> bytes:
    """A client's hello v1 for ``connect``, as one line."""
    hello = {
        "vibeHello": HELLO_VERSION,
        "build": build,
        "intent": "connect",
        "clientPid": os.getpid(),
    }
    return json.dumps(hello).encode() + b"\n"


def server_log_tail(vibe_home: Path, pid: int, lines: int = 5) -> str:
    """The last lines of the server's own stderr log, where it writes why it stopped."""
    for log in (vibe_home / "logs" / "app-server").glob(f"*-{pid}.stderr.log"):
        with suppress(OSError):
            return "\n".join(log.read_text(errors="replace").splitlines()[-lines:])
    return ""


def remove_run_dir(run_dir: Path) -> None:
    """Remove a run dir the bench made; the server leaves its read-only ``cwd`` in it."""
    for directory, _, _ in os.walk(run_dir):
        with suppress(OSError):
            os.chmod(directory, 0o700)
    shutil.rmtree(run_dir, ignore_errors=True)


@dataclass(eq=False)
class SocketAppServer(AppServer):
    """One shared app server process; each channel is one connection to its socket.

    ``build`` is the server's build id, ``run_dir`` the run directory it was started with; the
    bench made it for this server and removes it at ``stop``.
    """

    build: str = field(kw_only=True)
    run_dir: Path = field(kw_only=True)
    pid: int | None = None
    """The process the bench started (``AppServer.pid``)."""
    server_pid: int | None = None
    """The pid the server's hello answer names: the serving process."""
    socket_path: Path | None = None
    """The server's socket, once it listens."""
    _writers: dict[str, asyncio.StreamWriter] = field(default_factory=dict)
    _readers: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    _connecting: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def start(self) -> None:
        self.t_spawn = time.time()
        with self.stderr_path.open("ab") as stderr:
            self.process = await asyncio.create_subprocess_exec(
                *self.command,
                cwd=self.cwd,
                env=dict(self.env),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=stderr,
                # As the CLI starts it: the server must lead a session of its own.
                start_new_session=True,
            )
        self.pid = self.process.pid
        self.socket_path = await self._wait_for_socket()

    async def _wait_for_socket(self) -> Path:
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            found = sorted(self.run_dir.glob("*.sock"))
            if found:
                return found[0]
            process = self.process
            assert process is not None
            if process.returncode is not None:
                raise RuntimeError(self._exit_message("exited before it listened"))
            if time.monotonic() > deadline:
                raise RuntimeError(self._exit_message("did not listen in time"))
            await asyncio.sleep(POLL_S)

    def _exit_message(self, what: str) -> str:
        code = None if self.process is None else self.process.returncode
        home = Path(self.env.get("VIBE_HOME", "."))
        tail = server_log_tail(home, self.pid or 0)
        if not tail:
            with suppress(OSError):
                tail = "\n".join(self.stderr_path.read_text().splitlines()[-5:])
        return f"shared app server {what} (exit code {code}): {tail}"

    @property
    def alive(self) -> bool:
        return self.process is not None and self.process.returncode is None

    async def initialize(
        self,
        channel: str,
        *,
        resume_left_turns: bool = False,
        extra_capabilities: Mapping[str, Any] | None = None,
        timeout: float = 300.0,
    ) -> JsonObject:
        await self._connect(channel)
        return await super().initialize(
            channel,
            resume_left_turns=resume_left_turns,
            extra_capabilities=extra_capabilities,
            timeout=timeout,
        )

    async def _connect(self, channel: str) -> None:
        """Open ``channel``'s connection and pass its hello.

        One hello at a time: the server reads its access checks on at most 4 threads and
        refuses a peer that finds them all held, so a burst of connects could be refused.
        """
        socket_path = self.socket_path
        if socket_path is None or not self.alive:
            raise ConnectionError("shared app server is not running")
        async with self._connecting:
            reader, writer = await self._open(socket_path)
            try:
                writer.write(hello_line(self.build))
                await writer.drain()
                line = await asyncio.wait_for(reader.readline(), HELLO_TIMEOUT_S)
                answer = json.loads(line) if line else None
            except (OSError, TimeoutError, ValueError) as e:
                writer.close()
                raise HelloRefused(f"shared app server hello failed: {e!r}") from e
            if not isinstance(answer, dict) or answer.get("ok") is not True:
                writer.close()
                raise HelloRefused(f"shared app server refused the hello: {answer}")
        server_pid = answer.get("pid")
        if isinstance(server_pid, int):
            self.server_pid = server_pid
        self._writers[channel] = writer
        self._readers[channel] = asyncio.create_task(
            self._read_channel(channel, reader)
        )

    async def _open(
        self, socket_path: Path
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        # The socket file exists from its bind; it takes connections once the server listens.
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            try:
                return await asyncio.open_unix_connection(
                    os.fspath(socket_path), limit=LINE_LIMIT
                )
            except (ConnectionRefusedError, FileNotFoundError):
                if not self.alive or time.monotonic() > deadline:
                    raise
                await asyncio.sleep(POLL_S)

    async def send(self, channel: str, message: JsonObject | None) -> None:
        if message is None:
            await self.close_channel(channel)
            return
        writer = self._writers.get(channel)
        if writer is None or writer.is_closing():
            raise ConnectionError(f"channel {channel} is not connected")
        writer.write((json.dumps(message) + "\n").encode())
        await writer.drain()

    async def close_channel(self, channel: str) -> None:
        writer = self._writers.pop(channel, None)
        if writer is None:
            return
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()

    async def _read_channel(self, channel: str, reader: asyncio.StreamReader) -> None:
        try:
            async for line in reader:
                self.stdout_bytes += len(line)
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self._receive(channel, message, len(line))
        except OSError:
            pass
        finally:
            closed = self._closed.get(channel)
            if closed is not None:
                closed.set()
            writer = self._writers.pop(channel, None)
            if writer is not None:
                writer.close()
            for (pending_channel, request_id), future in list(self._pending.items()):
                if pending_channel == channel and not future.done():
                    future.set_exception(ConnectionError("connection closed"))
                    self._pending.pop((pending_channel, request_id), None)

    async def stop(
        self,
        grace: float = 15.0,
        *,
        signal_number: int = signal.SIGTERM,
        close_first: bool = False,
    ) -> int | None:
        """Stop the server like its last clients leaving, then by signal after ``grace``.

        ``close_first`` closes every connection and gives the server ``grace`` s to exit on its
        own: once no client is connected and no turn runs, it lingers a few seconds and exits.
        """
        process = self.process
        if close_first:
            for channel in list(self._writers):
                await self.close_channel(channel)
        if process is not None:
            if close_first and process.returncode is None:
                with suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), grace)
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal_number)
                try:
                    await asyncio.wait_for(process.wait(), grace)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    await process.wait()
        for channel in list(self._writers):
            await self.close_channel(channel)
        for task in self._readers.values():
            task.cancel()
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ConnectionError("app server exited"))
        self._pending.clear()
        remove_run_dir(self.run_dir)
        return None if process is None else process.returncode


__all__ = [
    "TEST_CLI_ENV",
    "HelloRefused",
    "SocketAppServer",
    "hello_line",
    "remove_run_dir",
    "server_log_tail",
    "this_program",
]
