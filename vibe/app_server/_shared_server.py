"""How the shared app server gets its listener (ADR 0023).

Started with ``--shared --build <id> --run-dir <dir>``, detached from any
terminal. Before the runtime loads, in this order:

1. stdin and stdout become null and stderr goes to
   ``$VIBE_HOME/logs/app-server/<build>-<pid>.stderr.log``; it leads a session
   of its own and ignores SIGINT and SIGHUP;
2. it reads its private variables (``VIBE_APP_SERVER_*``,
   ``VIBE_SHARED_*``: how a client starts it, test overrides) into its
   :class:`SharedServerSetup`, then removes them from its environment,
   before anything that may start a process (the build check runs ``git``),
   so no process it starts inherits them and nothing later reads them;
3. it refuses a build id other than its own and a run directory that is not
   its own 0700 directory (``stdio.main`` refused another user's Vibe home
   before it set the home up);
4. started to replace a stuck server (:data:`REPLACE_STUCK_ENV`), it removes
   ``<key>.lock`` when another server holds it and that server's socket went
   untouched for that long (:func:`retire_stuck_server`);
5. it takes ``<key>.lock`` for its whole life, waiting up to 27 s for a server
   still draining; without it, it exits with :data:`EXIT_LOST_ELECTION` and
   touches nothing;
6. it moves to the empty, read-only ``<run dir>/cwd``;
7. only then does it remove a stale ``<key>.sock`` and bind its own socket,
   mode 0600.

A failure in 6 or 7 once step 4 did retire a stuck server exits with
:data:`EXIT_LOST_ELECTION` rather than :data:`EXIT_REFUSED` (:func:`_post_lock_refusal`):
the key is unlocked either way, but the CLI only retries a lost election, not
a refusal, and a client waiting on the replacement should get one, not a
private server. Unlike a plain lock race, its stderr log keeps the reason:
something worth a look, even though the CLI heals on its own.

On Windows, ``_shared_pipe`` runs the same steps with Windows means: no
session but no elevation and no job that ends it with its starter, an
owner-only DACL instead of mode 0700, and a named pipe whose name it publishes
instead of a socket. Serving is ``_shared_serving``, through
:class:`SharedServerEndpoint`, whichever the platform. The process runs no
other code before this, so a server that must not serve exits fast, with the
reason last in its stderr log.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass
import os
from pathlib import Path
import re
import signal
import socket
import stat
import sys
import time
from typing import TYPE_CHECKING, Protocol

from vibe.app_server._run_dir import (
    RunDirRejected,
    SharedEndpoint,
    check_run_dir,
    check_vibe_home_owner,
    current_rendezvous_key,
    prepare_run_dir,
    prepare_server_cwd,
)
from vibe.app_server._socket_transport import MAX_LINE_BYTES, peer_pid, peer_uid

if TYPE_CHECKING:
    from vibe.app_server._peer_process import ConnectedPeer

# Another server holds the key's lock (EX_TEMPFAIL): the client connects to it.
EXIT_LOST_ELECTION = 75
# This server must not serve this key (EX_CONFIG): the client uses a private
# server and shows the reason, the last line of the stderr log.
EXIT_REFUSED = 78

# Longer than an idle exit can hold the lock once its endpoint is gone: it
# waits up to 15 s for the hellos still under way (``_shared_serving``), then
# winds down within the 10 s of ``TERMINATION_DEADLINE_S``, past which it
# exits at once. A server started meanwhile takes the lock once it is let go,
# within the 30 s a client waits for the server it started.
LOCK_WAIT_S = 27.0
SELF_CHECK_INTERVAL_S = 30.0
MISSED_SELF_CHECKS = 4
# How long the server stays up once no client is connected and no session
# runs a turn; a client that connects meanwhile keeps it up.
LINGER_S = 5.0
# How long the event loop may stay blocked in a call that releases the GIL
# (a read, a write, a process or a lock waited for on the loop) before the
# server ends itself (``_shared_watchdog``). A call that holds the GIL, as a
# collection or a fork does, stops the watchdog too and never counts. Meanwhile
# each CLI that connects waits out its 15 s hello and uses a private server.
LOOP_STUCK_S = 60.0
STDERR_LOGS_KEPT = 5
_LOCK_POLL_S = 0.05
# The server's own variables: how a client starts it, and test overrides.
# No process it starts may see them.
PRIVATE_VARIABLE_PREFIXES = ("VIBE_APP_SERVER_", "VIBE_SHARED_")
# Test overrides, in milliseconds. Read once, as the server starts
# (``SharedServerTimings.from_env``): its private variables leave its
# environment after that.
LOCK_WAIT_ENV = "VIBE_SHARED_APP_SERVER_LOCK_WAIT_MS"
SELF_CHECK_ENV = "VIBE_SHARED_APP_SERVER_SELF_CHECK_MS"
LINGER_ENV = "VIBE_SHARED_APP_SERVER_LINGER_MS"
# 0 turns the watchdog off, as for a debugger that pauses the loop.
WATCHDOG_ENV = "VIBE_SHARED_APP_SERVER_WATCHDOG_MS"
REPLACE_STUCK_ENV = "VIBE_SHARED_APP_SERVER_REPLACE_STUCK_MS"
# Tests run the server against clients that are not ``vibe-rs``: the file
# they run instead, accepted as this build's CLI. A source checkout's server
# only: a release ignores it (``_shared_access``).
TEST_CLI_ENV = "VIBE_SHARED_APP_SERVER_TEST_CLI"
# Windows CI agents may run elevated: an elevated server serves there.
ALLOW_ELEVATED_ENV = "VIBE_SHARED_APP_SERVER_TEST_ALLOW_ELEVATED"
TELEMETRY_ENV = "VIBE_ENABLE_TELEMETRY"
_ON = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True, slots=True)
class SharedServerTimings:
    lock_wait_s: float = LOCK_WAIT_S
    self_check_interval_s: float = SELF_CHECK_INTERVAL_S
    linger_s: float = LINGER_S
    # 0: no watchdog.
    loop_stuck_s: float = LOOP_STUCK_S
    replace_stuck_after_s: float | None = None

    @classmethod
    def from_env(cls) -> SharedServerTimings:
        replace = os.environ.get(REPLACE_STUCK_ENV)
        return cls(
            lock_wait_s=_env_ms(LOCK_WAIT_ENV, LOCK_WAIT_S),
            self_check_interval_s=_env_ms(SELF_CHECK_ENV, SELF_CHECK_INTERVAL_S),
            linger_s=_env_ms(LINGER_ENV, LINGER_S),
            loop_stuck_s=_env_ms(WATCHDOG_ENV, LOOP_STUCK_S),
            replace_stuck_after_s=(
                _env_ms(REPLACE_STUCK_ENV, 0.0) if replace else None
            ),
        )


class SharedServerRefused(Exception):
    """The process must not serve; it exits with ``exit_code``.

    ``keep_log`` overrides the default that an :data:`EXIT_LOST_ELECTION` has
    nothing worth keeping: a failure after this process already retired a
    stuck holder (:func:`_post_lock_refusal`) sets it, so its stderr log
    survives with the reason, unlike a plain lock race.
    """

    def __init__(
        self, message: str, *, exit_code: int = EXIT_REFUSED, keep_log: bool = False
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.keep_log = keep_log


type ConnectionHandler = Callable[
    [asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]
]


class Listening(Protocol):
    """A listener taking connections, until closed."""

    def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class PeerIdentity:
    """Who connected, as the OS told it when the connection was accepted."""

    same_user: bool
    # For logs: the peer's uid, or its SID on Windows; None when unknown.
    user: str | None
    pid: int | None
    # The accepted socket, for checks that ask the kernel about the peer;
    # None on a named pipe.
    sock: socket.socket | None
    # On a named pipe: the process that connected, as the pipe named it when
    # the server accepted it (``_shared_access``); None on a socket.
    connected: Callable[[], AbstractContextManager[ConnectedPeer | None]] | None = None


class SharedServerEndpoint(Protocol):
    """What serving needs from a prepared server: its listener, and the
    endpoint and lock only it may touch. A socket on macOS and Linux
    (:class:`SharedServerSetup`), a named pipe whose name is published on
    Windows (``_shared_pipe.PipeServerSetup``).
    """

    @property
    def endpoint(self) -> SharedEndpoint: ...

    @property
    def build(self) -> str: ...

    @property
    def timings(self) -> SharedServerTimings: ...

    @property
    def test_cli(self) -> str | None:
        """Read before the private variables left the environment."""
        ...

    # Whether the environment the server started with, and its ``.env``, let
    # it send telemetry (D14); False until read.
    telemetry_allowed: bool

    @property
    def session_job(self) -> int | None:
        """On Windows, the job object the server put itself in, so every
        process it starts is in it; None on a socket.
        """
        ...

    @property
    def address(self) -> str:
        """The socket path or pipe name, for logs and the registry."""
        ...

    async def listen(self, on_connection: ConnectionHandler) -> Listening: ...

    def peer(self, writer: asyncio.StreamWriter) -> PeerIdentity: ...

    def take_queued(self) -> list[socket.socket]:
        """The connections queued on the listener and not accepted yet, now
        the caller's. A named pipe has none: its listener hands each client
        over as it connects.
        """
        ...

    def lock_is_ours(self) -> bool: ...

    def endpoint_is_ours(self) -> bool:
        """The socket file, or the published pipe name, is still this
        server's.
        """
        ...

    def endpoint_is_gone(self) -> bool: ...

    async def restore_endpoint(
        self, on_connection: ConnectionHandler
    ) -> Listening | None:
        """Make a gone endpoint reachable again, as only the lock holder may,
        once its directory passes its checks again (raises
        ``RunDirRejected`` otherwise). Never removes anything: something that
        appeared meanwhile makes it raise ``OSError``. Returns the new
        listener when it had to listen again; the previous one is then the
        caller's to close.
        """
        ...

    def refresh_timestamps(self) -> None:
        """Touch the endpoint (when still this server's), the lock file and
        the run directory, so that cleaners of temporary files keep them.
        Raises ``OSError`` when one cannot be touched.
        """
        ...

    def remove_endpoint(self) -> None:
        """Remove the endpoint only if it is still this server's. Raises
        ``OSError`` when it cannot.
        """
        ...

    def release_lock(self) -> None: ...


@dataclass(frozen=True, slots=True)
class _FileId:
    device: int
    inode: int

    @classmethod
    def of(cls, status: os.stat_result) -> _FileId:
        return cls(status.st_dev, status.st_ino)


@dataclass(slots=True)
class SharedListener:
    """The listening socket and the file it bound: only that file is ever
    checked or removed.
    """

    sock: socket.socket
    bound_file: _FileId


def lock_file_is_ours(path: Path, lock_fd: int) -> bool:
    """The file at ``path`` is still the one ``lock_fd`` locked."""
    try:
        on_disk = os.lstat(path)
    except OSError:
        return False
    return _FileId.of(on_disk) == _FileId.of(os.fstat(lock_fd))


@dataclass(slots=True)
class SharedServerSetup:
    """The socket on macOS and Linux."""

    endpoint: SharedEndpoint
    build: str
    lock_fd: int
    listener: SharedListener
    timings: SharedServerTimings = SharedServerTimings()
    # Read before the private variables left the environment.
    test_cli: str | None = None
    # Whether the environment the server started with, and its ``.env``, let
    # it send telemetry (D14); False until read.
    telemetry_allowed: bool = False

    @property
    def session_job(self) -> None:
        return None

    @property
    def address(self) -> str:
        return os.fspath(self.endpoint.socket)

    async def listen(self, on_connection: ConnectionHandler) -> Listening:
        # Python 3.13 would remove the socket's file on close: the server
        # removes it itself (``remove_endpoint``).
        cleanup = {"cleanup_socket": False} if sys.version_info >= (3, 13) else {}
        return await asyncio.start_unix_server(
            on_connection, sock=self.listener.sock, limit=MAX_LINE_BYTES, **cleanup
        )

    def peer(self, writer: asyncio.StreamWriter) -> PeerIdentity:
        sock: socket.socket = writer.get_extra_info("socket")
        try:
            uid: int | None = peer_uid(sock)
        except OSError:
            uid = None
        return PeerIdentity(
            same_user=uid == os.geteuid(),
            user=None if uid is None else str(uid),
            pid=peer_pid(sock),
            sock=sock,
        )

    def take_queued(self) -> list[socket.socket]:
        return _accept_queued(self.listener.sock)

    def endpoint_is_ours(self) -> bool:
        try:
            return (
                _FileId.of(os.lstat(self.endpoint.socket)) == self.listener.bound_file
            )
        except OSError:
            return False

    def endpoint_is_gone(self) -> bool:
        try:
            os.lstat(self.endpoint.socket)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return False

    async def restore_endpoint(self, on_connection: ConnectionHandler) -> Listening:
        """Bind the socket again where its file is gone, and listen on it."""
        check_run_dir(self.endpoint.run_dir, euid=os.geteuid())
        self.listener = _bind_new(self.endpoint.socket)
        return await self.listen(on_connection)

    def lock_is_ours(self) -> bool:
        return lock_file_is_ours(self.endpoint.lock, self.lock_fd)

    def refresh_timestamps(self) -> None:
        """For cleaners of ``/tmp``."""
        if self.endpoint_is_ours():
            os.utime(self.endpoint.socket, follow_symlinks=False)
        # Through the descriptor: the file it locked, whatever the path holds.
        os.utime(self.lock_fd)
        os.utime(self.endpoint.run_dir, follow_symlinks=False)

    def remove_endpoint(self) -> None:
        """A server never removes a socket it did not bind."""
        if self.endpoint_is_ours():
            os.unlink(self.endpoint.socket)

    def release_lock(self) -> None:
        os.close(self.lock_fd)


def prepare_shared_server(
    *, build: str, run_dir: Path, vibe_home: Path
) -> SharedServerEndpoint:
    """Everything before serving, in the order of the module's docstring.
    The caller refused another user's Vibe home before setting the home up
    (:func:`refuse_another_users_vibe_home`). Raises
    :class:`SharedServerRefused`.
    """
    # First: its timings, read before the private variables leave its
    # environment (``_prepare_detached``).
    timings = SharedServerTimings.from_env()
    telemetry_allowed = telemetry_allowed_at_start(vibe_home)
    try:
        log_path = detach_stdio(vibe_home, build)
    except OSError as e:
        raise SharedServerRefused(f"Could not open the stderr log: {e}") from e
    try:
        setup = _prepare_detached(
            build=build, run_dir=run_dir, vibe_home=vibe_home, timings=timings
        )
    except BaseException as e:
        if (
            isinstance(e, SharedServerRefused)
            and e.exit_code == EXIT_LOST_ELECTION
            and not e.keep_log
        ):
            # A plain lock race: nothing to tell, the exit code says it. On
            # Windows the log is this process's open stderr, which stays
            # until a later server prunes it: the code must still be 75,
            # never an OSError's 1.
            with suppress(OSError):
                log_path.unlink(missing_ok=True)
        else:
            # Its own log, with the reason, stays for the client to show.
            prune_stderr_logs(log_path.parent, keep=log_path)
        raise
    prune_stderr_logs(log_path.parent, keep=log_path)
    setup.telemetry_allowed = telemetry_allowed
    return setup


def _prepare_detached(
    *, build: str, run_dir: Path, vibe_home: Path, timings: SharedServerTimings
) -> SharedServerEndpoint:
    # First: the build check runs git, whose processes (an fsmonitor daemon
    # too) must not inherit the private variables. Nothing reads them again.
    test_cli = os.environ.get(TEST_CLI_ENV) or None
    allow_elevated = os.environ.get(ALLOW_ELEVATED_ENV) == "1"
    remove_private_variables()
    if sys.platform == "win32":
        from vibe.app_server._shared_pipe import prepare_pipe_server

        return prepare_pipe_server(
            build=build,
            run_dir=run_dir,
            vibe_home=vibe_home,
            timings=timings,
            test_cli=test_cli,
            allow_elevated=allow_elevated,
        )
    detach_from_terminal()
    check_build(build)
    try:
        prepare_run_dir(run_dir, euid=os.geteuid())
    except RunDirRejected as e:
        raise SharedServerRefused(f"Run directory refused: {e}") from e
    endpoint = SharedEndpoint(run_dir, current_rendezvous_key(build, vibe_home))
    retired = False
    if timings.replace_stuck_after_s is not None:
        stuck_after_s = max(
            timings.replace_stuck_after_s, MISSED_SELF_CHECKS * SELF_CHECK_INTERVAL_S
        )
        retired = retire_stuck_server(endpoint, stuck_after_s=stuck_after_s)
    lock_fd = take_lifetime_lock(endpoint.lock, wait_s=timings.lock_wait_s)
    try:
        try:
            os.chdir(prepare_server_cwd(endpoint))
        except (OSError, RunDirRejected) as e:
            raise _post_lock_refusal(f"Working directory refused: {e}", retired) from e
        try:
            listener = bind_listener(endpoint)
        except SharedServerRefused as e:
            raise _post_lock_refusal(str(e), retired) from e
    except BaseException:
        os.close(lock_fd)
        raise
    return SharedServerSetup(
        endpoint, build, lock_fd, listener, timings, test_cli=test_cli
    )


def _post_lock_refusal(message: str, retired: bool) -> SharedServerRefused:
    """A working-directory or bind failure once this process already holds
    the lock. A retirement already freed the key before this process took
    it: a client that started it is still waiting for a replacement, and
    this failure leaves the key unlocked again, exactly as a lost election
    does. Exiting with :data:`EXIT_LOST_ELECTION` there, instead of
    :data:`EXIT_REFUSED`, makes the CLI retry once more
    (``elect.rs``'s ``may_start``) instead of showing this reason and
    falling back to a private server while the key sits unlocked for
    whichever CLI next happens to need it.

    Unlike a plain lock race, this is worth a line in the stderr log: a
    retirement already happened, so the reason (and its errno, folded into
    ``message`` by the ``OSError`` it came from) stays for whoever looks,
    rather than vanishing with the rest of a lost election's log.
    """
    exit_code = EXIT_LOST_ELECTION if retired else EXIT_REFUSED
    return SharedServerRefused(message, exit_code=exit_code, keep_log=True)


def refuse_another_users_vibe_home(vibe_home: Path) -> None:
    """Before the process creates its home: one that exists must be this
    user's. A missing one is created as this user.
    """
    if not vibe_home.exists():
        return
    if sys.platform == "win32":
        from vibe.app_server._shared_pipe import refuse_another_users_windows_home

        refuse_another_users_windows_home(vibe_home)
        return
    try:
        check_vibe_home_owner(vibe_home, euid=os.geteuid())
    except RunDirRejected as e:
        raise SharedServerRefused(f"Run directory refused: {e}") from e


def detach_stdio(vibe_home: Path, build: str) -> Path:
    """Null stdin and stdout, stderr to this server's own log file, so the
    terminal that started it can close.
    """
    log_dir = stderr_log_dir(vibe_home)
    # Level by level: ``parents=True`` would make ``logs`` with the umask's mode.
    for directory in (log_dir.parent, log_dir):
        directory.mkdir(mode=0o700, exist_ok=True)
    safe_build = re.sub(r"[^A-Za-z0-9.+_-]", "_", build)
    log_path = log_dir / f"{safe_build}-{os.getpid()}.stderr.log"
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    # Neither exists on Windows, which has no controlling terminal, and
    # where the logs directory is the user's own.
    no_tty = getattr(os, "O_NOCTTY", 0)
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    null = os.open(os.devnull, os.O_RDWR | no_tty)
    log = os.open(
        log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | no_tty | no_follow, 0o600
    )
    try:
        os.dup2(null, 0)
        os.dup2(null, 1)
        os.dup2(log, 2)
    finally:
        os.close(null)
        os.close(log)
    return log_path


def stderr_log_dir(vibe_home: Path) -> Path:
    """Where shared servers write their stderr logs."""
    return vibe_home / "logs" / "app-server"


_LOG_PID = re.compile(r"-(\d+)\.stderr\.log$")


def prune_stderr_logs(log_dir: Path, *, keep: Path) -> None:
    """Keep ``keep`` and the newest logs of servers that have exited, up to
    :data:`STDERR_LOGS_KEPT` in all. A running server's log is never removed.
    """
    logs: list[tuple[float, Path]] = []
    for path in log_dir.glob("*.stderr.log"):
        if path == keep or _is_running(path):
            continue
        try:
            logs.append((path.stat().st_mtime, path))
        except OSError:
            continue
    logs.sort(reverse=True)
    for _, path in logs[STDERR_LOGS_KEPT - 1 :]:
        path.unlink(missing_ok=True)


def _is_running(log: Path) -> bool:
    match = _LOG_PID.search(log.name)
    if match is None:
        return False
    if sys.platform == "win32":
        from vibe.app_server._win_security import pid_is_running

        # Never ``os.kill(pid, 0)`` there: it terminates the process.
        return pid_is_running(int(match.group(1)))
    try:
        os.kill(int(match.group(1)), 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # It exists, as another user's.
    return True


def ignore_signal(_signum: int, _frame: object) -> None:
    pass


def detach_from_terminal() -> None:
    """Lead a session of its own, so no terminal can signal the server, and
    ignore SIGINT and SIGHUP. Raises :class:`SharedServerRefused` when the
    process cannot: started as a process-group leader (a new process group
    without ``setsid``), it is still in its starter's session.
    """
    try:
        os.setsid()
    except OSError:
        pass  # EPERM: already a process-group or session leader; checked next.
    if os.getsid(0) != os.getpid():
        raise SharedServerRefused(
            "The shared app server must start in a session of its own: start "
            "it with setsid, not only in a new process group"
        )
    # Handlers, not SIG_IGN: an ignored signal stays ignored in every command,
    # hook and MCP server the server starts; a handled one resets on exec.
    for signum in (signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, ignore_signal)


def check_build(expected: str) -> None:
    from vibe.core.build_id import current_build_id

    own = current_build_id()
    if own != expected:
        raise SharedServerRefused(
            f"Build mismatch: started for {expected}, this install is "
            f"{own or 'of unknown build'}"
        )


def take_lifetime_lock(path: Path, *, wait_s: float) -> int:
    """Hold ``path`` locked for the process's life: the descriptor stays open
    and is not inherited by the processes the server starts (descriptors are
    not, since PEP 446). Windows locks its first byte: it cannot delete or
    replace a file another process holds open.
    """
    deadline = time.monotonic() + wait_s
    while True:
        fd = _open_lock(path)
        try:
            _try_lock(fd)
        except BlockingIOError:
            os.close(fd)
            if time.monotonic() >= deadline:
                raise SharedServerRefused(
                    "Another shared app server holds this key",
                    exit_code=EXIT_LOST_ELECTION,
                ) from None
            time.sleep(_LOCK_POLL_S)
            continue
        except OSError as e:
            os.close(fd)
            raise SharedServerRefused(f"Could not lock {path}: {e.strerror}") from e
        if _still_names(path, fd):
            return fd
        os.close(fd)
        if time.monotonic() >= deadline:
            raise SharedServerRefused(
                "Another shared app server holds this key", exit_code=EXIT_LOST_ELECTION
            )


def _open_lock(path: Path) -> int:
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        return os.open(path, flags, 0o600)
    except OSError as e:
        raise SharedServerRefused(f"Lock file {path} refused: {e.strerror}") from e


def _still_names(path: Path, fd: int) -> bool:
    """Whether ``path`` is still the file open as ``fd``."""
    if sys.platform == "win32":
        return True
    try:
        named = os.lstat(path)
    except FileNotFoundError:
        return False
    held = os.fstat(fd)
    return (named.st_dev, named.st_ino) == (held.st_dev, held.st_ino)


def retire_stuck_server(endpoint: SharedEndpoint, *, stuck_after_s: float) -> bool:
    """Remove ``<key>.lock`` when another server holds it and its socket went
    untouched for ``stuck_after_s``: that server finds its lock gone at its
    next self-check and only serves its connected clients until they leave.
    """
    try:
        touched = os.lstat(endpoint.socket).st_mtime
    except FileNotFoundError:
        return False
    untouched_s = time.time() - touched
    if untouched_s < stuck_after_s or not _lock_is_held(endpoint.lock):
        return False
    with suppress(FileNotFoundError):
        os.unlink(endpoint.lock)
    from vibe.observability.logging import logger

    logger.warning(
        "Retired the stuck shared app server: its socket went untouched for %.0f s",
        untouched_s,
    )
    return True


def _lock_is_held(path: Path) -> bool:
    try:
        fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return False
    try:
        _try_lock(fd)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


def _try_lock(fd: int) -> None:
    """Lock ``fd`` without waiting; ``BlockingIOError`` when it is held."""
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except PermissionError as e:
            # LK_NBLCK fails with EACCES when another process holds it.
            raise BlockingIOError from e
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def bind_listener(endpoint: SharedEndpoint) -> SharedListener:
    """Bind ``<key>.sock`` by hand. Only the lock holder calls this, so a
    socket file already there is stale. Never ``start_unix_server(path=)``:
    it removes whatever sits at the path, even a live server's socket.
    """
    path = endpoint.socket
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISDIR(existing.st_mode):
            raise SharedServerRefused(f"{path} is a directory")
        try:
            os.unlink(path)
        except OSError as e:
            raise SharedServerRefused(f"Could not remove stale {path}: {e}") from e
    try:
        return _bind_new(path)
    except OSError as e:
        raise SharedServerRefused(f"Could not bind {path}: {e}") from e


def _bind_new(path: Path) -> SharedListener:
    """Bind and listen at ``path``, mode 0600. Raises ``OSError``, also when
    a file is already there.
    """
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(os.fspath(path))
        # The run directory is 0700, so nobody else reached it meanwhile.
        os.chmod(path, 0o600)
        bound = _FileId.of(os.lstat(path))
        sock.listen(socket.SOMAXCONN)
    except OSError:
        sock.close()
        raise
    return SharedListener(sock, bound)


def _accept_queued(listener: socket.socket) -> list[socket.socket]:
    """The connections queued on ``listener``, a non-blocking socket."""
    queued: list[socket.socket] = []
    while True:
        try:
            connection, _ = listener.accept()
        except (BlockingIOError, InterruptedError):
            return queued
        except OSError as e:
            from vibe.observability.logging import logger

            logger.warning("Could not take a queued shared connection: %s", e)
            return queued
        queued.append(connection)


@dataclass(frozen=True, slots=True)
class _RecordStat:
    device: int
    inode: int
    size: int
    mtime_ns: int

    @classmethod
    def of(cls, status: os.stat_result) -> _RecordStat:
        return cls(status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)


def is_private_variable(name: str) -> bool:
    return name.upper().startswith(PRIVATE_VARIABLE_PREFIXES)


class InstallWatch:
    """Whether an update replaced the files of the install the server runs
    from, until it runs from its own per-version install (VIBE-6432).

    A release install's ``dist-info/RECORD`` lists every installed file with
    its hash, and the build id is its hash: the install changed when the file
    is gone or its build id is no longer the server's. A source checkout has no
    ``RECORD``, and never changes this way.
    """

    def __init__(self, build: str, version: str, record: Path | None) -> None:
        self._build = build
        self._version = version
        self._record = record
        # The file last seen with the server's build id: hashed again only
        # once its status differs.
        self._seen: _RecordStat | None = None

    @classmethod
    def of_running_install(cls, build: str) -> InstallWatch:
        from vibe import VIBE_ROOT, __version__
        from vibe.core.build_id import release_record

        return cls(build, __version__, release_record(VIBE_ROOT.resolve(), __version__))

    def changed(self) -> bool:
        from vibe.core.build_id import release_build_id

        record = self._record
        if record is None:
            return False
        try:
            seen = _RecordStat.of(os.stat(record))
            if seen == self._seen:
                return False
            content = record.read_bytes()
        except OSError:
            return True
        if release_build_id(self._version, content) != self._build:
            return True
        self._seen = seen
        return False


def telemetry_allowed_at_start(
    vibe_home: Path, environ: Mapping[str, str] = os.environ
) -> bool:
    """Whether ``VIBE_ENABLE_TELEMETRY``, in the environment the server
    started with and in ``$VIBE_HOME/.env``, lets it send telemetry. Its name
    matches in any case, as the config's environment layer reads it. Fails
    closed: any value that does not read as on, or a ``.env`` that cannot be
    read, turns it off (D14). Read once, before the private variables leave
    the environment.
    """
    dotenv = _dotenv_values(vibe_home / ".env")
    return dotenv is not None and all(
        telemetry_value_allows(value)
        for values in (environ, dotenv)
        for name, value in values.items()
        if name.upper() == TELEMETRY_ENV
    )


def telemetry_value_allows(value: object) -> bool:
    """Whether one source's ``enable_telemetry`` leaves telemetry on: unset,
    or a value that reads as on.
    """
    if value is None or value is True:
        return True
    if isinstance(value, str):
        return not value.strip() or value.strip().lower() in _ON
    return False


def _dotenv_values(path: Path) -> Mapping[str, str] | None:
    """The non-empty values of a ``.env`` file (none when it is missing), or
    None when they cannot be read. A file that is not a regular file (a FIFO,
    which a read would drain) is not read.

    The minimal equivalent of P16's ``DotenvFile``: switch to it once this
    branch sits on P16.
    """
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    if not stat.S_ISREG(mode):
        return None
    from dotenv import dotenv_values

    try:
        parsed = dotenv_values(path)
    except (OSError, ValueError):
        return None
    return {key: value for key, value in parsed.items() if value}


def remove_private_variables(
    environ: MutableMapping[str, str] | None = None,
) -> list[str]:
    """Remove the server's private variables from ``environ`` (the process
    environment by default), once the server has read them; the names
    removed.
    """
    target = os.environ if environ is None else environ
    removed = [name for name in target if is_private_variable(name)]
    for name in removed:
        del target[name]
    return removed


def _env_ms(name: str, default_s: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default_s
    try:
        return max(0.0, int(raw) / 1000)
    except ValueError:
        return default_s


__all__ = [
    "ALLOW_ELEVATED_ENV",
    "EXIT_LOST_ELECTION",
    "EXIT_REFUSED",
    "PRIVATE_VARIABLE_PREFIXES",
    "TEST_CLI_ENV",
    "WATCHDOG_ENV",
    "ConnectionHandler",
    "InstallWatch",
    "Listening",
    "PeerIdentity",
    "SharedListener",
    "SharedServerEndpoint",
    "SharedServerRefused",
    "SharedServerSetup",
    "SharedServerTimings",
    "bind_listener",
    "check_build",
    "detach_stdio",
    "ignore_signal",
    "is_private_variable",
    "lock_file_is_ours",
    "prepare_shared_server",
    "prune_stderr_logs",
    "refuse_another_users_vibe_home",
    "remove_private_variables",
    "retire_stuck_server",
    "stderr_log_dir",
    "take_lifetime_lock",
    "telemetry_allowed_at_start",
    "telemetry_value_allows",
]
