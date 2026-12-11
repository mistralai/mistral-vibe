from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from io import BytesIO
import os
from pathlib import Path

import pytest

from vibe import _thread_stack
from vibe.app_server import stdio


class _BeforeBootstrap(Exception):
    pass


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--multiplex"],
        ["--agent-socket", "unused"],
        ["--shared", "--build", "test", "--run-dir", "unused"],
    ],
)
def test_stdio_policy_precedes_bootstrap_in_every_console_mode(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        _thread_stack, "configure_thread_stack", lambda: calls.append("policy")
    )

    def stop() -> None:
        calls.append("bootstrap")
        raise _BeforeBootstrap

    monkeypatch.setattr("vibe.core.paths.bootstrap_vibe_home", stop)
    monkeypatch.setattr(
        stdio,
        "_refuse_another_users_vibe_home",
        lambda: calls.append("shared-home-gate"),
    )
    with pytest.raises(_BeforeBootstrap):
        stdio.main(arguments)
    assert calls[0] == "policy"
    assert calls[-1] == "bootstrap"


@pytest.mark.parametrize("multiplex", [False, True])
@pytest.mark.asyncio
async def test_programmatic_stdio_policy_precedes_executor_and_serving(
    monkeypatch: pytest.MonkeyPatch, multiplex: bool
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        _thread_stack, "configure_thread_stack", lambda: calls.append("policy")
    )

    def executor(**kwargs):
        calls.append("executor")
        assert calls[0] == "policy"
        return ThreadPoolExecutor(**kwargs)

    monkeypatch.setattr(stdio, "ThreadPoolExecutor", executor)

    async def serve(*_args, **_kwargs):
        calls.append("serve")

    monkeypatch.setattr(stdio, "_serve", serve)
    await stdio.serve_stdio(reader=object(), writer=object(), multiplex=multiplex)  # type: ignore[arg-type]
    assert calls == (
        ["policy", "serve"] if multiplex else ["policy", "executor", "serve"]
    )


def test_stdio_policy_error_is_stderr_only_before_home_creation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def fail() -> None:
        raise ValueError("VIBE_MUSL_THREAD_STACK_SIZE requires decimal bytes")

    monkeypatch.setattr(_thread_stack, "configure_thread_stack", fail)
    monkeypatch.setattr(
        "vibe.core.paths.bootstrap_vibe_home", lambda: pytest.fail("home created")
    )
    with pytest.raises(SystemExit) as caught:
        stdio.main([])
    assert caught.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "VIBE_MUSL_THREAD_STACK_SIZE" in captured.err


@pytest.mark.asyncio
async def test_programmatic_policy_error_prevents_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail() -> None:
        raise ValueError("invalid bytes")

    monkeypatch.setattr(_thread_stack, "configure_thread_stack", fail)
    monkeypatch.setattr(
        stdio, "ThreadPoolExecutor", lambda **_: pytest.fail("executor created")
    )
    with pytest.raises(ValueError, match="invalid bytes"):
        await stdio.serve_stdio(reader=object(), writer=object())  # type: ignore[arg-type]


@pytest.mark.parametrize("multiplex", [False, True])
@pytest.mark.parametrize(
    ("launch_value", "dotenv_value"),
    [
        (None, "abc"),
        (None, "2097152"),
        (None, "0"),
        ("2097152", "abc"),
        ("0", "2097152"),
        ("abc", "0"),
    ],
)
def test_console_policy_uses_launch_environment_once_before_dotenv(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    multiplex: bool,
    launch_value: str | None,
    dotenv_value: str,
) -> None:
    from vibe.app_server import _termination, transport
    from vibe.core.config import vibe_schema

    env_name = _thread_stack.MUSL_THREAD_STACK_SIZE_ENV
    # Track the initially absent key too, so real dotenv injection is undone.
    monkeypatch.setenv(env_name, "")
    monkeypatch.delenv(env_name)
    if launch_value is not None:
        monkeypatch.setenv(env_name, launch_value)
    env_path = tmp_path / ".env"
    env_path.write_text(f"{env_name}={dotenv_value}\n")
    monkeypatch.setattr(vibe_schema, "_ENV_VALUE_ORIGINS", {})
    monkeypatch.setattr(_thread_stack, "interpreter_uses_musl", lambda: True)
    current = [8_388_608 if launch_value == "0" else 0]
    initial = current[0]
    stack_calls: list[int | None] = []
    stages: list[str] = []

    def stack_size(size: int | None = None) -> int:
        stack_calls.append(size)
        previous = current[0]
        current[0] = size or 0  # A CPython policy read is destructive too.
        return previous

    monkeypatch.setattr(_thread_stack.threading, "stack_size", stack_size)
    expected_size = (
        (initial if launch_value == "0" else int(launch_value or "1048576"))
        if launch_value != "abc"
        else initial
    )
    expected_calls = [] if launch_value in {"0", "abc"} else [None, expected_size]

    def bootstrap() -> None:
        stages.append("bootstrap")
        assert stack_calls == expected_calls
        assert current[0] == expected_size

    def load_dotenv() -> None:
        stages.append("dotenv")
        assert stages == ["bootstrap", "dotenv"]
        vibe_schema.load_dotenv_values(env_path)
        assert os.environ[env_name] == (launch_value or dotenv_value)

    def executor(**kwargs):
        stages.append("executor")
        assert stack_calls == expected_calls
        assert current[0] == expected_size
        return ThreadPoolExecutor(**kwargs)

    async def serve(*_args, **_kwargs) -> None:
        stages.append("serve")
        assert stack_calls == expected_calls
        assert current[0] == expected_size

    monkeypatch.setattr("vibe.core.paths.bootstrap_vibe_home", bootstrap)
    monkeypatch.setattr("vibe.core.config.load_dotenv_values", load_dotenv)
    monkeypatch.setattr(
        "vibe.core.config.harness_files.init_harness_files_manager", lambda *_: None
    )
    monkeypatch.setattr("vibe.observability.logging.init_file_logging", lambda *_: None)
    monkeypatch.setattr(
        "vibe.observability.sentry.claim_cli_crash_report_dsn", lambda: None
    )
    monkeypatch.setattr(stdio, "_set_process_title", lambda: None)
    monkeypatch.setattr(stdio, "_neutralize_stdout", lambda: None)
    monkeypatch.setattr(stdio, "ThreadPoolExecutor", executor)
    monkeypatch.setattr(stdio, "_serve", serve)
    monkeypatch.setattr(
        transport.StdioJsonRpcTransport,
        "from_standard_streams",
        lambda: transport.StdioJsonRpcTransport(BytesIO(), BytesIO()),
    )
    monkeypatch.setattr(_termination, "ending_on_sigterm", nullcontext)
    if launch_value == "abc":
        with pytest.raises(SystemExit) as caught:
            stdio.main(["--multiplex"] if multiplex else [])
        assert caught.value.code == 1
        assert stages == []
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "VIBE_MUSL_THREAD_STACK_SIZE must be ASCII decimal bytes" in captured.err
    else:
        stdio.main(["--multiplex"] if multiplex else [])
        assert stages == (
            ["bootstrap", "dotenv", "serve"]
            if multiplex
            else ["bootstrap", "dotenv", "executor", "serve"]
        )
        assert capsys.readouterr().err == ""
    assert stack_calls == expected_calls
