"""The Windows pipe server's decisions, on every OS: its access rules, the
published name, the directory checks and the self check. The Win32 calls
themselves run in ``test_shared_pipe_windows.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import ctypes
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

import pytest

from tests.app_server._shared_servers import IN_PROCESS_BUILD, EchoHost, no_sessions
from vibe.app_server import _run_dir, _shared_pipe, _shared_server, _win_security
from vibe.app_server._run_dir import RunDirRejected, SharedEndpoint, rendezvous_key
from vibe.app_server._shared_pipe import (
    ALLOW_ELEVATED_ENV,
    ELEVATED,
    ClientCalls,
    PipeListener,
    PipeServerSetup,
    PublishedPipe,
    check_shared_parent_dir,
    detach_windows,
    is_local_pipe_name,
    new_pipe_name,
    open_client,
    pipe_name,
    prepare_owner_only_dir,
    publish,
    published_path,
    read_published,
    start_refusal,
)
from vibe.app_server._shared_server import (
    EXIT_REFUSED,
    TEST_CLI_ENV,
    Listening,
    SharedServerRefused,
    SharedServerTimings,
    take_lifetime_lock,
)
from vibe.app_server._shared_serving import SharedListenerServer
from vibe.app_server._win_security import (
    SYSTEM_SID,
    Ace,
    DirectoryState,
    JobState,
    SecurityInfo,
    logon_session_hex,
    owner_only_dir_sddl,
    owner_only_problem,
    pipe_sddl,
    read_only_dir_sddl,
    shared_parent_problem,
)

# Made-up SIDs: never a real account's.
_USER = "S-1-5-21-1111111111-2222222222-3333333333-1001"
_OTHER = "S-1-5-21-1111111111-2222222222-3333333333-1002"
_ADMINISTRATORS = "S-1-5-32-544"
# Pipe names as a server of key "k" or "abc" publishes them.
_OURS = pipe_name(_USER, "k", "0" * 32)
_THEIRS = pipe_name(_USER, "k", "1" * 32)
_ABC = pipe_name(_USER, "abc", "2" * 32)
_ABC_NEW = pipe_name(_USER, "abc", "3" * 32)
_EVERYONE = "S-1-1-0"
_USERS = "S-1-5-32-545"
_CREATOR_OWNER = "S-1-3-0"
_OWNER_RIGHTS = "S-1-3-4"
_ALLOW, _DENY = 0, 1
_OBJECT_ALLOW = 5


def test_the_windows_rendezvous_key_matches_its_test_vector() -> None:
    """The Windows CLI computes the same key: keep this vector in its tests
    too. The user is the SID, the boot id is empty, the mount namespace is
    the logon session, and every value is made up.
    """
    shared_by = rendezvous_key(
        user=_USER,
        vibe_home="C:\\Users\\ada\\.vibe",
        build="3.2.0+r.3fa9c1d2e4b5",
        machine_id="6f1e2d3c-4b5a-4968-8778-695a4b3c2d1e",
        boot_id="",
        mount_namespace=logon_session_hex(0, 0xA1B2C),
    )

    assert shared_by == "6db6d83e8cbe1213"


@pytest.mark.parametrize(
    ("high_part", "low_part", "written"),
    [
        (0, 0xA1B2C, "00000000000a1b2c"),
        (0, 0x3E7, "00000000000003e7"),
        (1, 0xFFFFFFFF, "00000001ffffffff"),
        # HighPart is a LONG: a negative one is its unsigned 32 bits.
        (-1, 0, "ffffffff00000000"),
    ],
)
def test_a_logon_session_is_written_as_16_hex_digits_high_part_first(
    high_part: int, low_part: int, written: str
) -> None:
    assert logon_session_hex(high_part, low_part) == written


def test_the_windows_mount_namespace_is_the_logon_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        _win_security, "current_logon_session", lambda: "00000000000a1b2c"
    )
    assert _run_dir.mount_namespace() == "00000000000a1b2c"

    def unreadable() -> str:
        raise OSError(5, "Access is denied")

    monkeypatch.setattr(_win_security, "current_logon_session", unreadable)
    assert _run_dir.mount_namespace() == ""


def test_the_windows_machine_id_is_the_machine_guid_else_the_host_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(_run_dir.socket, "gethostname", lambda: "ada-pc")

    monkeypatch.setattr(_run_dir, "_windows_machine_guid", lambda: "6f1e2d3c")
    assert _run_dir.machine_id() == "6f1e2d3c"
    assert _run_dir.boot_id() == ""

    monkeypatch.setattr(_run_dir, "_windows_machine_guid", lambda: "")
    assert _run_dir.machine_id() == "ada-pc"


def test_the_pipe_denies_the_network_first_and_allows_only_the_user_and_system() -> (
    None
):
    assert pipe_sddl(_USER) == (
        f"O:{_USER}D:P(D;;GA;;;NU)(A;;GA;;;{_USER})(A;;GA;;;SY)"
    )


def test_directories_are_owned_by_the_user_and_open_only_to_it_and_system() -> None:
    assert owner_only_dir_sddl(_USER) == (
        f"O:{_USER}D:P(A;OICI;FA;;;{_USER})(A;OICI;FA;;;SY)"
    )
    # The server's working directory: listed, never written in.
    assert read_only_dir_sddl(_USER) == (
        f"O:{_USER}D:P(A;OICI;FRFX;;;{_USER})(A;OICI;FA;;;SY)"
    )


def _info(*aces: Ace, owner: str = _USER) -> SecurityInfo:
    return SecurityInfo(owner, aces)


def _allow(sid: str, flags: int = 0) -> Ace:
    return Ace(_ALLOW, flags, 0x1F01FF, sid)


@pytest.mark.parametrize(
    ("info", "problem"),
    [
        (_info(_allow(_USER), _allow(SYSTEM_SID)), None),
        # A deny ACE lets nobody in.
        (_info(Ace(_DENY, 0, 0x1F01FF, _EVERYONE), _allow(_USER)), None),
        (_info(), None),
        (_info(_allow(_USER), owner=_OTHER), f"belongs to {_OTHER}"),
        (_info(_allow(_USER), owner=_ADMINISTRATORS), f"belongs to {_ADMINISTRATORS}"),
        (SecurityInfo(_USER, None), "no access control list"),
        (_info(_allow(_USER), _allow(_EVERYONE)), f"lets {_EVERYONE} in"),
        (_info(_allow(_ADMINISTRATORS)), f"lets {_ADMINISTRATORS} in"),
        # Inherit-only: it grants on what is created inside.
        (_info(_allow(_OTHER, flags=0x0B)), f"lets {_OTHER} in"),
        # An object ACE whose SID was not read is not trusted.
        (_info(Ace(_OBJECT_ALLOW, 0, 0x1F01FF, "")), "lets an unknown account in"),
        # Vibe makes these with a protected DACL, which never holds it.
        (_info(_allow(_USER), _allow(_OWNER_RIGHTS)), f"lets {_OWNER_RIGHTS} in"),
    ],
)
def test_only_an_owner_only_descriptor_passes(
    info: SecurityInfo, problem: str | None
) -> None:
    found = owner_only_problem(info, _USER)

    if problem is None:
        assert found is None
    else:
        assert found is not None
        assert problem in found


def test_the_pipe_name_carries_the_sid_the_key_and_128_random_bits() -> None:
    assert pipe_name(_USER, "abc", "00ff") == rf"\\.\pipe\vibe-{_USER}-abc-00ff"

    first, second = new_pipe_name(_USER, "abc"), new_pipe_name(_USER, "abc")

    assert re.fullmatch(rf"\\\\\.\\pipe\\vibe-{_USER}-abc-[0-9a-f]{{32}}", first)
    assert first != second


def test_the_name_is_published_whole_and_read_back(tmp_path: Path) -> None:
    path = published_path(tmp_path, "abc")
    path.parent.mkdir(parents=True)
    assert path == tmp_path / "active" / "shared-app-server" / "abc.json"

    publish(path, PublishedPipe(_ABC, 5151), replace=True)

    assert json.loads(path.read_text()) == {"pipe": _ABC, "pid": 5151}
    assert read_published(path, _USER) == PublishedPipe(_ABC, 5151)
    assert list(path.parent.iterdir()) == [path]


def test_a_stale_publication_is_replaced_only_when_asked(tmp_path: Path) -> None:
    path = tmp_path / "abc.json"
    publish(path, PublishedPipe(_ABC, 1), replace=True)

    with pytest.raises(FileExistsError):
        publish(path, PublishedPipe(_ABC_NEW, 2), replace=False)
    assert read_published(path, _USER) == PublishedPipe(_ABC, 1)

    publish(path, PublishedPipe(_ABC_NEW, 2), replace=True)
    assert read_published(path, _USER) == PublishedPipe(_ABC_NEW, 2)
    assert list(tmp_path.iterdir()) == [path]


def test_a_publication_that_cannot_be_written_leaves_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write_part_then_fail(self: Path, data: bytes) -> int:
        with self.open("wb") as file:
            file.write(data[:1])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_bytes", write_part_then_fail)

    with pytest.raises(OSError, match="No space left"):
        publish(tmp_path / "abc.json", PublishedPipe("p", 1), replace=True)
    assert list(tmp_path.iterdir()) == []


def _content(pipe: object, pid: object = 1, **more: object) -> bytes:
    return json.dumps({"pipe": pipe, "pid": pid, **more}).encode()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (_content(_ABC, 1, future=True), PublishedPipe(_ABC, 1)),
        (json.dumps({"pipe": _ABC}).encode(), None),
        (_content(_ABC, True), None),
        (_content(_ABC, 0), None),
        (_content(_ABC, -1), None),
        (_content(1), None),
        (b"[]", None),
        (b"not json", None),
    ],
)
def test_readers_ignore_unknown_fields_and_refuse_a_bad_publication(
    tmp_path: Path, content: bytes, expected: PublishedPipe | None
) -> None:
    path = tmp_path / "abc.json"
    path.write_bytes(content)

    assert read_published(path, _USER) == expected


_LOCAL = "\\\\.\\"


@pytest.mark.parametrize(
    "pipe",
    [
        # Another host's pipe: opening it would authenticate the user there.
        _ABC.replace(_LOCAL, "\\\\evil-host\\"),
        r"\\evil-host\pipe\x",
        _ABC.replace(_LOCAL, "\\\\localhost\\"),
        _ABC.replace(_LOCAL, "\\\\127.0.0.1\\"),
        _ABC.replace(_LOCAL, "\\\\?\\"),
        r"\\.\pipe\a",
        # Another user's, another key's, or not exactly this form.
        pipe_name(_OTHER, "abc", "2" * 32),
        pipe_name(_USER, "abd", "2" * 32),
        pipe_name(_USER, "abc", "A" * 32),
        _ABC.replace("pipe", "PIPE"),
        _ABC[:-1],
        _ABC + "0",
        _ABC + "\n",
        "C:\\Users\\ada\\file",
        "",
    ],
)
def test_only_a_local_pipe_of_this_user_and_key_is_read(
    tmp_path: Path, pipe: str
) -> None:
    path = tmp_path / "abc.json"
    path.write_bytes(_content(pipe))

    assert not is_local_pipe_name(pipe, _USER, "abc")
    assert read_published(path, _USER) is None


def test_a_new_pipe_name_is_local() -> None:
    assert is_local_pipe_name(new_pipe_name(_USER, "abc"), _USER, "abc")
    assert not is_local_pipe_name(new_pipe_name(_USER, "abc"), _OTHER, "abc")


def test_a_missing_publication_is_gone(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read_published(tmp_path / "abc.json", _USER)


class _FakeDirectories:
    """Directories as Windows would report them, by path."""

    def __init__(self) -> None:
        self.states: dict[Path, DirectoryState] = {}
        self.created: list[tuple[Path, str]] = []
        self.create_error: OSError | None = None

    def create(self, path: Path, sddl: str) -> None:
        if self.create_error is not None:
            raise self.create_error
        if path in self.states:
            raise FileExistsError(path)
        self.created.append((path, sddl))
        self.states[path] = _directory(_allow(_USER), _allow(SYSTEM_SID))

    def state(self, path: Path) -> DirectoryState:
        try:
            return self.states[path]
        except KeyError:
            raise FileNotFoundError(path) from None


def _directory(
    *aces: Ace,
    owner: str = _USER,
    is_directory: bool = True,
    is_reparse_point: bool = False,
) -> DirectoryState:
    return DirectoryState(is_directory, is_reparse_point, SecurityInfo(owner, aces))


def _prepare(directories: _FakeDirectories, path: Path) -> Path:
    return prepare_owner_only_dir(
        path, _USER, create=directories.create, state=directories.state
    )


def test_a_missing_directory_is_created_owner_only(tmp_path: Path) -> None:
    directories = _FakeDirectories()

    assert _prepare(directories, tmp_path / "run") == tmp_path / "run"
    assert directories.created == [(tmp_path / "run", owner_only_dir_sddl(_USER))]


def test_an_owner_only_directory_is_kept(tmp_path: Path) -> None:
    directories = _FakeDirectories()
    directories.states[tmp_path] = _directory(_allow(_USER), _allow(SYSTEM_SID))

    _prepare(directories, tmp_path)

    assert directories.created == []


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        (_directory(_allow(_USER), is_reparse_point=True), "link or a junction"),
        (_directory(_allow(_USER), is_directory=False), "not a directory"),
        (_directory(_allow(_USER), owner=_OTHER), f"belongs to {_OTHER}"),
        (_directory(_allow(_USER), _allow(_ADMINISTRATORS)), "lets S-1-5-32-544 in"),
    ],
)
def test_an_existing_directory_is_refused_never_fixed(
    tmp_path: Path, state: DirectoryState, reason: str
) -> None:
    directories = _FakeDirectories()
    directories.states[tmp_path] = state

    with pytest.raises(RunDirRejected, match=reason):
        _prepare(directories, tmp_path)
    assert directories.states[tmp_path] == state


def test_a_directory_that_cannot_be_created_is_refused(tmp_path: Path) -> None:
    directories = _FakeDirectories()
    directories.create_error = PermissionError(13, "Access is denied")

    with pytest.raises(RunDirRejected, match="cannot be created: Access is denied"):
        _prepare(directories, tmp_path / "run")


_PID = 4242
# The job uv's trampoline and CPython's venv launcher put their one child in.
_LAUNCHER_JOB = JobState(
    kills_on_close=True, silent_breakaway=True, process_count=1, process_ids=(_PID,)
)
_TERMINAL_JOB = JobState(
    kills_on_close=True,
    silent_breakaway=False,
    process_count=3,
    process_ids=(100, 200, _PID),
)


@pytest.mark.parametrize(
    ("job", "refused"),
    [
        (None, False),
        (_LAUNCHER_JOB, False),
        # A job that outlives its starter is never a reason.
        (JobState(False, False, 3, (100, 200, _PID)), False),
        (_TERMINAL_JOB, True),
        # Its children stay out, but another process is in it: the starter's.
        (JobState(True, True, 2, (100, _PID)), True),
        # Children join it: not a launcher's job, even with one process yet.
        (JobState(True, False, 1, (_PID,)), True),
        # Another process alone in it.
        (JobState(True, True, 1, (100,)), True),
        # Too many processes to list.
        (JobState(True, True, 40, ()), True),
    ],
)
def test_only_a_launchers_job_that_kills_on_close_is_accepted(
    job: JobState | None, refused: bool
) -> None:
    reason = start_refusal(elevated=False, allow_elevated=False, job=job, pid=_PID)

    assert (reason is not None) == refused
    if refused:
        assert reason is not None
        assert "CREATE_BREAKAWAY_FROM_JOB" in reason


def test_an_elevated_server_is_refused_with_the_contracts_reason() -> None:
    assert (
        start_refusal(elevated=True, allow_elevated=False, job=None, pid=_PID)
        == ELEVATED
        == "elevated"
    )
    # The test override; a job that kills on close is still refused.
    assert start_refusal(elevated=True, allow_elevated=True, job=None, pid=_PID) is None
    assert (
        start_refusal(elevated=True, allow_elevated=True, job=_TERMINAL_JOB, pid=_PID)
        is not None
    )


@pytest.fixture
def fake_process(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """This process as ``detach_windows`` sees it on Windows."""
    state: dict[str, Any] = {"elevated": False, "job": None, "joined": []}
    monkeypatch.setattr(os, "getpid", lambda: _PID)
    monkeypatch.setattr(_shared_pipe.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(_win_security, "restore_ctrl_c_for_children", lambda: None)
    monkeypatch.setattr(_win_security, "token_is_elevated", lambda: state["elevated"])
    monkeypatch.setattr(_win_security, "own_job", lambda: state["job"])

    def join_new_job() -> int:
        state["joined"].append(_SESSION_JOB)
        return _SESSION_JOB

    monkeypatch.setattr(_win_security, "join_new_job", join_new_job)
    return state


_SESSION_JOB = 0x1F4


def test_detaching_refuses_with_exit_78_and_the_reason_last(
    fake_process: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    fake_process["elevated"] = True
    with pytest.raises(SharedServerRefused) as elevated:
        detach_windows(allow_elevated=False)
    assert (str(elevated.value), elevated.value.exit_code) == (ELEVATED, EXIT_REFUSED)
    detach_windows(allow_elevated=True)

    fake_process["elevated"] = False
    fake_process["job"] = _TERMINAL_JOB
    with pytest.raises(SharedServerRefused) as in_job:
        detach_windows(allow_elevated=False)
    assert in_job.value.exit_code == EXIT_REFUSED

    fake_process["job"] = _LAUNCHER_JOB
    assert detach_windows(allow_elevated=False) == _SESSION_JOB
    # The job is logged on every start, before any reason.
    assert capsys.readouterr().err.splitlines()[-2] == (
        f"Process {_PID}: in a job of 1 process(es) [{_PID}], kill on close True, "
        "silent breakaway True"
    )


def test_a_server_that_may_serve_joins_a_job_of_its_own_and_one_that_may_not_does_not(
    fake_process: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    fake_process["elevated"] = True
    with pytest.raises(SharedServerRefused):
        detach_windows(allow_elevated=False)
    assert fake_process["joined"] == []

    fake_process["elevated"] = False
    assert detach_windows(allow_elevated=False) == _SESSION_JOB
    assert fake_process["joined"] == [_SESSION_JOB]
    assert capsys.readouterr().err.splitlines()[-1] == (
        f"Process {_PID}: in a job of its own, which every process it starts is in "
        "unless started to break away"
    )


def test_a_server_that_cannot_join_a_job_of_its_own_refuses_to_serve(
    fake_process: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied() -> int:
        raise OSError(5, "Access is denied")

    monkeypatch.setattr(_win_security, "join_new_job", denied)

    with pytest.raises(SharedServerRefused) as refused:
        detach_windows(allow_elevated=False)

    assert refused.value.exit_code == EXIT_REFUSED
    assert str(refused.value).startswith(
        "Could not put this server in a job of its own:"
    )


class _JobCalls:
    """kernel32's job calls, recorded; the job handle is 77."""

    def __init__(self, set_ok: bool) -> None:
        self.set_ok = set_ok
        self.limits: list[tuple[int, Any, int]] = []
        self.closed: list[int] = []

    def CreateJobObjectW(self, _attributes: object, _name: object) -> int:
        return 77

    def SetInformationJobObject(
        self, job: int, info_class: int, info: Any, size: int
    ) -> bool:
        assert job == 77
        self.limits.append((info_class, info._obj, size))
        return self.set_ok

    def CloseHandle(self, handle: int) -> bool:
        self.closed.append(handle)
        return True


@pytest.mark.parametrize("set_ok", [True, False])
def test_a_new_job_allows_breakaway_through_the_extended_limits(
    monkeypatch: pytest.MonkeyPatch, set_ok: bool
) -> None:
    calls = _JobCalls(set_ok)
    api = type("Win32", (), {"kernel32": calls})
    monkeypatch.setattr(_win_security, "_api", lambda: api)
    monkeypatch.setattr(
        _win_security,
        "_win_error",
        lambda code=None: OSError(87, "The parameter is incorrect"),
    )

    if set_ok:
        assert _win_security.new_job() == 77
    else:
        with pytest.raises(OSError):
            _win_security.new_job()

    # The breakaway limits are refused (ERROR_INVALID_PARAMETER) through
    # JobObjectBasicLimitInformation: only the extended class (9) takes them.
    [(info_class, limits, size)] = calls.limits
    extended = _win_security._extended_limits_type()
    assert info_class == 9
    assert type(limits) is extended
    assert size == ctypes.sizeof(extended)
    assert limits.BasicLimitInformation.LimitFlags == 0x800
    assert calls.closed == ([] if set_ok else [77])


def test_a_query_that_fails_refuses_and_names_what_failed(
    fake_process: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def bad_length() -> JobState:
        raise OSError(24, "The program issued a command but the length is incorrect")

    monkeypatch.setattr(_win_security, "own_job", bad_length)

    with pytest.raises(SharedServerRefused, match="Could not read this process's job"):
        detach_windows(allow_elevated=False)


@pytest.mark.parametrize(
    ("value", "allowed"), [("1", True), ("0", False), (None, False)]
)
def test_the_elevation_override_is_read_from_the_environment_at_start(
    monkeypatch: pytest.MonkeyPatch, value: str | None, allowed: bool, tmp_path: Path
) -> None:
    seen: list[tuple[bool, str | None, str | None]] = []

    def prepare(*, allow_elevated: bool, test_cli: str | None, **_: object) -> Any:
        seen.append((allow_elevated, test_cli, os.environ.get(ALLOW_ELEVATED_ENV)))
        raise SharedServerRefused("stop here")

    if value is None:
        monkeypatch.delenv(ALLOW_ELEVATED_ENV, raising=False)
    else:
        monkeypatch.setenv(ALLOW_ELEVATED_ENV, value)
    monkeypatch.setenv(TEST_CLI_ENV, "C:\\vibe-rs.exe")
    monkeypatch.setattr(_shared_pipe, "prepare_pipe_server", prepare)
    monkeypatch.setattr(sys, "platform", "win32")

    with pytest.raises(SharedServerRefused, match="stop here"):
        _shared_server._prepare_detached(
            build=IN_PROCESS_BUILD,
            run_dir=tmp_path / "run",
            vibe_home=tmp_path,
            timings=SharedServerTimings(),
        )
    # Read, then gone before anything else runs.
    assert seen == [(allowed, "C:\\vibe-rs.exe", None)]


class _NotListening:
    def close(self) -> None:
        pass


class _InProcessPipeSetup(PipeServerSetup):
    """A pipe setup whose listener takes no connections: what serving
    decides about the published name, without Windows.
    """

    # The directories it checked, in order.
    checked: list[Path]

    async def listen(self, on_connection: Any) -> Listening:
        return _NotListening()


@pytest.fixture
def pipe_setup(tmp_path: Path) -> Iterator[_InProcessPipeSetup]:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    endpoint = SharedEndpoint(run_dir, "k")
    published = published_path(tmp_path, "k")
    published.parent.mkdir(parents=True)
    checked: list[Path] = []
    setup = _InProcessPipeSetup(
        endpoint,
        IN_PROCESS_BUILD,
        take_lifetime_lock(endpoint.lock, wait_s=0),
        _USER,
        _OURS,
        published,
        None,
        checked.append,
    )
    setup.checked = checked
    publish(published, PublishedPipe(setup.pipe, os.getpid()), replace=True)
    try:
        yield setup
    finally:
        setup.release_lock()


def test_the_publication_says_whether_the_endpoint_is_ours(
    pipe_setup: PipeServerSetup,
) -> None:
    assert pipe_setup.address == _OURS
    assert pipe_setup.endpoint_is_ours()
    assert not pipe_setup.endpoint_is_gone()
    assert pipe_setup.lock_is_ours()

    publish(pipe_setup.published, PublishedPipe(_THEIRS, 1), replace=True)
    assert not pipe_setup.endpoint_is_ours()
    assert not pipe_setup.endpoint_is_gone()

    pipe_setup.published.unlink()
    assert not pipe_setup.endpoint_is_ours()
    assert pipe_setup.endpoint_is_gone()


async def _no_connection(_reader: Any, _writer: Any) -> None:
    raise AssertionError("no connection is expected")


@pytest.mark.asyncio
async def test_a_gone_publication_is_written_again_in_a_checked_directory(
    pipe_setup: _InProcessPipeSetup,
) -> None:
    pipe_setup.published.unlink()

    restored = await pipe_setup.restore_endpoint(_no_connection)

    # The pipe still listens: nothing to listen on again.
    assert restored is None
    assert read_published(pipe_setup.published, _USER) == PublishedPipe(
        pipe_setup.pipe, os.getpid()
    )
    assert pipe_setup.checked == [pipe_setup.published.parent]


def test_only_its_own_publication_is_removed(pipe_setup: PipeServerSetup) -> None:
    publish(pipe_setup.published, PublishedPipe(_THEIRS, 1), replace=True)
    pipe_setup.remove_endpoint()
    assert read_published(pipe_setup.published, _USER) == PublishedPipe(_THEIRS, 1)

    publish(pipe_setup.published, PublishedPipe(pipe_setup.pipe, 1), replace=True)
    pipe_setup.remove_endpoint()
    assert pipe_setup.endpoint_is_gone()


async def _no_handler(_reader: Any, _writer: Any) -> None:
    pass


def test_a_failed_listener_drains_but_still_removes_its_own_publication(
    pipe_setup: PipeServerSetup,
) -> None:
    listener = PipeListener(pipe_setup.pipe, _USER, 0, _no_handler)
    pipe_setup.listener = listener
    assert pipe_setup.endpoint_is_ours()

    listener.failed = True

    assert not pipe_setup.endpoint_is_ours()
    pipe_setup.remove_endpoint()
    assert pipe_setup.endpoint_is_gone()


@pytest.mark.asyncio
async def test_a_failed_listener_is_never_published_again(
    pipe_setup: _InProcessPipeSetup,
) -> None:
    listener = PipeListener(pipe_setup.pipe, _USER, 0, _no_handler)
    listener.failed = True
    pipe_setup.listener = listener
    pipe_setup.published.unlink()

    with pytest.raises(OSError, match="stopped accepting"):
        await pipe_setup.restore_endpoint(_no_connection)

    assert pipe_setup.endpoint_is_gone()


@pytest.mark.asyncio
async def test_closing_a_listener_before_it_ran_closes_its_first_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[int] = []
    monkeypatch.setattr(_shared_pipe, "close_instance", closed.append)
    listener = PipeListener("pipe", _USER, 7, _no_handler)

    listener.start()
    listener.close()
    await asyncio.sleep(0)
    listener.close()

    assert closed == [7]


@pytest.mark.asyncio
async def test_instances_that_keep_failing_end_in_an_error_not_a_retry_forever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: list[None] = []

    def no_instance() -> None:
        attempts.append(None)

    monkeypatch.setattr(_shared_pipe, "_INSTANCE_RETRY_S", 0)
    listener = PipeListener("pipe", _USER, 7, _no_handler)
    monkeypatch.setattr(listener, "_try_new_instance", no_instance)

    with pytest.raises(OSError, match="no shared pipe instance"):
        await listener._new_instance()

    assert len(attempts) == _shared_pipe._INSTANCE_ATTEMPTS


def test_a_publication_that_stays_unreadable_keeps_the_server_but_is_never_removed(
    pipe_setup: PipeServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An antivirus holding the file for longer than the retry: the server
    # keeps serving (its lock says the endpoint is its own), and reads it
    # again at the next self-check; it never removes a file it cannot read.
    def held(_path: Path, _user_sid: str) -> PublishedPipe | None:
        raise PermissionError(13, "sharing violation")

    monkeypatch.setattr(_shared_pipe, "read_published", held)

    assert pipe_setup.endpoint_is_ours()
    pipe_setup.remove_endpoint()
    assert pipe_setup.published.exists()


@pytest.mark.asyncio
async def test_the_self_check_keeps_serving_through_an_unreadable_publication(
    pipe_setup: PipeServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    def held(_path: Path, _user_sid: str) -> PublishedPipe | None:
        raise PermissionError(13, "sharing violation")

    monkeypatch.setattr(_shared_pipe, "read_published", held)
    listener = SharedListenerServer(
        EchoHost(), pipe_setup, self_check_interval_s=0.01, sessions=no_sessions
    )
    serving = asyncio.create_task(listener.serve())
    try:
        # Twenty self-checks: a replaced endpoint would have stopped it.
        await asyncio.sleep(0.2)
        assert not serving.done()
    finally:
        listener.stop()
        await asyncio.wait_for(serving, 10)
    assert listener.exit_reason == "stop"


def test_removing_the_publication_waits_out_a_reader_holding_it(
    pipe_setup: PipeServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_unlink = Path.unlink
    held = [PermissionError(32, "sharing violation")]

    def unlink(path: Path, missing_ok: bool = False) -> None:
        if held:
            raise held.pop()
        real_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)

    # Retried on a thread: the event loop never waits for the reader.
    pipe_setup.remove_endpoint()
    assert pipe_setup.removing is not None
    pipe_setup.wait_for_removal()

    assert held == []
    assert pipe_setup.endpoint_is_gone()


def test_releasing_the_lock_removes_a_name_published_again_after_the_shutdown(
    pipe_setup: PipeServerSetup,
) -> None:
    # A republish the cancelled idle exit left running ended after the
    # shutdown removed the publication.
    pipe_setup.remove_endpoint()
    publish(
        pipe_setup.published, PublishedPipe(pipe_setup.pipe, os.getpid()), replace=False
    )

    pipe_setup.release_lock()
    # The fixture releases it too.
    pipe_setup.lock_fd = os.open(pipe_setup.endpoint.lock, os.O_RDONLY)

    assert not pipe_setup.published.exists()


@pytest.mark.asyncio
async def test_nothing_is_published_once_the_lock_is_released(
    pipe_setup: PipeServerSetup,
) -> None:
    pipe_setup.remove_endpoint()
    pipe_setup.released = True

    with pytest.raises(OSError, match="stopping"):
        await pipe_setup.restore_endpoint(_no_handler)

    assert not pipe_setup.published.exists()


@pytest.mark.asyncio
async def test_a_removal_still_retrying_ends_before_the_name_is_published_again(
    pipe_setup: PipeServerSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_unlink = Path.unlink
    held = [PermissionError(32, "sharing violation")] * 3

    def unlink(path: Path, missing_ok: bool = False) -> None:
        if held:
            raise held.pop()
        real_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    pipe_setup.remove_endpoint()

    # The idle exit was cancelled: the name is published again, never
    # removed by the late retry.
    await pipe_setup.restore_endpoint(_no_handler)

    assert held == []
    assert read_published(pipe_setup.published, _USER) == PublishedPipe(
        pipe_setup.pipe, os.getpid()
    )


class _Writer:
    def __init__(self, **extra: Any) -> None:
        self._extra = extra

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        return self._extra.get(name, default)


@pytest.mark.parametrize(
    ("sid", "same_user"), [(_USER, True), (_OTHER, False), (None, False)]
)
def test_a_pipe_peer_is_the_same_user_only_with_the_servers_sid(
    pipe_setup: PipeServerSetup, sid: str | None, same_user: bool
) -> None:
    writer = _Writer(vibe_pipe_client_pid=4242, vibe_pipe_client_sid=sid)

    peer = pipe_setup.peer(writer)  # pyright: ignore[reportArgumentType]

    assert (peer.same_user, peer.user, peer.pid, peer.sock) == (
        same_user,
        sid,
        4242,
        None,
    )


def test_a_pipe_peer_is_checked_through_the_process_the_listener_holds(
    pipe_setup: PipeServerSetup,
) -> None:
    held = _Writer(
        vibe_pipe_client_pid=4242,
        vibe_pipe_client_sid=_USER,
        vibe_pipe_client_process=7,
    )
    not_held = _Writer(vibe_pipe_client_pid=4242, vibe_pipe_client_sid=_USER)

    peer = pipe_setup.peer(held)  # pyright: ignore[reportArgumentType]
    assert peer.connected is not None
    assert pipe_setup.peer(not_held).connected is None  # pyright: ignore[reportArgumentType]
    # A pipe has no queue: each client is handed over as it connects.
    assert pipe_setup.take_queued() == []


# When the server accepted the client, in 100 ns since 1601.
_ACCEPTED = 134_000_000_000_000_000


class _Client:
    """Made-up Win32 answers about a pipe's client process."""

    def __init__(
        self,
        *,
        pid: int | None = 4242,
        opens: bool = True,
        connected: bool = True,
        sid: str | None = _USER,
        created: int = _ACCEPTED - 1,
    ) -> None:
        self.pid, self.opens, self.connected, self.sid = pid, opens, connected, sid
        self.created = created
        self.closed: list[int] = []

    def calls(self) -> ClientCalls:
        return ClientCalls(
            self._client_pid,
            self._open_process,
            lambda _pipe: self.connected,
            self._user_sid,
            self.closed.append,
            lambda: _ACCEPTED,
            lambda _process: self.created,
        )

    def _client_pid(self, _pipe: int) -> int:
        if self.pid is None:
            raise OSError(233, "No process is on the other end of the pipe")
        return self.pid

    def _open_process(self, _pid: int) -> int:
        if not self.opens:
            raise OSError(5, "Access is denied")
        return 7

    def _user_sid(self, _process: int) -> str:
        if self.sid is None:
            raise OSError(5, "Access is denied")
        return self.sid


def test_a_pipe_client_is_held_with_its_sid() -> None:
    client = _Client()

    opened = open_client(3, calls=client.calls())

    assert (opened.pid, opened.sid, opened.process) == (4242, _USER, 7)
    opened.close()
    opened.close()
    assert client.closed == [7]


@pytest.mark.parametrize(
    ("client", "pid"),
    [
        # Gone once opened: its pid may name another process.
        (_Client(connected=False), 4242),
        # Its pid names a process created after the accept.
        (_Client(created=_ACCEPTED + 1), 4242),
        (_Client(sid=None), 4242),
        (_Client(opens=False), 4242),
        (_Client(pid=None), None),
    ],
    ids=[
        "gone",
        "created after the accept",
        "token unreadable",
        "cannot open",
        "no pid",
    ],
)
def test_a_pipe_client_the_server_cannot_hold_has_no_sid(
    client: _Client, pid: int | None
) -> None:
    opened = open_client(3, calls=client.calls())

    assert (opened.pid, opened.sid, opened.process) == (pid, None, None)
    assert client.closed == ([7] if client.opens and client.pid else [])


async def _until(condition: Any) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_the_self_check_republishes_a_gone_name_and_drains_on_another_pipe(
    pipe_setup: PipeServerSetup,
) -> None:
    listener = SharedListenerServer(
        EchoHost(), pipe_setup, self_check_interval_s=0.01, sessions=no_sessions
    )
    serving = asyncio.create_task(listener.serve())

    pipe_setup.published.unlink()
    await _until(pipe_setup.endpoint_is_ours)
    assert not serving.done()

    publish(pipe_setup.published, PublishedPipe(_THEIRS, 1), replace=True)
    # No client is connected: it stops at once, and leaves their name.
    await asyncio.wait_for(serving, 10)
    assert read_published(pipe_setup.published, _USER) == PublishedPipe(_THEIRS, 1)


_READ_EXECUTE = 0x1200A9
_DELETE_CHILD = 0x40
_GENERIC_WRITE = 0x40000000
_INHERIT_ONLY = 0x0B  # OI | CI | IO
_INHERITED = 0x13  # OI | CI | INHERITED


@pytest.mark.parametrize(
    ("info", "problem"),
    [
        # What a home under the user's profile inherits.
        (
            _info(
                _allow(SYSTEM_SID, flags=0x03),
                _allow(_ADMINISTRATORS, flags=0x03),
                _allow(_USER, flags=0x03),
                _allow(_CREATOR_OWNER, flags=_INHERIT_ONLY),
            ),
            None,
        ),
        # What it inherits from a folder Python's mkdtemp or mkdir(0o700)
        # made (VIBE-7278): OWNER RIGHTS grants only the owner, the user.
        (
            _info(
                _allow(SYSTEM_SID, flags=_INHERITED),
                _allow(_ADMINISTRATORS, flags=_INHERITED),
                _allow(_OWNER_RIGHTS, flags=_INHERITED),
            ),
            None,
        ),
        # Set on the folder itself, not inherited: still only the owner.
        (_info(_allow(_OWNER_RIGHTS)), None),
        (_info(_allow(_OWNER_RIGHTS), owner=_OTHER), f"belongs to {_OTHER}"),
        # Reading and listing it changes nothing in it.
        (_info(_allow(_USER), Ace(_ALLOW, 0, _READ_EXECUTE, _USERS)), None),
        (_info(Ace(_DENY, 0, 0x1F01FF, _EVERYONE), _allow(_USER)), None),
        # Inherit-only: nothing on the directory itself.
        (_info(_allow(_USER), _allow(_OTHER, flags=_INHERIT_ONLY)), None),
        (_info(_allow(_USER), owner=_OTHER), f"belongs to {_OTHER}"),
        (_info(_allow(_USER), owner=_ADMINISTRATORS), f"belongs to {_ADMINISTRATORS}"),
        (SecurityInfo(_USER, None), "no access control list"),
        (_info(_allow(_USER), _allow(_EVERYONE)), f"lets {_EVERYONE} write"),
        (
            _info(_allow(_USER), Ace(_ALLOW, 0, _DELETE_CHILD, _USERS)),
            f"lets {_USERS} write",
        ),
        (
            _info(_allow(_USER), Ace(_ALLOW, 0, _GENERIC_WRITE, _OTHER)),
            f"lets {_OTHER} write",
        ),
        (_info(Ace(_OBJECT_ALLOW, 0, 0x1F01FF, "")), "lets an unknown account write"),
    ],
)
def test_a_shared_parent_passes_only_when_no_one_else_may_change_it(
    info: SecurityInfo, problem: str | None
) -> None:
    found = shared_parent_problem(info, _USER)

    if problem is None:
        assert found is None
    else:
        assert found is not None
        assert problem in found


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        (_directory(_allow(_USER), is_reparse_point=True), "link or a junction"),
        (_directory(_allow(_USER), is_directory=False), "not a directory"),
        (_directory(_allow(_USER), owner=_OTHER), f"belongs to {_OTHER}"),
        # What an elevated Vibe made: the refusal says how to get out of it.
        (
            _directory(_allow(_USER), owner=_ADMINISTRATORS),
            rf"belongs to Administrators \({_ADMINISTRATORS}\), as when an "
            "elevated Vibe made it: close every Vibe, then delete that folder$",
        ),
        (_directory(_allow(_USER), _allow(_EVERYONE)), f"lets {_EVERYONE} write"),
    ],
)
def test_a_shared_parent_is_refused_never_fixed(
    tmp_path: Path, state: DirectoryState, reason: str
) -> None:
    directories = _FakeDirectories()
    directories.states[tmp_path] = state

    with pytest.raises(RunDirRejected, match=reason):
        check_shared_parent_dir(tmp_path, _USER, state=directories.state)
    assert directories.states[tmp_path] == state


def test_a_shared_parent_that_cannot_be_read_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RunDirRejected, match="cannot be read"):
        check_shared_parent_dir(tmp_path, _USER, state=_FakeDirectories().state)


def test_a_shared_parent_with_profile_permissions_passes(tmp_path: Path) -> None:
    directories = _FakeDirectories()
    directories.states[tmp_path] = _directory(
        _allow(SYSTEM_SID), _allow(_ADMINISTRATORS), _allow(_USER)
    )

    check_shared_parent_dir(tmp_path, _USER, state=directories.state)
