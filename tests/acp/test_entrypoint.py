from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import subprocess
import sys
from typing import IO

import pytest

from tests.conftest import build_test_vibe_config
import vibe.acp.entrypoint as entrypoint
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

    entrypoint._start_crash_reporting(config)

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
    from vibe import _thread_stack

    monkeypatch.setattr(_thread_stack, "configure_thread_stack", _forbid)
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
def test_acp_starts_over_stdio_pipes(
    pipe: tuple[IO[str], IO[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    reader, writer = pipe

    with pytest.raises(AssertionError, match="ACP startup ran"):
        _start_acp(monkeypatch, reader, writer)
