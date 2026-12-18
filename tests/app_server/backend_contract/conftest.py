from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
import importlib
import json
from pathlib import Path
import sys
import tomllib
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx
import tomli_w

from tests.constants import (
    CHAT_COMPLETIONS_PATH,
    CONNECTORS_BOOTSTRAP_PATH,
    MISTRAL_BASE_URL,
)
from tests.stubs.mistral_responses import mistral_completion, mistral_sse_payload
from vibe.app_server._account import AccountGateway
from vibe.app_server._identity import IdentityGateway
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.host import AppServerHost
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ClientInfo,
    ConnectionEnvironment,
    ProtocolError,
    SessionOptions,
    SessionReadParams,
    SessionReadResponse,
    SessionStopParams,
)
from vibe.app_server.session import AppServerSession
from vibe.app_server.transport import memory_transport_pair


@dataclass(frozen=True, slots=True)
class BackendContractConnection:
    client: AppServerClient
    host: AppServerHost


class _GatedSSEStream(httpx.AsyncByteStream):
    def __init__(
        self, payload: bytes, started: asyncio.Event, release: asyncio.Event
    ) -> None:
        self._payload = payload
        self._started = started
        self._release = release

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self._started.set()
        await self._release.wait()
        yield self._payload


class _PartialThenGatedSSEStream(httpx.AsyncByteStream):
    """Say part of the answer, then hang until released.

    The gate opens only once the model has really produced visible text, which
    is the state a mid-answer interrupt has to be judged against: something is
    already on screen and the turn is still open.
    """

    def __init__(
        self,
        partial: bytes,
        remainder: bytes,
        started: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        self._partial = partial
        self._remainder = remainder
        self._started = started
        self._release = release

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._partial
        self._started.set()
        await self._release.wait()
        yield self._remainder


async def connect_backend_contract_host(
    *,
    session_options: SessionOptions,
    capabilities: ClientCapabilities,
    account_gateway: AccountGateway | None = None,
    identity_gateway: IdentityGateway | None = None,
    process_services: ProcessServices,
    process: HarnessProcess | None = None,
    client_info: ClientInfo | None = None,
    environment: ConnectionEnvironment | None = None,
) -> BackendContractConnection:
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        account_gateway=account_gateway,
        identity_gateway=identity_gateway,
        process=process or HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    host = await AppServerHost.connect(
        client,
        client_info=client_info
        or ClientInfo(name="backend-contract-test", version="0"),
        capabilities=capabilities,
        session_options=session_options,
        client_factory=harness.connect_client,
        environment=environment,
    )
    return BackendContractConnection(client=client, host=host)


async def connect_backend_contract_client(
    *,
    session_options: SessionOptions,
    capabilities: ClientCapabilities,
    process_services: ProcessServices,
    process: HarnessProcess | None = None,
    client_info: ClientInfo | None = None,
    environment: ConnectionEnvironment | None = None,
) -> AppServerClient:
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=process or HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    try:
        await client.start()
        await client.initialize(
            client_info or ClientInfo(name="backend-contract-test", version="0"),
            capabilities,
            environment=environment,
        )
        await client.notify("initialized")
    except BaseException:
        await client.close()
        raise
    return client


def add_models(
    config_dir: Path,
    models: list[dict[str, Any]],
    *,
    providers: list[dict[str, Any]] | None = None,
) -> None:
    """Append ``models``, and the ``providers`` they may name, to the user config."""
    # GitPython's first import briefly changes the environment, which would
    # make the derivation differ by more than the model. Import it up front.
    importlib.import_module("vibe.core.git.repository")
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["providers"].extend(providers or [])
    config["models"].extend(models)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def add_alternate_model(config_dir: Path) -> None:
    """Add a model with the alias ``alternate`` to the user config."""
    add_models(
        config_dir,
        [{"name": "alternate-model", "provider": "mistral", "alias": "alternate"}],
    )


async def read_session(client: AppServerClient, session_id: str) -> SessionReadResponse:
    return SessionReadResponse.model_validate(
        await client.request("session/read", SessionReadParams(session_id=session_id))
    )


async def stop_session(client: AppServerClient, session_id: str) -> None:
    await client.request("session/stop", SessionStopParams(session_id=session_id))


async def until_idle(
    client: AppServerClient, session_id: str, timeout: float = 10
) -> None:
    """Wait until the Session's last Turn has ended."""
    async with asyncio.timeout(timeout):
        while True:
            turns = (await read_session(client, session_id)).state.turns or []
            if turns and turns[-1].status.value != "in_progress":
                return
            await asyncio.sleep(0.02)


async def refused(request: Awaitable[object]) -> ProtocolError:
    """The error ``request`` is refused with."""
    with pytest.raises(AppServerResponseError) as exc_info:
        await request
    return exc_info.value.error


_opened_backends: list[Any] = []

SESSION_API_SWITCH = "VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API"

# The adapter takes a different path to the runtime for these commands when the
# Session API switch is off. A test that drives one of them must say on which
# positions it runs: ``both_paths`` when what it asserts comes from the command
# (turn events, callback state, compaction, ...), ``one_path`` when the command
# is only setup for a behavior both paths share. Reads, subscriptions and host
# routes (rename, catalogs, feedback, ...) need no marker.
_PATH_DEPENDENT_COMMANDS = (
    "start_turn",
    "steer_turn",
    "interrupt_turn",
    "respond_to_callback",
    "compact",
    "write_config",
    "write_model_config",
    "reload_config",
)


def _path_marker(item: pytest.Item) -> str | None:
    """The closest of ``both_paths`` and ``one_path``, a test's over its module's."""
    for marker in item.iter_markers():
        if marker.name in {"both_paths", "one_path"}:
            return marker.name
    return None


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Run ``both_paths`` tests with the switch off and on, the others with it on."""
    if "session_api_path" not in metafunc.fixturenames:
        return
    if _path_marker(metafunc.definition) == "both_paths":
        metafunc.parametrize(
            "session_api_path", [False, True], ids=["direct", "session_api"]
        )
        return
    metafunc.parametrize("session_api_path", [True], ids=["session_api"])


@pytest.fixture(autouse=True)
def _record_opened_backends(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    session_api_path: bool,
) -> Iterator[list[Any]]:
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )

    monkeypatch.setenv(SESSION_API_SWITCH, "true" if session_api_path else "false")
    # A list of this test's own; ``wait_for_background_integrations`` reads it.
    opened: list[Any] = []
    monkeypatch.setattr(sys.modules[__name__], "_opened_backends", opened)
    initialize = UnifiedHarnessBackendAdapter.initialize_integrations

    async def recording(self: UnifiedHarnessBackendAdapter) -> None:
        # The switch decides the path: a mismatch means the test ran the wrong one.
        assert (self._api_path is not None) is session_api_path
        opened.append(self)
        await initialize(self)

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "initialize_integrations", recording
    )
    driven: set[str] = set()
    if _path_marker(request.node) is None:
        for name in _PATH_DEPENDENT_COMMANDS:
            monkeypatch.setattr(
                UnifiedHarnessBackendAdapter,
                name,
                _recording_command(getattr(UnifiedHarnessBackendAdapter, name), driven),
            )
    yield opened
    if driven:
        pytest.fail(
            f"{request.node.name} drives {', '.join(sorted(driven))}, whose path "
            "depends on the Session API switch: mark it both_paths or one_path"
        )


def _recording_command(
    command: Callable[..., Awaitable[Any]], driven: set[str]
) -> Callable[..., Awaitable[Any]]:
    async def recorded(*args: Any, **kwargs: Any) -> Any:
        driven.add(command.__name__)
        return await command(*args, **kwargs)

    return recorded


@pytest.fixture
def opened_backends(_record_opened_backends: list[Any]) -> list[Any]:
    """The adapters of the sessions this test opened, in order."""
    return _record_opened_backends


async def wait_for_background_integrations() -> None:
    """Wait for the connector and MCP loads every opened session runs after open.

    ``session/ready/wait`` does not cover them: turns never wait on them.
    """
    for backend in list(_opened_backends):
        for task in (backend._connector_resolve_task, backend._mcp_discovery_task):
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
def backend_contract_session_options() -> SessionOptions:
    return SessionOptions()


@pytest.fixture
def backend_contract_capabilities() -> ClientCapabilities:
    return ClientCapabilities()


@pytest.fixture(autouse=True)
def _mock_identity_endpoint(respx_mock: respx.MockRouter) -> None:
    # The connector read path resolves the caller's identity (for the console
    # manage-connectors link) via a module-global cache that issues a real
    # request. Stub it so strict-RESPX contract tests don't fail on it; 401 makes
    # identity resolve to None, which the projection assertions don't depend on.
    respx_mock.get(f"{MISTRAL_BASE_URL}/v1/users/me").mock(
        return_value=httpx.Response(401)
    )
    # Same for /whoami, read for the private-connectors warning.
    respx_mock.get("https://console.mistral.ai/api/vibe/whoami").mock(
        return_value=httpx.Response(401)
    )


@pytest.fixture
def backend_contract_mistral_api(respx_mock: respx.MockRouter) -> respx.Route:
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    return respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}")


@pytest.fixture
def target_model(backend_contract_mistral_api: respx.Route) -> Iterator[respx.Route]:
    """The completion route of target Sessions; script it with ``mock``.

    The suite's mocker does not patch the target runtime's HTTPX calls (model
    and model facts), so they are answered here through the suite's route.
    """
    suite = backend_contract_mistral_api

    def answer(request: httpx.Request) -> httpx.Response:
        response = suite.match(request)
        assert isinstance(response, httpx.Response)
        suite.calls.record(request, response)
        return response

    with respx.mock(using="httpcore", assert_all_called=False) as router:
        router.get(url__regex=rf"{MISTRAL_BASE_URL}/v1/models/.*").mock(
            return_value=httpx.Response(
                200, json={"id": "model", "max_context_length": 128_000}
            )
        )
        router.post(f"{MISTRAL_BASE_URL}/v1/chat/completions").mock(side_effect=answer)
        yield suite


@pytest.fixture
def backend_contract_mistral_response() -> Callable[..., httpx.Response]:
    def build(
        content: str,
        *,
        tool_calls: list[dict[str, Any]] | None = None,
        finish_reason: str | None = None,
        completion_tokens: int = 50,
    ) -> httpx.Response:
        return httpx.Response(
            200,
            stream=httpx.ByteStream(
                stream=mistral_sse_payload(
                    content,
                    tool_calls,
                    finish_reason=finish_reason,
                    completion_tokens=completion_tokens,
                )
            ),
            headers={"Content-Type": "text/event-stream"},
        )

    return build


@pytest.fixture
def backend_contract_gated_mistral_response() -> Callable[..., httpx.Response]:
    def build(
        content: str,
        *,
        started: asyncio.Event,
        release: asyncio.Event,
        tool_calls: list[dict[str, Any]] | None = None,
    ) -> httpx.Response:
        return httpx.Response(
            200,
            stream=_GatedSSEStream(
                mistral_sse_payload(content, tool_calls=tool_calls), started, release
            ),
            headers={"Content-Type": "text/event-stream"},
        )

    return build


@pytest.fixture
def backend_contract_partial_mistral_response() -> Callable[..., httpx.Response]:
    """A provider that streams ``partial``, then holds the turn open."""

    def build(
        partial: str, *, started: asyncio.Event, release: asyncio.Event
    ) -> httpx.Response:
        return httpx.Response(
            200,
            stream=_PartialThenGatedSSEStream(
                _mistral_sse_delta(partial), _mistral_sse_terminator(), started, release
            ),
            headers={"Content-Type": "text/event-stream"},
        )

    return build


def _mistral_sse_delta(content: str) -> bytes:
    """One streamed delta, with no finish reason: the answer is still coming."""
    response = mistral_completion(content, tool_calls=None)
    response["model"] = "mistral-vibe-cli-latest"
    response["object"] = "chat.completion.chunk"
    choice = response["choices"][0]
    message = choice.pop("message")
    message.pop("tool_calls", None)
    choice["delta"] = message
    choice["finish_reason"] = None
    return b"data: " + json.dumps(response).encode() + b"\n\n"


def _mistral_sse_terminator() -> bytes:
    """The closing chunk: no new text, just a finish reason.

    Deltas concatenate, so anything with content here would be appended to what
    the stream already said rather than replacing it.
    """
    response = mistral_completion("", tool_calls=None)
    response["model"] = "mistral-vibe-cli-latest"
    response["object"] = "chat.completion.chunk"
    choice = response["choices"][0]
    _ = choice.pop("message")
    choice["delta"] = {}
    choice["finish_reason"] = "stop"
    return b"data: " + json.dumps(response).encode() + b"\n\ndata: [DONE]"


@pytest_asyncio.fixture
async def backend_contract_host(
    backend_contract_session_options: SessionOptions,
    backend_contract_capabilities: ClientCapabilities,
    process_services: ProcessServices,
) -> AsyncIterator[AppServerHost]:
    connection = await connect_backend_contract_host(
        session_options=backend_contract_session_options,
        capabilities=backend_contract_capabilities,
        process_services=process_services,
    )
    try:
        yield connection.host
    finally:
        await connection.host.close()


@pytest_asyncio.fixture
async def backend_contract_connection(
    backend_contract_session_options: SessionOptions,
    backend_contract_capabilities: ClientCapabilities,
    process_services: ProcessServices,
) -> AsyncIterator[BackendContractConnection]:
    connection = await connect_backend_contract_host(
        session_options=backend_contract_session_options,
        capabilities=backend_contract_capabilities,
        process_services=process_services,
    )
    try:
        yield connection
    finally:
        await connection.host.close()


@pytest_asyncio.fixture
async def backend_contract_session(
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
) -> AsyncIterator[AppServerSession]:
    session = await backend_contract_connection.host.open_session()
    try:
        yield session
    finally:
        await session.close()


@pytest.fixture
def backend_contract_persistent_config(config_dir: Path, tmp_path: Path) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["session_logging"] = {
        "enabled": True,
        "save_dir": str(tmp_path / "sessions"),
    }
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest_asyncio.fixture
async def backend_contract_persistent_connection(
    backend_contract_persistent_config: None, process_services: ProcessServices
) -> AsyncIterator[BackendContractConnection]:
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        yield connection
    finally:
        await connection.host.close()


@pytest_asyncio.fixture
async def backend_contract_persistent_session(
    backend_contract_mistral_api: respx.Route,
    backend_contract_persistent_connection: BackendContractConnection,
) -> AsyncIterator[AppServerSession]:
    session = await backend_contract_persistent_connection.host.open_session()
    try:
        yield session
    finally:
        await session.close()
