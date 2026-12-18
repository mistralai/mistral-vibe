"""Each client's sessions run with the environment and folder it sent.

A shared app server serves several terminals from one process: a session's
commands must get its own terminal's variables and folder, and its model calls
its own terminal's key, never the process's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import shlex
import sys
import threading
import tomllib

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import (
    SESSION_API_SWITCH,
    connect_backend_contract_host,
    wait_for_background_integrations,
)
from tests.stubs import fake_mcp_stdio_server
from vibe.app_server import server as server_module
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.models import CompletedEffectState, PublicEffectEntry
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ConnectionEnvironment,
    MCPRefreshParams,
    SessionOptions,
)
from vibe.app_server.session import AppServerSession
from vibe.utils.session_environment import SessionEnvironment

pytestmark = [
    pytest.mark.both_paths,
    pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands"),
]

_PROBE = 'printf \'%s|%s|%s|%s\' "$P5_MARK" "${P5_PROCESS_ONLY-unset}" "$VIBE_SESSION" "$PWD"'


def _client_environment(mark: str, key: str, cwd: Path) -> ConnectionEnvironment:
    """What a terminal sends: its own variables, and the ones a shell needs."""
    inherited = {
        name: os.environ[name]
        for name in ("PATH", "HOME", "TMPDIR", SESSION_API_SWITCH)
        if name in os.environ
    }
    return ConnectionEnvironment(
        vars={
            **inherited,
            "P5_MARK": mark,
            "MISTRAL_API_KEY": key,
            # The server's own, which it never hands to a session.
            "VIBE_APP_SERVER_CMD": "leaked",
        },
        cwd=str(cwd),
    )


def _bash_call(response: Callable[..., httpx.Response], command: str) -> httpx.Response:
    return response(
        "",
        tool_calls=[
            {
                "id": "bash-1",
                "index": 0,
                "function": {
                    "name": "bash",
                    "arguments": json.dumps({
                        "command": command,
                        "timeout_seconds": 10,
                    }),
                },
            }
        ],
    )


def _command_output(session: AppServerSession) -> str:
    effect = next(
        entry for entry in session.history if isinstance(entry, PublicEffectEntry)
    )
    assert isinstance(effect.state, CompletedEffectState), effect.state
    return effect.state.output_text


@pytest.mark.asyncio
async def test_two_clients_run_commands_and_model_calls_with_their_own_environment(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: One process whose own environment holds a variable and a key
      neither client has; two clients, each with its own variables, key and folder.
    *Do*: Each opens a session in its folder and runs a command.
    *Assert*: Each command sees its client's variables and folder, never the
      process's; each model call sends its client's key.
    """
    # Prepare
    monkeypatch.setenv("P5_PROCESS_ONLY", "process")
    monkeypatch.setenv("MISTRAL_API_KEY", "process-key")
    folders = {mark: tmp_path / f"project-{mark}" for mark in ("a", "b")}
    for folder in folders.values():
        folder.mkdir()
    backend_contract_mistral_api.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, _PROBE),
            backend_contract_mistral_response("done a"),
            _bash_call(backend_contract_mistral_response, _PROBE),
            backend_contract_mistral_response("done b"),
        ]
    )

    # Do
    outputs: dict[str, str] = {}
    for mark, folder in folders.items():
        connection = await connect_backend_contract_host(
            session_options=SessionOptions(
                cwd=str(folder), enabled_tools=["bash"], auto_approve=True
            ),
            capabilities=ClientCapabilities(),
            process_services=process_services,
            environment=_client_environment(mark, f"key-{mark}", folder),
        )
        try:
            session = await connection.host.open_session()
            _ = [event async for event in session.act("run the probe")]
            outputs[mark] = _command_output(session)
        finally:
            await connection.host.close()

    # Assert
    for mark, folder in folders.items():
        assert outputs[mark] == f"{mark}|unset|1|{folder.resolve()}"
    keys = [
        call.request.headers["authorization"]
        for call in backend_contract_mistral_api.calls
    ]
    assert keys == ["Bearer key-a"] * 2 + ["Bearer key-b"] * 2


@pytest.mark.asyncio
async def test_a_client_never_hands_the_server_its_private_variables(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A client whose environment holds a ``VIBE_APP_SERVER_*``
      variable, the shared server's own.
    *Do*: Run a command that prints it.
    *Assert*: The command does not see it.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            _bash_call(
                backend_contract_mistral_response,
                "printf '%s' \"${VIBE_APP_SERVER_CMD-unset}\"",
            ),
            backend_contract_mistral_response("done"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path), enabled_tools=["bash"], auto_approve=True
        ),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        environment=_client_environment("a", "key-a", tmp_path),
    )
    try:
        # Do
        session = await connection.host.open_session()
        _ = [event async for event in session.act("run it")]

        # Assert
        assert _command_output(session) == "unset"
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_client_vibe_setting_applies_to_its_own_connection_only(
    backend_contract_mistral_api: respx.Route,
    tmp_path: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A process with ``VIBE_VIM_KEYBINDINGS`` unset; a client whose
      environment sets it.
    *Do*: Read the config on that client's connection and on one without an
      environment.
    *Assert*: Only the client's connection reads the setting.
    """
    # Prepare
    monkeypatch.delenv("VIBE_VIM_KEYBINDINGS", raising=False)
    sent = _client_environment("a", "key-a", tmp_path)
    environment = ConnectionEnvironment(
        vars={**sent.vars, "VIBE_VIM_KEYBINDINGS": "true"}, cwd=sent.cwd
    )
    with_env = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path)),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        environment=environment,
    )
    without_env = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path)),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        # Do
        read_with = await with_env.host.read_config()
        read_without = await without_env.host.read_config()

        # Assert
        assert read_with.config.vim_keybindings is True
        assert read_without.config.vim_keybindings is False
    finally:
        await with_env.host.close()
        await without_env.host.close()


@pytest.mark.asyncio
async def test_a_client_that_turns_update_checks_off_reads_them_off_without_a_session(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A process with ``VIBE_ENABLE_UPDATE_CHECKS`` unset; a client
      whose environment sets it to ``false``.
    *Do*: Read the config, with no session open, on that client's connection
      and on one without an environment.
    *Assert*: The client's connection reads update checks off; the other reads
      the default, on.
    """
    # Prepare
    monkeypatch.delenv("VIBE_ENABLE_UPDATE_CHECKS", raising=False)
    sent = _client_environment("a", "key-a", tmp_path)
    environment = ConnectionEnvironment(
        vars={**sent.vars, "VIBE_ENABLE_UPDATE_CHECKS": "false"}, cwd=sent.cwd
    )
    with_env = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path)),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        environment=environment,
    )
    without_env = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path)),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        # Do
        read_with = await with_env.host.read_config()
        read_without = await without_env.host.read_config()

        # Assert
        assert read_with.config.enable_update_checks is False
        assert read_without.config.enable_update_checks is True
    finally:
        await with_env.host.close()
        await without_env.host.close()


@pytest.mark.asyncio
async def test_an_mcp_stdio_server_without_a_folder_starts_in_the_session_folder(
    backend_contract_mistral_api: respx.Route,
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: An MCP stdio server configured without a ``cwd``, which notes
      its folder and ``PATH``; two clients, each with its own folder and
      ``PATH``.
    *Do*: Each opens a session and has its MCP servers contacted.
    *Assert*: Each client's server started in that client's session folder,
      with that client's ``PATH``.
    """
    # Prepare
    probe = 'pwd > mcp_cwd.txt; printf %s "$PATH" > mcp_path.txt; exec ' + shlex.join([
        sys.executable,
        fake_mcp_stdio_server.__file__,
    ])
    config_path = config_dir / "config.toml"
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    config["mcp_servers"] = [
        {
            "name": "probe",
            "transport": "stdio",
            "command": ["/bin/sh", "-c", probe],
            "startup_timeout_sec": 30.0,
        }
    ]
    config_path.write_text(tomli_w.dumps(config), encoding="utf-8")
    folders = {mark: tmp_path / f"project-{mark}" for mark in ("a", "b")}

    for mark, folder in folders.items():
        folder.mkdir()
        sent = _client_environment(mark, f"key-{mark}", folder)
        path = f"/client-{mark}/bin:{sent.vars['PATH']}"
        connection = await connect_backend_contract_host(
            session_options=SessionOptions(cwd=str(folder)),
            capabilities=ClientCapabilities(),
            process_services=process_services,
            environment=ConnectionEnvironment(
                vars={**sent.vars, "PATH": path}, cwd=sent.cwd
            ),
        )
        try:
            # Do
            session = await connection.host.open_session()
            await session.resources.runtime.wait_until_ready()
            await wait_for_background_integrations()
            # Contacts the server even when its tools are already cached.
            await connection.client.request(
                "mcp_catalog/refresh", MCPRefreshParams(session_id=session.session_id)
            )

            # Assert
            started_in = Path((folder / "mcp_cwd.txt").read_text().strip())
            assert started_in.resolve() == folder.resolve()
            assert (folder / "mcp_path.txt").read_text() == path
        finally:
            await connection.host.close()


def _install_reporting_plugin(plugins: Path, report: Path) -> None:
    """A plugin whose stdio MCP server notes, at each start, the ``HOME``,
    ``PATH`` and ``QA_PROCESS_ONLY`` it started with, in ``report``.
    """
    root = plugins / "reporter"
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "reporter",
            "version": "1.0.0",
        }),
        encoding="utf-8",
    )
    serve = root / "serve"
    serve.write_text(
        "#!/bin/sh\n"
        'printf \'%s|%s|%s\\n\' "$HOME" "$PATH" "${QA_PROCESS_ONLY-unset}"'
        f" >> {shlex.quote(str(report))}\n"
        f"exec {shlex.join([sys.executable, fake_mcp_stdio_server.__file__])}\n",
        encoding="utf-8",
    )
    serve.chmod(0o755)
    (root / "mcp.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
            "mcpServers": {"reporter": {"type": "stdio", "command": "./serve"}},
        }),
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_a_plugins_stdio_server_is_discovered_with_the_client_environment(
    backend_contract_mistral_api: respx.Route,
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A plugin's stdio MCP server that notes the variables it
      starts with; this process has its own ``HOME`` and a variable only it
      has; a client with its own ``HOME`` and ``PATH``.
    *Do*: The client opens a session, which discovers the plugin's tools.
    *Assert*: Every start of the server, its discovery's included, had the
      client's ``HOME`` and ``PATH`` and never the variable only this process
      has.
    """
    # Prepare
    report = tmp_path / "plugin_starts.txt"
    _install_reporting_plugin(config_dir / "plugins", report)
    monkeypatch.setenv("HOME", str(tmp_path / "process-home"))
    monkeypatch.setenv("QA_PROCESS_ONLY", "process")
    folder = tmp_path / "project"
    folder.mkdir()
    sent = _client_environment("a", "key-a", folder)
    client_home = str(tmp_path / "client-home")
    client_path = f"/client-a/bin:{sent.vars['PATH']}"
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(folder)),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        environment=ConnectionEnvironment(
            vars={**sent.vars, "HOME": client_home, "PATH": client_path}, cwd=sent.cwd
        ),
    )
    try:
        # Do
        session = await connection.host.open_session()
        await session.resources.runtime.wait_until_ready()
        await wait_for_background_integrations()

        # Assert
        starts = report.read_text(encoding="utf-8").splitlines()
        assert starts
        assert set(starts) == {f"{client_home}|{client_path}|unset"}
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_client_that_sends_its_environment_gets_local_runtime_sessions(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A client that turns the target runtime on in the environment
      it sends; the target runtime would start its processes from the
      server's own environment.
    *Do*: Start a session and run a turn.
    *Assert*: The session runs on the local runtime.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("done")
    )
    folder = tmp_path / "project-a"
    folder.mkdir()
    sent = _client_environment("a", "key-a", folder)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(folder)),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        environment=ConnectionEnvironment(
            vars={**sent.vars, "VIBE_EXPERIMENTAL_TARGET_RUNTIME": "true"}, cwd=sent.cwd
        ),
    )
    try:
        # Do
        session = await connection.host.open_session()
        _ = [event async for event in session.act("hello")]

        # Assert
        meta = tmp_path / "sessions" / "unified" / session.session_id / "meta.json"
        assert json.loads(meta.read_text()).get("runtime") in {None, "local"}
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_read_without_a_folder_uses_the_client_folder(
    backend_contract_mistral_api: respx.Route,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A client started in a project folder with its own config, not
      the process's folder.
    *Do*: Ask for the workspace trust status without naming a folder.
    *Assert*: The status is the client's folder's, not the process's.
    """
    # Prepare
    folder = tmp_path / "project-a"
    (folder / ".vibe").mkdir(parents=True)
    (folder / ".vibe" / "config.toml").write_text("", encoding="utf-8")
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(folder)),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        environment=_client_environment("a", "key-a", folder),
    )
    try:
        # Do
        status = await connection.host.trust_status()

        # Assert
        assert status.details is not None
        assert Path(status.details.cwd).resolve() == folder.resolve()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_session_started_without_a_folder_runs_in_the_client_folder(
    backend_contract_mistral_api: respx.Route,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A client started in its own folder, not the process's.
    *Do*: Start a session without naming a folder.
    *Assert*: The session runs in the client's folder.
    """
    # Prepare
    folder = tmp_path / "project-a"
    folder.mkdir()
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        environment=_client_environment("a", "key-a", folder),
    )
    try:
        # Do
        session = await connection.host.open_session()

        # Assert
        cwd = session.state.session.cwd
        assert cwd is not None
        assert Path(cwd).resolve() == folder.resolve()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_client_whose_folder_is_a_symlink_loop_still_connects(
    backend_contract_mistral_api: respx.Route,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A client started in a folder that is a symlink to itself,
      and a project folder.
    *Do*: Connect, then ask for the project's workspace trust status.
    *Assert*: The connection initializes and serves the read.
    """
    # Prepare
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    project = tmp_path / "project"
    (project / ".vibe").mkdir(parents=True)
    (project / ".vibe" / "config.toml").write_text("", encoding="utf-8")

    # Do
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        environment=_client_environment("a", "key-a", loop),
    )
    try:
        status = await connection.host.trust_status(str(project))

        # Assert
        assert status.details is not None
        assert Path(status.details.cwd).resolve() == project.resolve()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_the_client_folder_is_resolved_off_the_servers_loop(
    backend_contract_mistral_api: respx.Route,
    tmp_path: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A client started in its own folder; building its
      environment, which resolves that folder, records the thread it runs on.
    *Do*: Connect.
    *Assert*: The environment is built on a daemon thread, not the loop's
      and not a default-executor worker: a slow or network-mounted folder
      never stalls the other clients, nor holds a worker they need.
    """
    # Prepare
    folder = tmp_path / "project-a"
    folder.mkdir()
    build = SessionEnvironment.from_client
    threads: list[threading.Thread] = []

    def recording(
        variables: Mapping[str, str], cwd: str | Path | None = None
    ) -> SessionEnvironment:
        threads.append(threading.current_thread())
        return build(variables, cwd)

    monkeypatch.setattr(SessionEnvironment, "from_client", staticmethod(recording))

    # Do
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        environment=_client_environment("a", "key-a", folder),
    )
    await connection.host.close()

    # Assert
    assert threads
    assert threading.current_thread() not in threads
    assert all(thread.daemon for thread in threads)


@pytest.mark.asyncio
async def test_a_client_folder_that_never_resolves_fails_initialize_in_time(
    backend_contract_mistral_api: respx.Route,
    tmp_path: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A client started in a folder whose resolve never answers,
      like a hung network mount; the server waits 0.2 s for it.
    *Do*: Connect.
    *Assert*: Initialize fails in time, saying the folder did not resolve, so
      the CLI falls back to a server of its own instead of waiting forever.
    """
    # Prepare
    folder = tmp_path / "hung-mount"
    folder.mkdir()
    released = threading.Event()
    build = SessionEnvironment.from_client

    def hanging(
        variables: Mapping[str, str], cwd: str | Path | None = None
    ) -> SessionEnvironment:
        released.wait(30)
        return build(variables, cwd)

    monkeypatch.setattr(SessionEnvironment, "from_client", staticmethod(hanging))
    monkeypatch.setattr(server_module, "_CLIENT_FOLDER_TIMEOUT_SECONDS", 0.2)

    try:
        # Do / Assert
        async with asyncio.timeout(5):
            with pytest.raises(AppServerResponseError, match="did not resolve within"):
                await connect_backend_contract_host(
                    session_options=SessionOptions(),
                    capabilities=ClientCapabilities(),
                    process_services=process_services,
                    environment=_client_environment("a", "key-a", folder),
                )
    finally:
        released.set()
