"""The shared app server's named pipe, on native Windows: the access rules as
Windows reports them, the election, serving over the pipe, and one real
detached server. Windows CI runs this file (``vibe-windows-shell-tests.sh``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import contextlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Any, cast

import pytest

from tests.app_server._shared_servers import (
    IN_PROCESS_BUILD,
    READY_TIMEOUT_S,
    EchoHost,
    SharedServers,
    hello_line,
    no_sessions,
)
from vibe.app_server import _shared_pipe, _win_security
from vibe.app_server._peer_process import FileId, executable, executable_id
from vibe.app_server._run_dir import RunDirRejected, SharedEndpoint, mount_namespace
from vibe.app_server._shared_access import AccessChecks, SharedPeerChecks
from vibe.app_server._shared_pipe import (
    ALLOW_ELEVATED_ENV,
    PipeClient,
    PipeListener,
    PipeServerSetup,
    PublishedPipe,
    check_owner_only_dir,
    check_shared_parent_dir,
    close_instance,
    create_instance,
    listen_and_publish,
    new_pipe_name,
    prepare_owner_only_dir,
    published_path,
    read_published,
    refuse_another_users_windows_home,
)
from vibe.app_server._shared_server import (
    EXIT_LOST_ELECTION,
    SharedServerRefused,
    lock_file_is_ours,
    prune_stderr_logs,
    take_lifetime_lock,
)
from vibe.app_server._shared_serving import SharedListenerServer
from vibe.app_server._turns_in_flight_peers import APP_SERVERS, _register, _unregister
from vibe.app_server._win_security import (
    ADMINISTRATORS_SID,
    NETWORK_SID,
    OWNER_RIGHTS_SID,
    SYSTEM_SID,
    assign_to_job,
    close_handle,
    create_directory,
    current_logon_session,
    current_user_sid,
    directory_state,
    kernel_object_security,
    new_job,
    own_job,
    owner_only_problem,
    pid_is_running,
    pipe_sddl,
    token_is_elevated,
)
from vibe.core.build_id import current_build_id
from vibe.core.utils._windows_file_security import security_info

_SE_FILE_OBJECT = 1

pytestmark = [
    pytest.mark.skipif(sys.platform != "win32", reason="Windows named pipe"),
    pytest.mark.timeout(180),
]

_ALLOW, _DENY = 0, 1
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_NO_WINDOW = 0x08000000
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"clientInfo": {"name": "test", "version": "0"}, "capabilities": {}},
}


@pytest.fixture(scope="module")
def user_sid() -> str:
    return current_user_sid()


def test_the_pipe_is_open_only_to_the_user_and_system_and_closed_to_the_network(
    user_sid: str,
) -> None:
    handle = create_instance(new_pipe_name(user_sid, "k"), user_sid, first=True)
    try:
        security = kernel_object_security(handle)
    finally:
        close_instance(handle)

    assert security.owner == user_sid
    assert security.dacl is not None
    assert [(ace.ace_type, ace.sid) for ace in security.dacl] == [
        (_DENY, NETWORK_SID),
        (_ALLOW, user_sid),
        (_ALLOW, SYSTEM_SID),
    ]


def test_the_token_and_job_queries_answer() -> None:
    """The sizes Windows checks: a wrong one fails with ERROR_BAD_LENGTH."""
    assert isinstance(token_is_elevated(), bool)
    session = current_logon_session()
    assert re.fullmatch("[0-9a-f]{16}", session)
    assert session != "0" * 16
    assert mount_namespace() == session
    job = own_job()
    if job is not None and job.process_ids:
        assert os.getpid() in job.process_ids
        assert job.process_count >= len(job.process_ids)


def test_a_first_instance_fails_when_the_name_exists(user_sid: str) -> None:
    name = new_pipe_name(user_sid, "k")
    first = create_instance(name, user_sid, first=True)
    try:
        with pytest.raises(PermissionError):
            create_instance(name, user_sid, first=True)
        close_instance(create_instance(name, user_sid, first=False))
    finally:
        close_instance(first)


def test_a_directory_is_created_owner_only_and_what_it_holds_inherits_it(
    tmp_path: Path, user_sid: str
) -> None:
    run_dir = prepare_owner_only_dir(tmp_path / "run", user_sid)
    (run_dir / "k.lock").write_bytes(b"")

    state = directory_state(os.fspath(run_dir))
    held = directory_state(os.fspath(run_dir / "k.lock")).security

    assert state.is_directory
    assert not state.is_reparse_point
    assert state.security.owner == user_sid
    assert owner_only_problem(state.security, user_sid) is None
    assert held.dacl is not None
    assert {ace.sid for ace in held.dacl} == {user_sid, SYSTEM_SID}
    # Kept as it is the next time.
    prepare_owner_only_dir(run_dir, user_sid)


def test_a_directory_open_to_others_is_refused_never_fixed(
    tmp_path: Path, user_sid: str
) -> None:
    wide = tmp_path / "run"
    everyone_reads = f"O:{user_sid}D:P(A;OICI;FA;;;{user_sid})(A;OICI;FR;;;WD)"
    create_directory(os.fspath(wide), everyone_reads)

    with pytest.raises(RunDirRejected, match="lets S-1-1-0 in"):
        prepare_owner_only_dir(wide, user_sid)
    security = directory_state(os.fspath(wide)).security
    assert security.dacl is not None
    assert "S-1-1-0" in {ace.sid for ace in security.dacl}


def test_a_junction_is_refused(tmp_path: Path, user_sid: str) -> None:
    import _winapi  # pyright: ignore[reportMissingModuleSource]

    target = prepare_owner_only_dir(tmp_path / "target", user_sid)
    junction = tmp_path / "run"
    cast(Any, _winapi).CreateJunction(os.fspath(target), os.fspath(junction))

    with pytest.raises(RunDirRejected, match="link or a junction"):
        prepare_owner_only_dir(junction, user_sid)


def test_a_publication_parent_made_in_the_users_home_passes(
    tmp_path: Path, user_sid: str
) -> None:
    # As the server makes it: the user as owner, the DACL the home passes on.
    home = prepare_owner_only_dir(tmp_path / "home", user_sid)
    create_directory(os.fspath(home / "active"), f"O:{user_sid}")

    check_shared_parent_dir(home / "active", user_sid)
    assert directory_state(os.fspath(home / "active")).security.owner == user_sid


def test_a_publication_parent_under_a_folder_python_made_owner_only_passes(
    tmp_path: Path, user_sid: str
) -> None:
    # VIBE-7278: the DACL CPython 3.12+ gives what mkdtemp or mkdir(0o700)
    # makes. The home inherits OWNER RIGHTS, which grants only the owner.
    home = tmp_path / "home"
    create_directory(
        os.fspath(home),
        f"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;{ADMINISTRATORS_SID})(A;OICI;FA;;;OW)",
    )
    create_directory(os.fspath(home / "active"), f"O:{user_sid}")

    security = directory_state(os.fspath(home / "active")).security
    assert OWNER_RIGHTS_SID in {ace.sid for ace in security.dacl or ()}
    check_shared_parent_dir(home / "active", user_sid)


def test_a_publication_parent_with_profile_permissions_passes(
    tmp_path: Path, user_sid: str
) -> None:
    active = tmp_path / "active"
    profile = (
        f"O:{user_sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;S-1-5-32-544)"
        f"(A;OICI;FA;;;{user_sid})"
        "(A;OICIIO;GA;;;CO)"
    )
    create_directory(os.fspath(active), profile)

    check_shared_parent_dir(active, user_sid)


def test_a_publication_parent_where_others_may_delete_is_refused(
    tmp_path: Path, user_sid: str
) -> None:
    active = tmp_path / "active"
    users_delete_children = f"O:{user_sid}D:P(A;OICI;FA;;;{user_sid})(A;;0x40;;;BU)"
    create_directory(os.fspath(active), users_delete_children)

    with pytest.raises(RunDirRejected, match="lets S-1-5-32-545 write"):
        check_shared_parent_dir(active, user_sid)


def test_a_server_refuses_a_publication_parent_that_is_a_junction(
    tmp_path: Path, user_sid: str
) -> None:
    import _winapi  # pyright: ignore[reportMissingModuleSource]

    home = prepare_owner_only_dir(tmp_path / "home", user_sid)
    elsewhere = prepare_owner_only_dir(tmp_path / "elsewhere", user_sid)
    cast(Any, _winapi).CreateJunction(os.fspath(elsewhere), os.fspath(home / "active"))
    endpoint = SharedEndpoint(prepare_owner_only_dir(home / "run", user_sid), "k")
    lock_fd = take_lifetime_lock(endpoint.lock, wait_s=0)
    try:
        with pytest.raises(
            SharedServerRefused, match="Published name directory refused.*junction"
        ):
            listen_and_publish(endpoint, IN_PROCESS_BUILD, lock_fd, user_sid, home)
    finally:
        os.close(lock_fd)
    assert not (elsewhere / "shared-app-server").exists()


def test_a_shared_server_takes_the_active_directory_any_app_server_made_first(
    tmp_path: Path, user_sid: str
) -> None:
    # A multiplexed app server may register first, an elevated one too, where
    # a plain mkdir would give `active` to Administrators.
    home = prepare_owner_only_dir(tmp_path / "home", user_sid)
    registry = home / APP_SERVERS
    registration = _register(registry, "private", 1, "token", os.getpid())
    try:
        active = home / "active"
        assert directory_state(os.fspath(active)).security.owner == user_sid
        endpoint = SharedEndpoint(prepare_owner_only_dir(home / "run", user_sid), "k")
        lock_fd = take_lifetime_lock(endpoint.lock, wait_s=0)
        try:
            setup = listen_and_publish(
                endpoint, IN_PROCESS_BUILD, lock_fd, user_sid, home
            )
        except BaseException:
            os.close(lock_fd)
            raise
        if setup.first_instance is not None:
            close_instance(setup.first_instance)
        setup.release_lock()
    finally:
        _unregister(registry, "private", registration)


def test_only_the_user_and_system_may_open_a_registration(
    tmp_path: Path, user_sid: str
) -> None:
    import msvcrt

    registry = tmp_path / APP_SERVERS
    registration = _register(registry, "server", 1, "token", os.getpid())
    try:
        with (registry / "server.json").open("rb") as opened:
            handle = msvcrt.get_osfhandle(opened.fileno())  # pyright: ignore[reportAttributeAccessIssue]
            info = security_info(handle, _SE_FILE_OBJECT)
            assert json.loads(opened.read())["token"] == "token"
        assert owner_only_problem(info, user_sid) is None
    finally:
        _unregister(registry, "server", registration)


def test_a_server_refuses_an_active_directory_administrators_own_and_says_why(
    tmp_path: Path, user_sid: str
) -> None:
    home = prepare_owner_only_dir(tmp_path / "home", user_sid)
    try:
        # What a plain mkdir from an elevated token makes.
        create_directory(os.fspath(home / "active"), f"O:{ADMINISTRATORS_SID}")
    except OSError as e:
        pytest.skip(f"this runner may not give a folder to Administrators: {e}")
    endpoint = SharedEndpoint(prepare_owner_only_dir(home / "run", user_sid), "k")
    lock_fd = take_lifetime_lock(endpoint.lock, wait_s=0)
    try:
        with pytest.raises(
            SharedServerRefused,
            match=(
                rf"active belongs to Administrators \({ADMINISTRATORS_SID}\), as "
                "when an elevated Vibe made it: close every Vibe, then delete"
            ),
        ):
            listen_and_publish(endpoint, IN_PROCESS_BUILD, lock_fd, user_sid, home)
    finally:
        os.close(lock_fd)


def test_the_users_own_vibe_home_passes(tmp_path: Path, user_sid: str) -> None:
    home = prepare_owner_only_dir(tmp_path / "home", user_sid)

    refuse_another_users_windows_home(home)


def test_a_second_server_loses_the_election_and_cannot_replace_the_lock(
    tmp_path: Path,
) -> None:
    lock = tmp_path / "k.lock"
    held = take_lifetime_lock(lock, wait_s=0)
    try:
        with pytest.raises(SharedServerRefused) as lost:
            take_lifetime_lock(lock, wait_s=0.2)
        assert lost.value.exit_code == EXIT_LOST_ELECTION
        # Windows keeps a file another handle holds open in place.
        with pytest.raises(PermissionError):
            lock.unlink()
        assert lock_file_is_ours(lock, held)
    finally:
        os.close(held)
    os.close(take_lifetime_lock(lock, wait_s=0))


def test_pruning_logs_never_terminates_a_running_server(tmp_path: Path) -> None:
    """``os.kill(pid, 0)`` terminates a process on Windows."""
    running = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        log = tmp_path / f"b-{running.pid}.stderr.log"
        log.write_text("")
        for age in range(6):
            # Pids no process has: Windows pids are multiples of 4, far below.
            old = tmp_path / f"b-{0x7FFF0000 + 4 * age}.stderr.log"
            old.write_text("")
            when = time.time() - 100 - age
            os.utime(old, (when, when))

        prune_stderr_logs(tmp_path, keep=tmp_path / "keep.stderr.log")

        assert running.poll() is None
        assert log.exists()
        assert len(list(tmp_path.glob("*.stderr.log"))) == 5
    finally:
        running.kill()
        running.wait()


@pytest.fixture
def pipe_setup(tmp_path: Path, user_sid: str) -> Iterator[PipeServerSetup]:
    # Owner-only, as under the user's profile: the agent's temporary
    # directory may let others write in it, which the server refuses.
    home = prepare_owner_only_dir(tmp_path / "home", user_sid)
    run_dir = prepare_owner_only_dir(home / "run", user_sid)
    endpoint = SharedEndpoint(run_dir, "k")
    lock_fd = take_lifetime_lock(endpoint.lock, wait_s=0)
    setup = listen_and_publish(endpoint, IN_PROCESS_BUILD, lock_fd, user_sid, home)
    try:
        yield setup
    finally:
        if setup.first_instance is not None:
            close_instance(setup.first_instance)
        setup.release_lock()


async def _open(pipe: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=1 << 20)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await cast(Any, loop).create_pipe_connection(lambda: protocol, pipe)
    return reader, asyncio.StreamWriter(transport, protocol, reader, loop)


async def _line(reader: asyncio.StreamReader) -> dict[str, Any] | None:
    try:
        line = await asyncio.wait_for(reader.readline(), 30)
    except ConnectionError:
        return None
    return json.loads(line) if line else None


@pytest.mark.asyncio
async def test_this_users_clients_are_served_over_the_published_pipe(
    pipe_setup: PipeServerSetup,
) -> None:
    published = read_published(pipe_setup.published, pipe_setup.user_sid)
    assert published == PublishedPipe(pipe_setup.pipe, os.getpid())
    check_owner_only_dir(pipe_setup.published.parent, pipe_setup.user_sid)
    host = EchoHost()
    listener = SharedListenerServer(
        host, pipe_setup, self_check_interval_s=60, sessions=no_sessions
    )
    serving = asyncio.create_task(listener.serve())
    try:
        reader, writer = await _open(pipe_setup.pipe)
        writer.write(hello_line(IN_PROCESS_BUILD, "status"))
        status = await _line(reader)
        writer.close()
        assert status is not None
        assert (status["ok"], status["pid"], status["sessions"]) == (
            True,
            os.getpid(),
            [],
        )

        for channel in ("1", "2"):
            reader, writer = await _open(pipe_setup.pipe)
            writer.write(hello_line(IN_PROCESS_BUILD, "connect"))
            writer.write(b'{"n": 1}\n')
            hello = await _line(reader)
            echo = await _line(reader)
            writer.close()
            assert hello is not None
            assert hello["ok"] is True
            assert echo == {"channel": channel, "echo": {"n": 1}}
    finally:
        listener.stop()
        await asyncio.wait_for(serving, 30)

    pipe_setup.remove_endpoint()
    assert not pipe_setup.published.exists()


@pytest.mark.asyncio
async def test_a_client_of_another_user_gets_no_answer(
    pipe_setup: PipeServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        _win_security, "process_handle_user_sid", lambda _process: "S-1-5-21-1-2-3-1002"
    )
    host = EchoHost()
    listener = SharedListenerServer(
        host, pipe_setup, self_check_interval_s=60, sessions=no_sessions
    )
    serving = asyncio.create_task(listener.serve())
    try:
        reader, writer = await _open(pipe_setup.pipe)
        writer.write(hello_line(IN_PROCESS_BUILD, "status"))

        assert await _line(reader) is None
        writer.close()
        assert host.channel_ids == []
    finally:
        listener.stop()
        await asyncio.wait_for(serving, 30)


def _server_service_runs() -> bool:
    """Whether the Server service (LanmanServer) runs: without it, no
    ``\\\\host\\pipe\\`` name of this machine can be opened at all.
    """
    done = subprocess.run(
        ["sc.exe", "query", "LanmanServer"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return "RUNNING" in done.stdout


def _through_the_network(pipe: str, host: str) -> str:
    return pipe.replace("\\\\.\\", f"\\\\{host}\\", 1)


def _open_error(path: str) -> OSError | None:
    """The error opening ``path`` read-write gives; None when it opens."""
    try:
        with open(path, "r+b", buffering=0):
            return None
    except OSError as e:
        return e


def _test_instance(name: str, sddl: str, *, reject_remote: bool) -> int:
    """A listening instance of ``name``, with ``sddl``, and the remote client
    rejection only when asked: what the real pipe has, one piece at a time.
    """
    import ctypes

    reject = _win_security.PIPE_REJECT_REMOTE_CLIENTS if reject_remote else 0
    with _win_security.security_attributes(sddl) as attributes:
        handle = _win_security._api().kernel32.CreateNamedPipeW(
            name,
            _win_security.PIPE_ACCESS_DUPLEX,
            reject,
            1,
            4096,
            4096,
            0,
            ctypes.byref(attributes),
        )
    if not handle or handle == _win_security._invalid_handle():
        raise _win_security._win_error()
    return handle


_NETWORK_HOSTS = ["localhost", "127.0.0.1"]


@pytest.fixture
def network_path() -> None:
    if not _server_service_runs():
        pytest.skip("the Server service (LanmanServer) does not run here")


@pytest.mark.usefixtures("network_path")
@pytest.mark.parametrize("host", _NETWORK_HOSTS)
@pytest.mark.parametrize("rejects_remote", [False, True])
def test_rejecting_remote_clients_refuses_a_client_through_the_network(
    user_sid: str, host: str, rejects_remote: bool
) -> None:
    # Without the deny NETWORK ACE: through loopback, the redirector can log
    # the client on with its own token, without the NETWORK SID, so that ACE
    # alone does not refuse it (it does refuse a client on another machine).
    # Here, only PIPE_REJECT_REMOTE_CLIENTS stands between them.
    name = new_pipe_name(user_sid, "network")
    sddl = pipe_sddl(user_sid).replace("(D;;GA;;;NU)", "")
    handle = _test_instance(name, sddl, reject_remote=rejects_remote)
    try:
        error = _open_error(_through_the_network(name, host))
    finally:
        close_handle(handle)

    if not rejects_remote:
        # The control: without it, the network path reaches the pipe, so the
        # refusal below comes from the flag, not from the path.
        if error is not None:
            pytest.skip(f"\\\\{host}\\pipe\\ cannot be opened here: {error}")
        return
    assert error is not None


@pytest.mark.asyncio
@pytest.mark.usefixtures("network_path")
@pytest.mark.parametrize("host", _NETWORK_HOSTS)
async def test_the_served_pipe_never_accepts_a_client_through_the_network(
    pipe_setup: PipeServerSetup, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    accepted: list[int] = []
    real_open_client = _shared_pipe.open_client

    def counting(pipe: int, **calls: Any) -> PipeClient:
        accepted.append(pipe)
        return real_open_client(pipe, **calls)

    monkeypatch.setattr(_shared_pipe, "open_client", counting)
    listener = SharedListenerServer(
        EchoHost(), pipe_setup, self_check_interval_s=60, sessions=no_sessions
    )
    serving = asyncio.create_task(listener.serve())
    try:
        remote = _through_the_network(pipe_setup.pipe, host)
        error = await asyncio.wait_for(asyncio.to_thread(_open_error, remote), 60)
        assert error is not None

        # A local client is still served, and is the only one the server saw.
        reader, writer = await _open(pipe_setup.pipe)
        writer.write(hello_line(IN_PROCESS_BUILD, "status"))
        status = await _line(reader)
        writer.close()
        assert status is not None
        assert status["ok"] is True
        assert len(accepted) == 1
    finally:
        listener.stop()
        await asyncio.wait_for(serving, 30)


def _start_detached(servers: SharedServers) -> subprocess.Popen[bytes]:
    """As the CLI starts it: no console, its own process group, out of the
    starter's job when the job allows it.
    """
    flags = _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW
    elevated = {ALLOW_ELEVATED_ENV: "1"}
    try:
        return servers.start(
            env=elevated, creationflags=flags | _CREATE_BREAKAWAY_FROM_JOB
        )
    except PermissionError:
        # This runner's job refuses breakaway.
        return servers.start(env=elevated, creationflags=flags)


def _wait_published(
    servers: SharedServers, process: subprocess.Popen[bytes]
) -> PublishedPipe | None:
    path = published_path(servers.vibe_home, servers.endpoint.key)
    deadline = time.monotonic() + READY_TIMEOUT_S
    while time.monotonic() < deadline and process.poll() is None:
        try:
            published = read_published(path, current_user_sid())
        except FileNotFoundError:
            published = None
        if published is not None:
            return published
        time.sleep(0.1)
    return None


def _server_logs(vibe_home: Path) -> str:
    """Every server log of the home: through a launcher (a venv's
    ``python.exe``), the server's pid is not the one started.
    """
    logs = sorted((vibe_home / "logs" / "app-server").glob("*.stderr.log"))
    return "\n".join(
        f"{log.name}: {log.read_text(errors='replace')[-4000:]}" for log in logs
    )


@pytest.mark.asyncio
async def test_a_detached_server_serves_on_its_published_pipe_until_hello_stop(
    tmp_path: Path, user_sid: str
) -> None:
    build = current_build_id()
    if build is None:
        pytest.skip("this checkout has no build id")
    # Owned by the user even on an elevated runner, whose files Administrators
    # would own.
    vibe_home = prepare_owner_only_dir(tmp_path / "home", user_sid)
    servers = SharedServers(vibe_home, build)
    process = _start_detached(servers)
    try:
        published = _wait_published(servers, process)
        assert published is not None, (
            f"exit code {process.poll()}, executable {sys.executable}, "
            f"logs:\n{_server_logs(vibe_home)}"
        )
        assert pid_is_running(published.pid)
        assert published.pipe.startswith(rf"\\.\pipe\vibe-{user_sid}-")
        # The log is named by the pid that serves, the published one, and
        # says which job it accepted.
        safe_build = re.sub(r"[^A-Za-z0-9.+_-]", "_", build)
        log = (
            vibe_home
            / "logs"
            / "app-server"
            / f"{safe_build}-{published.pid}.stderr.log"
        )
        logged = log.read_text(errors="replace")
        assert f"Process {published.pid}: in " in logged
        if published.pid != process.pid:
            # Started through a launcher: restarted out of its job, or, where
            # a job further out keeps the new process, served from it.
            restarted = (
                f"Process {published.pid}: restarted out of its launcher's job "
                "by process "
            )
            assert (
                restarted in logged
                or (
                    f"Process {published.pid}: could not restart out of its "
                    "launcher's job"
                )
                in logged
            ), logged
            if restarted in logged:
                assert f"Process {published.pid}: in no job" in logged, logged
                # The first process waits for the server's whole life.
                assert process.poll() is None, (
                    f"the first process exited early ({process.poll()}): {logged}"
                )
            else:
                assert (
                    f"Process {published.pid}: in a job of 1 process(es) "
                    f"[{published.pid}], kill on close True, silent breakaway True"
                ) in logged, logged

        reader, writer = await _open(published.pipe)
        writer.write(hello_line(build, "connect"))
        writer.write(json.dumps(_INITIALIZE).encode() + b"\n")
        hello = await _line(reader)
        initialized = await _line(reader)
        writer.close()
        assert hello is not None
        assert hello["ok"] is True, hello
        assert initialized is not None
        assert initialized["result"]["serverInfo"]["name"] == "vibe-app-server"

        reader, writer = await _open(published.pipe)
        writer.write(hello_line(build, "stop", force=True))
        stopping = await _line(reader)
        writer.close()
        assert stopping is not None
        assert stopping["stopping"] is True

        exit_code = await asyncio.to_thread(process.wait, 60)
        assert exit_code == 0, (
            f"exit code {exit_code}, logs:\n{_server_logs(vibe_home)}"
        )
        assert not published_path(vibe_home, servers.endpoint.key).exists()
        os.close(take_lifetime_lock(servers.endpoint.lock, wait_s=0))
    finally:
        servers.stop_all()


def test_a_detached_server_that_loses_the_election_exits_with_its_code(
    tmp_path: Path, user_sid: str
) -> None:
    # Through a launcher, the code of the restarted process reaches the CLI.
    build = current_build_id()
    if build is None:
        pytest.skip("this checkout has no build id")
    vibe_home = prepare_owner_only_dir(tmp_path / "home", user_sid)
    servers = SharedServers(vibe_home, build)
    prepare_owner_only_dir(servers.run_dir, user_sid)
    held = take_lifetime_lock(servers.endpoint.lock, wait_s=0)
    try:
        process = _start_detached(servers)
        exit_code = process.wait(120)
        assert exit_code == EXIT_LOST_ELECTION, (
            f"exit code {exit_code}, logs:\n{_server_logs(vibe_home)}"
        )
    finally:
        os.close(held)
        servers.stop_all()


# Restarts out of its launcher's job as the shared server does (unless
# ``--no-restart``), joins a job of its own, starts a sleeper, writes what it
# saw to argv[1], and exits 5 at once.
_SURVIVOR = """
import json, os, subprocess, sys
from vibe.app_server._shared_restart import restart_note, restart_out_of_launcher_job
from vibe.app_server._win_security import join_new_job, own_job

if "--no-restart" not in sys.argv:
    code = restart_out_of_launcher_job()
    if code is not None:
        sys.exit(code)
before = own_job()
join_new_job()
base = getattr(sys, "_base_executable", sys.executable)
# CREATE_NO_WINDOW
sleeper = subprocess.Popen(
    [base, "-c", "import time; time.sleep(120)"], creationflags=0x08000000
)
with open(sys.argv[1], "w") as out:
    json.dump({
        "sleeper": sleeper.pid,
        "note": restart_note(),
        "launcher_job": before is not None and before.kills_on_close,
    }, out)
sys.exit(5)
"""


def _run_survivor(out: Path, *args: str) -> tuple[int, dict[str, Any]]:
    command = [sys.executable, "-c", _SURVIVOR, str(out), *args]
    flags = _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW
    try:
        process = subprocess.Popen(
            command, creationflags=flags | _CREATE_BREAKAWAY_FROM_JOB
        )
    except PermissionError:
        # This runner's job refuses breakaway.
        process = subprocess.Popen(command, creationflags=flags)
    exit_code = process.wait(120)
    return exit_code, json.loads(out.read_text())


def _end(pid: int) -> None:
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)


def _gone_within(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while pid_is_running(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    return True


def test_a_process_a_restarted_server_leaves_running_outlives_its_launcher(
    tmp_path: Path,
) -> None:
    exit_code, seen = _run_survivor(tmp_path / "seen.json")
    try:
        note = seen["note"]
        if note is None:
            pytest.skip(f"{sys.executable} puts this process in no launcher's job")
        if note.startswith("could not restart"):
            # As on CI, whose runner's job (this test's) refuses breakaway.
            pytest.skip(
                f"a job further out keeps the new process: {note}; "
                f"this test's job: {own_job()}"
            )
        assert note.startswith("restarted out of its launcher's job by process ")
        assert exit_code == 5
        # The launcher and the first process are gone, its job closed.
        assert not _gone_within(seen["sleeper"], 3)
    finally:
        _end(seen["sleeper"])


def test_without_the_restart_the_launchers_job_ends_that_process(
    tmp_path: Path,
) -> None:
    # The control: the case VIBE-6813 fixes still happens without the restart.
    exit_code, seen = _run_survivor(tmp_path / "seen.json", "--no-restart")
    try:
        if not seen["launcher_job"]:
            pytest.skip(f"{sys.executable} puts this process in no launcher's job")
        assert exit_code == 5
        assert _gone_within(seen["sleeper"], 10)
    finally:
        _end(seen["sleeper"])


@pytest.mark.asyncio
async def test_a_listener_that_fails_drains_and_removes_its_publication(
    pipe_setup: PipeServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_self: PipeListener, _loop: Any, _pipe: Any) -> None:
        raise RuntimeError("broken")

    monkeypatch.setattr(PipeListener, "_serve", broken)
    listening = await pipe_setup.listen(_no_connection)
    try:
        with contextlib.suppress(OSError):
            _reader, writer = await _open(pipe_setup.pipe)
            writer.close()
        listener = pipe_setup.listener
        assert listener is not None
        async with asyncio.timeout(30):
            while not listener.failed:
                await asyncio.sleep(0.01)
        assert not pipe_setup.endpoint_is_ours()
    finally:
        listening.close()

    pipe_setup.remove_endpoint()
    assert not pipe_setup.published.exists()


async def _no_connection(_reader: Any, _writer: Any) -> None:
    raise AssertionError("no connection is expected")


async def _hello_answer(pipe: str, intent: str) -> dict[str, Any] | None:
    reader, writer = await _open(pipe)
    try:
        writer.write(hello_line(IN_PROCESS_BUILD, intent))
        return await _line(reader)
    finally:
        writer.close()


@pytest.mark.asyncio
async def test_a_server_draining_after_an_install_change_keeps_its_pipe_for_status_and_stop(
    pipe_setup: PipeServerSetup,
) -> None:
    changed = [False]
    host = EchoHost()
    listener = SharedListenerServer(
        host,
        pipe_setup,
        self_check_interval_s=0.05,
        install_changed=lambda: changed[0],
        sessions=no_sessions,
    )
    serving = asyncio.create_task(listener.serve())
    reader, writer = await _open(pipe_setup.pipe)
    try:
        writer.write(hello_line(IN_PROCESS_BUILD, "connect"))
        hello = await _line(reader)
        assert hello is not None
        assert hello["ok"] is True
        changed[0] = True
        async with asyncio.timeout(30):
            status = await _hello_answer(pipe_setup.pipe, "status")
            while status is None or "draining" not in status:
                await asyncio.sleep(0.05)
                status = await _hello_answer(pipe_setup.pipe, "status")

        assert (status["draining"], status["clients"]) == ("install_changed", 1)
        assert read_published(pipe_setup.published, pipe_setup.user_sid) == (
            PublishedPipe(pipe_setup.pipe, os.getpid())
        )
        # A new ``connect`` is closed unanswered.
        assert await _hello_answer(pipe_setup.pipe, "connect") is None
        stopped = await _hello_answer(pipe_setup.pipe, "stop")
        assert stopped is not None
        assert stopped["stopping"] is True
        await asyncio.wait_for(serving, 30)
    finally:
        writer.close()
        if not serving.done():
            listener.stop()
            await asyncio.wait_for(serving, 30)

    assert listener.exit_reason == "stop"
    async with asyncio.timeout(30):
        while pipe_setup.published.exists():
            await asyncio.sleep(0.05)


# Joins a new job as the server does, starts a child, and prints its job
# before and after the join, and which of itself, its child, a child started
# to break away, and the test process are in that job.
_JOINER = """
import json, os, subprocess, sys
from vibe.app_server._peer_process import windows_in_job
from vibe.app_server._win_security import JobState, join_new_job, own_job

before = own_job()
job = join_new_job()
after = own_job()
sleep = [sys.executable, "-c", "import time; time.sleep(60)"]
child = subprocess.Popen(sleep)
# CREATE_BREAKAWAY_FROM_JOB
breakaway = subprocess.Popen(sleep, creationflags=0x01000000)
try:
    print(json.dumps({
        "joined": after == JobState(False, False, 1, (os.getpid(),)),
        "moved": before != after,
        "self": windows_in_job(os.getpid(), job),
        "child": windows_in_job(child.pid, job),
        "breakaway": windows_in_job(breakaway.pid, job),
        "test": windows_in_job(int(sys.argv[1]), job),
    }))
finally:
    for process in (child, breakaway):
        process.kill()
        process.wait()
"""


def test_a_process_the_server_starts_is_in_its_job_and_another_is_not() -> None:
    # In a process of its own: a process cannot leave a job it joined. Started
    # through the venv's launcher, it is in that launcher's job, which its own
    # gets nested in, as the shared server's does.
    done = subprocess.run(
        [sys.executable, "-c", _JOINER, str(os.getpid())],
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr.decode(errors="replace")

    assert json.loads(done.stdout) == {
        "joined": True,
        "moved": True,
        "self": True,
        "child": True,
        "breakaway": False,
        "test": False,
    }


def test_the_executable_is_the_image_compared_by_file_id() -> None:
    image = executable(os.getpid())
    assert image is not None
    assert image.name.lower().startswith("python")
    assert executable_id(os.getpid()) == FileId.of(image)


# A client in another process: once told to, it connects, says its hello,
# and prints the answer. Standard library only, so it runs on the base
# interpreter, with no launcher between the test and it.
_CLIENT = """
import sys
sys.stdin.readline()
with open(sys.argv[1], "r+b", buffering=0) as pipe:
    pipe.write(bytes.fromhex(sys.argv[2]))
    sys.stdout.write(pipe.readline().decode())
"""
_INTERPRETER = getattr(sys, "_base_executable", sys.executable)


def _client_answer(pipe: str, hello: bytes, job: int | None) -> dict[str, Any] | None:
    """The answer the client gets, put in ``job`` first when given."""
    client = subprocess.Popen(
        [_INTERPRETER, "-c", _CLIENT, pipe, hello.hex()],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        if job is not None:
            assign_to_job(job, int(cast(Any, client)._handle))
        out, _ = client.communicate(b"go\n", timeout=60)
    finally:
        if client.poll() is None:
            client.kill()
            client.wait()
    line = out.decode().strip()
    return json.loads(line) if line else None


@pytest.mark.asyncio
@pytest.mark.parametrize("started_by_the_server", [True, False])
async def test_a_client_is_served_only_outside_the_servers_job(
    pipe_setup: PipeServerSetup, started_by_the_server: bool
) -> None:
    # This test process stands for the server, with a job of its own it is
    # not in; a client in that job stands for a process a session started.
    job = new_job()
    cli = FileId.of(_INTERPRETER)
    assert cli is not None
    checks = SharedPeerChecks(
        AccessChecks(server_pid=os.getpid(), cli=cli, windows=True, job=job)
    )
    listener = SharedListenerServer(
        EchoHost(),
        pipe_setup,
        self_check_interval_s=60,
        sessions=no_sessions,
        peer_checks=checks,
    )
    serving = asyncio.create_task(listener.serve())
    try:
        hello = hello_line(IN_PROCESS_BUILD, "connect")
        got = await asyncio.to_thread(
            _client_answer,
            pipe_setup.pipe,
            hello,
            job if started_by_the_server else None,
        )
    finally:
        listener.stop()
        await asyncio.wait_for(serving, 30)
        close_handle(job)

    assert got is not None
    if started_by_the_server:
        assert (got["ok"], got["reason"]) == (False, "started_by_a_session"), got
    else:
        assert got["ok"] is True, got
