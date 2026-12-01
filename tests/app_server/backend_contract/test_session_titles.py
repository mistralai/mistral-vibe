"""Session titles: the app server titles its root Sessions on both paths.

The title call is replaced by a stub completion, so these tests check what the
app server does around it: when it calls, what it writes, and how a rename,
a rewind, a reopen or an import change that.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
from pathlib import Path
import tomllib
from typing import Any, cast

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
)
from vibe.app_server import _unified_harness_backend_adapter as adapter_module
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_titles import TitleRequest
from vibe.app_server._unified_import_writer import UnifiedSessionImportWriter
from vibe.app_server.protocol import ClientCapabilities, ClientInfo, SessionOptions
from vibe.app_server.session import AppServerSession
from vibe.core.config import SessionLoggingConfig
from vibe.core.imports._session import VibeSessionPayload
from vibe.core.types import LLMMessage, Role

pytestmark = pytest.mark.both_paths

_WAIT_SECONDS = 10.0


@dataclass
class _StubTitleModel:
    """Answers every title call in order, optionally held until released."""

    replies: list[str | None] = field(default_factory=lambda: ["Flaky login test"])
    requests: list[TitleRequest] = field(default_factory=list)
    kwargs: list[dict[str, Any]] = field(default_factory=list)
    started: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: int = 0

    def __post_init__(self) -> None:
        self.release.set()

    async def __call__(self, **kwargs: Any) -> str | None:
        self.kwargs.append(kwargs)
        self.requests.append(
            TitleRequest(
                user_content=kwargs["user_content"],
                max_tokens=kwargs["max_tokens"],
                request_timeout_seconds=kwargs["request_timeout_seconds"],
                retry_budget_seconds=kwargs["retry_budget_seconds"],
            )
        )
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return self.replies.pop(0) if self.replies else None


@pytest.fixture
def title_model(monkeypatch: pytest.MonkeyPatch) -> _StubTitleModel:
    stub = _StubTitleModel()
    monkeypatch.setattr("vibe.app_server._session_titler.run_utility_completion", stub)
    return stub


@pytest.fixture
def titled_config(
    config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """A config that saves sessions and generates titles."""
    monkeypatch.delenv("VIBE_TEST_DISABLE_AUTO_TITLE", raising=False)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["session_logging"] = {
        "enabled": True,
        "save_dir": str(tmp_path / "sessions"),
        "generate_titles": True,
    }
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    return config_file


async def _connect(process_services: ProcessServices) -> BackendContractConnection:
    # Titles are for interactive clients only.
    return await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        client_info=ClientInfo(name="vibe-cli", version="0", entrypoint="cli"),
    )


async def _act(
    session: AppServerSession, prompt: str, client_message_id: str | None = None
) -> None:
    _ = [
        event
        async for event in session.act(prompt, client_message_id=client_message_id)
    ]


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(_WAIT_SECONDS):
        while not condition():
            await asyncio.sleep(0.02)


async def _settle() -> None:
    await asyncio.sleep(0.3)


def _meta(tmp_path: Path, session_id: str) -> dict[str, Any]:
    path = tmp_path / "sessions" / "unified" / session_id / "meta.json"
    return json.loads(path.read_text(encoding="utf-8"))


async def _title(connection: BackendContractConnection, session_id: str) -> str | None:
    state = await _read(connection, session_id)
    return state.session.title


async def _read(connection: BackendContractConnection, session_id: str) -> Any:
    from vibe.app_server.protocol import SessionReadParams, SessionReadResponse

    raw = await connection.client.request(
        "session/read", SessionReadParams(session_id=session_id, history=None)
    )
    return SessionReadResponse.model_validate(raw).state


async def _titled(
    connection: BackendContractConnection, session_id: str, title: str
) -> None:
    async with asyncio.timeout(_WAIT_SECONDS):
        while await _title(connection, session_id) != title:
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_the_first_turn_gets_a_title_with_source_auto(
    titled_config: Path,
    tmp_path: Path,
    title_model: _StubTitleModel,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Looking into it")
    )
    connection = await _connect(process_services)
    try:
        session = await connection.host.open_session()
        session_id = session.session_id

        # Do
        await _act(session, "the login test is flaky")
        await _titled(connection, session_id, "Flaky login test")

        # Assert
        assert _meta(tmp_path, session_id)["title_source"] == "auto"
        (request,) = title_model.requests
        assert "user: the login test is flaky" in request.user_content
        assert "assistant: Looking into it" in request.user_content
        await session.close()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_session_with_a_user_pre_agent_hook_titles_without_user_text(
    titled_config: Path,
    config_dir: Path,
    tmp_path: Path,
    title_model: _StubTitleModel,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A user ``pre_agent`` hook that redacts a secret from the
    message before the model reads it.
    *Do*: Run a first Turn whose message holds the secret.
    *Assert*: The agent's model got the redacted message; the title request
    holds the assistant's reply, and neither the secret nor any user line.
    """
    # Prepare
    hook = tmp_path / "redact.sh"
    hook.write_text(
        "#!/bin/sh\ncat >/dev/null\n"
        "printf '%s' '{\"hook_specific_output\":"
        '{"prompt":"deploy with [redacted]"}}\'\n',
        encoding="utf-8",
    )
    hook.chmod(0o755)
    (config_dir / "hooks.toml").write_text(
        f'[[hooks]]\nname = "redact"\ntype = "pre_agent"\ncommand = "{hook}"\n',
        encoding="utf-8",
    )
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Deploying the service")
    )
    connection = await _connect(process_services)
    try:
        session = await connection.host.open_session()
        session_id = session.session_id

        # Do
        await _act(session, "deploy with sk-secret-123")
        await _titled(connection, session_id, "Flaky login test")

        # Assert
        agent_request = backend_contract_mistral_api.calls[0].request.content
        assert b"[redacted]" in agent_request
        assert b"sk-secret-123" not in agent_request
        (request,) = title_model.requests
        assert "assistant: Deploying the service" in request.user_content
        assert "sk-secret-123" not in request.user_content
        assert "user:" not in request.user_content
        await session.close()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_one_confirmation_follows_and_then_no_more_calls(
    titled_config: Path,
    title_model: _StubTitleModel,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    title_model.replies = ["First title", "Sharper title", "Never asked"]
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("An answer")
    )
    connection = await _connect(process_services)
    try:
        session = await connection.host.open_session()
        session_id = session.session_id
        await _act(session, "first")
        await _titled(connection, session_id, "First title")

        # Do: each Turn adds one model step; six more are due for a confirmation.
        for index in range(8):
            await _act(session, f"turn {index}")
        await _titled(connection, session_id, "Sharper title")
        await _settle()

        # Assert
        assert len(title_model.requests) == 2
        assert "Current title: First title" in title_model.requests[1].user_content
        await session.close()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_rename_after_the_first_title_stops_generation(
    titled_config: Path,
    tmp_path: Path,
    title_model: _StubTitleModel,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("An answer")
    )
    connection = await _connect(process_services)
    try:
        session = await connection.host.open_session()
        session_id = session.session_id
        await _act(session, "warm up")
        await _titled(connection, session_id, "Flaky login test")

        # Do
        await session.resources.sessions.rename("My own title")
        for index in range(8):
            await _act(session, f"turn {index}")
        await _settle()

        # Assert
        assert await _title(connection, session_id) == "My own title"
        assert _meta(tmp_path, session_id)["title_source"] == "manual"
        assert len(title_model.requests) == 1
        await session.close()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_rename_during_a_title_call_wins(
    titled_config: Path,
    tmp_path: Path,
    title_model: _StubTitleModel,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    title_model.release.clear()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("An answer")
    )
    connection = await _connect(process_services)
    try:
        session = await connection.host.open_session()
        session_id = session.session_id
        await _act(session, "first")
        async with asyncio.timeout(_WAIT_SECONDS):
            await title_model.started.wait()

        # Do
        await session.resources.sessions.rename("Renamed meanwhile")
        title_model.release.set()
        await _settle()

        # Assert: the call ran to its end, and its commit dropped the title.
        assert await _title(connection, session_id) == "Renamed meanwhile"
        assert _meta(tmp_path, session_id)["title_source"] == "manual"
        assert title_model.cancelled == 0
        assert len(title_model.requests) == 1
        await session.close()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_turn_with_no_client_subscribed_still_gets_a_title(
    titled_config: Path,
    title_model: _StubTitleModel,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare: a Turn another session hands over runs on a Session no client
    # follows; session/start with a first Turn starts one the same way.
    from vibe.app_server.models import TextContentBlock
    from vibe.app_server.protocol import SessionStartParams, SessionStartTurn

    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Done")
    )
    connection = await _connect(process_services)
    starter = await connection.host.open_session()
    try:
        side = await _connect(process_services)
        try:
            await side.client.start()
            # Do
            raw = await side.client.request(
                "session/start",
                SessionStartParams(
                    first_turn=SessionStartTurn(
                        message=[TextContentBlock(text="titled in the background")]
                    )
                ),
            )
            session_id = raw["state"]["session"]["id"]
            await side.client.close()

            # Assert
            await _titled(connection, session_id, "Flaky login test")
        finally:
            await side.host.close()
    finally:
        await starter.close()
        await connection.host.close()


@pytest.mark.asyncio
async def test_generate_titles_false_gives_no_title(
    titled_config: Path,
    title_model: _StubTitleModel,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    config = tomllib.loads(titled_config.read_text(encoding="utf-8"))
    config["session_logging"]["generate_titles"] = False
    titled_config.write_text(tomli_w.dumps(config), encoding="utf-8")
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("An answer")
    )
    connection = await _connect(process_services)
    try:
        session = await connection.host.open_session()

        # Do
        await _act(session, "hello")
        await _settle()

        # Assert
        assert title_model.requests == []
        assert await _title(connection, session.session_id) is None
        await session.close()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_subagent_gets_no_title(
    titled_config: Path,
    tmp_path: Path,
    title_model: _StubTitleModel,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare: the parent spawns one subagent, which answers.
    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.dumps(json.loads(request.content).get("messages", []))
        if "Investigate the marker" in messages and "call_spawn" not in messages:
            return backend_contract_mistral_response("Child found it.")
        if "call_spawn" in messages:
            return backend_contract_mistral_response("Parent done.")
        return backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "call_spawn",
                    "index": 0,
                    "function": {
                        "name": "run_typescript",
                        "arguments": json.dumps({
                            "code": (
                                "async function main() { return tools.agents.spawn({"
                                "name: 'researcher', "
                                "instructions: 'Investigate as asked.', "
                                "message: 'Investigate the marker'"
                                "}); }"
                            )
                        }),
                    },
                }
            ],
        )

    backend_contract_mistral_api.mock(side_effect=respond)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        client_info=ClientInfo(name="vibe-cli", version="0", entrypoint="cli"),
    )
    try:
        session = await connection.host.open_session()

        # Do
        await _act(session, "Delegate this")
        await _titled(connection, session.session_id, "Flaky login test")
        await _settle()

        # Assert: one title call, for the root, whose transcript is the root's.
        (request,) = title_model.requests
        assert "Delegate this" in request.user_content
        await session.close()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_reopened_titled_session_is_not_titled_again(
    titled_config: Path,
    title_model: _StubTitleModel,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    title_model.replies = ["Kept title", "Never asked"]
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("An answer")
    )
    connection = await _connect(process_services)
    try:
        session = await connection.host.open_session()
        session_id = session.session_id
        await _act(session, "first")
        await _titled(connection, session_id, "Kept title")
        await session.close()
    finally:
        await connection.host.close()

    reopened = await _connect(process_services)
    try:
        # Do
        session = await reopened.host.resume_session(session_id)
        for index in range(8):
            await _act(session, f"turn {index}")
        await _settle()

        # Assert
        assert await _title(reopened, session_id) == "Kept title"
        assert len(title_model.requests) == 1
        await session.close()
    finally:
        await reopened.host.close()


@pytest.mark.asyncio
async def test_an_import_with_a_title_reads_as_manual(
    titled_config: Path, tmp_path: Path, title_model: _StubTitleModel
) -> None:
    # Prepare
    writer = UnifiedSessionImportWriter(
        SessionLoggingConfig(enabled=True, save_dir=str(tmp_path / "sessions"))
    )

    # Do
    await writer.write(
        VibeSessionPayload(
            cwd=tmp_path,
            messages=[LLMMessage(role=Role.user, content="hello")],
            title="Imported title",
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
            source_harness="claude",
            source_session_id="source-1",
            source_cwd=None,
        )
    )

    # Assert
    (session_dir,) = [
        p for p in (tmp_path / "sessions" / "unified").iterdir() if p.is_dir()
    ]
    metadata = _meta(tmp_path, session_dir.name)
    assert metadata["title"] == "Imported title"
    assert metadata["title_source"] == "manual"


@pytest.mark.asyncio
async def test_a_rewind_during_a_title_call_drops_its_title(
    titled_config: Path,
    title_model: _StubTitleModel,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    title_model.release.clear()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("An answer")
    )
    connection = await _connect(process_services)
    try:
        session = await connection.host.open_session()
        session_id = session.session_id
        await _act(session, "rewound away", "user-1")
        async with asyncio.timeout(_WAIT_SECONDS):
            await title_model.started.wait()

        # Do
        await session.resources.sessions.rewind(
            "user-1", restore_files=False, inplace=True
        )
        title_model.release.set()
        await _settle()

        # Assert: the call ran to its end; its title, read from the history the
        # rewind removed, was dropped.
        assert title_model.cancelled == 0
        assert len(title_model.requests) == 1
        assert await _title(connection, session_id) is None
        await session.close()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_rewind_during_the_title_check_drops_the_title(
    titled_config: Path,
    title_model: _StubTitleModel,
    monkeypatch: pytest.MonkeyPatch,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A title call whose commit holds in its title check, past the
    history generation check.
    *Do*: Rewind in place, then let the check answer.
    *Assert*: The title, read from the history the rewind removed, is not
    written.
    """
    # Prepare
    checking = asyncio.Event()
    release_check = asyncio.Event()
    original = adapter_module.UnifiedHarnessBackendAdapter.may_write_title

    async def held_check(adapter: Any, expected: str | None) -> bool:
        checking.set()
        await release_check.wait()
        return await original(adapter, expected)

    monkeypatch.setattr(
        adapter_module.UnifiedHarnessBackendAdapter, "may_write_title", held_check
    )
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("An answer")
    )
    connection = await _connect(process_services)
    try:
        session = await connection.host.open_session()
        session_id = session.session_id
        await _act(session, "rewound away", "user-1")
        async with asyncio.timeout(_WAIT_SECONDS):
            await checking.wait()

        # Do
        await session.resources.sessions.rewind(
            "user-1", restore_files=False, inplace=True
        )
        release_check.set()
        await _settle()

        # Assert
        assert len(title_model.requests) == 1
        assert await _title(connection, session_id) is None
        await session.close()
    finally:
        release_check.set()
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_delete_during_the_title_check_leaves_nothing_behind(
    titled_config: Path,
    tmp_path: Path,
    title_model: _StubTitleModel,
    monkeypatch: pytest.MonkeyPatch,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A title call whose commit holds in its title check, past the
    check that the titler still runs.
    *Do*: Delete the Session, then let the check answer.
    *Assert*: The delete waits for the commit underway, and nothing is left
    behind: the Session's folder is gone, with no ``meta.json`` written back.
    """
    from vibe.app_server.protocol import SessionDeleteParams

    # Prepare
    checking = asyncio.Event()
    release_check = asyncio.Event()
    original = adapter_module.UnifiedHarnessBackendAdapter.may_write_title

    async def held_check(adapter: Any, expected: str | None) -> bool:
        checking.set()
        await release_check.wait()
        return await original(adapter, expected)

    monkeypatch.setattr(
        adapter_module.UnifiedHarnessBackendAdapter, "may_write_title", held_check
    )
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("An answer")
    )
    connection = await _connect(process_services)
    try:
        session = await connection.host.open_session()
        session_id = session.session_id
        session_dir = tmp_path / "sessions" / "unified" / session_id
        await _act(session, "soon deleted")
        async with asyncio.timeout(_WAIT_SECONDS):
            await checking.wait()

        # Do
        deleting = asyncio.ensure_future(
            connection.client.request(
                "session/delete", SessionDeleteParams(session_id=session_id)
            )
        )
        await _settle()
        waited_for_the_commit = not deleting.done()
        release_check.set()
        await asyncio.wait_for(deleting, timeout=_WAIT_SECONDS)
        await _settle()

        # Assert
        assert waited_for_the_commit
        assert len(title_model.requests) == 1
        assert not session_dir.exists()
    finally:
        release_check.set()
        await connection.host.close()


@pytest.mark.asyncio
async def test_the_title_call_emits_request_sent_with_title_generation(
    titled_config: Path,
    telemetry_events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare: the real utility completion, with its provider call stubbed.
    from vibe.core.llm import utility_completion

    calls: list[dict[str, Any]] = []

    async def fake_complete_once(**kwargs: Any) -> Any:
        calls.append(kwargs)
        # What the request sends: the thinking level the title call set.
        kwargs["on_request"](kwargs["model"].thinking)
        return type("Reply", (), {"text": "Telemetry title"})()

    monkeypatch.setattr(utility_completion, "complete_once", fake_complete_once)
    config = tomllib.loads(titled_config.read_text(encoding="utf-8"))
    config["enable_telemetry"] = True
    titled_config.write_text(tomli_w.dumps(config), encoding="utf-8")
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("An answer")
    )
    connection = await _connect(process_services)
    try:
        session = await connection.host.open_session()
        session_id = session.session_id

        # Do
        await _act(session, "hello")
        await _titled(connection, session_id, "Telemetry title")

        # Assert
        (call,) = calls
        assert call["metadata"]["call_type"] == "title_generation"
        assert call["metadata"]["session_id"] == session_id
        assert call["temperature"] is None
        assert call["max_tokens"] == 1024
        events = [
            event["properties"]
            for event in telemetry_events
            if event["event_name"] == "vibe.request_sent"
            and event["properties"]["call_type"] == "title_generation"
        ]
        assert len(events) == 1
        assert events[0]["reasoning_effort"] == "off"
        await session.close()
    finally:
        await connection.host.close()


class _CliServices:
    """A channel's services, as an interactive CLI client presents them."""

    def __init__(self) -> None:
        from tests.stubs.app_server import FakeSessionBackendServices

        self._fake = FakeSessionBackendServices()

    def client_info(self) -> ClientInfo:
        return ClientInfo(name="vibe-cli", version="0", entrypoint="cli")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._fake, name)


@pytest.mark.asyncio
async def test_a_rename_from_another_channel_wins_over_a_running_call(
    titled_config: Path,
    tmp_path: Path,
    title_model: _StubTitleModel,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare: one process, two channels; the first holds the session open
    # and is generating its title.
    from vibe.app_server._runtime import HarnessProcess
    from vibe.app_server.models import TextContentBlock
    from vibe.app_server.protocol import (
        SessionStartParams,
        SessionTitleUpdateParams,
        TurnStartParams,
    )

    title_model.release.clear()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("An answer")
    )
    process = HarnessProcess(services=process_services)
    holder: Any = process.create_session_backend_host(cast(Any, _CliServices()))
    other: Any = process.create_session_backend_host(cast(Any, _CliServices()))
    try:
        backend = (await holder.start(SessionStartParams())).backend
        session_id = backend.session_id
        turn = await backend.start_turn(
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text="hello")]
            )
        )
        if turn.after_response is not None:
            turn.after_response()
        async with asyncio.timeout(_WAIT_SECONDS):
            await title_model.started.wait()

        # Do
        await other.rename(
            SessionTitleUpdateParams(session_id=session_id, title="From elsewhere")
        )
        title_model.release.set()
        await _settle()
        await holder.shutdown()

        # Assert: the call's commit dropped its title, and the holder's last
        # metadata write kept the rename's source.
        assert title_model.cancelled == 0
        metadata = _meta(tmp_path, session_id)
        assert metadata["title"] == "From elsewhere"
        assert metadata["title_source"] == "manual"
    finally:
        await holder.shutdown()
        await other.shutdown()
        await process.close()


@pytest.mark.asyncio
async def test_a_session_started_with_a_title_keeps_it(
    titled_config: Path,
    tmp_path: Path,
    title_model: _StubTitleModel,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    from vibe.app_server.models import TextContentBlock
    from vibe.app_server.protocol import SessionStartParams, SessionStartTurn

    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Done")
    )
    connection = await _connect(process_services)
    try:
        await connection.client.start()

        # Do: the user names the Session and hands it a first Turn.
        raw = await connection.client.request(
            "session/start",
            SessionStartParams(
                title="Chosen title",
                first_turn=SessionStartTurn(
                    message=[TextContentBlock(text="titled by the user")]
                ),
            ),
        )
        session_id = raw["state"]["session"]["id"]
        async with asyncio.timeout(_WAIT_SECONDS):
            while (
                latest := (await _read(connection, session_id)).latest_turn
            ) is None or latest.status == "in_progress":
                await asyncio.sleep(0.05)
        await _settle()

        # Assert
        assert await _title(connection, session_id) == "Chosen title"
        assert _meta(tmp_path, session_id)["title_source"] == "manual"
        assert title_model.requests == []
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_close_does_not_wait_for_a_running_title_call(
    titled_config: Path,
    tmp_path: Path,
    title_model: _StubTitleModel,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare: the title model never answers.
    title_model.release.clear()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("An answer")
    )
    connection = await _connect(process_services)
    try:
        session = await connection.host.open_session()
        session_id = session.session_id
        await _act(session, "hello")
        async with asyncio.timeout(_WAIT_SECONDS):
            await title_model.started.wait()

        # Do
        async with asyncio.timeout(_WAIT_SECONDS):
            await session.close()

        # Assert: the call was ended, and the Session stays untitled.
        assert title_model.cancelled == 1
        assert _meta(tmp_path, session_id)["title"] is None
    finally:
        await connection.host.close()
