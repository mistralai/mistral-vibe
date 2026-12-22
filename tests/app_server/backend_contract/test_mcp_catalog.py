from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
import sys
import tomllib
from typing import Any, cast

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
    wait_for_background_integrations,
)
from tests.constants import CONNECTORS_BOOTSTRAP_PATH, MISTRAL_BASE_URL
from tests.stubs import fake_mcp_stdio_server
from vibe.app_server._mcp_auth import MCPAuthenticationService
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server._session_backend_port import (
    SessionBackendError,
    SessionEventSubscription,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.events import MCPAuthorizationRequiredEvent
from vibe.app_server.models import MCPSourceStatus
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ClientInfo,
    MCPAddParams,
    MCPAddResponse,
    MCPCatalogMutationResponse,
    MCPLoginParams,
    MCPLogoutParams,
    MCPReadParams,
    MCPReadResponse,
    MCPRefreshParams,
    MCPRemoveParams,
    MCPRemoveResponse,
    MCPToggleParams,
    ProtocolErrorCode,
    SessionOptions,
    SessionReadyWaitParams,
    SessionStartParams,
    SessionStartResponse,
    SessionStopParams,
)
from vibe.app_server.session import AppServerSession
from vibe.app_server.transport import JsonRpcTransport, memory_transport_pair

_FAKE_MCP_SERVER = fake_mcp_stdio_server.__file__
_HEALTHY_SERVER = "healthy"
_OAUTH_SERVER = "oauth"


type BackendWithMCP = Any
type BackendWithMCPClass = type[Any]


@pytest.fixture(autouse=True)
def backend_contract_mcp_configuration(config_dir: Path) -> None:
    config_path = config_dir / "config.toml"
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    config["mcp_servers"] = [
        {
            "name": _HEALTHY_SERVER,
            "transport": "stdio",
            "command": [sys.executable, _FAKE_MCP_SERVER],
            "startup_timeout_sec": 30.0,
            "tool_timeout_sec": 30.0,
        },
        {
            "name": _OAUTH_SERVER,
            "transport": "streamable-http",
            "url": "http://127.0.0.1:9/mcp",
            "auth": {"type": "oauth", "scopes": []},
            "disabled": True,
        },
    ]
    config_path.write_text(tomli_w.dumps(config), encoding="utf-8")


def _backend_class() -> BackendWithMCPClass:

    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )

    return UnifiedHarnessBackendAdapter


def _source(response: MCPReadResponse, name: str):
    return next(source for source in response.mcp.sources if source.name == name)


@pytest.mark.asyncio
async def test_mcp_catalog_read_refresh_toggle_remove_and_compatibility_aliases(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    await backend_contract_session.resources.runtime.wait_until_ready()
    await wait_for_background_integrations()
    session_id = backend_contract_session.session_id
    canonical_read = MCPReadResponse.model_validate(
        await backend_contract_connection.client.request(
            "mcp_catalog/read", MCPReadParams(session_id=session_id)
        )
    )
    compatibility_read = MCPReadResponse.model_validate(
        await backend_contract_connection.client.request(
            "mcp/read", MCPReadParams(session_id=session_id)
        )
    )

    assert compatibility_read == canonical_read
    healthy = _source(canonical_read, _HEALTHY_SERVER)
    assert healthy.status is MCPSourceStatus.ENABLED
    assert sorted((tool.name, tool.enabled) for tool in healthy.tools) == [
        ("echo", True),
        ("summarize", True),
    ]
    # The `/mcp` detail view renders one non-wrapping row per tool, so every
    # backend must collapse free-form remote descriptions to a single line.
    descriptions = {tool.name: tool.description for tool in healthy.tools}
    assert descriptions["summarize"] == "Summarize a document."
    assert _source(canonical_read, _OAUTH_SERVER).status is MCPSourceStatus.DISABLED

    canonical_refresh = MCPCatalogMutationResponse.model_validate(
        await backend_contract_connection.client.request(
            "mcp_catalog/refresh", MCPRefreshParams(session_id=session_id)
        )
    )
    compatibility_refresh = MCPCatalogMutationResponse.model_validate(
        await backend_contract_connection.client.request(
            "mcp/refresh", MCPRefreshParams(session_id=session_id)
        )
    )
    assert canonical_refresh.runtime is not None
    assert compatibility_refresh.runtime is not None
    assert (
        _source(
            MCPReadResponse(mcp=compatibility_refresh.runtime.mcp), _HEALTHY_SERVER
        ).status
        is MCPSourceStatus.ENABLED
    )

    disabled = MCPCatalogMutationResponse.model_validate(
        await backend_contract_connection.client.request(
            "mcp_catalog/toggle",
            MCPToggleParams(
                session_id=session_id,
                name=_HEALTHY_SERVER,
                source="server",
                disabled=True,
            ),
        )
    )
    enabled = MCPCatalogMutationResponse.model_validate(
        await backend_contract_connection.client.request(
            "mcp/toggle",
            MCPToggleParams(
                session_id=session_id,
                name=_HEALTHY_SERVER,
                source="server",
                disabled=False,
            ),
        )
    )
    assert disabled.runtime is not None
    assert disabled.runtime.mcp.statuses[_HEALTHY_SERVER] == "disabled"
    assert enabled.runtime is not None
    assert enabled.runtime.mcp.statuses[_HEALTHY_SERVER] == "enabled"

    removed = MCPRemoveResponse.model_validate(
        await backend_contract_connection.client.request(
            "mcp_catalog/remove",
            MCPRemoveParams(session_id=session_id, name=_OAUTH_SERVER),
        )
    )
    assert removed.name == _OAUTH_SERVER
    assert removed.removed is True
    assert removed.runtime is not None
    assert _OAUTH_SERVER not in removed.runtime.mcp.statuses


@pytest.mark.asyncio
@pytest.mark.usefixtures("connectors_enabled")
async def test_local_mcp_servers_stay_usable_when_connectors_reject_the_key(
    backend_contract_connection: BackendContractConnection, respx_mock: respx.MockRouter
) -> None:
    """A shared-only or service-account key the connector service rejects must
    not take the user's local MCP servers down with it.
    """
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(401)
    )
    session = await backend_contract_connection.host.open_session()
    try:
        await session.resources.runtime.wait_until_ready()
        await wait_for_background_integrations()

        read = MCPReadResponse.model_validate(
            await backend_contract_connection.client.request(
                "mcp_catalog/read", MCPReadParams(session_id=session.session_id)
            )
        )
        state = await session.resources.mcp.read()

        healthy = _source(read, _HEALTHY_SERVER)
        assert healthy.status is MCPSourceStatus.ENABLED
        assert {tool.name for tool in healthy.tools} == {"echo", "summarize"}
        assert any(source.name == _HEALTHY_SERVER for source in state.sources)
        assert state.connector_error is not None
        assert "401" in state.connector_error
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_mcp_catalog_add_login_logout_aliases_and_notification_order(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    backend_type = _backend_class()

    async def keep_current_state(
        backend: BackendWithMCP, *args: object, **kwargs: object
    ):
        del args, kwargs
        return await backend.read_mcp()

    async def login(
        service: MCPAuthenticationService,
        name: str,
        *,
        on_url,
        owner: object | None = None,
        principal_scope: str | None = None,
        desktop_client_info: object | None = None,
    ) -> str:
        await on_url("https://auth.example.test/authorize")
        return service.descriptor_revision(name, principal_scope=principal_scope)

    async def logout(
        service: MCPAuthenticationService,
        name: str,
        *,
        owner: object | None = None,
        principal_scope: str | None = None,
    ) -> str:
        return service.descriptor_revision(name, principal_scope=principal_scope)

    monkeypatch.setattr(backend_type, "reconfigure_mcp", keep_current_state)
    monkeypatch.setattr(backend_type, "authorization_changed", keep_current_state)
    monkeypatch.setattr(backend_type, "suspend_mcp", keep_current_state)
    monkeypatch.setattr(MCPAuthenticationService, "login", login)
    monkeypatch.setattr(MCPAuthenticationService, "logout", logout)
    connection = await _connect_recording_client(process_services=process_services)
    session_id: str | None = None
    try:
        started = SessionStartResponse.model_validate(
            await connection.client.request("session/start", SessionStartParams())
        )
        session_id = started.state.session.id
        await connection.client.request(
            "session/ready/wait", SessionReadyWaitParams(session_id=session_id)
        )
        await wait_for_background_integrations()

        canonical_add = MCPAddResponse.model_validate(
            await connection.client.request(
                "mcp_catalog/add",
                MCPAddParams(
                    session_id=session_id,
                    url="https://added.example.test/mcp",
                    name="added",
                    scopes=[],
                    transport="streamable-http",
                ),
            )
        )
        compatibility_add = MCPAddResponse.model_validate(
            await connection.client.request(
                "mcp/add",
                MCPAddParams(
                    session_id=session_id,
                    url="https://added.example.test/mcp",
                    name="added",
                    scopes=[],
                    transport="streamable-http",
                ),
            )
        )
        assert canonical_add.created is True
        assert compatibility_add.created is False
        assert canonical_add.runtime is not None
        assert compatibility_add.runtime is not None

        start = len(connection.transport.timeline)
        canonical_login = MCPCatalogMutationResponse.model_validate(
            await connection.client.request(
                "mcp_catalog/login", MCPLoginParams(session_id=session_id, name="added")
            )
        )
        assert canonical_login.runtime is not None
        await connection.transport.wait_for(
            lambda timeline: (
                _received_method_count(timeline[start:], "runtime/updated") == 1
            )
        )
        _assert_login_wire_order(connection.transport.timeline[start:])

        compatibility_login = MCPCatalogMutationResponse.model_validate(
            await connection.client.request(
                "mcp/login", MCPLoginParams(session_id=session_id, name="added")
            )
        )
        canonical_logout = MCPCatalogMutationResponse.model_validate(
            await connection.client.request(
                "mcp_catalog/logout",
                MCPLogoutParams(session_id=session_id, name="added"),
            )
        )
        compatibility_logout = MCPCatalogMutationResponse.model_validate(
            await connection.client.request(
                "mcp/logout", MCPLogoutParams(session_id=session_id, name="added")
            )
        )
        assert compatibility_login.runtime is not None
        assert canonical_logout.runtime is not None
        assert compatibility_logout.runtime is not None
    finally:
        await connection.close(session_id)


@pytest.mark.asyncio
async def test_mcp_catalog_auth_required_is_deduplicated_across_backend_events(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    backend_type = _backend_class()
    original_subscribe = backend_type.subscribe

    async def subscribe_twice(
        backend: BackendWithMCP, params
    ) -> SessionEventSubscription:
        subscription = await original_subscribe(backend, params)

        async def duplicated_events() -> AsyncIterator:
            async for event in subscription.events:
                yield event
                if isinstance(event.event, MCPAuthorizationRequiredEvent):
                    yield event

        return SessionEventSubscription(
            snapshot=subscription.snapshot, events=duplicated_events()
        )

    monkeypatch.setattr(backend_type, "subscribe", subscribe_twice)
    connection = await _connect_recording_client(process_services=process_services)
    session_id: str | None = None
    try:
        started = SessionStartResponse.model_validate(
            await connection.client.request("session/start", SessionStartParams())
        )
        session_id = started.state.session.id
        await connection.client.request(
            "mcp_catalog/toggle",
            MCPToggleParams(
                session_id=session_id,
                name=_OAUTH_SERVER,
                source="server",
                disabled=False,
            ),
        )
        await connection.transport.wait_for(
            lambda timeline: (
                _received_method_count(timeline, "mcp_catalog/authRequired") == 1
            )
        )
        await connection.transport.wait_for(
            lambda timeline: _received_method_count(timeline, "runtime/updated") >= 1
        )
        await asyncio.sleep(0)

        auth_required = [
            message
            for direction, message in connection.transport.timeline
            if direction == "received"
            and message.get("method") == "mcp_catalog/authRequired"
        ]
        assert len(auth_required) == 1
        assert auth_required[0]["params"]["sessionId"] == session_id
        assert auth_required[0]["params"]["name"] == _OAUTH_SERVER
        assert "descriptorRevision" in auth_required[0]["params"]
    finally:
        await connection.close(session_id)


@pytest.mark.asyncio
async def test_mcp_login_for_disabled_source_performs_no_runtime_authorization(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await backend_contract_session.resources.runtime.wait_until_ready()
    await wait_for_background_integrations()
    session_id = backend_contract_session.session_id
    resolve_calls: list[str] = []
    original_resolve = MCPAuthenticationService.resolve

    async def login(
        service: MCPAuthenticationService,
        name: str,
        *,
        on_url,
        owner: object | None = None,
        principal_scope: str | None = None,
        desktop_client_info: object | None = None,
    ) -> str:
        del principal_scope
        await on_url("https://auth.example.test/disabled")
        return "descriptor-after-login"

    async def track_resolve(service: MCPAuthenticationService, reference):
        resolve_calls.append(reference.server_name)
        return await original_resolve(service, reference)

    monkeypatch.setattr(MCPAuthenticationService, "login", login)
    monkeypatch.setattr(MCPAuthenticationService, "resolve", track_resolve)

    response = MCPCatalogMutationResponse.model_validate(
        await backend_contract_connection.client.request(
            "mcp_catalog/login",
            MCPLoginParams(session_id=session_id, name=_OAUTH_SERVER),
        )
    )

    assert response.runtime is not None
    assert response.runtime.mcp.statuses[_OAUTH_SERVER] == "disabled"
    assert _OAUTH_SERVER not in resolve_calls


@pytest.mark.asyncio
async def test_sessionless_mcp_mutations_do_not_build_a_session_runtime_and_bootstrap(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    process = HarnessProcess(services=process_services)
    build_calls = 0
    build_name = "build_unified_session_context"
    original_build = getattr(process, build_name)

    async def tracked_build(*args: object, **kwargs: object):
        nonlocal build_calls
        build_calls += 1
        return await original_build(*args, **kwargs)

    async def login(
        service: MCPAuthenticationService,
        name: str,
        *,
        on_url,
        owner: object | None = None,
        principal_scope: str | None = None,
        desktop_client_info: object | None = None,
    ) -> str:
        await on_url("https://auth.example.test/sessionless")
        return service.descriptor_revision(name, principal_scope=principal_scope)

    async def logout(
        service: MCPAuthenticationService,
        name: str,
        *,
        owner: object | None = None,
        principal_scope: str | None = None,
    ) -> str:
        return service.descriptor_revision(name, principal_scope=principal_scope)

    monkeypatch.setattr(process, build_name, tracked_build)
    monkeypatch.setattr(MCPAuthenticationService, "login", login)
    monkeypatch.setattr(MCPAuthenticationService, "logout", logout)
    connection = await _connect_recording_client(
        process=process, process_services=process_services
    )
    session_id: str | None = None
    try:
        added = MCPAddResponse.model_validate(
            await connection.client.request(
                "mcp_catalog/add",
                MCPAddParams(
                    url="https://sessionless.example.test/mcp",
                    name="sessionless",
                    scopes=[],
                    transport="streamable-http",
                ),
            )
        )
        alias_add = MCPAddResponse.model_validate(
            await connection.client.request(
                "mcp/add",
                MCPAddParams(
                    url="https://sessionless.example.test/mcp",
                    name="sessionless",
                    scopes=[],
                    transport="streamable-http",
                ),
            )
        )
        disabled = MCPCatalogMutationResponse.model_validate(
            await connection.client.request(
                "mcp_catalog/toggle",
                MCPToggleParams(name="sessionless", source="server", disabled=True),
            )
        )
        enabled = MCPCatalogMutationResponse.model_validate(
            await connection.client.request(
                "mcp/toggle",
                MCPToggleParams(name="sessionless", source="server", disabled=False),
            )
        )
        logged_in = MCPCatalogMutationResponse.model_validate(
            await connection.client.request(
                "mcp_catalog/login", MCPLoginParams(name="sessionless")
            )
        )
        alias_login = MCPCatalogMutationResponse.model_validate(
            await connection.client.request(
                "mcp/login", MCPLoginParams(name="sessionless")
            )
        )
        logged_out = MCPCatalogMutationResponse.model_validate(
            await connection.client.request(
                "mcp_catalog/logout", MCPLogoutParams(name="sessionless")
            )
        )
        alias_logout = MCPCatalogMutationResponse.model_validate(
            await connection.client.request(
                "mcp/logout", MCPLogoutParams(name="sessionless")
            )
        )
        final_disable = MCPCatalogMutationResponse.model_validate(
            await connection.client.request(
                "mcp_catalog/toggle",
                MCPToggleParams(name="sessionless", source="server", disabled=True),
            )
        )
        removed = MCPRemoveResponse.model_validate(
            await connection.client.request(
                "mcp_catalog/remove", MCPRemoveParams(name=_HEALTHY_SERVER)
            )
        )

        assert added.runtime is None
        assert alias_add.runtime is None
        assert disabled.runtime is None
        assert enabled.runtime is None
        assert logged_in.runtime is None
        assert alias_login.runtime is None
        assert logged_out.runtime is None
        assert alias_logout.runtime is None
        assert final_disable.runtime is None
        assert removed.runtime is None
        assert build_calls == 0
        assert (
            _received_method_count(connection.transport.timeline, "runtime/updated")
            == 0
        )

        started = SessionStartResponse.model_validate(
            await connection.client.request("session/start", SessionStartParams())
        )
        session_id = started.state.session.id
        assert build_calls == 1
        read = MCPReadResponse.model_validate(
            await connection.client.request(
                "mcp_catalog/read", MCPReadParams(session_id=session_id)
            )
        )
        assert _source(read, "sessionless").status is MCPSourceStatus.DISABLED
        assert _HEALTHY_SERVER not in read.mcp.statuses
    finally:
        await connection.close(session_id)


@pytest.fixture
def global_tool_filter(
    request: pytest.FixtureRequest,
    config_dir: Path,
    backend_contract_mcp_configuration: None,
) -> None:
    config_path = config_dir / "config.toml"
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    config.update(request.param)
    config_path.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.fixture
def echo_disabled_on_server(
    config_dir: Path, backend_contract_mcp_configuration: None
) -> None:
    config_path = config_dir / "config.toml"
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    config["mcp_servers"][0]["disabled_tools"] = ["echo"]
    config_path.write_text(tomli_w.dumps(config), encoding="utf-8")


async def _enable_echo(
    connection: BackendContractConnection, session_id: str
) -> MCPReadResponse:
    await connection.client.request(
        "mcp_catalog/toggle",
        MCPToggleParams(
            session_id=session_id,
            name=_HEALTHY_SERVER,
            source="server",
            disabled=False,
            tool_name="echo",
        ),
    )
    return MCPReadResponse.model_validate(
        await connection.client.request(
            "mcp_catalog/read", MCPReadParams(session_id=session_id)
        )
    )


@pytest.mark.parametrize(
    ("global_tool_filter", "reason", "summarize_enabled"),
    [
        (
            {"disabled_tools": [f"{_HEALTHY_SERVER}_echo"]},
            "your disabled_tools setting matches",
            True,
        ),
        (
            {"disabled_tools": ["re:broken("]},
            "your disabled_tools setting has an invalid re: pattern, which hides",
            False,
        ),
        (
            {"enabled_tools": [f"{_HEALTHY_SERVER}_summarize"]},
            "your enabled_tools setting does not match",
            True,
        ),
    ],
    indirect=["global_tool_filter"],
)
@pytest.mark.asyncio
async def test_enabling_a_tool_hidden_by_the_global_filter_names_the_filter(
    global_tool_filter: None,
    reason: str,
    summarize_enabled: bool,
    config_dir: Path,
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: The global enabled_tools or disabled_tools hides one tool of a connected server.
    *Do*: Enable that tool from the MCP catalog.
    *Assert*: The toggle is rejected with the setting to change, and nothing is written.
    """
    await backend_contract_session.resources.runtime.wait_until_ready()
    await wait_for_background_integrations()
    session_id = backend_contract_session.session_id
    config_path = config_dir / "config.toml"
    before = config_path.read_text(encoding="utf-8")

    with pytest.raises(AppServerResponseError) as exc_info:
        await _enable_echo(backend_contract_connection, session_id)

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert exc_info.value.error.message == (
        f"'echo' stays off: {reason} healthy_echo. "
        "Change enabled_tools/disabled_tools to turn it on."
    )
    assert config_path.read_text(encoding="utf-8") == before
    read = MCPReadResponse.model_validate(
        await backend_contract_connection.client.request(
            "mcp_catalog/read", MCPReadParams(session_id=session_id)
        )
    )
    assert sorted(
        (tool.name, tool.enabled) for tool in _source(read, _HEALTHY_SERVER).tools
    ) == [("echo", False), ("summarize", summarize_enabled)]


@pytest.mark.parametrize(
    "global_tool_filter",
    [{"disabled_tools": [f"{_HEALTHY_SERVER}_echo"]}],
    indirect=True,
)
@pytest.mark.asyncio
async def test_enabling_a_tool_hidden_on_its_server_and_globally_clears_the_server_entry(
    echo_disabled_on_server: None,
    global_tool_filter: None,
    config_dir: Path,
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: Both the server's disabled_tools and the global disabled_tools hide one tool.
    *Do*: Enable that tool from the MCP catalog.
    *Assert*: The server entry is cleared without a refusal; the global filter still hides the tool.
    """
    await backend_contract_session.resources.runtime.wait_until_ready()
    await wait_for_background_integrations()

    read = await _enable_echo(
        backend_contract_connection, backend_contract_session.session_id
    )

    config = tomllib.loads((config_dir / "config.toml").read_text(encoding="utf-8"))
    assert config["mcp_servers"][0]["disabled_tools"] == []
    assert config["disabled_tools"] == [f"{_HEALTHY_SERVER}_echo"]
    assert sorted(
        (tool.name, tool.enabled) for tool in _source(read, _HEALTHY_SERVER).tools
    ) == [("echo", False), ("summarize", True)]


@pytest.mark.parametrize(
    "global_tool_filter",
    [{"enabled_tools": [""], "disabled_tools": [" "]}],
    indirect=True,
)
@pytest.mark.asyncio
async def test_blank_tool_filter_entries_hide_no_tools(
    global_tool_filter: None,
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: config.toml holds `enabled_tools = [""]` and `disabled_tools = [" "]`.
    *Do*: Read the MCP catalog of a session.
    *Assert*: Every tool stays enabled, as with no filter at all.
    """
    await backend_contract_session.resources.runtime.wait_until_ready()
    await wait_for_background_integrations()

    read = MCPReadResponse.model_validate(
        await backend_contract_connection.client.request(
            "mcp_catalog/read",
            MCPReadParams(session_id=backend_contract_session.session_id),
        )
    )

    assert sorted(
        (tool.name, tool.enabled) for tool in _source(read, _HEALTHY_SERVER).tools
    ) == [("echo", True), ("summarize", True)]


@pytest.mark.asyncio
async def test_sessionless_mcp_mutation_conflicts_with_an_active_session(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    await backend_contract_session.resources.runtime.wait_until_ready()
    await wait_for_background_integrations()
    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_connection.client.request(
            "mcp_catalog/toggle",
            MCPToggleParams(name=_HEALTHY_SERVER, source="server", disabled=True),
        )

    assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["additive", "restrictive"])
async def test_mcp_convergence_failure_preserves_safe_public_state(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    await backend_contract_session.resources.runtime.wait_until_ready()
    await wait_for_background_integrations()
    backend_type = _backend_class()

    async def fail_convergence(*args: object, **kwargs: object):
        del args, kwargs
        raise SessionBackendError(
            ProtocolErrorCode.INTERNAL_ERROR, "injected backend convergence failure"
        )

    monkeypatch.setattr(backend_type, "reconfigure_mcp", fail_convergence)
    session_id = backend_contract_session.session_id
    with pytest.raises(AppServerResponseError) as exc_info:
        if change == "additive":
            await backend_contract_connection.client.request(
                "mcp_catalog/add",
                MCPAddParams(
                    session_id=session_id,
                    url="https://drift.example.test/mcp",
                    name="drift",
                    scopes=[],
                    transport="streamable-http",
                ),
            )
        else:
            await backend_contract_connection.client.request(
                "mcp_catalog/toggle",
                MCPToggleParams(
                    session_id=session_id,
                    name=_HEALTHY_SERVER,
                    source="server",
                    disabled=True,
                ),
            )

    assert exc_info.value.error.code is ProtocolErrorCode.INTERNAL_ERROR
    read = MCPReadResponse.model_validate(
        await backend_contract_connection.client.request(
            "mcp_catalog/read", MCPReadParams(session_id=session_id)
        )
    )
    affected = "drift" if change == "additive" else _HEALTHY_SERVER
    assert _source(read, affected).status is MCPSourceStatus.UNAVAILABLE
    assert "did not converge" in read.mcp.discovery_errors[affected]
    assert _source(read, _OAUTH_SERVER).status is MCPSourceStatus.DISABLED


class _RecordingTransport:
    def __init__(self, delegate: JsonRpcTransport) -> None:
        self._delegate = delegate
        self.timeline: list[tuple[str, dict[str, Any]]] = []
        self._changed = asyncio.Event()

    async def send(self, message: dict[str, Any]) -> None:
        self.timeline.append(("sent", message.copy()))
        self._changed.set()
        await self._delegate.send(message)

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        async for message in self._delegate.messages():
            self.timeline.append(("received", message.copy()))
            self._changed.set()
            yield message

    async def close(self) -> None:
        await self._delegate.close()

    async def wait_for(self, predicate, *, timeout: float = 5.0) -> None:
        async def wait() -> None:
            while not predicate(self.timeline):
                self._changed.clear()
                if predicate(self.timeline):
                    return
                await self._changed.wait()

        await asyncio.wait_for(wait(), timeout=timeout)


@dataclass(slots=True)
class _RecordingConnection:
    client: AppServerClient
    process: HarnessProcess
    transport: _RecordingTransport

    async def close(self, session_id: str | None) -> None:
        if session_id is not None:
            try:
                await self.client.request(
                    "session/stop", SessionStopParams(session_id=session_id)
                )
            except (AppServerResponseError, RuntimeError):
                pass
        await self.client.close()
        await self.process.close()


async def _connect_recording_client(
    *, process: HarnessProcess | None = None, process_services: ProcessServices
) -> _RecordingConnection:
    effective_process = process or HarnessProcess(services=process_services)
    client_transport, server_transport = memory_transport_pair()
    recording = _RecordingTransport(cast(JsonRpcTransport, client_transport))
    harness = await create_harness_server(
        server_transport, transport_kind="in_process", process=effective_process
    )
    client = AppServerClient(recording, run_peer=harness.serve)
    try:
        await client.start()
        await client.initialize(
            ClientInfo(name="mcp-backend-contract-test", version="0"),
            ClientCapabilities(),
        )
        await client.notify("initialized")
    except BaseException:
        await client.close()
        await effective_process.close()
        raise
    return _RecordingConnection(client, effective_process, recording)


def _received_method_count(
    timeline: list[tuple[str, dict[str, Any]]], method: str
) -> int:
    return sum(
        direction == "received" and message.get("method") == method
        for direction, message in timeline
    )


def _assert_login_wire_order(timeline: list[tuple[str, dict[str, Any]]]) -> None:
    login_request = next(
        message
        for direction, message in timeline
        if direction == "sent" and message.get("method") == "mcp_catalog/login"
    )
    request_id = login_request["id"]

    def received_index(predicate) -> int:
        return next(
            index
            for index, (direction, message) in enumerate(timeline)
            if direction == "received" and predicate(message)
        )

    auth_url = received_index(
        lambda message: message.get("method") == "mcp_catalog/authUrl"
    )
    compatibility_auth_url = received_index(
        lambda message: message.get("method") == "mcp/authUrl"
    )
    response = received_index(lambda message: message.get("id") == request_id)
    runtime_updated = received_index(
        lambda message: message.get("method") == "runtime/updated"
    )
    assert auth_url < response
    assert compatibility_auth_url < response
    assert response < runtime_updated


def _configure_counting_servers(config_dir: Path, tmp_path: Path) -> dict[str, Path]:
    """A healthy and a failing stdio server, each logging every tools/list."""
    logs = {name: tmp_path / f"{name}.log" for name in ("counted", "failing")}
    config_path = config_dir / "config.toml"
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    config["mcp_servers"] = [
        {
            "name": name,
            "transport": "stdio",
            "command": [
                sys.executable,
                _FAKE_MCP_SERVER,
                str(log),
                "fail" if name == "failing" else "ok",
            ],
            "startup_timeout_sec": 30.0,
            "tool_timeout_sec": 30.0,
        }
        for name, log in logs.items()
    ]
    config_path.write_text(tomli_w.dumps(config), encoding="utf-8")
    return logs


def _listed(log: Path) -> int:
    return len(log.read_text().splitlines()) if log.exists() else 0


@pytest.mark.asyncio
async def test_sessions_of_one_process_discover_each_mcp_server_once(
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
) -> None:
    """*Prepare*: A healthy and a failing stdio MCP server, nothing cached, and
      two channels of one multiplexed process.
    *Do*: Open a session on the first channel and let its discovery finish,
      then open one on the second channel.
    *Assert*: The second session routes the healthy server's tools from the
      shared cache and reports the failing one unavailable, and neither
      server is contacted again.
    """
    # Prepare
    logs = _configure_counting_servers(config_dir, tmp_path)
    connections = [
        await connect_backend_contract_host(
            session_options=SessionOptions(),
            capabilities=ClientCapabilities(),
            process_services=process_services,
        )
        for _ in range(2)
    ]

    # Do
    sessions: list[AppServerSession] = []
    reads: list[MCPReadResponse] = []
    listed: list[dict[str, int]] = []
    try:
        for connection in connections:
            session = await connection.host.open_session()
            sessions.append(session)
            await session.resources.runtime.wait_until_ready()
            await wait_for_background_integrations()
            reads.append(
                MCPReadResponse.model_validate(
                    await connection.client.request(
                        "mcp_catalog/read", MCPReadParams(session_id=session.session_id)
                    )
                )
            )
            listed.append({name: _listed(log) for name, log in logs.items()})
    finally:
        for session in sessions:
            await session.close()
        for connection in connections:
            await connection.host.close()

    # Assert
    assert listed == [{"counted": 1, "failing": 1}] * 2
    for read in reads:
        counted = _source(read, "counted")
        assert counted.status is MCPSourceStatus.ENABLED
        assert {tool.name for tool in counted.tools} == {"echo", "summarize"}
        assert _source(read, "failing").status is MCPSourceStatus.UNAVAILABLE
