r"""The shared app server's named pipe on Windows (ADR 0023, "Endpoint").

The Windows twin of ``_shared_server``'s socket steps. Before the runtime
loads, in this order:

1. stdin and stdout become null and stderr goes to the server's own log, and
   it reads its private variables, then removes them from its environment
   (``_shared_server``); SIGINT and SIGBREAK do nothing. It refuses to run
   elevated (a non-elevated CLI of the same user would run its sessions as
   administrator) and inside a job that ends it when its starter closes,
   unless only a launcher put it there (:func:`start_refusal`); from such a
   job it has already started itself again out of it (``_shared_restart``).
   Then it puts itself in a job object of its own, which allows breakaway
   only on request: every process its sessions start is in it, unless
   started with ``CREATE_BREAKAWAY_FROM_JOB``, and the access checks refuse
   it (``_shared_access``). It refuses to run when it cannot. That job does
   not end its processes when it closes, so a process a session leaves
   running outlives the server, as on POSIX; only when the restart failed is
   it nested in the launcher's job, which ends them when the launcher exits;
2. it refuses a build id other than its own, and creates or checks
   ``$VIBE_HOME\run`` (owner-only, :mod:`_win_security`);
3. it takes ``<key>.lock`` for its whole life, waiting up to 27 s for a server
   still draining; without it, it exits with 75 and touches nothing;
4. it moves to the empty, read-only ``run\cwd``;
5. only then does it create the first instance of a pipe of a new random name,
   ``\\.\pipe\vibe-<user SID>-<key>-<128-bit hex>``, open only to the user and
   SYSTEM, closed to the network and to remote clients, and publish that name
   in the owner-only ``$VIBE_HOME\active\shared-app-server\<key>.json``.

A client finds the pipe through that file, which only the lock holder writes:
``{"pipe": "<name>", "pid": <server pid>}``; readers ignore other fields. The
pid, like the one in the stderr log's name, is the Python process that
serves: started through a launcher (a console script, a venv's
``python.exe``, ``uv run``), it is not the pid the CLI started. The
pipe itself cannot vanish while the server holds an instance, so the self
check watches the file: gone, it is written again; naming another pipe, the
server drains.

The listener opens each client's process as it accepts it
(``GetNamedPipeClientProcessId``), and holds it until the connection ends: the
same-user check reads that process's token, and the other access checks
(``_shared_access``) read it through that handle, so its pid cannot name
another process meanwhile. A client gone before it was opened, or whose pid
now names a process created after the accept, has no SID: another user's.

:class:`PipeListener` accepts clients through the Proactor event loop with the
same calls as ``loop.start_serving_pipe``, which cannot be used: it creates
instances with the default DACL (Everyone may read) and accepts remote
clients.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass, field
import functools
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import sys
import threading
import time
from typing import Any, Final

from vibe.app_server._peer_process import held_process_peer
from vibe.app_server._run_dir import (
    RunDirRejected,
    SharedEndpoint,
    current_rendezvous_key,
)
from vibe.app_server._shared_parent_dir import ACTIVE_DIR, make_user_owned_dir
from vibe.app_server._shared_restart import restart_note
from vibe.app_server._shared_server import (
    ALLOW_ELEVATED_ENV,
    ConnectionHandler,
    Listening,
    PeerIdentity,
    SharedServerRefused,
    SharedServerTimings,
    check_build,
    ignore_signal,
    lock_file_is_ours,
    take_lifetime_lock,
)
from vibe.app_server._socket_transport import MAX_LINE_BYTES
from vibe.app_server._win_security import (
    ADMINISTRATORS_SID,
    DirectoryState,
    JobState,
    launcher_job,
    owner_only_dir_sddl,
    owner_only_problem,
    read_only_dir_sddl,
)

PUBLISHED_DIR: Final = ACTIVE_DIR / "shared-app-server"
_PIPE_RANDOM_BYTES: Final = 16
_PUBLISH_ATTEMPTS: Final = 20
_PUBLISH_RETRY_S: Final = 0.05
_INSTANCE_RETRY_S: Final = 1.0
# Then the listener fails and the server drains, so a new server can take over.
_INSTANCE_ATTEMPTS: Final = 30
# The client's pid, user SID and process handle, as the pipe told them on
# accept.
_CLIENT_PID: Final = "vibe_pipe_client_pid"
_CLIENT_SID: Final = "vibe_pipe_client_sid"
_CLIENT_PROCESS: Final = "vibe_pipe_client_process"


def pipe_name(user_sid: str, key: str, random_hex: str) -> str:
    return rf"\\.\pipe\vibe-{user_sid}-{key}-{random_hex}"


def new_pipe_name(user_sid: str, key: str) -> str:
    """A name nobody can create first: 128 random bits."""
    return pipe_name(user_sid, key, secrets.token_hex(_PIPE_RANDOM_BYTES))


def published_path(vibe_home: Path, key: str) -> Path:
    return vibe_home / PUBLISHED_DIR / f"{key}.json"


@dataclass(frozen=True, slots=True)
class PublishedPipe:
    pipe: str
    pid: int


def is_local_pipe_name(pipe: str, user_sid: str, key: str) -> bool:
    """Whether ``pipe`` is exactly a name :func:`new_pipe_name` gives for
    ``user_sid`` and ``key``: a pipe of this machine
    (``\\\\.\\pipe\\``), never one of another host, which opening would
    authenticate the user to over the network before any check could run.
    """
    random_hex = f"[0-9a-f]{{{2 * _PIPE_RANDOM_BYTES}}}"
    local = re.escape(pipe_name(user_sid, key, "")) + random_hex
    return re.fullmatch(local, pipe) is not None


def read_published(path: Path, user_sid: str) -> PublishedPipe | None:
    """The pipe ``path`` names; None when it is not a valid publication: a
    ``pipe`` other than a local name of ``user_sid`` and the key the file is
    named after (:func:`is_local_pipe_name`), or a ``pid`` that is not a
    positive integer. Raises ``FileNotFoundError`` when it is gone,
    ``OSError`` when it cannot be read.
    """
    raw = path.read_bytes()
    try:
        data: object = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    pipe = data.get("pipe")
    pid = data.get("pid")
    if not isinstance(pipe, str) or type(pid) is not int or pid <= 0:
        return None
    if not is_local_pipe_name(pipe, user_sid, path.stem):
        return None
    return PublishedPipe(pipe, pid)


def publish(path: Path, published: PublishedPipe, *, replace: bool) -> None:
    """Write ``published`` to ``path`` whole, through a file in the same
    directory: a reader sees the old content or the new one. ``replace``:
    overwrite what is there (only the lock holder publishes, so it is a
    stale publication); otherwise a file that appeared meanwhile raises
    ``FileExistsError``. A reader holding the file open makes Windows refuse
    the replace for a moment: it is retried.
    """
    content = json.dumps({"pipe": published.pipe, "pid": published.pid}).encode()
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(content)
        for attempt in range(_PUBLISH_ATTEMPTS):
            try:
                if replace:
                    os.replace(temporary, path)
                else:
                    # Never overwrites: Windows refuses an existing target.
                    if path.exists():
                        raise FileExistsError(path)
                    os.rename(temporary, path)
                return
            except PermissionError:
                if attempt == _PUBLISH_ATTEMPTS - 1:
                    raise
                time.sleep(_PUBLISH_RETRY_S)
    finally:
        temporary.unlink(missing_ok=True)


def _windows_directory_state(path: Path) -> DirectoryState:
    from vibe.app_server._win_security import directory_state

    return directory_state(os.fspath(path))


def _windows_create_directory(path: Path, sddl: str) -> None:
    from vibe.app_server._win_security import create_directory

    create_directory(os.fspath(path), sddl)


type DirectoryReader = Callable[[Path], DirectoryState]
type DirectoryCreator = Callable[[Path, str], None]


def check_owner_only_dir(
    path: Path, user_sid: str, *, state: DirectoryReader = _windows_directory_state
) -> None:
    """Require a real directory, not a link or junction, owned by
    ``user_sid`` and open only to it and SYSTEM. Raises
    :class:`RunDirRejected`.
    """
    try:
        found = state(path)
    except OSError as e:
        raise RunDirRejected(f"{path} cannot be read: {e.strerror or e}") from e
    if found.is_reparse_point:
        raise RunDirRejected(f"{path} is a link or a junction")
    if not found.is_directory:
        raise RunDirRejected(f"{path} is not a directory")
    problem = owner_only_problem(found.security, user_sid)
    if problem is not None:
        raise RunDirRejected(f"{path}: {problem}")


def check_shared_parent_dir(
    path: Path, user_sid: str, *, state: DirectoryReader = _windows_directory_state
) -> None:
    """Require a real directory, not a link or junction, owned by
    ``user_sid`` where only it, SYSTEM and Administrators may write or delete
    a child: the owner-only directory inside it is safe only then. Raises
    :class:`RunDirRejected`.
    """
    from vibe.app_server._win_security import shared_parent_problem

    try:
        found = state(path)
    except OSError as e:
        raise RunDirRejected(f"{path} cannot be read: {e.strerror or e}") from e
    if found.is_reparse_point:
        raise RunDirRejected(f"{path} is a link or a junction")
    if not found.is_directory:
        raise RunDirRejected(f"{path} is not a directory")
    problem = shared_parent_problem(found.security, user_sid)
    if problem is None:
        return
    if found.security.owner == ADMINISTRATORS_SID:
        # What an elevated Vibe made before every process made it as the
        # user. It holds only running processes' files, so deleting it once
        # no Vibe runs is safe; the next one makes it right.
        raise RunDirRejected(
            f"{path} belongs to Administrators ({ADMINISTRATORS_SID}), as when "
            "an elevated Vibe made it: close every Vibe, then delete that folder"
        )
    raise RunDirRejected(f"{path}: {problem}")


def prepare_owner_only_dir(
    path: Path,
    user_sid: str,
    *,
    sddl: str | None = None,
    create: DirectoryCreator = _windows_create_directory,
    state: DirectoryReader = _windows_directory_state,
) -> Path:
    """Create ``path`` with ``sddl`` (owner-only by default) if missing, then
    check it. One that exists is checked, never fixed: another user may have
    made it.
    """
    try:
        create(path, sddl or owner_only_dir_sddl(user_sid))
    except FileExistsError:
        pass
    except OSError as e:
        raise RunDirRejected(f"{path} cannot be created: {e.strerror or e}") from e
    check_owner_only_dir(path, user_sid, state=state)
    return path


def refuse_another_users_windows_home(vibe_home: Path) -> None:
    """The Vibe home must be the user's: started as another user (``runas``
    keeps a given ``VIBE_HOME``), the server would serve their home.
    """
    from vibe.app_server._win_security import current_user_sid, directory_state

    try:
        user_sid = current_user_sid()
        owner = directory_state(os.fspath(vibe_home), follow=True).security.owner
    except OSError as e:
        raise SharedServerRefused(
            f"Run directory refused: {vibe_home} cannot be read: {e}"
        ) from e
    if owner != user_sid:
        raise SharedServerRefused(
            f"Run directory refused: {vibe_home} belongs to {owner}, not to "
            f"this process's user {user_sid}"
        )


ELEVATED: Final = "elevated"


def start_refusal(
    *, elevated: bool, allow_elevated: bool, job: JobState | None, pid: int
) -> str | None:
    """Why process ``pid`` must not serve; None when it may.

    An elevated server is refused, with the contract's reason ``elevated``:
    a CLI that is not would run its sessions as administrator.

    So is one whose job ends it when the job's last handle closes, as a
    terminal's job does: it would stop with the terminal that started it.
    The job a launcher puts it in is not refused (:func:`launcher_job`):
    that launcher is what the CLI started detached, and lives as long as
    the server. Only the immediate job is seen, not one it is nested in.
    """
    if elevated and not allow_elevated:
        return ELEVATED
    if job is not None and job.kills_on_close and not launcher_job(job, pid):
        return (
            "The shared app server must start outside a job that ends it when "
            "its starter closes: start it with CREATE_BREAKAWAY_FROM_JOB"
        )
    return None


def describe_job(job: JobState | None) -> str:
    if job is None:
        return "in no job"
    return (
        f"in a job of {job.process_count} process(es) {list(job.process_ids)}, "
        f"kill on close {job.kills_on_close}, silent breakaway "
        f"{job.silent_breakaway}"
    )


def detach_windows(*, allow_elevated: bool) -> int:
    """Console events do nothing (the CLI starts the server with no console
    and in a process group of its own), then :func:`start_refusal`, then
    the server joins a job of its own. Returns that job's handle.
    """
    from vibe.app_server._win_security import (
        join_new_job,
        own_job,
        restore_ctrl_c_for_children,
        token_is_elevated,
    )

    # Handlers, not SIG_IGN, as on POSIX; and Ctrl+C no longer ignored, so the
    # commands it starts do not inherit that.
    for name in ("SIGINT", "SIGBREAK"):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, ignore_signal)
    with contextlib.suppress(OSError):
        restore_ctrl_c_for_children()
    try:
        elevated = token_is_elevated()
    except OSError as e:
        raise SharedServerRefused(f"Could not read this process's token: {e}") from e
    try:
        job = own_job()
    except OSError as e:
        raise SharedServerRefused(f"Could not read this process's job: {e}") from e
    # In the log, before any reason, which must stay its last line.
    note = restart_note()
    if note is not None:
        print(f"Process {os.getpid()}: {note}", file=sys.stderr, flush=True)
    print(f"Process {os.getpid()}: {describe_job(job)}", file=sys.stderr, flush=True)
    reason = start_refusal(
        elevated=elevated, allow_elevated=allow_elevated, job=job, pid=os.getpid()
    )
    if reason is not None:
        raise SharedServerRefused(reason)
    # Without it, the access checks could not tell the processes its sessions
    # start from a CLI: no shared server rather than one they may use.
    try:
        session_job = join_new_job()
    except OSError as e:
        raise SharedServerRefused(
            f"Could not put this server in a job of its own: {e}"
        ) from e
    print(
        f"Process {os.getpid()}: in a job of its own, which every process it "
        "starts is in unless started to break away",
        file=sys.stderr,
        flush=True,
    )
    return session_job


@dataclass(slots=True)
class PipeServerSetup:
    """The named pipe on Windows: its name, published while the server holds
    the key's lock, and its first instance until the listener takes it.
    """

    endpoint: SharedEndpoint
    build: str
    lock_fd: int
    user_sid: str
    pipe: str
    published: Path
    # The instance created at start, so clients may connect before serving.
    first_instance: int | None
    check_dir: Callable[[Path], None] = field(default=lambda _path: None)
    listener: PipeListener | None = None
    timings: SharedServerTimings = SharedServerTimings()
    # Read before the private variables left the environment.
    test_cli: str | None = None
    # Whether the environment the server started with, and its ``.env``, let
    # it send telemetry (D14); False until read.
    telemetry_allowed: bool = False
    # Retries the removal of a publication a reader held, off the event loop.
    removing: threading.Thread | None = None
    # Held while the name is published again on a thread; ``released`` once
    # the lock is let go, after which nothing publishes it.
    publishing: threading.Lock = field(default_factory=threading.Lock)
    released: bool = False
    # The job object the server put itself in (:func:`detach_windows`).
    session_job: int | None = None

    @property
    def address(self) -> str:
        return self.pipe

    async def listen(self, on_connection: ConnectionHandler) -> Listening:
        first, self.first_instance = self.first_instance, None
        if first is None:
            raise RuntimeError("The pipe's first instance is already listening")
        listener = PipeListener(self.pipe, self.user_sid, first, on_connection)
        listener.start()
        self.listener = listener
        return listener

    def peer(self, writer: asyncio.StreamWriter) -> PeerIdentity:
        sid = writer.get_extra_info(_CLIENT_SID)
        pid: int | None = writer.get_extra_info(_CLIENT_PID)
        process: int | None = writer.get_extra_info(_CLIENT_PROCESS)
        return PeerIdentity(
            same_user=sid is not None and sid == self.user_sid,
            user=sid,
            pid=pid,
            sock=None,
            connected=None
            if pid is None or process is None
            else functools.partial(held_process_peer, pid, process),
        )

    def take_queued(self) -> list[socket.socket]:
        return []

    def lock_is_ours(self) -> bool:
        return lock_file_is_ours(self.endpoint.lock, self.lock_fd)

    def endpoint_is_ours(self) -> bool:
        """Also false once the listener failed: the server then drains. A
        publication it cannot read counts as still its own: the self-check
        reads it again next time, and the lock, checked first, says whether
        the endpoint is still this server's to serve.
        """
        if self.listener is not None and self.listener.failed:
            return False
        ours = self._publication_is_ours()
        if ours is None:
            from vibe.observability.logging import logger

            logger.warning(
                "Could not read the shared pipe's publication %s; still serving",
                self.published,
            )
            return True
        return ours

    def _publication_is_ours(self) -> bool | None:
        """Whether the publication names this server's pipe; None when it
        cannot be read (a reader or an antivirus holding the file makes
        Windows refuse a read for a moment). Never waits: it runs on the
        event loop.
        """
        try:
            found = read_published(self.published, self.user_sid)
        except FileNotFoundError:
            return False
        except OSError:
            return None
        return found is not None and found.pipe == self.pipe

    def endpoint_is_gone(self) -> bool:
        try:
            self.published.lstat()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return False

    async def restore_endpoint(self, on_connection: ConnectionHandler) -> None:
        """Publish the name again where its file is gone: the pipe still
        listens. Raises ``OSError`` once the listener failed: nothing would
        answer on that name, so the server drains instead.
        """
        if self.listener is not None and self.listener.failed:
            raise OSError("The pipe's listener stopped accepting clients")
        # Off the event loop: a removal still retrying ends first, and the
        # write retries while a reader holds the file.
        await asyncio.to_thread(self._publish_again)

    def _publish_again(self) -> None:
        with self.publishing:
            # A thread the shutdown no longer waits for (it cancelled the
            # idle exit that started it) must not publish a dead pipe.
            if self.released:
                raise OSError("The shared app server is stopping")
            self.wait_for_removal()
            self.check_dir(self.published.parent)
            publish(
                self.published, PublishedPipe(self.pipe, os.getpid()), replace=False
            )

    def refresh_timestamps(self) -> None:
        """The publication (when still this server's), the lock file (when
        still the one it holds) and the run directory.
        """
        if self._publication_is_ours() is True:
            os.utime(self.published)
        if self.lock_is_ours():
            os.utime(self.endpoint.lock)
        os.utime(self.endpoint.run_dir)

    def remove_endpoint(self) -> None:
        """A server never removes a publication of another pipe. Its pipe
        instances close with it.
        """
        # Nor one it cannot read.
        if self._publication_is_ours() is not True:
            return
        try:
            self.published.unlink(missing_ok=True)
        except PermissionError:
            # A reader holds the file open for a moment: retried on a thread,
            # so the event loop never waits; the lock is released after it.
            if self.removing is None or not self.removing.is_alive():
                self.removing = threading.Thread(
                    target=self._remove_held_publication,
                    name="vibe-pipe-publication-removal",
                )
                self.removing.start()

    def _remove_held_publication(
        self, *, first_wait_s: float = _PUBLISH_RETRY_S
    ) -> None:
        failure: OSError | None = None
        for attempt in range(_PUBLISH_ATTEMPTS):
            time.sleep(first_wait_s if attempt == 0 else _PUBLISH_RETRY_S)
            try:
                self.published.unlink(missing_ok=True)
                return
            except OSError as e:
                failure = e
                if not isinstance(e, PermissionError):
                    break
        from vibe.observability.logging import logger

        logger.warning(
            "Could not remove the shared pipe's publication %s: %s",
            self.published,
            failure,
        )

    def wait_for_removal(self) -> None:
        """Until a removal retrying on its thread has ended."""
        if self.removing is not None:
            self.removing.join()

    def release_lock(self) -> None:
        """Once serving ended. Waits for a publish or a removal still running
        on its thread, then removes the publication if it is still this
        server's (one published again after the shutdown removed it): the
        next lock holder publishes its own name, which a late write or
        removal would replace.
        """
        with self.publishing:
            self.released = True
            self.wait_for_removal()
            if self._publication_is_ours() is True:
                self._remove_held_publication(first_wait_s=0)
        os.close(self.lock_fd)


def prepare_pipe_server(
    *,
    build: str,
    run_dir: Path,
    vibe_home: Path,
    timings: SharedServerTimings,
    test_cli: str | None,
    allow_elevated: bool,
) -> PipeServerSetup:
    """Steps 1 to 5 of the module's docstring, after ``_shared_server`` sent
    stdio to the log and read the private variables (``test_cli``,
    ``allow_elevated``: :data:`ALLOW_ELEVATED_ENV`). Raises
    :class:`SharedServerRefused`.
    """
    from vibe.app_server._win_security import current_user_sid

    session_job = detach_windows(allow_elevated=allow_elevated)
    check_build(build)
    try:
        user_sid = current_user_sid()
    except OSError as e:
        raise SharedServerRefused(f"Could not read this process's user: {e}") from e
    try:
        prepare_owner_only_dir(run_dir, user_sid)
    except RunDirRejected as e:
        raise SharedServerRefused(f"Run directory refused: {e}") from e
    endpoint = SharedEndpoint(run_dir, current_rendezvous_key(build, vibe_home))
    lock_fd = take_lifetime_lock(endpoint.lock, wait_s=timings.lock_wait_s)
    try:
        try:
            cwd = prepare_owner_only_dir(
                endpoint.server_cwd, user_sid, sddl=read_only_dir_sddl(user_sid)
            )
            os.chdir(cwd)
        except (OSError, RunDirRejected) as e:
            raise SharedServerRefused(f"Working directory refused: {e}") from e
        setup = listen_and_publish(endpoint, build, lock_fd, user_sid, vibe_home)
    except BaseException:
        os.close(lock_fd)
        raise
    setup.timings = timings
    setup.test_cli = test_cli
    setup.session_job = session_job
    return setup


def listen_and_publish(
    endpoint: SharedEndpoint, build: str, lock_fd: int, user_sid: str, vibe_home: Path
) -> PipeServerSetup:
    published = published_path(vibe_home, endpoint.key)

    def check_dir(path: Path) -> None:
        check_shared_parent_dir(path.parent, user_sid)
        check_owner_only_dir(path, user_sid)

    try:
        # Shared with other Vibe files, so not owner-only, but checked: a
        # junction, or a user who may delete a child, could swap the
        # owner-only directory below. Made as every Vibe process makes it.
        make_user_owned_dir(published.parent.parent, user_sid=user_sid, windows=True)
        check_shared_parent_dir(published.parent.parent, user_sid)
        prepare_owner_only_dir(published.parent, user_sid)
    except (OSError, RunDirRejected) as e:
        raise SharedServerRefused(f"Published name directory refused: {e}") from e
    name = new_pipe_name(user_sid, endpoint.key)
    try:
        first = create_instance(name, user_sid, first=True)
    except OSError as e:
        # Someone made that name first, or pipes cannot be created.
        raise SharedServerRefused(f"Could not create the pipe {name}: {e}") from e
    try:
        publish(published, PublishedPipe(name, os.getpid()), replace=True)
    except OSError as e:
        close_instance(first)
        raise SharedServerRefused(f"Could not publish the pipe's name: {e}") from e
    return PipeServerSetup(
        endpoint, build, lock_fd, user_sid, name, published, first, check_dir
    )


def create_instance(name: str, user_sid: str, *, first: bool) -> int:
    from vibe.app_server._win_security import (
        create_pipe_instance,
        pipe_sddl,
        security_attributes,
    )

    with security_attributes(pipe_sddl(user_sid)) as attributes:
        return create_pipe_instance(name, attributes, first=first)


def close_instance(handle: int) -> None:
    from asyncio.windows_utils import (
        PipeHandle,  # pyright: ignore[reportAttributeAccessIssue]
    )

    PipeHandle(handle).close()


class PipeListener:
    """Accepts clients on pipe ``name``, one instance at a time, each served
    as ``on_connection(reader, writer)`` with the client's pid and user SID
    in the writer's extra info. A new instance is created as soon as one is
    connected, so the name never stops listening.
    """

    def __init__(
        self,
        name: str,
        user_sid: str,
        first_instance: int,
        on_connection: ConnectionHandler,
    ) -> None:
        self._name = name
        self._user_sid = user_sid
        self._first_instance: int | None = first_instance
        self._on_connection = on_connection
        self._task: asyncio.Task[None] | None = None
        self.failed = False

    def start(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._accept_all())

    def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
        # Still set when the task has not run yet: it never will now.
        if self._first_instance is not None:
            close_instance(self._first_instance)
        self._first_instance = None

    async def _accept_all(self) -> None:
        from asyncio.windows_utils import (
            PipeHandle,  # pyright: ignore[reportAttributeAccessIssue]
        )

        from vibe.observability.logging import logger

        loop: Any = asyncio.get_running_loop()
        first, self._first_instance = self._first_instance, None
        if first is None:
            return
        pending: Any = PipeHandle(first)
        try:
            while True:
                try:
                    await loop._proactor.accept_pipe(pending)
                except OSError as e:
                    logger.warning("The shared pipe could not accept a client: %s", e)
                    # The new instance first: the name must not disappear.
                    replacement = await self._new_instance()
                    pending.close()
                    pending = replacement
                    continue
                connected, pending = pending, self._try_new_instance()
                try:
                    self._serve(loop, connected)
                except BaseException:
                    connected.close()
                    raise
                if pending is None:
                    pending = await self._new_instance()
        except Exception:
            # Nothing accepts anymore: the self check sees it and drains.
            logger.exception("The shared pipe stopped accepting clients")
            self.failed = True
        finally:
            if pending is not None:
                pending.close()

    def _try_new_instance(self) -> Any:
        from asyncio.windows_utils import (
            PipeHandle,  # pyright: ignore[reportAttributeAccessIssue]
        )

        from vibe.observability.logging import logger

        try:
            return PipeHandle(create_instance(self._name, self._user_sid, first=False))
        except OSError as e:
            logger.warning("Could not create a shared pipe instance: %s", e)
            return None

    async def _new_instance(self) -> Any:
        for attempt in range(_INSTANCE_ATTEMPTS):
            if attempt:
                await asyncio.sleep(_INSTANCE_RETRY_S)
            if (instance := self._try_new_instance()) is not None:
                return instance
        raise OSError(
            f"no shared pipe instance could be created in {_INSTANCE_ATTEMPTS} attempts"
        )

    def _serve(self, loop: Any, pipe: Any) -> None:
        client = open_client(pipe.handle)
        reader = asyncio.StreamReader(limit=MAX_LINE_BYTES, loop=loop)
        protocol = _ClientProtocol(reader, self._on_connection, client, loop=loop)
        try:
            loop._make_duplex_pipe_transport(
                pipe,
                protocol,
                extra={
                    _CLIENT_PID: client.pid,
                    _CLIENT_SID: client.sid,
                    _CLIENT_PROCESS: client.process,
                },
            )
        except BaseException:
            client.close()
            raise


@dataclass(slots=True)
class PipeClient:
    """The process at the other end of a pipe instance, as the server found
    it when it accepted it; each field None when it could not tell.
    """

    pid: int | None
    sid: str | None
    # Held until the connection ends: while open, ``pid`` names this process.
    process: int | None
    close_process: Callable[[int], None] = field(default=lambda _handle: None)

    def close(self) -> None:
        process, self.process = self.process, None
        if process is not None:
            self.close_process(process)


@dataclass(frozen=True, slots=True)
class ClientCalls:
    """The Win32 calls :func:`open_client` makes; tests pass fakes."""

    client_pid: Callable[[int], int]
    open_process: Callable[[int], int]
    still_connected: Callable[[int], bool]
    user_sid: Callable[[int], str]
    close_process: Callable[[int], None]
    # Now, and a process's creation time, in 100 ns since 1601.
    now: Callable[[], int]
    created: Callable[[int], int]


def _windows_client_calls() -> ClientCalls:
    from vibe.app_server._win_security import (
        close_handle,
        open_process,
        pipe_client_pid,
        pipe_is_connected,
        process_created,
        process_handle_user_sid,
        system_time,
    )

    return ClientCalls(
        pipe_client_pid,
        open_process,
        pipe_is_connected,
        process_handle_user_sid,
        close_handle,
        system_time,
        process_created,
    )


def open_client(pipe: int, *, calls: ClientCalls | None = None) -> PipeClient:
    """The client of pipe instance ``pipe``: its pid, its process, opened
    and held, and the user SID of that process's token.

    The pipe names its client by pid only, which Windows gives to another
    process once the client exits. So the pipe must still be connected once
    the process is open: the client then had not exited when it was opened,
    since its exit closes its end. And the process opened must have been
    created before the accept, which is when the event loop handled the
    connection, not when the client connected: a client that passed its end to a process it
    started, then exited, leaves the pipe connected and its pid free. A
    client that is gone, or whose process cannot be opened, has no SID:
    another user's, as far as the server can tell.
    """
    win32 = calls or _windows_client_calls()
    accepted = win32.now()
    try:
        pid = win32.client_pid(pipe)
    except OSError:
        return PipeClient(None, None, None)
    try:
        process = win32.open_process(pid)
    except OSError:
        return PipeClient(pid, None, None)
    client = PipeClient(pid, None, process, win32.close_process)
    try:
        if win32.still_connected(pipe) and win32.created(process) <= accepted:
            client.sid = win32.user_sid(process)
    except OSError:
        pass
    if client.sid is None:
        client.close()
    return client


class _ClientProtocol(asyncio.StreamReaderProtocol):
    """Closes the client's process handle once the connection is lost."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        on_connection: ConnectionHandler,
        client: PipeClient,
        *,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        super().__init__(reader, on_connection, loop=loop)
        self._client = client

    def connection_lost(self, exc: Exception | None) -> None:
        try:
            super().connection_lost(exc)
        finally:
            self._client.close()


__all__ = [
    "ALLOW_ELEVATED_ENV",
    "ELEVATED",
    "PUBLISHED_DIR",
    "ClientCalls",
    "PipeClient",
    "PipeListener",
    "PipeServerSetup",
    "PublishedPipe",
    "check_owner_only_dir",
    "check_shared_parent_dir",
    "close_instance",
    "create_instance",
    "describe_job",
    "detach_windows",
    "is_local_pipe_name",
    "listen_and_publish",
    "new_pipe_name",
    "open_client",
    "pipe_name",
    "prepare_owner_only_dir",
    "prepare_pipe_server",
    "publish",
    "published_path",
    "read_published",
    "refuse_another_users_windows_home",
    "start_refusal",
]
