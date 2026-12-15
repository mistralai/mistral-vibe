from __future__ import annotations

import asyncio
import os
from pathlib import Path, PureWindowsPath
import shutil
import stat
import sys
from types import SimpleNamespace

import pytest

from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.utils import api_keys, keyring_reads, session_environment
from vibe.utils.api_keys import (
    ApiKeySource,
    credential_set,
    resolve_api_key_with_origin,
)
from vibe.utils.session_environment import (
    SessionEnvironment,
    base_environ_for,
    credential_variables,
    current_session_environment,
    environ_snapshot,
    fallback_cwd,
    session_environ,
    session_getenv,
    session_search_path,
    session_which,
    using_session_environment,
)


def credential_value(name: str) -> str | None:
    """``name`` as a session reads a credential variable alone."""
    found = credential_set((name,))
    return None if found is None else found[name]


def _write_dotenv(text: str) -> Path:
    path = GLOBAL_ENV_FILE.path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_a_client_environment_never_holds_the_server_private_variables() -> None:
    """*Prepare*: A client environment with the shared server's own variables.
    *Do*: Take it as a session environment.
    *Assert*: ``VIBE_APP_SERVER_*`` and ``VIBE_SHARED_*`` are gone, in any case;
      the rest is kept.
    """
    # Do
    environment = SessionEnvironment.from_client(
        {
            "PATH": "/client/bin",
            "VIBE_APP_SERVER_CMD": "x",
            "vibe_shared_run_dir": "y",
            "VIBE_ACTIVE_MODEL": "devstral",
        },
        "/work/a",
    )

    # Assert
    assert dict(environment.vars) == {
        "PATH": "/client/bin",
        "VIBE_ACTIVE_MODEL": "devstral",
    }
    # Resolved: on Windows that adds the current drive.
    assert environment.cwd == Path("/work/a").resolve()


def test_without_a_session_environment_the_process_one_applies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A process variable, no session environment.
    *Do*: Read it as a session would.
    *Assert*: The process's own environment answers, as in a private server.
    """
    monkeypatch.setenv("P5_PROCESS", "process")

    assert current_session_environment() is None
    assert session_environ()["P5_PROCESS"] == "process"
    assert credential_value("P5_PROCESS") == "process"


def test_a_session_environment_replaces_the_process_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A process variable and a session environment without it.
    *Do*: Read both names inside the session, and in a task it starts.
    *Assert*: Only the session's variables are seen, the task inherits them,
      and the process's come back outside.
    """
    # Prepare
    monkeypatch.setenv("P5_PROCESS", "process")
    environment = SessionEnvironment.from_client({"P5_SESSION": "session"})

    async def read_in_task() -> str | None:
        return session_environ().get("P5_SESSION")

    # Do
    with using_session_environment(environment):
        inside = dict(session_environ())
        in_task = asyncio.run(read_in_task())

    # Assert
    assert inside == {"P5_SESSION": "session"}
    assert in_task == "session"
    assert session_environ().get("P5_PROCESS") == "process"


def test_a_session_base_for_children_is_its_environment_else_the_process_child_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A process variable, and a session environment without it.
    *Do*: Take the base the harness reads at each command, with and without
      the session environment.
    *Assert*: With one, its variables and a stable base (a model switch keeps
      it); without, the process's ``child_process_environ``.
    """
    # Prepare
    monkeypatch.setenv("P5_PROCESS", "process")
    environment = SessionEnvironment.from_client({"P5_SESSION": "session"})

    # Do
    session_base = base_environ_for(environment)
    process_base = base_environ_for(None)

    # Assert
    assert dict(session_base()) == {"P5_SESSION": "session"}
    assert session_base == base_environ_for(environment)
    assert process_base is api_keys.child_process_environ
    assert process_base()["P5_PROCESS"] == "process"


def test_a_session_credential_comes_from_its_environment_then_the_current_dotenv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A shared server's process, whose own keys were removed at
      start; a ``.env`` key; and a session with a key of its own for one
      variable only.
    *Do*: Read both variables, then change ``.env`` and read again.
    *Assert*: The session's key wins, the other comes from the current ``.env``.
    """
    # Prepare
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("OTHER_API_KEY", raising=False)
    monkeypatch.setattr(keyring_reads, "get_api_key_from_keyring", lambda _name: None)
    dotenv = _write_dotenv("MISTRAL_API_KEY=dotenv-key\nOTHER_API_KEY=dotenv-one\n")
    environment = SessionEnvironment.from_client({"MISTRAL_API_KEY": "session-key"})

    with using_session_environment(environment):
        # Do
        first = (credential_value("MISTRAL_API_KEY"), credential_value("OTHER_API_KEY"))
        dotenv.write_text("OTHER_API_KEY=dotenv-two-longer\n", encoding="utf-8")
        second = credential_value("OTHER_API_KEY")
        dotenv.unlink()
        third = credential_value("OTHER_API_KEY")

    # Assert
    assert first == ("session-key", "dotenv-one")
    assert second == "dotenv-two-longer"
    assert third is None


def test_a_credential_set_never_mixes_two_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: AWS keys in ``.env`` with a session token; a client exporting
      a key pair without a token, and another exporting only a key id.
    *Do*: Read the AWS set in each client's session.
    *Assert*: The first gets its own pair and no token; the second, whose
      environment lacks the secret, gets ``.env``'s whole set.
    """
    # Prepare
    names = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(keyring_reads, "get_api_key_from_keyring", lambda _name: None)
    _write_dotenv(
        "AWS_ACCESS_KEY_ID=file-id\n"
        "AWS_SECRET_ACCESS_KEY=file-secret\n"
        "AWS_SESSION_TOKEN=file-token\n"
    )
    pair = SessionEnvironment.from_client({
        "AWS_ACCESS_KEY_ID": "client-id",
        "AWS_SECRET_ACCESS_KEY": "client-secret",
    })
    key_id_only = SessionEnvironment.from_client({"AWS_ACCESS_KEY_ID": "lone-id"})

    # Do
    results = []
    for environment in (pair, key_id_only):
        with using_session_environment(environment):
            results.append(credential_set(names[:2], names[2:]))

    # Assert
    assert results == [
        {"AWS_ACCESS_KEY_ID": "client-id", "AWS_SECRET_ACCESS_KEY": "client-secret"},
        {
            "AWS_ACCESS_KEY_ID": "file-id",
            "AWS_SECRET_ACCESS_KEY": "file-secret",
            "AWS_SESSION_TOKEN": "file-token",
        },
    ]


@pytest.mark.asyncio
async def test_a_key_only_the_process_has_is_invisible_to_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Keys the shared server inherited from the terminal that
      started it (terminal A), a key setup holds in the process, and a
      session of terminal B, whose environment sets none of them.
    *Do*: Resolve them in B's session, and report its provider's source.
    *Assert*: A's keys are never seen; the held key still answers.
    """
    from vibe.app_server import _provider_auth
    from vibe.app_server._provider_auth import active_credential_source
    from vibe.core.config import ProviderConfig
    from vibe.core.types import Backend

    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "terminal-a")
    monkeypatch.setenv("GITHUB_TOKEN", "terminal-a-github")
    monkeypatch.delenv("HELD_API_KEY", raising=False)
    monkeypatch.setattr(keyring_reads, "get_api_key_from_keyring", lambda _name: None)
    monkeypatch.setattr(
        _provider_auth,
        "probe_env_file",
        lambda _path, _var: _provider_auth.SourceProbe(value=None),
    )
    monkeypatch.setattr(
        _provider_auth,
        "probe_keyring",
        lambda _var: _provider_auth.SourceProbe(value=None),
    )
    provider = ProviderConfig(
        name="mistral-like",
        api_base="https://models.example.test/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.GENERIC,
    )
    environment = SessionEnvironment.from_client({"PATH": "/bin"})
    api_keys.hold_process_api_key("HELD_API_KEY", "held")
    try:
        # Do
        with using_session_environment(environment):
            mistral = resolve_api_key_with_origin("MISTRAL_API_KEY", allow_oidc=False)
            github = credential_value("GITHUB_TOKEN")
            held = credential_value("HELD_API_KEY")
            source = await active_credential_source(provider)
    finally:
        api_keys.release_process_api_key("HELD_API_KEY")

    # Assert
    assert mistral is None
    assert github is None
    assert held == "held"
    assert source is None


def test_setup_status_reports_the_clients_key_never_the_process_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A key the shared server inherited from terminal A, and the
      sessions of terminal B without a key and of terminal C with its own.
    *Do*: Assess the auth state (``setup/status``) in B's, then C's session.
    *Assert*: B is signed out, never signed in with A's key; C is signed in
      with its environment key.
    """
    from vibe.core.config import ProviderConfig
    from vibe.core.types import Backend
    from vibe.setup.auth import auth_state
    from vibe.setup.auth.auth_state import AuthStateKind, assess_auth_state

    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "terminal-a")
    monkeypatch.setattr(auth_state, "get_api_key_from_keyring", lambda _name: None)
    provider = ProviderConfig(
        name="mistral-like",
        api_base="https://models.example.test/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.GENERIC,
    )
    terminal_b = SessionEnvironment.from_client({"PATH": "/bin"})
    terminal_c = SessionEnvironment.from_client({"MISTRAL_API_KEY": "terminal-c"})

    # Do
    with using_session_environment(terminal_b):
        b_state = assess_auth_state(provider)
    with using_session_environment(terminal_c):
        c_state = assess_auth_state(provider)

    # Assert
    assert b_state.kind is AuthStateKind.SIGNED_OUT
    assert c_state.kind is AuthStateKind.PROCESS_ENV


def test_api_key_resolution_reads_the_session_then_dotenv_then_the_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A shared server's process, whose own key was removed at
      start; a keyring key; and a session without a key.
    *Do*: Resolve the key with no ``.env``, then with one.
    *Assert*: The keyring answers first, the ``.env`` once it holds the key,
      each reported with its source.
    """
    # Prepare
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(
        keyring_reads, "get_api_key_from_keyring", lambda _name: "keyring-key"
    )
    environment = SessionEnvironment.from_client({"PATH": "/bin"})

    with using_session_environment(environment):
        # Do
        from_keyring = resolve_api_key_with_origin("MISTRAL_API_KEY", allow_oidc=False)
        _write_dotenv("MISTRAL_API_KEY=dotenv-key\n")
        from_dotenv = resolve_api_key_with_origin("MISTRAL_API_KEY", allow_oidc=False)

    # Assert
    assert from_keyring is not None
    assert from_keyring[0] == "keyring-key"
    assert from_keyring[1].source is ApiKeySource.KEYRING
    assert from_dotenv is not None
    assert from_dotenv[0] == "dotenv-key"
    assert from_dotenv[1].source is ApiKeySource.ENV_FILE


def test_a_session_key_comes_before_one_the_process_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A key setup holds in the process, and a session with its own.
    *Do*: Resolve the key in the session, then outside it.
    *Assert*: The session's key, reported as an environment key; outside, the
      held key.
    """
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    api_keys.hold_process_api_key("MISTRAL_API_KEY", "held-key")
    try:
        environment = SessionEnvironment.from_client({"MISTRAL_API_KEY": "client"})
        with using_session_environment(environment):
            inside = resolve_api_key_with_origin("MISTRAL_API_KEY", allow_oidc=False)
        outside = api_keys.resolve_api_key("MISTRAL_API_KEY", allow_oidc=False)
    finally:
        api_keys.release_process_api_key("MISTRAL_API_KEY")

    assert inside is not None
    assert inside[0] == "client"
    assert inside[1].source is ApiKeySource.ENVIRONMENT
    assert outside == "held-key"


def test_a_key_the_process_holds_is_never_read_as_a_set_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: No session environment, no ``MISTRAL_API_KEY`` exported, and
      a key setup holds in the process.
    *Do*: Read the variable as a session would, ask whether the shell set it,
      and build a child's base.
    *Assert*: The read and the shell check see no variable; only the child's
      base carries the held key.
    """
    from vibe.setup.auth._auth_mechanism import has_explicit_shell_api_key

    # Prepare
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    api_keys.hold_process_api_key("MISTRAL_API_KEY", "held-key")
    try:
        # Do
        read = session_getenv("MISTRAL_API_KEY")
        set_by_shell = has_explicit_shell_api_key("MISTRAL_API_KEY")
        child_has_key = session_environ().get("MISTRAL_API_KEY") == "held-key"
    finally:
        api_keys.release_process_api_key("MISTRAL_API_KEY")

    # Assert
    assert read is None
    assert not set_by_shell
    assert child_has_key


def test_the_connection_policy_carries_its_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A connection environment with its own key.
    *Do*: Resolve the key inside the connection's policy, then outside.
    *Assert*: Inside, the connection's key; outside, the process's.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "process-key")
    environment = SessionEnvironment.from_client({"MISTRAL_API_KEY": "client-key"})

    with api_keys.connection_api_key_policy(
        allow_cli_oidc=False, environment=environment
    ):
        inside = api_keys.resolve_api_key("MISTRAL_API_KEY")

    assert inside == "client-key"
    assert api_keys.resolve_api_key("MISTRAL_API_KEY", allow_oidc=False) == (
        "process-key"
    )


def test_on_windows_a_client_variable_is_found_whatever_its_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Windows client that sends ``Path`` and ``ComSpec``.
    *Do*: Look them up as ``PATH`` and ``COMSPEC``.
    *Assert*: Both are found, as ``os.environ`` finds them on Windows.
    """
    monkeypatch.setattr("vibe.utils.session_environment.sys.platform", "win32")

    environment = SessionEnvironment.from_client({
        "Path": r"C:\client\bin",
        "ComSpec": r"C:\Windows\cmd.exe",
    })

    assert environment.get("PATH") == r"C:\client\bin"
    assert environment.vars.get("COMSPEC") == r"C:\Windows\cmd.exe"
    assert "path" in environment.vars


def test_process_wide_settings_never_come_from_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: The process trusts the system store; a client sends the
      opposite, a log level, and a setting of its own.
    *Do*: Read the variables its settings layer gets.
    *Assert*: TLS trust, the client certificate and the log level are the
      process's; the client's other setting is kept.
    """
    monkeypatch.setenv("VIBE_ENABLE_SYSTEM_TRUST_STORE", "true")
    monkeypatch.delenv("VIBE_LOG_LEVEL", raising=False)
    environment = SessionEnvironment.from_client({
        "VIBE_ENABLE_SYSTEM_TRUST_STORE": "false",
        "VIBE_CLIENT_CERT": "/client/cert.pem",
        "vibe_log_level": "DEBUG",
        "VIBE_ACTIVE_MODEL": "devstral",
    })

    assert environment.settings_variables() == {
        "VIBE_ACTIVE_MODEL": "devstral",
        "VIBE_ENABLE_SYSTEM_TRUST_STORE": "true",
    }


def test_a_client_environment_drops_the_hidden_windows_drive_variables() -> None:
    environment = SessionEnvironment.from_client({"=C:": r"C:\work", "PATH": "/bin"})

    assert dict(environment.vars) == {"PATH": "/bin"}


def test_the_fallback_folder_is_the_client_folder_then_the_process_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A process working in one folder; a client started in another,
      and one that sent no folder.
    *Do*: Read the fallback folder for each, and with no session environment.
    *Assert*: The client's folder when it sent one, else the process's.
    """
    process_folder = tmp_path / "process"
    process_folder.mkdir()
    monkeypatch.chdir(process_folder)
    with_folder = SessionEnvironment.from_client({}, tmp_path / "client")
    without_folder = SessionEnvironment.from_client({})

    with using_session_environment(with_folder):
        from_client = fallback_cwd()
    with using_session_environment(without_folder):
        from_process = fallback_cwd()

    assert from_client == tmp_path / "client"
    assert from_process == Path.cwd()
    assert fallback_cwd() == Path.cwd()


def test_the_client_folder_is_resolved_once_for_every_reader(tmp_path: Path) -> None:
    """*Prepare*: A client that sends its folder with a ``..`` segment.
    *Do*: Read the fallback folder.
    *Assert*: The resolved folder, as the session folders and config keys use.
    """
    (tmp_path / "client").mkdir()
    environment = SessionEnvironment.from_client(
        {}, tmp_path / "elsewhere" / ".." / "client"
    )

    with using_session_environment(environment):
        folder = fallback_cwd()

    assert folder == (tmp_path / "client").resolve()


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges")
def test_a_client_folder_that_is_a_symlink_loop_is_kept_as_sent(tmp_path: Path) -> None:
    """*Prepare*: A client folder that is a symlink to itself, which no
      resolve can follow.
    *Do*: Build the client's environment.
    *Assert*: It is built, with the folder as the client sent it.
    """
    loop = tmp_path / "loop"
    loop.symlink_to(loop)

    environment = SessionEnvironment.from_client({}, str(loop))

    assert environment.cwd == loop


def test_credential_variables_prefer_the_credentials_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MISTRAL_PROJECT_ID", "process-ambient")
    bound = SimpleNamespace(
        session_environment=SessionEnvironment.from_client({
            "MISTRAL_PROJECT_ID": "client-terminal"
        })
    )
    unbound = SimpleNamespace(session_environment=None)
    other_env = SessionEnvironment.from_client({"MISTRAL_PROJECT_ID": "other-terminal"})

    assert credential_variables(unbound)["MISTRAL_PROJECT_ID"] == "process-ambient"
    with using_session_environment(other_env):
        assert credential_variables(bound)["MISTRAL_PROJECT_ID"] == "client-terminal"
        assert credential_variables(None)["MISTRAL_PROJECT_ID"] == "other-terminal"


def test_programs_are_looked_up_on_the_clients_path_else_the_os_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A process ``PATH``; clients that send a ``PATH`` or none.
    *Do*: Ask where a session's programs are looked up.
    *Assert*: The client's ``PATH``, the OS default when it sent none, and
        ``None`` (the process's) without a session environment; relative
        folders, which would name the server's working folder, are dropped and
        quoted ones unquoted.
    """
    monkeypatch.setenv("PATH", "/process/bin")

    assert session_search_path() is None
    with using_session_environment(
        SessionEnvironment.from_client({"PATH": "/client/bin"})
    ):
        assert session_search_path() == "/client/bin"
    with using_session_environment(SessionEnvironment.from_client({})):
        # Windows' starts with ``.``, which is dropped.
        assert session_search_path() == os.pathsep.join(
            folder for folder in os.defpath.split(os.pathsep) if os.path.isabs(folder)
        )
    relative = os.pathsep.join(["/client/bin", "bin", ".", "", '"/quoted"'])
    with using_session_environment(SessionEnvironment.from_client({"PATH": relative})):
        assert session_search_path() == os.pathsep.join(["/client/bin", "/quoted"])


@pytest.mark.skipif(sys.platform == "win32", reason="Windows simulated on POSIX")
def test_a_session_program_is_never_found_in_the_servers_working_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Windows, where ``shutil.which`` searches the working folder
        first; a ``tool.exe`` in the server's working folder and one on the
        client's ``PATH``.
    *Do*: Look ``tool`` up for the client's session.
    *Assert*: The client's, where ``shutil.which(path=...)`` alone takes the
        working folder's.
    """

    # Prepare
    def program(folder: Path) -> Path:
        folder.mkdir(parents=True)
        path = folder / "tool.EXE"
        path.write_text("", encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    program(tmp_path / "server-cwd")
    client_tool = program(tmp_path / "client")
    monkeypatch.chdir(tmp_path / "server-cwd")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "_win_path_needs_curdir", lambda *_: True)
    monkeypatch.setenv("PATHEXT", ".EXE")
    client = SessionEnvironment.from_client({"PATH": str(client_tool.parent)})

    # Do / Assert
    assert shutil.which("tool", path=str(client_tool.parent)) != str(client_tool)
    with using_session_environment(client):
        assert session_which("tool") == str(client_tool)


def test_a_folder_without_a_drive_is_not_a_session_program_folder_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Windows paths: a client ``PATH`` with a folder on a drive,
        one with a root but no drive, and a relative one.
    *Do*: Ask where the session's programs are looked up.
    *Assert*: Only the folder on a drive: the others would be resolved on
        the server's current drive or working folder, not the client's.
    """
    monkeypatch.setattr(session_environment, "Path", PureWindowsPath)
    monkeypatch.setattr(os, "pathsep", ";")
    client = SessionEnvironment.from_client({"PATH": r"C:\Tools;\Tools\bin;/x;bin"})

    with using_session_environment(client):
        assert session_search_path() == r"C:\Tools"


class _VanishingEnviron(dict[str, str]):
    """Lists a variable that another thread deletes before it is read."""

    def __iter__(self):
        yield from (*super().__iter__(), "GONE")


def test_a_snapshot_omits_a_variable_deleted_while_it_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "environ", _VanishingEnviron(KEPT="1"))

    assert environ_snapshot() == {"KEPT": "1"}
