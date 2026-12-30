"""Who may use the shared app server (ADR 0023, "Access checks"), and how the
server keeps its endpoint away from the processes it starts.

Every accepted connection is checked before it is served:

1. the peer runs as the server's user, or the connection is closed
   unanswered (``_shared_serving``);
2. the peer is not a process the server started, nor one those started: a
   command, hook, MCP server or background process of a session. Reason
   ``started_by_a_session``. Its parent chain must not reach the server, and
   a double fork that keeps its session does not help: the peer must not be
   in the server's session (the server leads one, which what it starts stays
   in unless it makes its own), in a session one of the server's processes
   made and still leads, nor in a session whose first process has exited, as
   one a command started in a session of its own leaves. On Linux, when the server could give
   itself a cgroup (``_peer_process.move_to_own_cgroup``), a peer in that
   cgroup is refused too, even one that daemonized out of the parent chain;
3. once the hello says what it wants: for ``connect``, the peer runs this
   build's ``vibe-rs``; for ``status`` and ``stop``, which cross builds, a
   ``vibe-rs`` of any build. Reason ``not_vibe_cli``.

A peer the OS cannot tell about is refused, as is one whose process exited
while it was checked, since its pid may name another process by then
(:func:`_peer_process.connected_peer`). The checks read the OS on threads of
their own (:class:`CheckThreads`), a few at most: a read that hangs holds one
until it ends, never the event loop or the threads the server's other work
uses. While all are held, a new check waits for one in turn, as when several
CLIs start at once; each of a connection's two checks may wait so. A check
that cannot get one in time, or finds too many waiting already, refuses its
peer as ``overloaded``, which says nothing about who it is.

These checks stop the simple cases, not a process of the user set on getting
around them. Not covered (security review VIBE-6440, before the shared server
is on by default):

- leaving the server's process tree on purpose, outside a cgroup: the daemon
  pattern (fork, ``setsid`` in the child, the parent exits), whose new
  session's first process runs on outside the tree; writing its pid to the
  parent cgroup's ``cgroup.procs``, which the user may write; ``launchctl
  submit``, ``systemd-run --user``; a ``tmux`` server, one the agent starts
  or the user's own, which a command reaches through ``TMUX`` in the
  environment it gets;
- the executable check proves which file the peer runs, not who drives it: a
  process forks, and its child execs this build's ``vibe-rs``, which passes
  and then does what its parent tells it. On macOS the file is the one at
  the path the process was started from (``proc_pidpath``), read when the
  peer connects: a hard link or a symlink put at that path after the exec
  passes too. Comparing the code signature the kernel holds (``csops`` with
  ``CS_OPS_CDHASH``) with this build's ``vibe-rs`` would close the latter.
  A process that connects and then execs this build's ``vibe-rs`` passes too,
  on both OSes: each check reads the process the connection names as it is
  then. On macOS an exec during a check is caught (it changes the
  pidversion), one before the check is not; on Linux neither is (a pidfd,
  and the start time, stay the same across an exec);
- the server's private variables leave its own environment only: they stay
  readable in its initial environment (``/proc/<pid>/environ``, ``ps -E``,
  ``KERN_PROCARGS2``), and its run directory in its command line
  (``--run-dir``);
- any file named ``vibe-rs`` may ask for ``status`` and ``stop``: a renamed
  copy of any program too;
- the loopback registry's token is read from a file, so a command a session
  runs can send through it what session ownership (``_session_ownership``)
  routes through a session's holder: ``session/rename``, ``session/pin``,
  ``session/markAsSeen``, ``session/markAsUnseen``, and ``session/archive``
  with ``requireIdle``. The agent's session tools can do the same. Reaching
  the shared server through its socket, where these checks apply, rather than
  with the token, would close it (VIBE-6440);
- a process of the user, a command a session runs too, may end the server
  with a signal and serve its endpoint in its place: it takes the lifetime
  lock the server freed and binds the socket (on Windows, it makes a pipe
  and publishes its name, which the same user may rewrite). A CLI checks
  only that the endpoint's server runs as its user, so every later CLI
  connects to that process and sends it its ``initialize`` environment: the
  terminal's whole environment except the server's private variables;
- on Windows, a registration another user put in the loopback registry: the
  directory is not checked there, only each registration is made owner-only,
  so in a Vibe home where other users may create files, peers would send
  their requests to the port such a registration names. ``vibe stop
  --force`` does not end the pid it names: it skips a registration whose
  file another user owns, or that gives no ``startedAt``
  (``registry::windows_owner_check``, ``terminate::force_check``).

Session ownership (``_session_ownership``) refuses a write to what another
client holds, not a change it routes through the session's holder (listed
above).

The endpoint stays out of the processes the server starts:

- the server's private variables (``VIBE_APP_SERVER_*``, ``VIBE_SHARED_*``)
  leave its environment once it has read them, before it starts any other
  process, so no command, hook, MCP server or background process inherits
  them (``_shared_server``);
- the processes' loopback registry (``_turns_in_flight_peers``), whose token
  any process of the user can read, is a way around these checks: the shared
  server answers only its peers' reads through it
  (``TurnsInFlightPeers.refuse_writes``), and session ownership refuses a
  held write to a session another connection holds, though not a change it
  routes through the session's holder (listed above).

On Windows, with the named pipe (``_shared_pipe``), the peer is the pipe
client's process (``GetNamedPipeClientProcessId``), which the server opens
when it accepts the client (``PROCESS_QUERY_LIMITED_INFORMATION``) and holds
until the connection ends, so its pid names it all along
(``_peer_process.held_process_peer``).

- Check 1 compares the user SID of its token with the server's.
- Check 2 refuses a peer in the server's own job object (``IsProcessInJob``,
  ``_peer_process.windows_in_job``). At start, the server creates an unnamed
  job and puts itself in it (``_shared_pipe``), so every process it starts,
  and every process those start, is in it, even once the process between
  them exited. The server restarts out of a launcher's job first
  (``_shared_restart``); when it cannot, this job is nested in the
  launcher's. The job allows breakaway on request
  (``JOB_OBJECT_LIMIT_BREAKAWAY_OK``, not the silent kind): without it,
  ``CREATE_BREAKAWAY_FROM_JOB`` fails with access denied, which breaks the
  commands, MCP servers, hooks and tools that ask for it. A peer the server cannot ask
  about is refused. The parent chain is not read: Windows keeps a parent pid
  after that parent exits and gives it to another process, and a CLI in a
  terminal opened after the server must pass. Windows has no POSIX session
  to check.
- Check 3 reads the image path (``QueryFullProcessImageNameW``) and compares
  the file, by volume serial number and file index, with this build's
  ``vibe-rs.exe``; for ``status`` and ``stop``, its name, in any case.

Not covered on Windows either (VIBE-6440):

- a process the server started that leaves its job on purpose: started with
  ``CREATE_BREAKAWAY_FROM_JOB``, or by a process outside the job through a
  service, a scheduled task or ``WMI`` (``Win32_Process.Create``);
- a process a session left running when its server exited (it outlives the
  server, ``_shared_restart``): it is in that server's job, not in a later
  server's, so the later server's check 2 accepts it;
- a client's pid reused before the server handled its connection: the
  creation time check (``_shared_pipe.open_client``) compares with the time
  the event loop handled the connection, not the client's connect, so a
  process started in between under the pid of a client that already exited
  passes it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import functools
import os
from pathlib import Path
import sys
import threading
from typing import Final

from vibe.app_server._peer_process import (
    FileId,
    cgroup,
    connected_peer,
    executable,
    executable_id,
    in_cgroup,
    is_descendant,
    session_id,
    windows_in_job,
)
from vibe.app_server._shared_hello import (
    HELLO_TIMEOUT_S,
    ChecksOverloaded,
    HelloIntent,
    HelloPeer,
    NotAllowedReason,
)
from vibe.app_server._shared_server import TEST_CLI_ENV
from vibe.observability.logging import logger

# A ``vibe-rs`` of any build.
_CLI_NAMES = frozenset({"vibe-rs", "vibe-rs.exe"})
# How many checks may read the OS at once. Each read is short; a thread is
# held longer only by a read that hangs.
CHECK_THREADS: Final = 4
# How many checks may wait for a thread meanwhile, in turn; one more is
# refused at once. Far more than the CLIs a user starts together.
CHECK_WAITERS: Final = 64


def check_wait_s(hello_timeout_s: float) -> float:
    """How long one check may wait for a thread, given the hello timeout
    that bounds each check, its wait and its read together: less, so that a
    peer that got no thread is refused as ``overloaded`` rather than with
    the check's own reason, with time left for the read of one that got one.
    A connection runs two checks, each with its own wait.
    """
    return hello_timeout_s * 0.8


# 4 s with the hello's 5 s.
CHECK_WAIT_S: Final = check_wait_s(HELLO_TIMEOUT_S)


@dataclass(frozen=True, slots=True)
class AccessChecks:
    """The checks of one shared server process.

    ``cli`` is this build's ``vibe-rs``; None refuses every ``connect``.
    ``cgroup`` is the server's own cgroup, None where it has none.
    ``windows``: check as on Windows, which has no POSIX session.
    ``job``: on Windows, the job the server put itself in; None refuses every
    peer.
    """

    server_pid: int
    cli: FileId | None
    cgroup: str | None = None
    windows: bool = sys.platform == "win32"
    job: int | None = None

    @classmethod
    def for_this_server(
        cls,
        *,
        build: str,
        test_cli: str | None,
        cgroup: str | None,
        job: int | None = None,
    ) -> AccessChecks:
        """The checks of this process, of build ``build``: ``test_cli`` is
        the test knob's program, taken in a source checkout only; ``cgroup``
        is the one the process moved into (``move_to_own_cgroup``); ``job``
        the one it put itself in on Windows.
        """
        cli_path = _test_cli(build, test_cli) or this_builds_cli()
        cli = None if cli_path is None else FileId.of(cli_path)
        if cli is None:
            logger.warning(
                "This install has no vibe-rs: the shared app server refuses "
                "every connect"
            )
        return cls(server_pid=os.getpid(), cli=cli, cgroup=cgroup, job=job)

    def before_hello(self, pid: int) -> NotAllowedReason | None:
        """Check 2, on the connecting process ``pid``; None when it passes."""
        if self.windows:
            why = self._why_in_the_servers_job(pid)
        else:
            why = self._why_started_by_a_session(pid)
        return None if why is None else _refused(pid, "started_by_a_session", why)

    def _why_in_the_servers_job(self, pid: int) -> str | None:
        """Why the Windows check takes ``pid`` for a process a session
        started, for the log; None when it does not. Unknown is refused, as
        on POSIX.
        """
        if self.job is None:
            return "the server has no job to tell its processes by"
        match windows_in_job(pid, self.job):
            case None:
                return "its job cannot be read"
            case True:
                return "it is in the server's job"
            case False:
                return None

    def _why_started_by_a_session(self, pid: int) -> str | None:
        """Why the POSIX checks take ``pid`` for a process a session started,
        for the log; None when they do not.
        """
        if self.cgroup is not None:
            peer_cgroup = cgroup(pid)
            if peer_cgroup is None:
                return "its cgroup cannot be read"
            if in_cgroup(peer_cgroup, self.cgroup):
                return "it is in the server's cgroup"
        descends = is_descendant(pid, self.server_pid)
        if descends is None:
            return "its parent chain cannot be read"
        if descends:
            return "it descends from the server"
        return self._why_in_a_servers_session(pid)

    def _why_in_a_servers_session(self, pid: int) -> str | None:
        """Why the peer counts as in a session the server's processes made or
        are in, as a process a command left behind with a double fork is;
        None when it does not.
        """
        peer_session = session_id(pid)
        if peer_session is None or peer_session < 0:
            return "its session cannot be read"
        if peer_session == 0:
            return "its session began in another PID namespace"
        # The shared server leads its own session, which every process it
        # starts stays in unless it makes its own.
        if peer_session == self.server_pid:
            return "it is in the server's session"
        # The peer leads its session, and descends not from the server.
        if peer_session == pid:
            return None
        return self._why_session_leader(peer_session)

    def _why_session_leader(self, leader: int) -> str | None:
        """Why the first process of the peer's session, ``leader``, counts as
        the server's; None when it does not. A CLI in a terminal is in its
        shell's session.
        """
        # What a command started in a session of its own leaves behind.
        if session_id(leader) != leader:
            return (
                f"the first process of its session, {leader}, has exited, as one "
                "a command starts in a session of its own does"
            )
        match is_descendant(leader, self.server_pid):
            case None:
                return (
                    f"the parent chain of its session's first process, {leader}, "
                    "cannot be read"
                )
            case True:
                return f"its session was made by {leader}, a process of the server"
            case False:
                return None

    def for_intent(self, pid: int, intent: HelloIntent) -> NotAllowedReason | None:
        """Check 3, on the connecting process ``pid`` once its hello says
        ``intent``; None when it passes.
        """
        why = self._why_not_vibe_cli(pid, intent)
        return None if why is None else _refused(pid, "not_vibe_cli", why)

    def _why_not_vibe_cli(self, pid: int, intent: HelloIntent) -> str | None:
        """Why ``pid`` may not ask for ``intent``, for the log; None when it
        may.
        """
        peer = executable_id(pid)
        if peer is None:
            return "its executable cannot be read"
        if peer == self.cli:
            return None
        if intent == "connect":
            return "it does not run this build's vibe-rs"
        path = executable(pid)
        if path is None:
            return "the path of its executable cannot be read"
        # Windows file names match in any case.
        name = path.name.lower() if self.windows else path.name
        return None if name in _CLI_NAMES else "it does not run a vibe-rs"


def _refused(pid: int, reason: NotAllowedReason, why: str) -> NotAllowedReason:
    """``reason``, logged with ``why``: the one line a failed check leaves in
    the log. It says what the check found, not what the server answered: a
    check that ends after the hello timeout no longer decides the answer.
    """
    logger.warning(
        "Pid %s fails the shared app server's %s check: %s", pid, reason, why
    )
    return reason


class CheckThreadsBusy(ChecksOverloaded):
    """No check thread came free in time, or too many checks wait for one."""


class CheckThreads:
    """Runs the checks' blocking reads, at most ``limit`` at once, each on a
    daemon thread of its own. A check that finds them all held waits for one,
    in turn, behind at most ``waiters`` others and for at most ``wait_s``.

    A check the hello timeout gave up on keeps its thread until its read
    ends: it holds one of these, not a thread of the default executor, which
    the server's other work shares, and not the process at exit.
    """

    def __init__(
        self,
        limit: int = CHECK_THREADS,
        *,
        waiters: int = CHECK_WAITERS,
        wait_s: float = CHECK_WAIT_S,
    ) -> None:
        # Taken and given back on the event loop: a thread that ends hands
        # its slot back through ``call_soon_threadsafe``.
        self._slots = asyncio.Semaphore(limit)
        self._max_waiters = waiters
        self._wait_s = wait_s
        self._waiters = 0

    @property
    def wait_s(self) -> float:
        """How long one check may wait for a thread."""
        return self._wait_s

    async def run[T](self, read: Callable[[], T]) -> T:
        """``read``'s result, read on a check thread once one is free.
        Raises :class:`CheckThreadsBusy` when none came free within
        ``wait_s``, or at once when ``waiters`` checks wait already.
        """
        await self._take_slot()
        loop = asyncio.get_running_loop()
        done: asyncio.Future[T] = loop.create_future()

        def settle(outcome: Callable[[], None]) -> None:
            self._slots.release()
            if not done.done():  # Given up on otherwise.
                outcome()

        def work() -> None:
            try:
                result = read()
            except BaseException as e:
                outcome = functools.partial(done.set_exception, e)
            else:
                outcome = functools.partial(done.set_result, result)
            # The loop may be closed by then: no one waits any more.
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(settle, outcome)

        try:
            threading.Thread(target=work, name="shared-peer-check", daemon=True).start()
        except BaseException:
            self._slots.release()
            raise
        return await done

    async def _take_slot(self) -> None:
        if not self._slots.locked():
            await self._slots.acquire()  # Free: taken without waiting.
            return
        if self._waiters >= self._max_waiters:
            raise CheckThreadsBusy(
                f"{self._waiters} checks already wait for a check thread"
            )
        self._waiters += 1
        try:
            async with asyncio.timeout(self._wait_s):
                await self._slots.acquire()
        except TimeoutError:
            raise CheckThreadsBusy(
                f"no check thread came free within {self._wait_s:g}s"
            ) from None
        finally:
            self._waiters -= 1


class SharedPeerChecks:
    """The shared server's checks of each connection (``PeerChecks`` of
    ``_shared_hello``): checks 2 and 3 of :class:`AccessChecks`, on the
    process the kernel says connected, read on :class:`CheckThreads`.
    """

    def __init__(
        self, access: AccessChecks, threads: CheckThreads | None = None
    ) -> None:
        self._access = access
        self._threads = threads or CheckThreads()

    @property
    def wait_s(self) -> float:
        """How long one check may wait for a check thread: less than the
        hello timeout the server gives each check.
        """
        return self._threads.wait_s

    async def before_hello(self, peer: HelloPeer) -> NotAllowedReason | None:
        return await self._threads.run(
            lambda: _check_connected(
                peer, self._access.before_hello, "started_by_a_session"
            )
        )

    async def for_intent(
        self, peer: HelloPeer, intent: HelloIntent
    ) -> NotAllowedReason | None:
        return await self._threads.run(
            lambda: _check_connected(
                peer, lambda pid: self._access.for_intent(pid, intent), "not_vibe_cli"
            )
        )


def _check_connected(
    connection: HelloPeer,
    check: Callable[[int], NotAllowedReason | None],
    refused: NotAllowedReason,
) -> NotAllowedReason | None:
    """``check`` of the process that connected (to the socket, or to the named
    pipe); ``refused`` when the OS cannot tell which it is, or when it exits
    before ``check`` ends.
    """
    if connection.sock is not None:
        opened = connected_peer(connection.sock)
    elif connection.connected is not None:
        opened = connection.connected()
    else:
        return refused
    with opened as peer:
        if peer is None:
            # On macOS, what a client that hung up already leaves: its socket
            # keeps its user, not its pid. Nobody reads the answer then.
            logger.warning(
                "A peer fails the shared app server's %s check: the server "
                "cannot tell who connected (it may have hung up already)",
                refused,
            )
            return refused
        reason = check(peer.pid)
        if not peer.is_same():
            # A refusal of the check is logged already.
            if reason is None:
                logger.warning(
                    "Pid %s fails the shared app server's %s check: it exited "
                    "while it was checked",
                    peer.pid,
                    refused,
                )
            return refused
        return reason


def _test_cli(build: str, path: str | None) -> str | None:
    """The test knob's program, in a source checkout only: a release never
    takes another program for its CLI.
    """
    if not path:
        return None
    if not is_source_checkout_build(build):
        logger.warning("%s is ignored outside a source checkout", TEST_CLI_ENV)
        return None
    return path


def is_source_checkout_build(build: str) -> bool:
    """Whether ``build`` names a source checkout's build, not a release's
    (``vibe.core.build_id``).
    """
    return "+dev." in build


def this_builds_cli() -> Path | None:
    """The ``vibe-rs`` the ``vibe`` launcher of this install execs."""
    from vibe.cli.launcher import installed_rust_cli_binary

    return installed_rust_cli_binary()


__all__ = [
    "CHECK_THREADS",
    "CHECK_WAITERS",
    "CHECK_WAIT_S",
    "AccessChecks",
    "CheckThreads",
    "CheckThreadsBusy",
    "SharedPeerChecks",
    "check_wait_s",
    "is_source_checkout_build",
    "this_builds_cli",
]
