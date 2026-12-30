"""The shared app server's access checks against real processes and
connections, the threads they read the OS on, and the variables it keeps from
the processes it starts.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import contextlib
import functools
import logging
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

from tests.app_server._programs import copy_of_sleep
from tests.app_server._shared_servers import this_program
from vibe.app_server import _shared_access
from vibe.app_server._peer_process import ConnectedPeer, FileId
from vibe.app_server._shared_access import (
    AccessChecks,
    CheckThreads,
    CheckThreadsBusy,
    SharedPeerChecks,
)
from vibe.app_server._shared_hello import HelloIntent, HelloPeer
from vibe.app_server._shared_server import remove_private_variables

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX peer checks"),
    pytest.mark.usefixtures("host_platform"),
]


@pytest.fixture
def binaries(tmp_path: Path) -> Path:
    """``vibe-rs`` of this build, ``other/vibe-rs`` of another, and
    ``not-vibe``: copies of one program, so only the file tells them apart.
    """
    for name in ("vibe-rs", "other/vibe-rs", "not-vibe"):
        copy_of_sleep(tmp_path / name)
    return tmp_path


@pytest.fixture
def run() -> Iterator[list[subprocess.Popen[bytes]]]:
    started: list[subprocess.Popen[bytes]] = []
    try:
        yield started
    finally:
        for process in started:
            process.kill()
            process.wait()


def _start(run: list[subprocess.Popen[bytes]], binary: Path) -> int:
    process = subprocess.Popen([str(binary), "60"])
    run.append(process)
    return process.pid


def _unrelated_pid() -> int:
    """The pid of a process that has exited: no peer descends from it."""
    process = subprocess.Popen(["/bin/sleep", "0"])
    process.wait()
    return process.pid


def test_a_process_the_server_started_is_refused(
    binaries: Path, run: list[subprocess.Popen[bytes]]
) -> None:
    # This test process stands for the server; its child for a command.
    checks = AccessChecks(server_pid=os.getpid(), cli=FileId.of(binaries / "vibe-rs"))
    command = _start(run, binaries / "vibe-rs")

    assert checks.before_hello(command) == "started_by_a_session"
    assert checks.before_hello(os.getpid()) == "started_by_a_session"


def test_a_refusal_logs_which_check_refused(
    binaries: Path, run: list[subprocess.Popen[bytes]], caplog: pytest.LogCaptureFixture
) -> None:
    checks = AccessChecks(server_pid=os.getpid(), cli=FileId.of(binaries / "vibe-rs"))
    command = _start(run, binaries / "vibe-rs")

    with caplog.at_level(logging.WARNING, logger="vibe"):
        assert checks.before_hello(command) == "started_by_a_session"

    [refusal] = [r for r in caplog.records if f"Pid {command} " in r.getMessage()]
    assert refusal.getMessage() == (
        f"Pid {command} fails the shared app server's started_by_a_session "
        "check: it descends from the server"
    )


_SERVER = 100
_PEER = 200
_LEADER = 300


@pytest.mark.parametrize(
    ("server_cgroup", "peer_cgroup", "descends", "sessions", "why"),
    [
        ("/u/vibe-app-server-100", None, {}, {}, "its cgroup cannot be read"),
        (
            "/u/vibe-app-server-100",
            "/u/vibe-app-server-100/x",
            {},
            {},
            "it is in the server's cgroup",
        ),
        (None, None, {_PEER: None}, {}, "its parent chain cannot be read"),
        (None, None, {_PEER: True}, {}, "it descends from the server"),
        (None, None, {}, {_PEER: None}, "its session cannot be read"),
        (None, None, {}, {_PEER: 0}, "its session began in another PID namespace"),
        (None, None, {}, {_PEER: _SERVER}, "it is in the server's session"),
        (
            None,
            None,
            {},
            {_PEER: _LEADER, _LEADER: None},
            f"the first process of its session, {_LEADER}, has exited, as one a "
            "command starts in a session of its own does",
        ),
        (
            None,
            None,
            {_LEADER: None},
            {_PEER: _LEADER, _LEADER: _LEADER},
            f"the parent chain of its session's first process, {_LEADER}, cannot be read",
        ),
        (
            None,
            None,
            {_LEADER: True},
            {_PEER: _LEADER, _LEADER: _LEADER},
            f"its session was made by {_LEADER}, a process of the server",
        ),
        (None, None, {}, {_PEER: _LEADER, _LEADER: _LEADER}, None),
        (None, None, {}, {_PEER: _PEER}, None),
    ],
)
def test_each_posix_refusal_logs_its_own_cause_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    server_cgroup: str | None,
    peer_cgroup: str | None,
    descends: dict[int, bool | None],
    sessions: dict[int, int | None],
    why: str | None,
) -> None:
    monkeypatch.setattr(_shared_access, "cgroup", lambda pid: peer_cgroup)
    monkeypatch.setattr(
        _shared_access, "is_descendant", lambda pid, ancestor: descends.get(pid, False)
    )
    monkeypatch.setattr(_shared_access, "session_id", lambda pid: sessions.get(pid))
    checks = AccessChecks(
        server_pid=_SERVER, cli=None, cgroup=server_cgroup, windows=False
    )

    with caplog.at_level(logging.WARNING, logger="vibe"):
        reason = checks.before_hello(_PEER)

    if why is None:
        assert reason is None
        assert caplog.records == []
        return
    assert reason == "started_by_a_session"
    [refusal] = caplog.records
    assert refusal.getMessage() == (
        f"Pid {_PEER} fails the shared app server's started_by_a_session check: {why}"
    )


@pytest.mark.parametrize(
    ("job", "in_job", "why"),
    [
        (None, False, "the server has no job to tell its processes by"),
        (7, None, "its job cannot be read"),
        (7, True, "it is in the server's job"),
        (7, False, None),
    ],
)
def test_each_windows_refusal_logs_its_own_cause_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    job: int | None,
    in_job: bool | None,
    why: str | None,
) -> None:
    monkeypatch.setattr(_shared_access, "windows_in_job", lambda pid, job: in_job)
    checks = AccessChecks(server_pid=_SERVER, cli=None, windows=True, job=job)

    with caplog.at_level(logging.WARNING, logger="vibe"):
        reason = checks.before_hello(_PEER)

    if why is None:
        assert reason is None
        assert caplog.records == []
        return
    assert reason == "started_by_a_session"
    [refusal] = caplog.records
    assert refusal.getMessage() == (
        f"Pid {_PEER} fails the shared app server's started_by_a_session check: {why}"
    )


_THIS_CLI = FileId(1, 1)
_OTHER_CLI = FileId(1, 2)


@pytest.mark.parametrize(
    ("intent", "peer_cli", "path", "why"),
    [
        ("connect", None, None, "its executable cannot be read"),
        ("connect", _THIS_CLI, None, None),
        ("connect", _OTHER_CLI, "/x/vibe-rs", "it does not run this build's vibe-rs"),
        ("status", _OTHER_CLI, None, "the path of its executable cannot be read"),
        ("status", _OTHER_CLI, "/x/not-vibe", "it does not run a vibe-rs"),
        ("stop", _OTHER_CLI, "/x/vibe-rs", None),
    ],
)
def test_each_executable_refusal_logs_its_own_cause_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    intent: HelloIntent,
    peer_cli: FileId | None,
    path: str | None,
    why: str | None,
) -> None:
    monkeypatch.setattr(_shared_access, "executable_id", lambda pid: peer_cli)
    monkeypatch.setattr(
        _shared_access, "executable", lambda pid: None if path is None else Path(path)
    )
    checks = AccessChecks(server_pid=_SERVER, cli=_THIS_CLI, windows=False)

    with caplog.at_level(logging.WARNING, logger="vibe"):
        reason = checks.for_intent(_PEER, intent)

    if why is None:
        assert reason is None
        assert caplog.records == []
        return
    assert reason == "not_vibe_cli"
    [refusal] = caplog.records
    assert refusal.getMessage() == (
        f"Pid {_PEER} fails the shared app server's not_vibe_cli check: {why}"
    )


def _connected(peer: ConnectedPeer | None) -> HelloPeer:
    """A peer whose connection names ``peer``, as a named pipe's does."""
    return HelloPeer(pid=None, connected=lambda: contextlib.nullcontext(peer))


@pytest.mark.parametrize(
    ("peer", "descends", "reason", "logged"),
    [
        (
            None,
            False,
            "started_by_a_session",
            "A peer fails the shared app server's started_by_a_session check: the "
            "server cannot tell who connected (it may have hung up already)",
        ),
        (
            ConnectedPeer(_PEER, lambda: False),
            False,
            "started_by_a_session",
            f"Pid {_PEER} fails the shared app server's started_by_a_session check: "
            "it exited while it was checked",
        ),
        # The check logged its own cause: the exit adds no second line.
        (
            ConnectedPeer(_PEER, lambda: False),
            True,
            "started_by_a_session",
            f"Pid {_PEER} fails the shared app server's started_by_a_session check: "
            "it descends from the server",
        ),
        (
            ConnectedPeer(_PEER, lambda: True),
            True,
            "started_by_a_session",
            f"Pid {_PEER} fails the shared app server's started_by_a_session check: "
            "it descends from the server",
        ),
        (ConnectedPeer(_PEER, lambda: True), False, None, None),
    ],
    ids=["cannot tell who", "exited", "refused then exited", "refused", "passes"],
)
@pytest.mark.asyncio
async def test_each_connection_refusal_logs_its_own_cause_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    peer: ConnectedPeer | None,
    descends: bool,
    reason: str | None,
    logged: str | None,
) -> None:
    monkeypatch.setattr(_shared_access, "is_descendant", lambda pid, ancestor: descends)
    monkeypatch.setattr(_shared_access, "session_id", lambda pid: pid)
    checks = SharedPeerChecks(AccessChecks(server_pid=_SERVER, cli=None, windows=False))

    with caplog.at_level(logging.WARNING, logger="vibe"):
        assert await checks.before_hello(_connected(peer)) == reason

    assert [record.getMessage() for record in caplog.records] == (
        [] if logged is None else [logged]
    )


def test_a_process_the_server_did_not_start_passes(
    binaries: Path, run: list[subprocess.Popen[bytes]]
) -> None:
    checks = AccessChecks(
        server_pid=_unrelated_pid(), cli=FileId.of(binaries / "vibe-rs")
    )

    assert checks.before_hello(_start(run, binaries / "vibe-rs")) is None


def test_connect_takes_this_builds_cli_only(
    binaries: Path, run: list[subprocess.Popen[bytes]]
) -> None:
    checks = AccessChecks(
        server_pid=_unrelated_pid(), cli=FileId.of(binaries / "vibe-rs")
    )
    this_build = _start(run, binaries / "vibe-rs")
    other_build = _start(run, binaries / "other" / "vibe-rs")
    not_vibe = _start(run, binaries / "not-vibe")

    assert checks.for_intent(this_build, "connect") is None
    assert checks.for_intent(other_build, "connect") == "not_vibe_cli"
    assert checks.for_intent(not_vibe, "connect") == "not_vibe_cli"


@pytest.mark.parametrize("intent", ["status", "stop"])
def test_status_and_stop_take_a_cli_of_any_build(
    binaries: Path, run: list[subprocess.Popen[bytes]], intent: HelloIntent
) -> None:
    checks = AccessChecks(
        server_pid=_unrelated_pid(), cli=FileId.of(binaries / "vibe-rs")
    )
    this_build = _start(run, binaries / "vibe-rs")
    other_build = _start(run, binaries / "other" / "vibe-rs")
    not_vibe = _start(run, binaries / "not-vibe")

    assert checks.for_intent(this_build, intent) is None
    assert checks.for_intent(other_build, intent) is None
    assert checks.for_intent(not_vibe, intent) == "not_vibe_cli"


def test_an_install_without_a_cli_refuses_every_connect(
    binaries: Path, run: list[subprocess.Popen[bytes]]
) -> None:
    checks = AccessChecks(server_pid=_unrelated_pid(), cli=None)

    assert checks.for_intent(_start(run, binaries / "vibe-rs"), "connect") == (
        "not_vibe_cli"
    )


def test_this_servers_checks_take_the_test_cli(binaries: Path) -> None:
    checks = AccessChecks.for_this_server(
        build="3.2.0+dev.0123456789ab",
        test_cli=str(binaries / "vibe-rs"),
        cgroup="/user.slice/vibe-app-server-1",
    )

    assert checks.server_pid == os.getpid()
    assert checks.cli == FileId.of(binaries / "vibe-rs")
    assert checks.cgroup == "/user.slice/vibe-app-server-1"


def test_a_release_ignores_the_test_cli(
    binaries: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_shared_access, "this_builds_cli", lambda: None)

    checks = AccessChecks.for_this_server(
        build="3.2.0+r.0123456789ab", test_cli=str(binaries / "vibe-rs"), cgroup=None
    )

    assert checks.cli is None


@pytest.fixture
def escaped(tmp_path: Path) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """A command in a session of its own, as the server starts one, and a
    process it left behind with a double fork: no longer its descendant,
    still in its session.
    """
    pid_file = tmp_path / "escaped.pid"
    command = subprocess.Popen(
        ["/bin/sh", "-c", f"(sleep 60 & echo $! > {pid_file}); sleep 60"],
        start_new_session=True,
    )
    escaped_pid = 0
    try:
        for _ in range(100):
            text = pid_file.read_text() if pid_file.exists() else ""
            if text.endswith("\n"):
                escaped_pid = int(text)
                break
            time.sleep(0.05)
        assert escaped_pid
        yield command, escaped_pid
    finally:
        command.kill()
        command.wait()
        if escaped_pid:
            with contextlib.suppress(ProcessLookupError):
                os.kill(escaped_pid, signal.SIGKILL)


def test_a_process_left_in_the_servers_session_is_refused(
    escaped: tuple[subprocess.Popen[bytes], int],
) -> None:
    """The shared server leads a session, which what it starts stays in."""
    command, escaped_pid = escaped
    checks = AccessChecks(server_pid=command.pid, cli=None)

    assert checks.before_hello(escaped_pid) == "started_by_a_session"


def test_a_process_left_in_a_commands_session_is_refused(
    escaped: tuple[subprocess.Popen[bytes], int],
) -> None:
    """This test process stands for the server, the command for one it
    started in a session of its own.
    """
    command, escaped_pid = escaped
    checks = AccessChecks(server_pid=os.getpid(), cli=None)
    elsewhere = AccessChecks(server_pid=_unrelated_pid(), cli=None)

    # In a session the command still runs in.
    assert checks.before_hello(escaped_pid) == "started_by_a_session"
    command.kill()
    command.wait()
    # In a session whose first process exited, whichever server asks.
    assert checks.before_hello(escaped_pid) == "started_by_a_session"
    assert elsewhere.before_hello(escaped_pid) == "started_by_a_session"


def test_a_peer_whose_session_is_not_visible_is_refused(
    binaries: Path, run: list[subprocess.Popen[bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux reads 0 for a session begun in another PID namespace."""
    peer = _start(run, binaries / "vibe-rs")
    checks = AccessChecks(server_pid=_unrelated_pid(), cli=None)
    monkeypatch.setattr(_shared_access, "session_id", lambda _pid: 0)

    assert checks.before_hello(peer) == "started_by_a_session"


def test_a_peer_in_the_servers_cgroup_is_refused(
    binaries: Path, run: list[subprocess.Popen[bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even one that left the parent chain, as a double fork does."""
    peer = _start(run, binaries / "vibe-rs")
    cgroups = {peer: "/app.scope/vibe-app-server-7/tool"}
    monkeypatch.setattr(_shared_access, "cgroup", cgroups.get)
    checks = AccessChecks(
        server_pid=_unrelated_pid(),
        cli=FileId.of(binaries / "vibe-rs"),
        cgroup="/app.scope/vibe-app-server-7",
    )

    assert checks.before_hello(peer) == "started_by_a_session"
    cgroups[peer] = "/app.scope"
    assert checks.before_hello(peer) is None


def test_the_servers_private_variables_leave_its_environment() -> None:
    environ = {
        "VIBE_APP_SERVER_BIN": "/x/vibe-app-server",
        "VIBE_APP_SERVER_BUILD": "3.2.0+r.1",
        "VIBE_SHARED_APP_SERVER_SELF_CHECK_MS": "200",
        "vibe_shared_app_server_test_cli": "/x/python",
        "VIBE_HOME": "/home/ada/.vibe",
        "VIBE_LOG_LEVEL": "DEBUG",
        "PATH": "/usr/bin",
    }

    removed = remove_private_variables(environ)

    assert sorted(removed) == [
        "VIBE_APP_SERVER_BIN",
        "VIBE_APP_SERVER_BUILD",
        "VIBE_SHARED_APP_SERVER_SELF_CHECK_MS",
        "vibe_shared_app_server_test_cli",
    ]
    assert environ == {
        "VIBE_HOME": "/home/ada/.vibe",
        "VIBE_LOG_LEVEL": "DEBUG",
        "PATH": "/usr/bin",
    }


@pytest.mark.asyncio
async def test_the_checks_ask_about_the_process_that_connected() -> None:
    """Not about the pid the hello carries, which is for logs."""
    cli = FileId.of(this_program())
    first, second = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with first, second:
        # This test process connected.
        peer = HelloPeer(pid=None, sock=first)
        as_its_server = SharedPeerChecks(AccessChecks(server_pid=os.getpid(), cli=cli))
        elsewhere = SharedPeerChecks(AccessChecks(server_pid=_unrelated_pid(), cli=cli))

        assert await as_its_server.before_hello(peer) == "started_by_a_session"
        assert await elsewhere.before_hello(peer) is None
        assert await elsewhere.for_intent(peer, "connect") is None


@pytest.mark.asyncio
async def test_a_peer_the_os_cannot_tell_about_is_refused() -> None:
    checks = SharedPeerChecks(
        AccessChecks(server_pid=_unrelated_pid(), cli=FileId.of(this_program()))
    )
    peer = HelloPeer(pid=os.getpid(), sock=None)

    assert await checks.before_hello(peer) == "started_by_a_session"
    assert await checks.for_intent(peer, "status") == "not_vibe_cli"


@pytest.mark.asyncio
async def test_a_peer_that_exits_while_checked_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its pid may name another process by the time the check read it."""

    @contextlib.contextmanager
    def gone_once_checked(_sock: socket.socket) -> Iterator[ConnectedPeer]:
        yield ConnectedPeer(os.getpid(), lambda: False)

    monkeypatch.setattr(_shared_access, "connected_peer", gone_once_checked)
    checks = SharedPeerChecks(
        AccessChecks(server_pid=_unrelated_pid(), cli=FileId.of(this_program()))
    )
    first, second = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with first, second:
        peer = HelloPeer(pid=None, sock=first)

        assert await checks.before_hello(peer) == "started_by_a_session"
        assert await checks.for_intent(peer, "connect") == "not_vibe_cli"


@pytest.mark.asyncio
async def test_a_burst_of_checks_waits_for_threads_in_turn() -> None:
    """More checks at once than threads, as when several CLIs start together:
    each waits for a thread rather than being refused, and no more than the
    limit read at once.
    """
    threads = CheckThreads(limit=2)
    lock = threading.Lock()
    reading = 0
    most = 0

    def read(n: int) -> int:
        nonlocal reading, most
        with lock:
            reading += 1
            most = max(most, reading)
        time.sleep(0.05)
        with lock:
            reading -= 1
        return n

    answers = await asyncio.wait_for(
        asyncio.gather(*(threads.run(functools.partial(read, n)) for n in range(8))), 10
    )

    assert answers == list(range(8))
    assert most == 2


@pytest.mark.asyncio
async def test_hung_checks_hold_their_own_threads_only() -> None:
    """Beyond the limit, a check waits for a thread for a bounded time, then
    is refused as busy; the default executor, which the server's other work
    uses, stays free.
    """
    threads = CheckThreads(limit=2, wait_s=0.1)
    release = threading.Event()
    held: list[threading.Thread] = []

    def hang() -> bool:
        held.append(threading.current_thread())
        return release.wait()

    hung = [asyncio.create_task(threads.run(hang)) for _ in range(2)]
    await asyncio.sleep(0.05)
    try:
        with pytest.raises(CheckThreadsBusy, match="no check thread came free"):
            await asyncio.wait_for(threads.run(lambda: None), 5)
        other = await asyncio.wait_for(asyncio.to_thread(lambda: "other"), 5)
        assert other == "other"
        # Two threads of this instance, neither of the default executor.
        assert len({thread.ident for thread in held}) == 2
        assert all(thread.name == "shared-peer-check" for thread in held)
    finally:
        release.set()

    assert await asyncio.wait_for(asyncio.gather(*hung), 5) == [True, True]
    assert await asyncio.wait_for(threads.run(lambda: 7), 5) == 7


@pytest.mark.asyncio
async def test_a_check_behind_too_many_waiters_is_refused_at_once() -> None:
    threads = CheckThreads(limit=1, waiters=1)
    release = threading.Event()
    hung = asyncio.create_task(threads.run(release.wait))
    await asyncio.sleep(0.05)
    waiting = asyncio.create_task(threads.run(lambda: "waited"))
    await asyncio.sleep(0.05)
    try:
        started = time.monotonic()
        with pytest.raises(CheckThreadsBusy, match="1 checks already wait"):
            await threads.run(lambda: None)
        assert time.monotonic() - started < 1
        assert not waiting.done()
    finally:
        release.set()

    assert await asyncio.wait_for(hung, 5) is True
    assert await asyncio.wait_for(waiting, 5) == "waited"


@pytest.mark.asyncio
async def test_a_waiter_cancelled_while_waiting_frees_its_place() -> None:
    """A peer whose hello timeout ends while it waits leaves the queue: the
    next one takes its place, and the thread goes to it once free.
    """
    threads = CheckThreads(limit=1, waiters=1)
    release = threading.Event()
    hung = asyncio.create_task(threads.run(release.wait))
    await asyncio.sleep(0.05)
    cancelled = asyncio.create_task(threads.run(lambda: "never"))
    await asyncio.sleep(0.05)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled

    waiting = asyncio.create_task(threads.run(lambda: "waited"))
    await asyncio.sleep(0.05)
    assert not waiting.done()  # Queued, not refused as one waiter too many.
    release.set()

    assert await asyncio.wait_for(hung, 5) is True
    assert await asyncio.wait_for(waiting, 5) == "waited"


@pytest.mark.asyncio
async def test_a_waiter_cancelled_as_the_thread_is_handed_to_it_passes_it_on() -> None:
    """The thread is handed to the first waiter, which is cancelled before
    it runs: the thread goes to the next waiter rather than being lost.
    """
    threads = CheckThreads(limit=1)
    loop = asyncio.get_running_loop()
    release = threading.Event()
    first: asyncio.Task[str]

    def hold_the_loop_then_cancel() -> None:
        # The held read ends meanwhile and queues the hand-over of its
        # thread, which runs before the cancel queued after this sleep.
        time.sleep(0.2)
        loop.call_soon(first.cancel)

    def held() -> str:
        release.wait()
        loop.call_soon_threadsafe(hold_the_loop_then_cancel)
        return "held"

    holding = asyncio.create_task(threads.run(held))
    await asyncio.sleep(0.05)
    first = asyncio.create_task(threads.run(lambda: "first"))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(threads.run(lambda: "second"))
    await asyncio.sleep(0.05)
    release.set()

    assert await asyncio.wait_for(holding, 5) == "held"
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await asyncio.wait_for(second, 5) == "second"
    assert await asyncio.wait_for(threads.run(lambda: 7), 5) == 7


@pytest.mark.asyncio
async def test_a_check_given_up_on_keeps_its_thread_until_its_read_ends() -> None:
    threads = CheckThreads(limit=1, wait_s=0.05)
    release = threading.Event()

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(threads.run(release.wait), 0.05)
    with pytest.raises(CheckThreadsBusy):
        await threads.run(lambda: None)
    release.set()

    assert await asyncio.wait_for(threads.run(lambda: 7), 5) == 7


@pytest.mark.asyncio
async def test_a_check_that_raises_raises_where_it_is_awaited() -> None:
    threads = CheckThreads(limit=1)

    def broken() -> None:
        raise OSError("unreadable")

    with pytest.raises(OSError, match="unreadable"):
        await threads.run(broken)
    assert await threads.run(lambda: 7) == 7
