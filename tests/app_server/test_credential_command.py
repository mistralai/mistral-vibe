"""A provider's ``credential_command``: run, cached, and run again when refused."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sys
from typing import TYPE_CHECKING

import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.core.config import ModelConfig, ProviderConfig

if TYPE_CHECKING:
    from collections.abc import Mapping

    from vibe.core.config import VibeConfigSchema

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from mistralai_vibe_local_harness.vibe import (
    ProviderAuthRequired,
    ProviderCredentialSnapshot,
)
from vibe.app_server import _credential_command as credential_command
from vibe.app_server._credential_command import (
    CREDENTIAL_COMMANDS,
    CredentialCommandError,
    CredentialCommands,
    command_to_launch,
    parse_command_output,
)
from vibe.app_server._provider_auth import build_provider_auth_view
from vibe.app_server._provider_credentials import ProviderCredentialService
from vibe.app_server.provider_auth import ProviderAuthKind

# Prints the next token of a counter file, one per run: "token-1", "token-2"...
_COUNTING_SCRIPT = """
import pathlib, sys
counter = pathlib.Path(sys.argv[1])
runs = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(runs))
print(f"token-{runs}")
"""


def _counting_command(tmp_path: Path) -> list[str]:
    return [sys.executable, "-c", _COUNTING_SCRIPT, str(tmp_path / "runs")]


def _runs(tmp_path: Path) -> int:
    counter = tmp_path / "runs"
    return int(counter.read_text()) if counter.exists() else 0


def _provider(command: list[str], *, api_style: str = "openai") -> ProviderConfig:
    return ProviderConfig(
        name="bedrock",
        api_base="https://bedrock.example/v1",
        api_style=api_style,
        credential_command=command,
    )


def _config(provider: ProviderConfig) -> VibeConfigSchema:
    return build_test_vibe_config(
        providers=[provider],
        models=[ModelConfig(name="model", provider=provider.name, alias="model")],
        active_model="model",
    )


def _service(provider: ProviderConfig) -> ProviderCredentialService:
    return ProviderCredentialService(FakeConfigOrchestrator(_config(provider)))


@pytest.fixture(autouse=True)
def _forget_cached_commands(tmp_path: Path) -> None:
    CREDENTIAL_COMMANDS.invalidate(_counting_command(tmp_path))


@pytest.mark.asyncio
async def test_the_command_runs_once_and_its_token_is_reused(tmp_path: Path) -> None:
    """*Prepare*: A provider whose credential command prints a new token on
      every run.
    *Do*: Resolve twice.
    *Assert*: The command ran once; both resolutions carry its bearer token.
    """
    # Prepare
    service = _service(_provider(_counting_command(tmp_path)))

    # Do
    first = await service.resolve()
    second = await service.resolve()

    # Assert
    assert isinstance(first, ProviderCredentialSnapshot)
    assert isinstance(second, ProviderCredentialSnapshot)
    assert first.token == second.token == "token-1"
    assert first.headers == {"Authorization": "Bearer token-1"}
    assert _runs(tmp_path) == 1


@pytest.mark.asyncio
async def test_a_refused_token_runs_the_command_again(tmp_path: Path) -> None:
    """*Prepare*: A resolved token from the command.
    *Do*: Report that the provider refused it with a 401, and resolve again.
    *Assert*: The command ran again and the new token has a new revision.
    """
    # Prepare
    service = _service(_provider(_counting_command(tmp_path)))
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)

    # Do
    await service.reject(observed_revision=sent.revision, reason="http_unauthorized")
    fresh = await service.resolve()

    # Assert
    assert isinstance(fresh, ProviderCredentialSnapshot)
    assert fresh.token == "token-2"
    assert fresh.revision != sent.revision
    assert _runs(tmp_path) == 2


@pytest.mark.asyncio
async def test_a_403_keeps_the_command_token(tmp_path: Path) -> None:
    """*Prepare*: A resolved token from the command.
    *Do*: Report that the provider refused the request with a 403, and resolve
      again.
    *Assert*: The command did not run again and the same token is offered: a
      403 refuses the account or the request, as for any other provider.
    """
    # Prepare
    service = _service(_provider(_counting_command(tmp_path)))
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)

    # Do
    await service.reject(observed_revision=sent.revision, reason="http_forbidden")
    again = await service.resolve()

    # Assert
    assert isinstance(again, ProviderCredentialSnapshot)
    assert again.revision == sent.revision
    assert _runs(tmp_path) == 1


@pytest.mark.asyncio
async def test_a_command_that_prints_the_refused_token_again_is_not_sent(
    tmp_path: Path,
) -> None:
    """*Prepare*: A command that always prints the same token.
    *Do*: Report a 401 for it and resolve again.
    *Assert*: A rejected state that names the command, not the same token.
    """
    # Prepare
    command = [sys.executable, "-c", "print('same')", str(tmp_path)]
    service = _service(_provider(command))
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)

    # Do
    await service.reject(observed_revision=sent.revision, reason="http_unauthorized")
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "rejected"
    assert "credential command" in result.message
    CREDENTIAL_COMMANDS.invalidate(command)


@pytest.mark.asyncio
async def test_a_token_renewed_after_a_withheld_one_is_picked_up(
    tmp_path: Path,
) -> None:
    """*Prepare*: A command that prints the token stored in a file, a 401 for
      it, and a resolution that withheld it because the command printed it
      again.
    *Do*: Renew the stored token, as its user would, and resolve again.
    *Assert*: The renewed token, without a restart.
    """
    # Prepare
    stored = tmp_path / "token"
    stored.write_text("old")
    command = [
        sys.executable,
        "-c",
        "import pathlib, sys; print(pathlib.Path(sys.argv[1]).read_text())",
        str(stored),
    ]
    service = _service(_provider(command))
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)
    await service.reject(observed_revision=sent.revision, reason="http_unauthorized")
    assert isinstance(await service.resolve(), ProviderAuthRequired)

    # Do
    stored.write_text("new")
    renewed = await service.resolve()

    # Assert
    assert isinstance(renewed, ProviderCredentialSnapshot)
    assert renewed.token == "new"
    CREDENTIAL_COMMANDS.invalidate(command)


@pytest.mark.asyncio
async def test_a_failing_command_is_a_state_that_carries_its_error(
    tmp_path: Path,
) -> None:
    """*Prepare*: A command that writes an error and exits with status 3, as a
      helper does when its single sign-on session has expired.
    *Do*: Resolve.
    *Assert*: An unavailable-credential state, which the Harness waits for
      and then fails as retryable, whose message carries the status and the
      command's stderr, and no exception.
    """
    # Prepare
    command = [
        sys.executable,
        "-c",
        "import sys; sys.stderr.write('SSO session expired'); sys.exit(3)",
        str(tmp_path),
    ]
    service = _service(_provider(command))

    # Do
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "unavailable"
    assert "status 3" in result.message
    assert "SSO session expired" in result.message


@pytest.mark.asyncio
async def test_a_command_that_times_out_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A command that runs past the timeout.
    *Do*: Resolve.
    *Assert*: An unavailable-credential state that says it timed out.
    """
    # Prepare
    monkeypatch.setattr(credential_command, "_TIMEOUT_S", 0.2)
    command = [sys.executable, "-c", "import time; time.sleep(5)", str(tmp_path)]
    service = _service(_provider(command))

    # Do
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "unavailable"
    assert "did not finish" in result.message


@pytest.mark.asyncio
async def test_a_command_that_prints_no_credential_is_missing(tmp_path: Path) -> None:
    """*Prepare*: A command that succeeds but prints nothing.
    *Do*: Resolve.
    *Assert*: A missing-credential state: the configuration is at fault, and
      running the command again cannot help.
    """
    # Prepare
    service = _service(_provider([sys.executable, "-c", "pass", str(tmp_path)]))

    # Do
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "missing"
    assert "printed nothing" in result.message


@pytest.mark.asyncio
async def test_a_missing_program_is_reported_by_name() -> None:
    """*Prepare*: A command whose program does not exist.
    *Do*: Resolve.
    *Assert*: The state names the program.
    """
    # Prepare
    service = _service(_provider(["vibe-test-no-such-credential-helper"]))

    # Do
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "missing"
    assert "vibe-test-no-such-credential-helper" in result.message
    assert "not found" in result.message


@pytest.mark.parametrize(
    ("stdout", "error"), [("", "printed nothing"), ("a\nb\n", "more than one line")]
)
def test_output_that_is_not_one_token_is_refused(stdout: str, error: str) -> None:
    """*Prepare*: Command output that is empty or spans several lines.
    *Do*: Parse it.
    *Assert*: A ``CredentialCommandError`` that does not echo the output.
    """
    # Do
    with pytest.raises(CredentialCommandError) as raised:
        parse_command_output(stdout)

    # Assert
    assert error in str(raised.value)
    assert "a\nb" not in str(raised.value)


def test_a_cache_runs_the_command_once_until_invalidated() -> None:
    """*Prepare*: A cache over a runner that counts its calls.
    *Do*: Read twice, invalidate, read again.
    *Assert*: Two runs.
    """
    # Prepare
    calls: list[tuple[str, ...]] = []

    def run(argv: object, _env: object, _cwd: object) -> str:
        calls.append(tuple(argv))  # pyright: ignore[reportArgumentType]
        return f"t{len(calls)}\n"

    commands = CredentialCommands(run)

    # Do
    first = commands.read(["helper"])
    again = commands.read(["helper"])
    commands.invalidate(["helper"])
    third = commands.read(["helper"])

    # Assert
    assert (first.token, again.token, third.token) == ("t1", "t1", "t2")
    assert calls == [("helper",), ("helper",)]


def test_status_reports_the_credential_command_kind(tmp_path: Path) -> None:
    """*Prepare*: A provider with a credential command.
    *Do*: Build its ``/status`` view.
    *Assert*: The auth kind says the credential comes from the command.
    """
    # Prepare
    provider = _provider(_counting_command(tmp_path))
    model = ModelConfig(name="model", provider=provider.name, alias="model")

    # Do
    view = build_provider_auth_view(model, provider, environ={})

    # Assert
    assert view.auth_kind is ProviderAuthKind.CREDENTIAL_COMMAND
    assert _runs(tmp_path) == 0


def test_credentials_near_their_expiration_are_read_again() -> None:
    """*Prepare*: A cache whose command prints keys expiring in 4 minutes.
    *Do*: Read twice.
    *Assert*: The command ran twice: keys that expire within 5 minutes are
      refreshed before use.
    """
    # Prepare
    now = datetime(2026, 11, 19, 9, 0, tzinfo=UTC)
    runs: list[int] = []

    def run(_argv: object, _env: object, _cwd: object) -> str:
        runs.append(1)
        return json.dumps({
            "Version": 1,
            "AccessKeyId": f"AKID{len(runs)}",
            "SecretAccessKey": "s",
            "Expiration": (now + timedelta(minutes=4)).isoformat(),
        })

    commands = CredentialCommands(run, clock=lambda: now)

    # Do
    commands.read(["helper"])
    second = commands.read(["helper"])

    # Assert
    assert len(runs) == 2
    assert second.aws is not None
    assert second.aws.access_key_id == "AKID2"


@pytest.mark.parametrize(
    ("stdout", "error"),
    [
        ('{"AccessKeyId": "a", "SecretAccessKey": "b"}', "Version"),
        ('{"Version": 1, "AccessKeyId": "a"}', "AccessKeyId and SecretAccessKey"),
        (
            '{"Version": 1, "AccessKeyId": "", "SecretAccessKey": "b"}',
            "AccessKeyId and SecretAccessKey",
        ),
        ('{"Version": 1', "could not be read"),
        (
            '{"Version": 1, "AccessKeyId": "a", "SecretAccessKey": "b", '
            '"Expiration": "soon"}',
            "ISO 8601",
        ),
    ],
)
def test_malformed_process_json_is_refused_without_echoing_secrets(
    stdout: str, error: str
) -> None:
    """*Prepare*: Process JSON that is incomplete or unreadable.
    *Do*: Parse it.
    *Assert*: An error naming what is wrong, without the secret key.
    """
    # Do
    with pytest.raises(CredentialCommandError) as raised:
        parse_command_output(stdout)

    # Assert
    assert error in str(raised.value)
    assert '"b"' not in str(raised.value)


def test_process_json_gives_aws_keys_and_their_expiration() -> None:
    """*Prepare*: AWS credential_process JSON, as ``aws configure
      export-credentials --format process`` prints it.
    *Do*: Parse it.
    *Assert*: The keys, the session token and the expiration in UTC.
    """
    # Prepare
    stdout = json.dumps({
        "Version": 1,
        "AccessKeyId": "AKID",
        "SecretAccessKey": "secret",
        "SessionToken": "session",
        "Expiration": "2026-11-19T12:00:00Z",
    })

    # Do
    credential = parse_command_output(stdout)

    # Assert
    assert credential.token is None
    assert credential.aws is not None
    assert credential.aws.access_key_id == "AKID"
    assert credential.aws.session_token == "session"
    assert credential.expires_at == datetime(2026, 11, 19, 12, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_aws_keys_are_refused_for_a_provider_that_does_not_sign(
    tmp_path: Path,
) -> None:
    """*Prepare*: An OpenAI-style provider whose command prints AWS JSON.
    *Do*: Resolve.
    *Assert*: A state that names the api_style, rather than a call sent
      without any credential.
    """
    # Prepare
    command = [
        sys.executable,
        "-c",
        "import json; print(json.dumps({'Version': 1, 'AccessKeyId': 'a', "
        "'SecretAccessKey': 'b'}))",
        str(tmp_path),
    ]
    service = _service(_provider(command))

    # Do
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert "'openai' api_style cannot use" in result.message
    CREDENTIAL_COMMANDS.invalidate(command)


_HELPER_CMD = r"C:\Program Files\Helper\token-helper.cmd"
_CMD_EXE = r"C:\Windows\system32\cmd.exe"


@pytest.mark.parametrize(
    ("platform", "resolved"),
    [
        ("linux", "/usr/local/bin/token-helper.cmd"),
        ("win32", r"C:\Tools\token-helper.exe"),
        ("win32", None),
    ],
)
def test_a_command_that_is_not_a_windows_batch_file_runs_as_written(
    platform: str, resolved: str | None
) -> None:
    """*Prepare*: A command outside Windows, or on Windows one that resolves to
      an executable or to nothing.
    *Do*: Build what ``subprocess.run`` launches.
    *Assert*: The argument list, unchanged.
    """
    # Prepare
    argv = ["token-helper", "--profile", "work"]

    # Do
    launched = command_to_launch(argv, platform=platform, which=lambda _: resolved)

    # Assert
    assert launched == argv


def test_a_session_command_on_windows_names_the_executable_its_path_found() -> None:
    """*Prepare*: On Windows, a command a session runs, which the session's
      ``PATH`` resolves to an executable.
    *Do*: Build what ``subprocess.run`` launches.
    *Assert*: The resolved executable, since ``CreateProcess`` would search
      the process's ``PATH`` instead.
    """
    # Prepare
    argv = ["token-helper", "--profile", "work"]

    # Do
    launched = command_to_launch(
        argv,
        platform="win32",
        which=lambda _: r"C:\Client\bin\token-helper.exe",
        pin_executable=True,
    )

    # Assert
    assert launched == [r"C:\Client\bin\token-helper.exe", "--profile", "work"]


def test_a_session_command_on_windows_that_its_path_does_not_find_is_refused() -> None:
    """*Prepare*: On Windows, a command a session runs, named without a folder,
      which the session's ``PATH`` does not find.
    *Do*: Build what ``subprocess.run`` launches.
    *Assert*: It is refused as not found: ``CreateProcess`` would search the
      process's ``PATH``, another terminal's.
    """
    # Prepare
    argv = ["token-helper", "--profile", "work"]

    # Do
    with pytest.raises(CredentialCommandError, match="was not found"):
        command_to_launch(
            argv, platform="win32", which=lambda _: None, pin_executable=True
        )


def test_a_session_command_on_windows_named_by_its_path_runs_as_written() -> None:
    """*Prepare*: On Windows, a command a session runs, named by its path,
      which ``which`` does not resolve.
    *Do*: Build what ``subprocess.run`` launches.
    *Assert*: The argument list, unchanged: ``CreateProcess`` searches no
      ``PATH`` for it.
    """
    # Prepare
    argv = [r"C:\Client\bin\token-helper", "--profile", "work"]

    # Do
    launched = command_to_launch(
        argv, platform="win32", which=lambda _: None, pin_executable=True
    )

    # Assert
    assert launched == argv


@pytest.mark.parametrize(
    ("session", "expected_search"),
    [({"PATH": r"C:\\Client\\bin"}, r"C:\\Client\\bin"), ({}, os.defpath)],
    ids=["session PATH", "session without PATH"],
)
def test_a_session_command_resolves_against_the_session_path(
    monkeypatch: pytest.MonkeyPatch, session: dict[str, str], expected_search: str
) -> None:
    """*Prepare*: A session environment whose ``PATH`` differs from the
      process's, or that has none.
    *Do*: Run a credential command in it.
    *Assert*: The launch looks the executable up on the session's ``PATH``
      (the OS default without one, never the process's), and pins it.
    """
    # Prepare
    searched: list[str | None] = []
    launches: list[dict[str, object]] = []

    def which(_name: str, path: str | None = None) -> str | None:
        searched.append(path)
        return None

    def launch(argv: list[str], **kwargs: object) -> list[str]:
        launches.append(kwargs)
        return argv

    def run(*_args: object, **_kwargs: object) -> object:
        raise FileNotFoundError

    monkeypatch.setattr(credential_command.shutil, "which", which)
    monkeypatch.setattr(credential_command, "command_to_launch", launch)
    monkeypatch.setattr(credential_command.subprocess, "run", run)

    # Do
    with pytest.raises(CredentialCommandError):
        credential_command.run_credential_command(["token-helper"], session)

    # Assert
    [kwargs] = launches
    resolve = kwargs["which"]
    assert callable(resolve)
    resolve("token-helper")
    assert searched == [expected_search]
    assert kwargs["pin_executable"] is True


def test_a_windows_batch_helper_runs_through_cmd_with_every_argument_quoted() -> None:
    """*Prepare*: On Windows, a program that resolves to a ``.cmd`` file under a
      path with a space, and arguments holding a space and ``cmd.exe``
      operators.
    *Do*: Build what ``subprocess.run`` launches.
    *Assert*: One ``cmd.exe /s /c`` command line that quotes the resolved path
      and every argument, so the operators stay literal.
    """
    # Prepare
    argv = ["token-helper", "--profile", "my work", "a&b|c"]

    # Do
    launched = command_to_launch(
        argv, platform="win32", which=lambda _: _HELPER_CMD, comspec=_CMD_EXE
    )

    # Assert
    assert launched == (
        f'"{_CMD_EXE}" /d /v:off /s /c ""{_HELPER_CMD}" "--profile" "my work" "a&b|c""'
    )


@pytest.mark.parametrize("argument", ['say "hi"', "%USERPROFILE%", "a\nb"])
def test_a_batch_argument_cmd_would_interpret_is_refused(argument: str) -> None:
    """*Prepare*: On Windows, a ``.bat`` helper and an argument holding a
      double quote, a percent sign or a line break.
    *Do*: Build what ``subprocess.run`` launches.
    *Assert*: A ``CredentialCommandError`` that names the program, rather than
      a command line ``cmd.exe`` would rewrite.
    """
    # Prepare
    argv = ["token-helper", argument]

    # Do
    with pytest.raises(CredentialCommandError) as raised:
        command_to_launch(
            argv,
            platform="win32",
            which=lambda _: r"C:\Tools\token-helper.BAT",
            comspec=_CMD_EXE,
        )

    # Assert
    assert "'token-helper'" in str(raised.value)
    assert "batch file" in str(raised.value)


def test_a_cache_keeps_one_credential_per_client_environment() -> None:
    """*Prepare*: A cache over a runner that prints the profile it runs with.
    *Do*: Read in two client environments, then again in the first.
    *Assert*: Each environment gets its own credential, and the first is
      served from the cache.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    calls: list[str | None] = []

    def run(_argv: object, env: Mapping[str, str] | None, _cwd: object) -> str:
        profile = None if env is None else env.get("AWS_PROFILE")
        calls.append(profile)
        return f"token-{profile}\n"

    commands = CredentialCommands(run)
    prod = SessionEnvironment.from_client({"AWS_PROFILE": "prod"})
    dev = SessionEnvironment.from_client({"AWS_PROFILE": "dev"})

    # Do
    with using_session_environment(prod):
        first = commands.read(["helper"])
    with using_session_environment(dev):
        second = commands.read(["helper"])
    with using_session_environment(prod):
        again = commands.read(["helper"])

    # Assert
    assert (first.token, second.token, again.token) == (
        "token-prod",
        "token-dev",
        "token-prod",
    )
    assert calls == ["prod", "dev"]


@pytest.mark.skipif(sys.platform == "win32", reason="runs a POSIX shell script")
def test_a_relative_helper_runs_from_the_clients_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A ``./helper.sh`` in the client's folder only, and the
      server process in another folder.
    *Do*: Run ``["./helper.sh"]`` with the client's environment and folder.
    *Assert*: The client's helper runs, from the client's folder.
    """
    # Prepare
    client_folder = tmp_path / "client"
    client_folder.mkdir()
    helper = client_folder / "helper.sh"
    helper.write_text('#!/bin/sh\necho "token-$(basename "$PWD")"\n')
    helper.chmod(0o755)
    server_folder = tmp_path / "server"
    server_folder.mkdir()
    monkeypatch.chdir(server_folder)

    # Do
    printed = credential_command.run_credential_command(
        ["./helper.sh"], {"PATH": os.defpath}, client_folder
    )

    # Assert
    assert printed == "token-client\n"


def test_a_cache_runs_the_command_from_the_clients_folder(tmp_path: Path) -> None:
    """*Prepare*: A cache over a runner that records the folder it runs in,
      and a client that started in ``tmp_path``.
    *Do*: Read in the client's environment, then with none.
    *Assert*: The client's read runs from its folder; the other inherits the
      process's (``None``).
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    folders: list[object] = []

    def run(_argv: object, _env: object, cwd: object) -> str:
        folders.append(cwd)
        return "token\n"

    commands = CredentialCommands(run)
    client = SessionEnvironment.from_client({}, cwd=tmp_path)

    # Do
    with using_session_environment(client):
        commands.read(["helper"])
    commands.read(["helper"])

    # Assert
    assert folders == [tmp_path, None]
