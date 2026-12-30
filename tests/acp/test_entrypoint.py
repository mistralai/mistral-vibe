from __future__ import annotations

from collections.abc import Callable, Iterator
import functools
import os
from pathlib import Path
import subprocess
import sys
import tomllib
from types import SimpleNamespace
from typing import IO, Any, cast

import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from tests.conftest import build_test_vibe_config
from vibe._experimental_harness import ExperimentalHarnessUnavailableError
import vibe.acp.entrypoint as entrypoint
from vibe.core.config import VibeConfigSchema
from vibe.core.config.layer import LayerImplementationError
from vibe.observability.sentry import _close_sentry
from vibe.utils.platform import is_windows

_POSIX_ONLY = pytest.mark.skipif(
    is_windows(), reason="Windows reads stdio from threads, not the event loop"
)


def _forbid(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("ACP startup ran")


def _record_exec(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    def _record(passthrough: list[str], **kwargs: object) -> None:
        calls.append({"passthrough": passthrough, **kwargs})

    monkeypatch.setattr(entrypoint, "exec_rust_cli", _record)
    monkeypatch.setattr(entrypoint, "bootstrap_vibe_home", _forbid)
    monkeypatch.setattr("sys.argv", ["vibe-acp", "--setup"])
    return calls


@pytest.mark.parametrize(
    ("api_base", "console_base_url", "telemetry", "enabled"),
    [
        ("https://api.mistral.ai/v1", "https://console.mistral.ai", True, True),
        (
            "https://api.customer.mistral.ai/v1",
            "https://console.mistral.ai",
            True,
            True,
        ),
        ("https://api.asml.example/v1", "https://console.mistral.ai", True, False),
        ("https://api.mistral.ai/v1", "https://console.asml.example", True, False),
        ("https://api.mistral.ai/v1", "https://console.mistral.ai", False, False),
    ],
)
def test_crash_reports_follow_telemetry_and_stay_off_self_hosted(
    api_base: str,
    console_base_url: str,
    telemetry: bool,
    enabled: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.core.config import ProviderConfig
    from vibe.core.types import Backend
    import vibe.observability.sentry as sentry

    calls: list[bool] = []
    monkeypatch.setattr(
        sentry, "init_sentry", lambda **kwargs: calls.append(kwargs["enabled"])
    )
    # A DSN in the environment does not turn reports on for a self-hosted host.
    monkeypatch.setenv("SENTRY_DSN", "https://key@sentry.example/1")
    config = build_test_vibe_config(
        enable_telemetry=telemetry,
        console_base_url=console_base_url,
        providers=[
            ProviderConfig(
                name="mistral",
                api_base=api_base,
                api_key_env_var="MISTRAL_API_KEY",
                backend=Backend.MISTRAL,
            )
        ],
    )

    entrypoint._start_crash_reporting(config, org_config_known=True)

    assert calls == [enabled]


def test_setup_runs_the_rust_wizard_before_acp_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _record_exec(monkeypatch)

    entrypoint.main()

    assert calls == [
        {
            "passthrough": ["--setup"],
            "extra_env": {"VIBE_SETUP_ENTRYPOINT": "acp"},
            "app_server_cmd": None,
        }
    ]


def test_frozen_setup_serves_the_app_server_from_its_own_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _record_exec(monkeypatch)
    monkeypatch.setattr("sys.frozen", True, raising=False)
    monkeypatch.setattr("sys.executable", "/bundle/vibe-acp")

    entrypoint.main()

    (call,) = calls
    assert call["app_server_cmd"] == ["/bundle/vibe-acp", "--setup-app-server"]


def test_setup_app_server_flag_serves_the_app_server_with_the_rest_of_argv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served_with: list[list[str]] = []
    monkeypatch.setattr("vibe.app_server.stdio.main", served_with.append)
    monkeypatch.setattr(entrypoint, "bootstrap_vibe_home", _forbid)
    monkeypatch.setattr("sys.argv", ["vibe-acp", "--setup-app-server", "--multiplex"])

    entrypoint.main()

    assert served_with == [["--multiplex"]]


def test_posix_pty_helper_flag_runs_the_harness_pty_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper_argv: list[list[str]] = []

    def _helper(argv: list[str]) -> int:
        helper_argv.append(argv)
        return 127

    monkeypatch.setattr(
        "mistralai_vibe_local_harness.vibe._processes._posix_helper.main", _helper
    )
    monkeypatch.setattr(entrypoint, "bootstrap_vibe_home", _forbid)
    monkeypatch.setattr(
        "sys.argv", ["vibe-acp", "--internal-posix-pty-helper", "3", "4", "5"]
    )

    with pytest.raises(SystemExit) as exit_info:
        entrypoint.main()

    assert helper_argv == [["3", "4", "5"]]
    assert exit_info.value.code == 127


@_POSIX_ONLY
def test_output_discard_flag_runs_early_in_acp_entrypoint_script() -> None:
    pipe_r, pipe_w = os.pipe()
    script_path = Path(entrypoint.__file__).resolve()
    env = {**os.environ, "PYTHONPATH": str(script_path.parents[2])}
    with os.fdopen(pipe_w, "wb") as pipe_writer:
        try:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(script_path),
                    "--internal-output-discard",
                    str(pipe_r),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                pass_fds=(pipe_r,),
                env=env,
            )
        finally:
            os.close(pipe_r)
        try:
            pipe_writer.write(b"x" * (256 * 1024))
            pipe_writer.close()
            _, stderr = proc.communicate(timeout=5.0)
            assert proc.returncode == 0
            assert stderr == b""
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


def test_setup_help_mentions_sign_in_and_api_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["vibe-acp", "--help"])
    with pytest.raises(SystemExit) as exit_info:
        entrypoint.parse_arguments()

    assert exit_info.value.code == 0
    help_output = capsys.readouterr().out
    assert "Sign in to Mistral or register an API key, then exit" in help_output


@pytest.fixture
def pipe() -> Iterator[tuple[IO[str], IO[str]]]:
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd) as reader, os.fdopen(write_fd, "w") as writer:
        yield reader, writer


def test_acp_policy_runs_before_bootstrap(
    pipe: tuple[IO[str], IO[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe import _thread_stack

    calls: list[str] = []
    monkeypatch.setattr(
        _thread_stack, "configure_thread_stack", lambda: calls.append("policy")
    )
    reader, writer = pipe
    with pytest.raises(AssertionError, match="ACP startup ran"):
        _start_acp(monkeypatch, reader, writer)
    assert calls == ["policy"]


def test_acp_raises_open_file_limit_before_bootstrap(
    pipe: tuple[IO[str], IO[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe import _open_files, _thread_stack

    calls: list[str] = []
    monkeypatch.setattr(
        _thread_stack, "configure_thread_stack", lambda: calls.append("stack")
    )
    monkeypatch.setattr(
        _open_files, "raise_open_file_limit", lambda: calls.append("open-files")
    )
    reader, writer = pipe
    with pytest.raises(AssertionError, match="ACP startup ran"):
        _start_acp(monkeypatch, reader, writer)
    assert calls == ["stack", "open-files"]


def test_acp_policy_error_stays_off_stdout(
    pipe: tuple[IO[str], IO[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from vibe import _thread_stack

    def fail() -> None:
        raise ValueError("VIBE_MUSL_THREAD_STACK_SIZE requires decimal bytes")

    monkeypatch.setattr(_thread_stack, "configure_thread_stack", fail)
    reader, writer = pipe
    with pytest.raises(SystemExit) as caught:
        _start_acp(monkeypatch, reader, writer)
    assert caught.value.code == 1
    assert "VIBE_MUSL_THREAD_STACK_SIZE" in capsys.readouterr().err
    writer.close()
    assert reader.read() == ""


@pytest.mark.parametrize(
    "arguments", [["--setup"], ["--setup-app-server"], ["--internal-background-worker"]]
)
def test_acp_special_routes_do_not_apply_normal_policy(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    from vibe import _open_files, _thread_stack

    monkeypatch.setattr(_thread_stack, "configure_thread_stack", _forbid)
    monkeypatch.setattr(_open_files, "raise_open_file_limit", _forbid)
    monkeypatch.setattr("sys.argv", ["vibe-acp", *arguments])
    monkeypatch.setattr(entrypoint, "_run_setup", lambda: None)
    monkeypatch.setattr("vibe.app_server.stdio.main", lambda _: None)
    monkeypatch.setattr(
        "vibe.app_server._background_worker_process.main", lambda _: None
    )
    entrypoint.main()


def _start_acp(
    monkeypatch: pytest.MonkeyPatch, stdin: IO[str], stdout: IO[str]
) -> None:
    monkeypatch.setattr("sys.stdin", stdin)
    monkeypatch.setattr("sys.stdout", stdout)
    monkeypatch.setattr("sys.argv", ["vibe-acp"])
    monkeypatch.setattr(entrypoint, "bootstrap_vibe_home", _forbid)
    entrypoint.main()


@_POSIX_ONLY
@pytest.mark.parametrize(
    ("redirected", "target"),
    [("stdin", "file"), ("stdin", "/dev/null"), ("stdout", "file")],
)
def test_acp_exits_before_startup_when_not_launched_over_stdio_pipes(
    redirected: str,
    target: str,
    pipe: tuple[IO[str], IO[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reader, writer = pipe
    path = Path(target)
    if target == "file":
        path = tmp_path / "stdio.txt"
        path.touch()
    with path.open("r+", encoding="utf-8") as redirect:
        stdin, stdout = (
            (redirect, writer) if redirected == "stdin" else (reader, redirect)
        )
        with pytest.raises(SystemExit) as exit_info:
            _start_acp(monkeypatch, stdin, stdout)

    assert exit_info.value.code == 1
    assert "must be launched by an ACP client" in capsys.readouterr().err


@_POSIX_ONLY
def test_acp_exits_before_startup_when_its_folder_was_deleted(
    pipe: tuple[IO[str], IO[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    project.rmdir()
    reader, writer = pipe

    with pytest.raises(SystemExit) as exit_info:
        _start_acp(monkeypatch, reader, writer)

    assert exit_info.value.code == 1
    assert "no longer exists" in capsys.readouterr().err


@_POSIX_ONLY
def test_acp_does_not_report_a_folder_deleted_during_startup(
    pipe: tuple[IO[str], IO[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    reported: list[BaseException] = []
    monkeypatch.setattr(
        entrypoint,
        "_report_startup_failure",
        lambda error, *, fatal: reported.append(error),
    )

    def harness_loses_the_folder() -> None:
        project.rmdir()
        raise ExperimentalHarnessUnavailableError("initialization failed")

    _launch_until_the_harness_check(
        monkeypatch,
        pipe,
        config=build_test_vibe_config(enable_telemetry=False),
        harness_check=harness_loses_the_folder,
    )

    assert reported == []
    assert "no longer exists" in capsys.readouterr().err


@_POSIX_ONLY
def test_acp_defers_other_folder_errors_to_normal_startup(
    pipe: tuple[IO[str], IO[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_getcwd() -> str:
        raise PermissionError("synthetic folder access failure")

    monkeypatch.setattr(entrypoint.os, "getcwd", fail_getcwd)
    reader, writer = pipe

    with pytest.raises(AssertionError, match="ACP startup ran"):
        _start_acp(monkeypatch, reader, writer)


@_POSIX_ONLY
def test_acp_starts_over_stdio_pipes(
    pipe: tuple[IO[str], IO[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    reader, writer = pipe

    with pytest.raises(AssertionError, match="ACP startup ran"):
        _start_acp(monkeypatch, reader, writer)


def _break_the_acp_dependency(
    monkeypatch: pytest.MonkeyPatch, pipe: tuple[IO[str], IO[str]], tmp_path: Path
) -> None:
    import acp.schema

    # As with an agent-client-protocol older than the one Vibe requires.
    monkeypatch.delattr(acp.schema, "AcceptElicitationResponse")
    monkeypatch.delitem(sys.modules, "vibe.acp.agent", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(entrypoint, "bootstrap_vibe_home", lambda: None)
    monkeypatch.setattr(entrypoint, "init_harness_files_manager", lambda *_: None)
    monkeypatch.setattr(entrypoint, "init_file_logging", lambda _path: None)
    monkeypatch.setattr(entrypoint, "_hold_crash_reports", lambda: None)
    monkeypatch.setattr("sys.stdin", pipe[0])
    monkeypatch.setattr("sys.stdout", pipe[1])
    monkeypatch.setattr("sys.argv", ["vibe-acp"])


@_POSIX_ONLY
def test_acp_exits_with_a_reinstall_hint_when_a_dependency_is_out_of_date(
    pipe: tuple[IO[str], IO[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _break_the_acp_dependency(monkeypatch, pipe, tmp_path)

    with pytest.raises(SystemExit) as exit_info:
        entrypoint.main()

    assert exit_info.value.code == 1
    error = capsys.readouterr().err
    assert "agent-client-protocol" in error
    assert "Reinstall Vibe" in error


@_POSIX_ONLY
def test_acp_still_crashes_when_the_failing_import_belongs_to_no_installed_package(
    pipe: tuple[IO[str], IO[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _break_the_acp_dependency(monkeypatch, pipe, tmp_path)
    monkeypatch.setattr("importlib.metadata.packages_distributions", dict)

    with pytest.raises(ImportError, match="AcceptElicitationResponse"):
        entrypoint.main()


def _launch_until_the_harness_check(
    monkeypatch: pytest.MonkeyPatch,
    pipe: tuple[IO[str], IO[str]],
    config: VibeConfigSchema | None,
    *,
    config_error: Exception | None = None,
    org_config_known: bool = True,
    harness_check: Callable[[], None] | None = None,
) -> None:
    async def build_orchestrator() -> object:
        if config is None:
            raise config_error or RuntimeError("config broken")
        return SimpleNamespace(config=config)

    def no_harness() -> None:
        raise ExperimentalHarnessUnavailableError("no harness")

    monkeypatch.setattr(entrypoint, "bootstrap_vibe_home", lambda: None)
    monkeypatch.setattr(entrypoint, "init_harness_files_manager", lambda *_: None)
    monkeypatch.setattr(entrypoint, "init_file_logging", lambda _path: None)
    monkeypatch.setattr(entrypoint, "build_default_orchestrator", build_orchestrator)
    monkeypatch.setattr(
        entrypoint, "require_experimental_harness", harness_check or no_harness
    )
    monkeypatch.setattr(
        entrypoint, "_apply_held_org_config", lambda _orchestrator: org_config_known
    )
    monkeypatch.setattr("sys.stdin", pipe[0])
    monkeypatch.setattr("sys.stdout", pipe[1])
    monkeypatch.setattr("sys.argv", ["vibe-acp"])
    with pytest.raises(SystemExit):
        entrypoint.main()
    _close_sentry()


@_POSIX_ONLY
def test_startup_failures_wait_until_a_launch_loads_the_config(
    pipe: tuple[IO[str], IO[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class _CapturingTransport(Transport):
        def capture_envelope(self, envelope: Envelope) -> None:
            if (event := envelope.get_event()) is not None:
                exception = cast(dict[str, Any], event)["exception"]
                events.append(exception["values"][0]["value"])

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "vibe.observability.sentry._ACP_SENTRY_DSN", "http://key@127.0.0.1:9/1"
    )
    monkeypatch.setattr(
        sentry_sdk,
        "init",
        functools.partial(sentry_sdk.init, transport=_CapturingTransport),
    )
    held = entrypoint._held_crash_reports_dir()

    _launch_until_the_harness_check(monkeypatch, pipe, config=None)
    assert events == []
    assert len(list(held.glob("*.envelope"))) == 2

    _launch_until_the_harness_check(
        monkeypatch, pipe, config=build_test_vibe_config(enable_telemetry=True)
    )
    assert events == ["RuntimeError", "no harness", "no harness"]
    assert list(held.glob("*.envelope")) == []


@_POSIX_ONLY
def test_a_session_without_a_startup_config_holds_only_the_startup_failure(
    pipe: tuple[IO[str], IO[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import vibe.acp.agent as agent

    async def broken_config() -> object:
        raise RuntimeError("config broken")

    reporting_while_serving: list[bool] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "vibe.observability.sentry._ACP_SENTRY_DSN", "http://key@127.0.0.1:9/1"
    )
    monkeypatch.setattr(entrypoint, "bootstrap_vibe_home", lambda: None)
    monkeypatch.setattr(entrypoint, "init_harness_files_manager", lambda *_: None)
    monkeypatch.setattr(entrypoint, "init_file_logging", lambda _path: None)
    monkeypatch.setattr(entrypoint, "build_default_orchestrator", broken_config)
    monkeypatch.setattr(entrypoint, "require_experimental_harness", lambda: None)
    monkeypatch.setattr(
        agent,
        "run_acp_server",
        lambda **_kwargs: reporting_while_serving.append(sentry_sdk.is_initialized()),
    )
    monkeypatch.setattr("sys.stdin", pipe[0])
    monkeypatch.setattr("sys.stdout", pipe[1])
    monkeypatch.setattr("sys.argv", ["vibe-acp"])

    entrypoint.main()

    assert reporting_while_serving == [False]
    assert len(list(entrypoint._held_crash_reports_dir().glob("*.envelope"))) == 1


@_POSIX_ONLY
def test_a_launch_never_sends_what_a_launch_with_telemetry_off_in_its_env_held(
    pipe: tuple[IO[str], IO[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class _CapturingTransport(Transport):
        def capture_envelope(self, envelope: Envelope) -> None:
            if (event := envelope.get_event()) is not None:
                exception = cast(dict[str, Any], event)["exception"]
                events.append(exception["values"][0]["value"])

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "vibe.observability.sentry._ACP_SENTRY_DSN", "http://key@127.0.0.1:9/1"
    )
    monkeypatch.setattr(
        sentry_sdk,
        "init",
        functools.partial(sentry_sdk.init, transport=_CapturingTransport),
    )
    monkeypatch.setenv("VIBE_ENABLE_TELEMETRY", "false")
    _launch_until_the_harness_check(monkeypatch, pipe, config=None)
    monkeypatch.delenv("VIBE_ENABLE_TELEMETRY")

    _launch_until_the_harness_check(
        monkeypatch, pipe, config=build_test_vibe_config(enable_telemetry=True)
    )

    assert events == ["no harness"]


@_POSIX_ONLY
def test_a_launch_never_sends_what_a_launch_with_telemetry_off_in_its_dotenv_held(
    pipe: tuple[IO[str], IO[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import vibe.core.config as core_config

    monkeypatch.chdir(tmp_path)
    events = _capture_events(monkeypatch)
    monkeypatch.setattr(
        core_config,
        "load_dotenv_values",
        lambda: monkeypatch.setenv("VIBE_ENABLE_TELEMETRY", "false"),
    )
    _launch_until_the_harness_check(monkeypatch, pipe, config=None)
    monkeypatch.delenv("VIBE_ENABLE_TELEMETRY")
    monkeypatch.setattr(core_config, "load_dotenv_values", lambda: None)

    _launch_until_the_harness_check(
        monkeypatch, pipe, config=build_test_vibe_config(enable_telemetry=True)
    )

    assert events == ["no harness"]


def _capture_events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    events: list[str] = []

    class _CapturingTransport(Transport):
        def capture_envelope(self, envelope: Envelope) -> None:
            if (event := envelope.get_event()) is not None:
                exception = cast(dict[str, Any], event)["exception"]
                events.append(exception["values"][0]["value"])

    monkeypatch.setattr(
        "vibe.observability.sentry._ACP_SENTRY_DSN", "http://key@127.0.0.1:9/1"
    )
    monkeypatch.setattr(
        sentry_sdk,
        "init",
        functools.partial(sentry_sdk.init, transport=_CapturingTransport),
    )
    return events


@_POSIX_ONLY
def test_a_config_error_is_held_without_the_values_it_quotes(
    pipe: tuple[IO[str], IO[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic import BaseModel, ValidationError

    class _McpServer(BaseModel):
        command: str

    # Built at runtime: the stack frames quote this file's source lines.
    secret = "ghp_" + "FAKESECRET0123"
    with pytest.raises(ValidationError) as caught:
        _McpServer.model_validate({"env": {"GITHUB_TOKEN": secret}})
    monkeypatch.chdir(tmp_path)
    _capture_events(monkeypatch)

    _launch_until_the_harness_check(
        monkeypatch, pipe, config=None, config_error=caught.value
    )

    held = b"".join(
        path.read_bytes()
        for path in entrypoint._held_crash_reports_dir().glob("*.envelope")
    )
    assert secret.encode() not in held
    assert b"ValidationError: command missing" in held


def _layer_error(layer: str, cause: Exception) -> LayerImplementationError:
    try:
        try:
            raise cause
        except Exception as e:
            raise LayerImplementationError(layer, "_build_config_snapshot") from e
    except LayerImplementationError as error:
        return error


@_POSIX_ONLY
def test_a_config_the_user_can_fix_is_not_reported(
    pipe: tuple[IO[str], IO[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _capture_events(monkeypatch)
    invalid_toml = tomllib.TOMLDecodeError("Unclosed array", "a = [", 4)

    _launch_until_the_harness_check(
        monkeypatch,
        pipe,
        config=None,
        config_error=_layer_error("user-toml", invalid_toml),
    )

    held = [
        path.read_bytes()
        for path in entrypoint._held_crash_reports_dir().glob("*.envelope")
    ]
    assert len(held) == 1
    assert b"no harness" in held[0]


@_POSIX_ONLY
def test_a_config_load_failure_is_held_with_its_layer_and_causes(
    pipe: tuple[IO[str], IO[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "ghp_" + "FAKESECRET0123"
    monkeypatch.chdir(tmp_path)
    _capture_events(monkeypatch)

    _launch_until_the_harness_check(
        monkeypatch,
        pipe,
        config=None,
        config_error=_layer_error("environment", KeyError(secret)),
    )

    held = b"".join(
        path.read_bytes()
        for path in entrypoint._held_crash_reports_dir().glob("*.envelope")
    )
    assert secret.encode() not in held
    assert b"LayerImplementationError: Layer 'environment'" in held
    assert b'"value":"KeyError"' in held


@_POSIX_ONLY
def test_reports_wait_while_the_org_config_is_unknown(
    pipe: tuple[IO[str], IO[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    events = _capture_events(monkeypatch)
    _launch_until_the_harness_check(monkeypatch, pipe, config=None)

    _launch_until_the_harness_check(
        monkeypatch,
        pipe,
        config=build_test_vibe_config(enable_telemetry=True),
        org_config_known=False,
    )

    assert events == ["no harness"]
    assert len(list(entrypoint._held_crash_reports_dir().glob("*.envelope"))) == 2


def test_without_a_mistral_provider_no_org_config_can_apply() -> None:
    config = VibeConfigSchema.model_construct(providers=[], models={})

    assert entrypoint._apply_held_org_config(cast(Any, SimpleNamespace(config=config)))


def test_a_mistral_provider_without_a_credential_keeps_the_reports_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from vibe.core.config.default_orchestrator import build_default_orchestrator

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    orchestrator = asyncio.run(build_default_orchestrator())

    assert not entrypoint._apply_held_org_config(orchestrator)


def test_a_held_org_opt_out_turns_crash_reports_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from vibe.app_server._org_config_service import OrgConfigService
    from vibe.core.config._self_hosted import crash_reports_allowed
    from vibe.core.config.default_orchestrator import build_default_orchestrator

    async def held_opt_out(_self: object, _key: object) -> str:
        return "enable_telemetry = false\n"

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("VIBE_ENABLE_TELEMETRY", "true")
    monkeypatch.setattr(OrgConfigService, "key_for", lambda _orchestrator: object())
    monkeypatch.setattr(OrgConfigService, "load", held_opt_out)
    orchestrator = asyncio.run(build_default_orchestrator())
    assert crash_reports_allowed(orchestrator.config)

    assert entrypoint._apply_held_org_config(orchestrator)

    assert not crash_reports_allowed(orchestrator.config)


def test_a_mistral_account_without_a_held_org_config_is_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from vibe.core.config.default_orchestrator import build_default_orchestrator

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    orchestrator = asyncio.run(build_default_orchestrator())

    assert not entrypoint._apply_held_org_config(orchestrator)
