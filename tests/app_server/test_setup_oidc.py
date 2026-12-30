from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import keyring
import pytest
import respx

from tests.app_server._helpers import setup_client
from vibe.app_server._credential_selection import ConnectionCredentialSelection
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._model import validate_wire
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import (
    HarnessProcess,
    HarnessServer,
    create_harness_server,
)
from vibe.app_server._setup_oidc import SetupOidcHandler
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientInfo,
    ConnectionEnvironment,
    ProtocolErrorCode,
    SetupAuthStatusResponse,
    SetupStatusResponse,
)
from vibe.app_server.provider_auth import ProviderCredentialSourceKind
from vibe.app_server.transport import memory_transport_pair
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider, AuthTelemetry
from vibe.setup.auth._cli_oidc_platform_credentials import (
    CliOidcPlatformCredentialProvider,
)
from vibe.setup.auth._oidc_service import OidcService
from vibe.utils import AgentEntrypoint

_STORED_OIDC_SESSION = "stored-oidc-session"


async def _setup_client_with_server(
    *,
    entrypoint: AgentEntrypoint,
    process_services: ProcessServices,
    environment: ConnectionEnvironment | None = None,
) -> tuple[AppServerClient, HarnessServer]:
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(
        ClientInfo(name="setup-test", version="1", entrypoint=entrypoint),
        environment=environment,
    )
    await client.notify("initialized")
    return client, server


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["start", "poll", "cancel", "probe", "clear"])
async def test_unregistered_custom_issuer_rejects_oidc_rpc(monkeypatch, method):
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    with pytest.raises(RequestFailure, match="VIBE_CLI_OIDC_CLIENT_ID"):
        await SetupOidcHandler().dispatch(f"setup/oidc-{method}", {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entrypoint", "extension_key_fallback", "expected"),
    [
        ("vscode", None, "VS Code"),
        ("desktop", "true", "VS Code"),
        ("cli", None, "your terminal"),
        ("desktop", None, "your terminal"),
    ],
)
async def test_oidc_start_sets_callback_return_destination_for_client(
    monkeypatch, entrypoint, extension_key_fallback, expected
):
    if extension_key_fallback is None:
        monkeypatch.delenv("VIBE_EXTENSION_KEY_FALLBACK", raising=False)
    else:
        monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", extension_key_fallback)
    attempt = SimpleNamespace(attempt_id="attempt")
    service = SimpleNamespace(start=AsyncMock(return_value=attempt), cancel=AsyncMock())
    monkeypatch.setattr(OidcService, "from_env", lambda: service)
    handler = SetupOidcHandler()

    await handler.dispatch(
        "setup/oidc-start",
        {},
        client_info=ClientInfo(name="test", version="1", entrypoint=entrypoint),
    )

    assert service.return_destination == expected


@pytest.mark.asyncio
async def test_oidc_rpc_projects_only_nonsecret_results(monkeypatch):
    attempt = SimpleNamespace(
        attempt_id="attempt",
        authorization_url="https://issuer.example/authorize",
        status="completed",
        detail=None,
        storage_notice=None,
    )
    service = SimpleNamespace(
        start=AsyncMock(return_value=attempt),
        poll=lambda _: attempt,
        cancel=AsyncMock(),
        probe=AsyncMock(return_value={"issuer": "issuer", "subject": "user"}),
        clear=AsyncMock(),
    )
    monkeypatch.setattr(OidcService, "from_env", lambda: service)
    handler = SetupOidcHandler()
    assert (await handler.dispatch("setup/oidc-start", {})).model_dump() == {
        "attemptId": "attempt"
    }
    assert (
        await handler.dispatch("setup/oidc-poll", {"attemptId": "attempt"})
    ).model_dump() == {
        "status": "completed",
        "authorizationUrl": "https://issuer.example/authorize",
        "detail": None,
    }
    assert (await handler.dispatch("setup/oidc-probe", {})).model_dump() == {
        "issuer": "issuer",
        "subject": "user",
    }
    await handler.dispatch("setup/oidc-clear", {})
    service.clear.assert_awaited_once()


@pytest.mark.asyncio
async def test_oidc_rpc_returns_id_then_polls_sanitized_initialization_failure(
    monkeypatch,
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "public-client")
    service = OidcService.from_env()

    def failing_session():
        raise ValueError("secret-token")

    monkeypatch.setattr(service.client, "session", failing_session)
    monkeypatch.setattr(OidcService, "from_env", lambda: service)
    handler = SetupOidcHandler()
    started = (await handler.dispatch("setup/oidc-start", {})).model_dump()
    assert set(started) == {"attemptId"}
    attempt_id = started["attemptId"]
    assert isinstance(attempt_id, str) and attempt_id
    assert (
        await handler.dispatch("setup/oidc-poll", {"attemptId": attempt_id})
    ).model_dump() == {"status": "waiting", "authorizationUrl": None, "detail": None}
    attempt = service.poll(attempt_id)
    assert attempt.task is not None
    await asyncio.wait_for(attempt.task, 1)
    polled = (
        await handler.dispatch("setup/oidc-poll", {"attemptId": attempt_id})
    ).model_dump()
    assert polled["status"] == "failed"
    assert polled["authorizationUrl"] is None
    assert polled["detail"] is not None
    assert "secret-token" not in str(polled)


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["cli", "acp"])
async def test_setup_status_allows_cli_api_key_fallback_while_keeping_oidc_primary(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, entrypoint: str
) -> None:
    """Interactive CLI / ACP setup keeps OIDC enabled as the primary flow
    while advertising ``allowMistralApiKeySetup=True`` so users can always
    fall back to pasting a Mistral API key.
    """
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    client, client_transport, server_transport = await setup_client(
        entrypoint=entrypoint, process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw["oidcEnabled"] is True
        assert raw["allowMistralApiKeySetup"] is True
        assert raw["provider"]["allowMistralApiKeySetup"] is True
        status = validate_wire(SetupStatusResponse, raw)
        assert status.oidc_enabled is True
        assert status.allow_mistral_api_key_setup is True
        assert status.provider.allow_mistral_api_key_setup is True
        assert status.has_api_key is False
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_setup_status_flag_does_not_replace_api_key_presence(
    monkeypatch, process_services: ProcessServices
):
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        status = validate_wire(
            SetupStatusResponse, await client.request("setup/status", {})
        )
        assert status.oidc_enabled is True
        assert status.allow_mistral_api_key_setup is False
        assert status.provider.allow_mistral_api_key_setup is False
        assert status.has_api_key is False
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_setup_status_allows_mistral_api_key_setup_when_api_key_persisted_under_flag(
    monkeypatch, process_services: ProcessServices
):
    """When ``api_key`` is persisted and ``VIBE_CLI_OIDC_ENABLED=true``,
    ``setup/status`` reports ``allowMistralApiKeySetup=True`` so the wizard
    does not block API-key submission client-side while the server allows it.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw["oidcEnabled"] is True
        assert raw["allowMistralApiKeySetup"] is True
        assert raw["provider"]["allowMistralApiKeySetup"] is True
        status = validate_wire(SetupStatusResponse, raw)
        assert status.allow_mistral_api_key_setup is True
        assert status.provider.allow_mistral_api_key_setup is True
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_setup_status_omits_allow_mistral_api_key_setup_when_issuer_unregistered(
    monkeypatch, process_services: ProcessServices
):
    """When a custom ``VIBE_CLI_OIDC_ISSUER`` has no client registration,
    ``allowMistralApiKeySetup`` and ``oidcFlow`` are omitted on the wire.
    """
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "device")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert "allowMistralApiKeySetup" not in raw
        assert "allowMistralApiKeySetup" not in raw["provider"]
        assert "oidcFlow" not in raw
        status = validate_wire(SetupStatusResponse, raw)
        assert status.allow_mistral_api_key_setup is None
        assert status.provider.allow_mistral_api_key_setup is None
        assert status.oidc_flow is None
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_updates", "platform", "expected_flow"),
    [
        ({"VIBE_CLI_OIDC_FLOW": "browser"}, None, "browser"),
        ({"VIBE_CLI_OIDC_FLOW": "device"}, None, "device"),
        ({"VIBE_CLI_OIDC_FLOW": "auto"}, "darwin", "browser"),
        ({"VIBE_CLI_OIDC_FLOW": "auto", "DISPLAY": ":0"}, "linux", "browser"),
        (
            {
                "VIBE_CLI_OIDC_FLOW": "auto",
                "SSH_CONNECTION": "10.0.0.1 12345 10.0.0.2 22",
            },
            "darwin",
            "device",
        ),
        ({"VIBE_CLI_OIDC_FLOW": "auto"}, "linux", "device"),
    ],
)
async def test_setup_status_reports_resolved_oidc_flow(
    monkeypatch,
    process_services: ProcessServices,
    env_updates: dict[str, str],
    platform: str | None,
    expected_flow: str,
):
    """When ``VIBE_CLI_OIDC_ENABLED=true``, ``setup/status`` exposes the
    server-resolved ``oidcFlow`` so clients render flow-aware onboarding copy.
    """
    from vibe.setup.auth import _oidc_config

    for var in (
        "VIBE_CLI_OIDC_FLOW",
        "SSH_CLIENT",
        "SSH_CONNECTION",
        "SSH_TTY",
        "DISPLAY",
        "WAYLAND_DISPLAY",
    ):
        monkeypatch.delenv(var, raising=False)
    for key, value in env_updates.items():
        monkeypatch.setenv(key, value)
    if platform is not None:
        monkeypatch.setattr(_oidc_config.sys, "platform", platform)
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw["oidcFlow"] == expected_flow
        status = validate_wire(SetupStatusResponse, raw)
        assert status.oidc_flow == expected_flow
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_setup_status_omits_oidc_flow_on_invalid_flow_env(
    monkeypatch, process_services: ProcessServices
):
    """An invalid ``VIBE_CLI_OIDC_FLOW`` must not break ``setup/status``; it
    omits ``oidcFlow`` and lets ``setup/oidc-start`` surface the error.
    """
    monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "magic")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw["oidcEnabled"] is True
        assert "oidcFlow" not in raw
        status = validate_wire(SetupStatusResponse, raw)
        assert status.oidc_flow is None
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_setup_status_reports_the_cli_oidc_session_over_a_keyring_key(
    monkeypatch, process_services: ProcessServices
):
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: "keyring-api-key"
    )
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.read_stored_oidc_tokens", lambda: object()
    )
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        status = validate_wire(
            SetupStatusResponse, await client.request("setup/status", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert status.active_credential_source is ProviderCredentialSourceKind.CLI_OIDC


def _mock_stored_cli_oidc_session(
    monkeypatch: pytest.MonkeyPatch, *, api_key: str | None = None
) -> dict[str, str | None]:
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    state: dict[str, str | None] = {"oidc": _STORED_OIDC_SESSION, "api_key": api_key}
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(
        "vibe.setup.auth.auth_state.get_api_key_from_keyring",
        lambda _: state["api_key"],
    )
    monkeypatch.setattr(
        "vibe.utils.keyring_reads.get_api_key_from_keyring", lambda _: state["api_key"]
    )
    monkeypatch.setattr(
        CliOidcPlatformCredentialProvider,
        "has_credential",
        lambda self: state["oidc"] is not None,
    )
    monkeypatch.setattr(
        CliOidcPlatformCredentialProvider,
        "credential_presence",
        lambda self: state["oidc"] is not None,
    )
    monkeypatch.setattr(
        ApiKeyPlatformCredentialProvider,
        "has_credential",
        lambda self: state["api_key"] is not None,
    )
    monkeypatch.setattr(
        ApiKeyPlatformCredentialProvider,
        "credential_presence",
        lambda self: state["api_key"] is not None,
    )

    def api_key_telemetry(_self: object) -> AuthTelemetry | None:
        if state["api_key"] is None:
            return None
        return AuthTelemetry(auth_mechanism="api_key", credential_source="os_keyring")

    monkeypatch.setattr(
        ApiKeyPlatformCredentialProvider, "auth_telemetry", api_key_telemetry
    )
    return state


@pytest.mark.asyncio
async def test_auth_status_reports_stored_cli_oidc_session_as_authenticated(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    _mock_stored_cli_oidc_session(monkeypatch)
    client, client_transport, server_transport = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.authenticated is True
    # The OIDC token bundle lives in the OS keyring, so the existing wire
    # state describes it without adding a client-visible enum value.
    assert response.auth_state == "os_keyring"
    assert response.sign_out_available is True


@pytest.mark.asyncio
async def test_auth_status_uses_the_custom_providers_api_key_target(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from vibe.core.config import DEFAULT_PROVIDERS

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    state["oidc"] = None
    provider = next(p for p in DEFAULT_PROVIDERS if p.name == "mistral").model_copy(
        update={"api_base": "https://custom.example/v1"}
    )
    monkeypatch.setattr("vibe.app_server._setup._seed_provider", lambda _: provider)
    client, client_transport, server_transport = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.authenticated is True
    assert response.auth_state == "os_keyring"


@pytest.mark.asyncio
async def test_cli_auth_status_offers_oidc_sign_out_with_a_shell_fallback(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    _mock_stored_cli_oidc_session(monkeypatch)
    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        # The connection bound OIDC before this shell fallback appeared; its
        # selected credential must not silently change to the fallback.
        monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.authenticated is True
    assert response.auth_state == "os_keyring"
    assert response.sign_out_available is True


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key", [None, "keyring-api-key"])
async def test_auth_status_rejects_unknown_selected_oidc_presence(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    api_key: str | None,
) -> None:
    _mock_stored_cli_oidc_session(monkeypatch, api_key=api_key)
    monkeypatch.setattr(
        CliOidcPlatformCredentialProvider, "credential_presence", lambda _self: None
    )
    client, client_transport, server_transport = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/auth-status", {})
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INTERNAL_ERROR
    assert "OIDC credential presence is unknown" in exc_info.value.error.message


@pytest.mark.asyncio
async def test_api_key_first_extension_disables_sign_out_while_oidc_is_unknown(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    monkeypatch.setattr(
        CliOidcPlatformCredentialProvider, "credential_presence", lambda _self: None
    )
    client, client_transport, server_transport = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.authenticated is True
    assert response.sign_out_available is False


@pytest.mark.asyncio
async def test_auth_status_does_not_use_a_fallback_key_for_a_missing_bound_oidc_session(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    state["oidc"] = None
    client, client_transport, server_transport = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.authenticated is False
    assert response.auth_state == "signed_out"
    # The bound OIDC session is absent, but sign-out can still clean up the
    # removable fallback key without authenticating through it.
    assert response.sign_out_available is True


@pytest.mark.asyncio
async def test_auth_status_keeps_the_connections_bound_api_key_mechanism(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    state = _mock_stored_cli_oidc_session(monkeypatch)
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        # Another process switches the shared mechanism after this connection
        # initialized. Its bound API-key choice must not change underneath it.
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert state["oidc"] == _STORED_OIDC_SESSION
    assert response.authenticated is False
    assert response.auth_state == "signed_out"


def _use_env_var_less_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    from vibe.core.config import DEFAULT_PROVIDERS

    provider = next(p for p in DEFAULT_PROVIDERS if p.name == "mistral").model_copy(
        update={"api_key_env_var": ""}
    )
    monkeypatch.setattr("vibe.app_server._setup._seed_provider", lambda _: provider)


@pytest.mark.asyncio
async def test_auth_status_does_not_borrow_oidc_for_env_var_less_provider(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    state = _mock_stored_cli_oidc_session(monkeypatch)
    _use_env_var_less_provider(monkeypatch)
    client, client_transport, server_transport = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert state["oidc"] == _STORED_OIDC_SESSION
    assert response.authenticated is True
    assert response.auth_state == "auth_not_required"
    assert response.sign_out_available is False


@pytest.mark.asyncio
async def test_sign_out_does_not_clear_oidc_for_env_var_less_provider(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    _mock_stored_cli_oidc_session(monkeypatch)
    _use_env_var_less_provider(monkeypatch)
    service = SimpleNamespace(clear=AsyncMock(), cancel=AsyncMock())
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    client, client_transport, server_transport = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/sign-out", {})
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    service.clear.assert_not_called()


@pytest.mark.asyncio
async def test_extension_sign_out_rejects_an_unremovable_env_key_before_clearing_oidc(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    state = _mock_stored_cli_oidc_session(monkeypatch)
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")
    service = SimpleNamespace(clear=AsyncMock(), cancel=AsyncMock())
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    client, client_transport, server_transport = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/sign-out", {})
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    service.clear.assert_not_called()
    assert state["oidc"] == _STORED_OIDC_SESSION


@pytest.mark.asyncio
@pytest.mark.parametrize("mechanism", ["oidc", "api_key"])
@pytest.mark.parametrize("api_key", [None, "keyring-api-key"])
async def test_extension_sign_out_fails_closed_when_oidc_presence_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    mechanism: str,
    api_key: str | None,
) -> None:
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key=api_key)
    write_persisted_auth_mechanism(AuthMechanism(mechanism))
    monkeypatch.setattr(
        CliOidcPlatformCredentialProvider, "credential_presence", lambda _self: None
    )
    service = SimpleNamespace(clear=AsyncMock(), cancel=AsyncMock())
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    monkeypatch.setattr(
        "vibe.app_server._setup.remove_api_key",
        lambda *_args, **_kwargs: pytest.fail(
            "unknown OIDC presence must block removal"
        ),
    )
    client, client_transport, server_transport = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/sign-out", {})
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INTERNAL_ERROR
    assert "OIDC credential presence is unknown" in exc_info.value.error.message
    service.clear.assert_not_called()
    assert state == {"oidc": _STORED_OIDC_SESSION, "api_key": api_key}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["setup/auth-status", "setup/sign-out"])
@pytest.mark.parametrize("entrypoint", ["vscode", "desktop"])
async def test_extension_without_oidc_registration_keeps_legacy_api_key_behavior(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    method: str,
    entrypoint: AgentEntrypoint,
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    removed: list[str] = []
    service = SimpleNamespace(clear=AsyncMock(), cancel=AsyncMock())

    def fake_remove(provider: object, **_kwargs: object) -> None:
        removed.append(getattr(provider, "name", "unknown"))
        state["api_key"] = None

    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    monkeypatch.setattr("vibe.app_server._setup.remove_api_key", fake_remove)
    client, _ = await _setup_client_with_server(
        entrypoint=entrypoint, process_services=process_services
    )
    try:
        result = await client.request(method, {})
    finally:
        await client.close()

    if method == "setup/auth-status":
        response = validate_wire(SetupAuthStatusResponse, result)
        assert response.authenticated is True
        assert response.auth_state == "os_keyring"
        assert response.sign_out_available is True
        assert removed == []
    else:
        assert result == {}
        assert removed == ["mistral"]
    service.clear.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "entrypoint",
        "expected_removed",
        "expected_authenticated",
        "expected_state",
        "expected_sign_out_available",
    ),
    [
        ("vscode", ["mistral"], False, "signed_out", False),
        ("desktop", ["mistral"], False, "signed_out", False),
        ("cli", [], True, "os_keyring", True),
    ],
)
async def test_sign_out_clears_oidc_and_only_extension_fallback_api_key(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    entrypoint: AgentEntrypoint,
    expected_removed: list[str],
    expected_authenticated: bool,
    expected_state: str,
    expected_sign_out_available: bool,
) -> None:
    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    cleared: list[bool] = []
    removed: list[str] = []
    invalidations: list[bool] = []
    service = SimpleNamespace(cancel=AsyncMock())

    async def fake_clear() -> None:
        from vibe.setup.auth._auth_mechanism import clear_persisted_auth_mechanism

        cleared.append(True)
        state["oidc"] = None
        clear_persisted_auth_mechanism()
        service.on_credentials_changed()

    service.clear = fake_clear
    original_invalidate = ConnectionCredentialSelection.invalidate_cli_oidc

    def record_invalidate(self: ConnectionCredentialSelection) -> None:
        invalidations.append(True)
        original_invalidate(self)

    def fake_remove(provider: object, **_kwargs: object) -> None:
        removed.append(getattr(provider, "name", "unknown"))
        state["api_key"] = None

    monkeypatch.setattr(
        ConnectionCredentialSelection, "invalidate_cli_oidc", record_invalidate
    )
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    monkeypatch.setattr("vibe.app_server._setup.remove_api_key", fake_remove)
    client, client_transport, server_transport = await setup_client(
        entrypoint=entrypoint, process_services=process_services
    )
    try:
        await client.request("setup/sign-out", {})
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert cleared == [True]
    assert invalidations
    assert removed == expected_removed
    assert response.authenticated is expected_authenticated
    assert response.auth_state == expected_state
    assert response.sign_out_available is expected_sign_out_available


@pytest.mark.asyncio
async def test_extension_sign_out_clears_oidc_when_api_key_is_preferred(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        clear_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    cleared: list[bool] = []
    removed: list[str] = []
    service = SimpleNamespace(cancel=AsyncMock())

    async def fake_clear() -> None:
        cleared.append(True)
        state["oidc"] = None
        clear_persisted_auth_mechanism()
        service.on_credentials_changed()

    def fake_remove(provider: object, **_kwargs: object) -> None:
        removed.append(getattr(provider, "name", "unknown"))
        state["api_key"] = None

    service.clear = fake_clear
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    monkeypatch.setattr("vibe.app_server._setup.remove_api_key", fake_remove)
    client, client_transport, server_transport = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        await client.request("setup/sign-out", {})
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert cleared == [True]
    assert removed == ["mistral"]
    assert state == {"oidc": None, "api_key": None}
    assert response.authenticated is False
    assert response.auth_state == "signed_out"


@pytest.mark.asyncio
async def test_extension_fallback_removal_failure_preserves_oidc(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from keyring.errors import KeyringError

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    service = SimpleNamespace(clear=AsyncMock(), cancel=AsyncMock())

    def fail_remove(*_args: object, **_kwargs: object) -> None:
        raise KeyringError("locked")

    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    monkeypatch.setattr("vibe.app_server._setup.remove_api_key", fail_remove)
    client, client_transport, server_transport = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/sign-out", {})
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INTERNAL_ERROR
    service.clear.assert_not_called()
    assert state == {"oidc": _STORED_OIDC_SESSION, "api_key": "keyring-api-key"}


@pytest.mark.asyncio
async def test_cli_sign_out_rebinds_to_the_preserved_api_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        AuthMechanismSource,
        clear_persisted_auth_mechanism,
    )

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    service = SimpleNamespace(cancel=AsyncMock())

    async def fake_clear() -> None:
        state["oidc"] = None
        clear_persisted_auth_mechanism()
        service.on_credentials_changed()

    service.clear = fake_clear
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    monkeypatch.setattr(
        "vibe.app_server._setup.remove_api_key",
        lambda *_args, **_kwargs: pytest.fail("the CLI fallback key must be preserved"),
    )
    client, server = await _setup_client_with_server(
        entrypoint="cli", process_services=process_services
    )
    try:
        selection = server._server._credential_selection
        assert selection is not None
        assert selection.cli_mechanism is AuthMechanism.OIDC

        await client.request("setup/sign-out", {})
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )

        assert selection.cli_mechanism is AuthMechanism.API_KEY
        assert selection.cli_mechanism_source is AuthMechanismSource.INFERRED
    finally:
        await client.close()

    assert state == {"oidc": None, "api_key": "keyring-api-key"}
    assert response.authenticated is True
    assert response.auth_state == "os_keyring"


@pytest.mark.asyncio
async def test_extension_sign_out_announces_after_removing_fallback_api_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from vibe.app_server.server import AppServer
    from vibe.setup.auth._auth_mechanism import clear_persisted_auth_mechanism

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    announcements: list[tuple[str | None, str | None]] = []
    original_announce = AppServer._announce_credential_change

    def record_announce(server: AppServer) -> None:
        announcements.append((state["oidc"], state["api_key"]))
        original_announce(server)

    service = SimpleNamespace(cancel=AsyncMock())

    async def fake_clear() -> None:
        state["oidc"] = None
        clear_persisted_auth_mechanism()
        service.on_credentials_changed()

    def fake_remove(_provider: object, **_kwargs: object) -> None:
        state["api_key"] = None

    service.clear = fake_clear
    monkeypatch.setattr(AppServer, "_announce_credential_change", record_announce)
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    monkeypatch.setattr("vibe.app_server._setup.remove_api_key", fake_remove)
    client, client_transport, server_transport = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    announcements.clear()
    try:
        await client.request("setup/sign-out", {})
    finally:
        await client_transport.close()
        await server_transport.close()

    assert len(announcements) >= 2
    assert announcements[-1] == (None, None)


@pytest.mark.asyncio
async def test_auth_status_uses_the_clients_environment_for_extension_identity(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    state = _mock_stored_cli_oidc_session(monkeypatch)
    monkeypatch.delenv("VIBE_EXTENSION_KEY_FALLBACK", raising=False)
    client, _ = await _setup_client_with_server(
        entrypoint="desktop",
        process_services=process_services,
        environment=ConnectionEnvironment(vars={"VIBE_EXTENSION_KEY_FALLBACK": "true"}),
    )
    try:
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
    finally:
        await client.close()

    assert state["oidc"] == _STORED_OIDC_SESSION
    assert response.authenticated is True
    assert response.auth_state == "os_keyring"
    assert response.sign_out_available is True


@pytest.mark.asyncio
async def test_extension_sign_out_rejects_a_client_only_env_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    state = _mock_stored_cli_oidc_session(monkeypatch)
    service = SimpleNamespace(clear=AsyncMock(), cancel=AsyncMock())
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    client, _ = await _setup_client_with_server(
        entrypoint="vscode",
        process_services=process_services,
        environment=ConnectionEnvironment(vars={"MISTRAL_API_KEY": "client-key"}),
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/sign-out", {})
    finally:
        await client.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    service.clear.assert_not_called()
    assert state["oidc"] == _STORED_OIDC_SESSION


@pytest.mark.asyncio
async def test_extension_sign_out_ignores_a_process_only_env_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from vibe.setup.auth._auth_mechanism import clear_persisted_auth_mechanism

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    monkeypatch.setenv("MISTRAL_API_KEY", "process-key")
    removed: list[str] = []
    service = SimpleNamespace(cancel=AsyncMock())

    async def fake_clear() -> None:
        state["oidc"] = None
        clear_persisted_auth_mechanism()
        service.on_credentials_changed()

    def fake_remove(provider: object, **_kwargs: object) -> None:
        removed.append(getattr(provider, "name", "unknown"))
        state["api_key"] = None

    service.clear = fake_clear
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    monkeypatch.setattr("vibe.app_server._setup.remove_api_key", fake_remove)
    client, _ = await _setup_client_with_server(
        entrypoint="vscode",
        process_services=process_services,
        environment=ConnectionEnvironment(vars={}),
    )
    try:
        await client.request("setup/sign-out", {})
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
    finally:
        await client.close()

    assert removed == ["mistral"]
    assert state == {"oidc": None, "api_key": None}
    assert response.authenticated is False
    assert response.auth_state == "signed_out"


@pytest.mark.asyncio
async def test_connection_auth_telemetry_reads_inside_the_connection_environment() -> (
    None
):
    from typing import cast

    from vibe.app_server.server import AppServer
    from vibe.utils.session_environment import (
        SessionEnvironment,
        current_session_environment,
    )

    environment = SessionEnvironment(vars={"CLIENT_ONLY": "true"})
    observed: list[SessionEnvironment | None] = []

    class Selection:
        def current_auth_telemetry(
            self, _env_var: str, _base_url: str | None = None
        ) -> None:
            observed.append(current_session_environment())
            return None

    server = cast(
        AppServer,
        SimpleNamespace(_environment=environment, _credential_selection=Selection()),
    )
    assert await AppServer._connection_auth_telemetry(server, "MISTRAL_API_KEY") is None
    assert observed == [environment]


@pytest.mark.asyncio
async def test_auth_status_waits_for_a_cold_oidc_keyring(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    import threading
    import time

    from pydantic import SecretStr

    from tests.stubs.slow_oidc_keyring import SlowOidcKeyring
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcTokens
    from vibe.utils.api_keys import process_keyring_reads

    real_presence = CliOidcPlatformCredentialProvider.credential_presence
    _mock_stored_cli_oidc_session(monkeypatch)
    client, _ = await _setup_client_with_server(
        entrypoint="vscode", process_services=process_services
    )
    try:
        config = OidcConfig.from_env()
        tokens = OidcTokens(
            issuer=config.issuer,
            client_id=config.client_id,
            audience=config.audience,
            subject="cold-user",
            access_token=SecretStr("access"),
            refresh_token=SecretStr("refresh"),
            id_token=SecretStr("id-token"),
            expires_at=time.time() + 3600,
        )
        slow_keyring = SlowOidcKeyring(tokens, delay_s=0.05).install(monkeypatch)
        # Initialization used the stored-session stub. Restore the real read
        # only now, so auth-status itself starts and awaits the cold read.
        monkeypatch.setattr(
            CliOidcPlatformCredentialProvider, "credential_presence", real_presence
        )
        with process_keyring_reads().off_loop(on_read=lambda: None):
            response = validate_wire(
                SetupAuthStatusResponse, await client.request("setup/auth-status", {})
            )
            assert await asyncio.to_thread(process_keyring_reads().wait_for_reads, 5)
            request_read_threads = list(slow_keyring.read_threads)
            assert threading.current_thread() not in request_read_threads
    finally:
        await client.close()

    assert request_read_threads
    assert response.authenticated is True
    assert response.auth_state == "os_keyring"
    assert response.sign_out_available is True


@pytest.mark.asyncio
async def test_api_key_first_auth_status_waits_for_a_cold_fallback_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    import threading

    from tests.stubs.slow_keyring import SlowKeyring
    from tests.stubs.slow_oidc_keyring import SlowOidcKeyring
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.utils.api_keys import process_keyring_reads

    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    client, _ = await _setup_client_with_server(
        entrypoint="vscode", process_services=process_services
    )
    try:
        api_keyring = SlowKeyring(
            "MISTRAL_API_KEY", "cold-keyring-key", delay_s=0.05
        ).install(monkeypatch)
        SlowOidcKeyring(None, delay_s=0.05).install(monkeypatch)
        with process_keyring_reads().off_loop(on_read=lambda: None):
            response = validate_wire(
                SetupAuthStatusResponse, await client.request("setup/auth-status", {})
            )
            assert await asyncio.to_thread(process_keyring_reads().wait_for_reads, 5)
            request_read_threads = list(api_keyring.read_threads)
            assert threading.current_thread() not in request_read_threads
    finally:
        await client.close()

    assert request_read_threads
    assert response.authenticated is True
    assert response.auth_state == "os_keyring"
    assert response.sign_out_available is True


@pytest.mark.asyncio
async def test_extension_sign_out_with_only_oidc_succeeds(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    state = _mock_stored_cli_oidc_session(monkeypatch)
    service = SimpleNamespace(cancel=AsyncMock())

    async def fake_clear() -> None:
        from vibe.setup.auth._auth_mechanism import clear_persisted_auth_mechanism

        state["oidc"] = None
        clear_persisted_auth_mechanism()
        service.on_credentials_changed()

    service.clear = fake_clear
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    monkeypatch.setattr(
        "vibe.app_server._setup.remove_api_key",
        lambda *_args, **_kwargs: pytest.fail("no API key should be removed"),
    )
    client, server = await _setup_client_with_server(
        entrypoint="vscode", process_services=process_services
    )
    try:
        selection = server._server._credential_selection
        assert selection is not None
        assert selection._extension_prefer_oidc is True

        await client.request("setup/sign-out", {})
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )

        assert selection._extension_prefer_oidc is False
    finally:
        await client.close()

    assert state["oidc"] is None
    assert response.authenticated is False
    assert response.auth_state == "signed_out"
    assert response.sign_out_available is False


@pytest.mark.asyncio
async def test_setup_status_disallows_api_key_setup_when_persisted_oidc_overridden_by_shell_key(
    monkeypatch, process_services: ProcessServices
):
    """With ``VIBE_CLI_OIDC_ENABLED=true`` and persisted ``oidc``, an exported
    shell ``MISTRAL_API_KEY`` overrides the active credential source to
    ``PROCESS_ENV`` ephemerally but must not allow API-key setup.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-key")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        status = validate_wire(
            SetupStatusResponse, await client.request("setup/status", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert status.oidc_enabled is True
    assert status.allow_mistral_api_key_setup is False
    assert status.active_credential_source is ProviderCredentialSourceKind.PROCESS_ENV


@pytest.mark.asyncio
async def test_setup_status_disallows_api_key_setup_on_fresh_flag_on_with_shell_key(
    monkeypatch, process_services: ProcessServices
):
    """On a fresh install (no ``auth_mechanism.json``) with
    ``VIBE_CLI_OIDC_ENABLED=true``, an exported shell ``MISTRAL_API_KEY`` still
    disallows API-key setup while reporting ``PROCESS_ENV`` as the active
    credential source.
    """
    from vibe.setup.auth._auth_mechanism import read_persisted_auth_mechanism

    monkeypatch.setenv("MISTRAL_API_KEY", "editor-key")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        status = validate_wire(
            SetupStatusResponse, await client.request("setup/status", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert status.oidc_enabled is True
    assert status.allow_mistral_api_key_setup is False
    assert status.active_credential_source is ProviderCredentialSourceKind.PROCESS_ENV
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
async def test_oidc_clear_allowed_for_legacy_unpersisted_oidc_with_flag_off_and_shell_key(
    monkeypatch,
):
    """A legacy unpersisted OIDC user (tokens in keyring, no
    ``auth_mechanism.json``) can still run flag-off ``setup/oidc-clear`` and
    ``OidcService.clear()`` even when an explicit shell ``MISTRAL_API_KEY`` is
    exported.
    """
    import time

    from pydantic import SecretStr

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        effective_cli_auth_mechanism,
        read_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcTokens,
        clear_oidc_token_cache,
    )

    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-key")

    config = OidcConfig.from_env()
    backend = FakeKeyring()
    backend.store[("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")] = OidcTokens(
        issuer=config.issuer,
        client_id=config.client_id,
        audience=config.audience,
        subject="user",
        access_token=SecretStr("access"),
        refresh_token=SecretStr("refresh"),
        id_token=SecretStr("id-token"),
        expires_at=time.time() + 3600,
    ).model_dump_json()
    keyring.set_keyring(backend)
    clear_oidc_token_cache()

    assert read_persisted_auth_mechanism() is None
    assert effective_cli_auth_mechanism() is AuthMechanism.API_KEY

    # 1. setup/oidc-clear succeeds without persisting auth_mechanism.json.
    stub_service = SimpleNamespace(clear=AsyncMock())
    monkeypatch.setattr(OidcService, "from_env", lambda: stub_service)
    await SetupOidcHandler().dispatch("setup/oidc-clear", {})
    stub_service.clear.assert_awaited_once()
    assert read_persisted_auth_mechanism() is None

    # 2. OidcService.clear() succeeds too.
    class _EmptyStore(OidcCredentialStore):
        async def take_all(self) -> list:
            return []

    real_service = OidcService(OidcClient(config), _EmptyStore())
    await real_service.clear()
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mismatch",
    [
        {},
        {"issuer": "https://other-issuer.example"},
        {"client_id": "other-client"},
        {"audience": "https://other-audience.example"},
    ],
    ids=["matching", "other_issuer", "other_client_id", "other_audience"],
)
async def test_oidc_clear_allowed_for_dormant_oidc_under_api_key_mechanism(
    monkeypatch, mismatch: dict[str, str]
):
    """``setup/oidc-clear`` and ``OidcService.clear()`` clear any dormant stored
    OIDC bundle (matching or for other issuer/client/audience settings) while
    ``auth_mechanism.json`` is ``api_key``.
    """
    import time

    from pydantic import SecretStr

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcTokens,
        clear_oidc_token_cache,
    )

    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    config = OidcConfig.from_env()
    tokens = OidcTokens(
        issuer=config.issuer,
        client_id=config.client_id,
        audience=config.audience,
        subject="dormant-user",
        access_token=SecretStr("access"),
        refresh_token=None,
        id_token=SecretStr("id-token"),
        expires_at=time.time() + 3600,
    ).model_copy(update=mismatch)
    backend = FakeKeyring()
    backend.store[("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")] = (
        tokens.model_dump_json()
    )
    keyring.set_keyring(backend)
    clear_oidc_token_cache()

    stub_service = SimpleNamespace(clear=AsyncMock())
    monkeypatch.setattr(OidcService, "from_env", lambda: stub_service)
    await SetupOidcHandler().dispatch("setup/oidc-clear", {})
    stub_service.clear.assert_awaited_once()
    assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY

    real_service = OidcService(OidcClient(config), OidcCredentialStore())
    await real_service.clear()
    assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
    assert ("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens") not in backend.store


@pytest.mark.asyncio
async def test_oidc_clear_allowed_when_persisted_oidc_and_flag_turned_off(monkeypatch):
    """A signed-in OIDC user can still sign out via ``setup/oidc-clear`` after
    a rollout flag rollback, and clearing removes the persisted mechanism.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    cleared = []

    async def fake_clear() -> None:
        from vibe.setup.auth._auth_mechanism import clear_persisted_auth_mechanism

        cleared.append(True)
        clear_persisted_auth_mechanism()

    service = SimpleNamespace(
        start=AsyncMock(),
        poll=lambda _: None,
        cancel=AsyncMock(),
        probe=AsyncMock(),
        clear=AsyncMock(side_effect=fake_clear),
    )
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    handler = SetupOidcHandler()
    await handler.dispatch("setup/oidc-clear", {})
    assert cleared == [True]
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
async def test_oidc_clear_allowed_with_flag_off_and_explicit_shell_api_key(monkeypatch):
    """Flag-off ``setup/oidc-clear`` still clears persisted OIDC when an
    explicit shell/editor ``MISTRAL_API_KEY`` ephemerally overrides the
    effective mechanism to ``api_key``.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        clear_persisted_auth_mechanism,
        effective_cli_auth_mechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-key")
    assert effective_cli_auth_mechanism() is AuthMechanism.API_KEY

    async def fake_clear() -> None:
        clear_persisted_auth_mechanism()

    service = SimpleNamespace(
        start=AsyncMock(),
        poll=lambda _: None,
        cancel=AsyncMock(),
        probe=AsyncMock(),
        clear=AsyncMock(side_effect=fake_clear),
    )
    monkeypatch.setattr(OidcService, "from_env", lambda: service)
    handler = SetupOidcHandler()
    await handler.dispatch("setup/oidc-clear", {})
    service.clear.assert_awaited_once()
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
async def test_oidc_service_clear_clears_mechanism(monkeypatch):
    """``OidcService.clear()`` removes tokens and ``auth_mechanism.json``."""
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore

    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    class _EmptyStore(OidcCredentialStore):
        async def take_all(self) -> list:
            return []

    service = OidcService(OidcClient(OidcConfig.from_env()), _EmptyStore())
    await service.clear()
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
async def test_oidc_service_clear_works_with_explicit_shell_api_key(monkeypatch):
    """``OidcService.clear()`` still clears persisted OIDC even when an
    explicit shell/editor ``MISTRAL_API_KEY`` overrides the effective
    mechanism to ``api_key``.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        effective_cli_auth_mechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-key")
    assert effective_cli_auth_mechanism() is AuthMechanism.API_KEY

    class _EmptyStore(OidcCredentialStore):
        async def take_all(self) -> list:
            return []

    service = OidcService(OidcClient(OidcConfig.from_env()), _EmptyStore())
    await service.clear()
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
async def test_oidc_service_clear_preserves_persisted_api_key_mechanism(monkeypatch):
    """Running OIDC clear while persisted mechanism is ``api_key`` must not
    wipe the user's API-key choice.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore

    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    class _EmptyStore(OidcCredentialStore):
        async def take_all(self) -> list:
            return []

    service = OidcService(OidcClient(OidcConfig.from_env()), _EmptyStore())
    await service.clear()
    assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY


@pytest.mark.asyncio
async def test_oidc_login_completes_even_if_persisting_mechanism_raises_os_error(
    monkeypatch,
):
    """An unwritable ``$VIBE_HOME`` must not fail an OIDC login after tokens
    were saved to keyring.
    """
    from vibe.setup.auth import _oidc_service

    def _fail_write(*args: object, **kwargs: object) -> None:
        raise PermissionError("read-only VIBE_HOME")

    monkeypatch.setattr(_oidc_service, "write_persisted_auth_mechanism", _fail_write)

    from urllib.parse import parse_qs, urlencode, urlsplit

    from authlib.integrations.httpx_client import AsyncOAuth2Client
    import httpx2
    from joserfc.jwk import RSAKey

    from tests.setup.auth.test_oidc_flow import FakeCallback, FakeIssuer, FakeStore
    from vibe.setup.auth import _oidc_client
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig

    key = RSAKey.generate_key(2048, parameters={"kid": "issuer-key"})
    issuer = FakeIssuer(key)
    callbacks: list[FakeCallback] = []
    monkeypatch.setattr(
        _oidc_client,
        "AsyncOAuth2Client",
        lambda **kwargs: AsyncOAuth2Client(
            transport=httpx2.MockTransport(issuer.reply), **kwargs
        ),
    )
    monkeypatch.setattr(
        _oidc_service,
        "OidcCallback",
        lambda uri, state: callbacks.append(c := FakeCallback(uri, state)) or c,
    )
    store = FakeStore()
    config = OidcConfig(
        "https://issuer.example",
        "vibe-public-cli",
        "https://api.example",
        "http://127.0.0.1:8766/callback",
    )
    service = OidcService(OidcClient(config), store)
    attempt = await service.start()
    while attempt.authorization_url is None:
        await asyncio.sleep(0)
    issuer.authorization = parse_qs(urlsplit(attempt.authorization_url).query)
    callback = callbacks[-1]
    callback.result.set_result(
        f"{callback.redirect_uri}?"
        + urlencode({"code": "authorization-code-secret", "state": callback.state})
    )
    assert attempt.task is not None
    await asyncio.wait_for(attempt.task, 2)
    assert attempt.status == "completed"
    assert await store.load() is not None


@pytest.mark.asyncio
async def test_store_credential_cancels_in_flight_oidc_attempt_and_poll_rebinds_once(
    monkeypatch, process_services
):
    """Storing an API key cancels any in-flight OIDC attempt on the connection,
    and repeated polls of an already-completed attempt do not overwrite a later
    API-key rebind.
    """
    from vibe.app_server._setup_oidc import SetupOidcHandler
    from vibe.setup.auth._auth_mechanism import AuthMechanism
    from vibe.setup.auth._oidc_service import OidcAttempt

    rebinds: list[AuthMechanism] = []
    cancelled: list[str | None] = []
    attempt = OidcAttempt(attempt_id="attempt-1", status="completed")

    class _FakeService:
        on_attempt_done = None
        on_attempt_started = None

        def poll(self, attempt_id: str) -> OidcAttempt:
            assert attempt_id == "attempt-1"
            return attempt

        async def cancel(self, attempt_id: str | None = None) -> None:
            cancelled.append(attempt_id)

    handler = SetupOidcHandler(on_auth_mechanism_selected=rebinds.append)
    handler._service = _FakeService()  # type: ignore[assignment]

    # First poll rebinds once; a subsequent poll of the same attempt does not.
    await handler.dispatch("setup/oidc-poll", {"attemptId": "attempt-1"})
    await handler.dispatch("setup/oidc-poll", {"attemptId": "attempt-1"})
    assert rebinds == [AuthMechanism.OIDC]

    # Cancelling in-flight OIDC (as setup/store-credential does) delegates to service.cancel.
    await handler.cancel_in_flight()
    assert cancelled == [None]


@pytest.mark.asyncio
async def test_cancel_during_oidc_mechanism_persist_waits_for_worker_thread(
    monkeypatch,
):
    """Cancelling an OIDC attempt while ``write_persisted_auth_mechanism`` is
    in flight must wait for that worker thread to finish before returning, so
    a subsequent API-key write cannot be clobbered by a late OIDC write.
    """
    import threading

    from vibe.setup.auth import _oidc_service
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    entered = threading.Event()
    release = threading.Event()
    original_write = write_persisted_auth_mechanism

    def _blocking_write(mechanism: AuthMechanism, **kwargs: object) -> None:
        if mechanism is AuthMechanism.OIDC:
            entered.set()
            assert release.wait(timeout=5)
        original_write(mechanism, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(
        _oidc_service, "write_persisted_auth_mechanism", _blocking_write
    )

    persist_task = asyncio.create_task(
        _oidc_service._persist_oidc_mechanism_on_complete()
    )
    await asyncio.to_thread(entered.wait, 5)
    assert entered.is_set()

    persist_task.cancel()
    await asyncio.sleep(0.02)
    # Must still be waiting for the worker thread rather than returning early.
    assert not persist_task.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await persist_task

    # Now a subsequent API-key write cannot be overwritten by the finished OIDC thread.
    original_write(AuthMechanism.API_KEY)
    assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY


@pytest.mark.asyncio
async def test_setup_oidc_clear_wires_invalidation_hook_into_service(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "public-client")
    invalidations: list[str] = []

    service = OidcService.from_env()

    async def fake_take_all():
        invalidations.append("take")
        return []

    monkeypatch.setattr(service.store, "take_all", fake_take_all)
    monkeypatch.setattr(OidcService, "from_env", lambda: service)
    handler = SetupOidcHandler(
        on_credentials_changed=lambda: invalidations.append("invalidate")
    )

    await handler.dispatch("setup/oidc-clear", {})

    # Invalidated both before taking storage and again once take() finishes.
    assert invalidations == ["invalidate", "take", "invalidate"]


@pytest.mark.asyncio
async def test_oidc_rpc_device_flow_fields_are_additive_and_omitted_when_none(
    monkeypatch,
):
    device_attempt = SimpleNamespace(
        attempt_id="device-attempt",
        flow="device",
        authorization_url=None,
        verification_uri="https://auth.mistral.ai/device",
        verification_uri_complete="https://auth.mistral.ai/device?user_code=ABCD-EFGH",
        user_code="ABCD-EFGH",
        expires_in=600,
        status="waiting",
        detail=None,
        storage_notice=None,
    )
    start_mock = AsyncMock(return_value=device_attempt)
    service = SimpleNamespace(
        start=start_mock,
        poll=lambda _: device_attempt,
        cancel=AsyncMock(),
        probe=AsyncMock(),
        clear=AsyncMock(),
    )
    monkeypatch.setattr(OidcService, "from_env", lambda: service)
    handler = SetupOidcHandler()

    started = (
        await handler.dispatch("setup/oidc-start", {"flow": "device"})
    ).model_dump()
    assert started == {"attemptId": "device-attempt", "flow": "device"}
    start_mock.assert_awaited_once_with(flow="device")

    from vibe.app_server._setup_oidc import OidcStartParams

    assert OidcStartParams().model_dump() == {}
    assert OidcStartParams(flow="auto", delegated=True).model_dump() == {
        "flow": "auto",
        "delegated": True,
    }

    start_mock.reset_mock()
    await handler.dispatch("setup/oidc-start", {"flow": "auto", "delegated": True})
    start_mock.assert_awaited_once_with(flow="auto", delegated=True)

    start_mock.reset_mock()
    await handler.dispatch("setup/oidc-start", {"flow": "browser", "delegated": False})
    start_mock.assert_awaited_once_with(flow="browser")

    polled = (
        await handler.dispatch("setup/oidc-poll", {"attemptId": "device-attempt"})
    ).model_dump()
    assert polled == {
        "status": "waiting",
        "authorizationUrl": None,
        "detail": None,
        "verificationUri": "https://auth.mistral.ai/device",
        "verificationUriComplete": "https://auth.mistral.ai/device?user_code=ABCD-EFGH",
        "userCode": "ABCD-EFGH",
        "expiresIn": 600,
    }

    device_attempt.verification_uri_complete = None
    polled_without_complete = (
        await handler.dispatch("setup/oidc-poll", {"attemptId": "device-attempt"})
    ).model_dump()
    assert "verificationUriComplete" not in polled_without_complete


@pytest.mark.asyncio
async def test_oidc_rpc_rejects_invalid_flow_param(monkeypatch):
    monkeypatch.setattr(OidcService, "from_env", lambda: SimpleNamespace())
    with pytest.raises(RequestFailure):
        await SetupOidcHandler().dispatch("setup/oidc-start", {"flow": "bogus"})


@pytest.mark.asyncio
async def test_oidc_rpc_auto_device_fallback_emits_browser_authorization_url_on_poll(
    monkeypatch,
):
    from authlib.integrations.httpx_client import AsyncOAuth2Client
    import httpx2
    from joserfc.jwk import RSAKey

    from tests.setup.auth.test_oidc_flow import FakeCallback, FakeIssuer, FakeStore
    from vibe.setup.auth import _oidc_client, _oidc_service
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig

    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 12345 10.0.0.2 22")

    key = RSAKey.generate_key(2048, parameters={"kid": "issuer-key"})
    issuer = FakeIssuer(key)
    monkeypatch.setattr(
        _oidc_client,
        "AsyncOAuth2Client",
        lambda **kwargs: AsyncOAuth2Client(
            transport=httpx2.MockTransport(issuer.reply), **kwargs
        ),
    )
    monkeypatch.setattr(_oidc_service, "OidcCallback", FakeCallback)

    config = OidcConfig(
        "https://issuer.example",
        "vibe-public-cli",
        "https://api.example",
        "http://127.0.0.1:8766/callback",
    )
    service = OidcService(OidcClient(config), FakeStore())
    monkeypatch.setattr(OidcService, "from_env", lambda: service)
    handler = SetupOidcHandler()
    try:
        started = (await handler.dispatch("setup/oidc-start", {})).model_dump()
        assert started["flow"] == "device"
        attempt_id = started["attemptId"]

        async with asyncio.timeout(2):
            while True:
                polled = (
                    await handler.dispatch("setup/oidc-poll", {"attemptId": attempt_id})
                ).model_dump()
                if polled["authorizationUrl"] is not None:
                    break
                await asyncio.sleep(0)

        assert polled["status"] == "waiting"
        assert polled["authorizationUrl"].startswith(
            "https://issuer.example/authorize?"
        )
        assert polled["detail"] is None
        assert "verificationUri" not in polled
        assert "verificationUriComplete" not in polled
        assert "userCode" not in polled
        assert "expiresIn" not in polled
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_oidc_rpc_auto_browser_bind_error_falls_back_to_device_on_poll(
    monkeypatch,
):
    import errno

    from authlib.integrations.httpx_client import AsyncOAuth2Client
    import httpx2
    from joserfc.jwk import RSAKey

    from tests.setup.auth.test_oidc_device_flow import (
        USER_CODE,
        VERIFICATION_URI,
        VERIFICATION_URI_COMPLETE,
        FakeDeviceIssuer,
    )
    from tests.setup.auth.test_oidc_flow import FakeCallback, FakeStore
    from vibe.setup.auth import _oidc_client, _oidc_service
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig

    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.delenv("SSH_TTY", raising=False)
    monkeypatch.delenv("SSH_CLIENT", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")

    key = RSAKey.generate_key(2048, parameters={"kid": "issuer-key"})
    issuer = FakeDeviceIssuer(key=key)
    issuer.poll_responses = [(400, {"error": "authorization_pending"})]
    monkeypatch.setattr(
        _oidc_client,
        "AsyncOAuth2Client",
        lambda **kwargs: AsyncOAuth2Client(
            transport=httpx2.MockTransport(issuer.reply), **kwargs
        ),
    )

    class _BusyCallback(FakeCallback):
        async def __aenter__(self) -> FakeCallback:
            raise OSError(errno.EADDRINUSE, "port already in use")

    monkeypatch.setattr(_oidc_service, "OidcCallback", _BusyCallback)

    real_sleep = asyncio.sleep
    release_poll = asyncio.Event()

    async def controlled_sleep(_delay: float) -> None:
        await release_poll.wait()

    monkeypatch.setattr(_oidc_service.asyncio, "sleep", controlled_sleep)

    config = OidcConfig(
        "https://issuer.example",
        "vibe-public-cli",
        "https://api.example",
        "http://127.0.0.1:8766/callback",
    )
    service = OidcService(OidcClient(config), FakeStore())
    monkeypatch.setattr(OidcService, "from_env", lambda: service)
    handler = SetupOidcHandler()
    try:
        started = (await handler.dispatch("setup/oidc-start", {})).model_dump()
        assert "flow" not in started
        attempt_id = started["attemptId"]

        async with asyncio.timeout(2):
            while True:
                polled = (
                    await handler.dispatch("setup/oidc-poll", {"attemptId": attempt_id})
                ).model_dump()
                if polled.get("verificationUri") is not None:
                    break
                await real_sleep(0)

        assert polled["status"] == "waiting"
        assert polled["authorizationUrl"] is None
        assert polled["detail"] is None
        assert polled["verificationUri"] == VERIFICATION_URI
        assert polled["verificationUriComplete"] == VERIFICATION_URI_COMPLETE
        assert polled["userCode"] == USER_CODE
        assert polled["expiresIn"] == 600
        assert polled["fallbackReason"] == "callback_bind_error"

        release_poll.set()
        async with asyncio.timeout(2):
            while True:
                polled = (
                    await handler.dispatch("setup/oidc-poll", {"attemptId": attempt_id})
                ).model_dump()
                if polled["status"] == "completed":
                    break
                await real_sleep(0)

        assert polled["status"] == "completed"
    finally:
        release_poll.set()
        await handler.close()


@pytest.mark.asyncio
async def test_setup_status_allows_api_key_setup_for_pinned_and_custom_consoles(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_CUSTOM_CONSOLE_URL", "https://console.acme.internal")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw["oidcEnabled"] is True
        assert raw["allowMistralApiKeySetup"] is True
        assert raw["provider"]["allowMistralApiKeySetup"] is True
        assert raw["pinnedConsoleUrl"] == "https://console.acme.internal"
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_setup_status_hides_oidc_enabled_but_reports_api_key_gate_for_desktop_connection(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Desktop connections keep ``oidcEnabled`` hidden in ``setup/status``
    while still receiving ``allowMistralApiKeySetup=False`` (top-level and
    per-provider) so status matches ``setup/store-credential``'s rejection.
    """
    monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "device")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    client, client_transport, server_transport = await setup_client(
        entrypoint="desktop", process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert "oidcEnabled" not in raw
        assert "oidcFlow" not in raw
        assert raw["allowMistralApiKeySetup"] is False
        assert raw["provider"]["allowMistralApiKeySetup"] is False
        status = validate_wire(SetupStatusResponse, raw)
        assert status.oidc_enabled is False
        assert status.oidc_flow is None
        assert status.allow_mistral_api_key_setup is False
        assert status.provider.allow_mistral_api_key_setup is False
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_setup_status_checks_offered_mistral_provider_for_api_key_gating(
    monkeypatch: pytest.MonkeyPatch, config_dir, process_services: ProcessServices
) -> None:
    """When the active provider is non-Mistral and ``setup/status`` offers the
    default Mistral SaaS provider, each provider view carries its own
    ``allowMistralApiKeySetup`` flag (allowed for the non-Mistral provider,
    gated for the offered Mistral SaaS provider) while the top-level field
    keeps reflecting the offered Mistral provider.
    """
    import tomli_w

    from tests.conftest import get_base_config

    base = get_base_config()
    base["providers"].append({
        "name": "custom",
        "api_base": "https://custom.example/v1",
        "api_key_env_var": "CUSTOM_API_KEY",
    })
    base["models"].append({
        "name": "custom-model",
        "provider": "custom",
        "alias": "custom-model",
    })
    base["active_model"] = "custom-model"
    (config_dir / "config.toml").write_text(tomli_w.dumps(base), encoding="utf-8")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw["provider"]["name"] == "custom"
        assert raw["provider"]["allowMistralApiKeySetup"] is True
        assert raw["mistralProvider"]["name"] == "mistral"
        assert raw["mistralProvider"]["allowMistralApiKeySetup"] is False
        assert raw["oidcEnabled"] is True
        assert raw["allowMistralApiKeySetup"] is False
    finally:
        await client_transport.close()
        await server_transport.close()

    # For CLI connections, both the offered Mistral provider and top-level
    # allowMistralApiKeySetup are True while oidcEnabled remains True.
    cli_client, cli_tx, cli_srv_tx = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        cli_raw = await cli_client.request("setup/status", {})
        assert cli_raw["provider"]["name"] == "custom"
        assert cli_raw["provider"]["allowMistralApiKeySetup"] is True
        assert cli_raw["mistralProvider"]["name"] == "mistral"
        assert cli_raw["mistralProvider"]["allowMistralApiKeySetup"] is True
        assert cli_raw["oidcEnabled"] is True
        assert cli_raw["allowMistralApiKeySetup"] is True
    finally:
        await cli_tx.close()
        await cli_srv_tx.close()


@pytest.mark.asyncio
async def test_setup_status_has_api_key_ignores_oidc_for_non_mistral_provider_reusing_mistral_env_var(
    monkeypatch: pytest.MonkeyPatch, config_dir, process_services: ProcessServices
) -> None:
    import tomli_w

    from tests.conftest import get_base_config

    base = get_base_config()
    base["providers"].append({
        "name": "generic-proxy",
        "api_base": "https://proxy.acme.internal/v1",
        "api_key_env_var": "MISTRAL_API_KEY",
        "backend": "generic",
    })
    base["models"].append({
        "name": "proxy-model",
        "provider": "generic-proxy",
        "alias": "proxy-model",
    })
    base["active_model"] = "proxy-model"
    (config_dir / "config.toml").write_text(tomli_w.dumps(base), encoding="utf-8")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw["provider"]["name"] == "generic-proxy"
        assert raw["provider"]["allowMistralApiKeySetup"] is True
        assert raw["mistralProvider"]["allowMistralApiKeySetup"] is False
        assert raw["hasApiKey"] is False
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.parametrize(
    "api_base", ["https://api.eu.mistral.ai/v1", "https://api.us.mistral.ai/v1"]
)
@pytest.mark.parametrize("preserve_api_base", [False, True])
@pytest.mark.asyncio
async def test_regional_mistral_host_enables_oidc_in_setup_status(
    monkeypatch: pytest.MonkeyPatch,
    config_dir,
    process_services: ProcessServices,
    api_base: str,
    preserve_api_base: bool,
) -> None:
    """``api.eu.mistral.ai`` and ``api.us.mistral.ai`` accept prod OIDC ID
    tokens, so ``setup/status`` enables OIDC (even when
    ``preserve_api_base=True``).
    """
    import tomli_w

    from tests.conftest import get_base_config

    base = get_base_config()
    for provider in base["providers"]:
        if provider["name"] == "mistral":
            provider["api_base"] = api_base
            if preserve_api_base:
                provider["preserve_api_base"] = True
    (config_dir / "config.toml").write_text(tomli_w.dumps(base), encoding="utf-8")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw["provider"]["apiBase"] == api_base
        assert raw["oidcEnabled"] is True
        assert raw["allowMistralApiKeySetup"] is False
        assert raw["provider"]["allowMistralApiKeySetup"] is False
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_configured_regional_host_enables_oidc_under_its_issuer(
    monkeypatch: pytest.MonkeyPatch, config_dir, process_services: ProcessServices
) -> None:
    import tomli_w

    from tests.conftest import get_base_config

    base = get_base_config()
    for provider in base["providers"]:
        if provider["name"] == "mistral":
            provider["api_base"] = "https://api.eu.acme.example/v1"
    (config_dir / "config.toml").write_text(tomli_w.dumps(base), encoding="utf-8")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://auth.acme.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "acme-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.acme.example")
    monkeypatch.setenv(
        "VIBE_CLI_OIDC_REGIONAL_API_ORIGINS", "https://api.eu.acme.example"
    )
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw["provider"]["apiBase"] == "https://api.eu.acme.example/v1"
        assert raw["oidcEnabled"] is True
        assert raw["allowMistralApiKeySetup"] is False
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.parametrize(
    "api_base",
    [
        "https://api.ap.mistral.ai/v1",
        "https://api.acme.mistral.ai/v1",
        "https://api.custom.example/v1",
    ],
)
@pytest.mark.asyncio
async def test_unsupported_regional_and_tenant_hosts_allow_api_key_setup_and_store_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    config_dir,
    process_services: ProcessServices,
    api_base: str,
) -> None:
    """Installs targeting still-unsupported regional or tenant hosts
    (``api.ap.mistral.ai``, ``api.acme.mistral.ai``, custom hosts) get
    ``allowMistralApiKeySetup=True`` and complete API-key setup cleanly
    without OIDC intercepting it.
    """
    import tomli_w

    from tests.conftest import get_base_config
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
    )

    base = get_base_config()
    for provider in base["providers"]:
        if provider["name"] == "mistral":
            provider["api_base"] = api_base
    (config_dir / "config.toml").write_text(tomli_w.dumps(base), encoding="utf-8")
    monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "device")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw["provider"]["apiBase"] == api_base
        assert raw.get("oidcEnabled", False) is False
        assert "oidcFlow" not in raw
        assert raw["allowMistralApiKeySetup"] is True
        assert raw["provider"]["allowMistralApiKeySetup"] is True

        stored = await client.request(
            "setup/store-credential",
            {"provider": "mistral", "apiKey": "regional-api-key"},
        )
        assert stored["outcome"] == "completed"
        assert stored["cliAuthMechanism"] == "api_key"
        assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_unsupported_regional_host_with_preserve_api_base_disables_oidc_in_setup_status(
    monkeypatch: pytest.MonkeyPatch, config_dir, process_services: ProcessServices
) -> None:
    import tomli_w

    from tests.conftest import get_base_config

    base = get_base_config()
    for provider in base["providers"]:
        if provider["name"] == "mistral":
            provider["api_base"] = "https://api.ap.mistral.ai/v1"
            provider["preserve_api_base"] = True
    (config_dir / "config.toml").write_text(tomli_w.dumps(base), encoding="utf-8")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw.get("oidcEnabled", False) is False
        assert raw["allowMistralApiKeySetup"] is True
        assert raw["provider"]["allowMistralApiKeySetup"] is True
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_setup_oidc_list_and_select_tenants_wire_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import time

    from pydantic import SecretStr

    from vibe.setup.auth import _oidc_tenant
    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcTenant as StoredOidcTenant,
        OidcTokens,
        oidc_session_generation,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenantOption

    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)

    store = OidcCredentialStore()
    tokens = OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="client-id",
        audience="https://api.mistral.ai",
        subject="sub-1",
        access_token=SecretStr("access"),
        refresh_token=SecretStr("refresh"),
        id_token=SecretStr("id-token"),
        expires_at=time.time() + 3600,
        id_token_expires_at=time.time() + 3600,
        tenant=StoredOidcTenant(
            selection="", organization_id="org-1", workspace_id="ws-1"
        ),
    )
    await store.save(tokens)

    service = SimpleNamespace(
        store=store,
        client=SimpleNamespace(
            config=SimpleNamespace(
                issuer=tokens.issuer,
                client_id=tokens.client_id,
                audience=tokens.audience,
            )
        ),
        access_tokens=AsyncMock(return_value=tokens),
    )
    monkeypatch.setattr(OidcService, "from_env", lambda **_: service)
    monkeypatch.setattr(
        _oidc_tenant,
        "list_oidc_tenants",
        AsyncMock(
            return_value=[
                OidcTenantOption("org-1", "Acme", "ws-1", "Default"),
                OidcTenantOption("org-2", "Beta", "ws-2", "Prod"),
            ]
        ),
    )

    changed = []
    handler = SetupOidcHandler(on_credentials_changed=lambda: changed.append(True))

    listed = (await handler.dispatch("setup/oidc-list-tenants", {})).model_dump()
    assert listed == {
        "tenants": [
            {
                "organizationId": "org-1",
                "organizationName": "Acme",
                "workspaceId": "ws-1",
                "workspaceName": "Default",
            },
            {
                "organizationId": "org-2",
                "organizationName": "Beta",
                "workspaceId": "ws-2",
                "workspaceName": "Prod",
            },
        ],
        "current": {"organizationId": "org-1", "workspaceId": "ws-1"},
    }
    assert "suggested" not in listed
    assert "envOverride" not in listed

    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "env-org")
    listed_env = (await handler.dispatch("setup/oidc-list-tenants", {})).model_dump()
    assert listed_env["envOverride"] == {"organizationId": "env-org"}
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")

    gen_before = oidc_session_generation()
    selected = (
        await handler.dispatch(
            "setup/oidc-select-tenant",
            {"organizationId": "org-2", "workspaceId": "ws-2"},
        )
    ).model_dump()
    assert selected == {"organizationId": "org-2", "workspaceId": "ws-2"}
    assert oidc_session_generation() == gen_before + 1
    assert changed == [True]
    reloaded = await store.reload()
    assert reloaded is not None
    assert reloaded.tenant == StoredOidcTenant(
        selection="", organization_id="org-2", workspace_id="ws-2"
    )

    # Partial org/workspace mismatch is unconditionally rejected, even with attemptId.
    for bad_params in (
        {"organizationId": "org-2", "workspaceId": ""},
        {"organizationId": "", "workspaceId": "ws-2"},
        {"organizationId": "org-2", "workspaceId": "", "attemptId": "attempt-1"},
        {"organizationId": "", "workspaceId": "ws-2", "attemptId": "attempt-1"},
    ):
        with pytest.raises(RequestFailure, match="both be set or both empty"):
            await handler.dispatch("setup/oidc-select-tenant", bad_params)

    # If session vanished/changed before save_tenant commits, return a clean error.
    monkeypatch.setattr(store, "save_tenant", lambda *args, **kwargs: False)
    with pytest.raises(RequestFailure, match="session changed"):
        await handler.dispatch(
            "setup/oidc-select-tenant",
            {"organizationId": "org-1", "workspaceId": "ws-1"},
        )


@pytest.mark.asyncio
async def test_oidc_clear_reports_an_incomplete_sign_out_as_is(monkeypatch):
    from vibe.setup.auth._oidc_credentials import OidcSignOutIncompleteError

    service = SimpleNamespace(
        clear=AsyncMock(side_effect=OidcSignOutIncompleteError([]))
    )
    monkeypatch.setattr(OidcService, "from_env", lambda: service)

    with pytest.raises(RequestFailure, match="sign out again"):
        await SetupOidcHandler().dispatch("setup/oidc-clear", {})


@pytest.mark.asyncio
async def test_setup_oidc_poll_emits_storage_notice_only_on_completed_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.setup.auth._oidc_service import OidcAttempt

    notice = (
        "macOS Keychain is not available over SSH: tokens are stored in "
        "~/.vibe/oidc_tokens.json (0600). Set VIBE_TOKEN_STORE=keyring to "
        "refuse this, or memory to keep them in memory only."
    )
    attempt = OidcAttempt(
        attempt_id="ssh-1", flow="device", status="waiting", storage_notice=notice
    )
    service = SimpleNamespace(poll=lambda attempt_id: attempt, cancel=AsyncMock())
    handler = SetupOidcHandler()
    handler._service = service  # type: ignore[assignment]

    # While waiting, storageNotice is omitted.
    waiting = await handler.dispatch("setup/oidc-poll", {"attemptId": "ssh-1"})
    assert "storageNotice" not in waiting.model_dump(by_alias=True)

    # Once completed, storageNotice is serialized on the poll response.
    attempt.status = "completed"
    completed = await handler.dispatch("setup/oidc-poll", {"attemptId": "ssh-1"})
    assert completed.model_dump(by_alias=True)["storageNotice"] == notice

    # Without a notice, the wire field stays omitted.
    attempt.storage_notice = None
    no_notice = await handler.dispatch("setup/oidc-poll", {"attemptId": "ssh-1"})
    assert "storageNotice" not in no_notice.model_dump(by_alias=True)


@pytest.mark.asyncio
async def test_setup_oidc_cancel_preserves_storage_notice_on_late_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If sign-in finishes while setup/oidc-cancel is awaiting service.cancel(),
    the cancel response still reports storageNotice even though OidcService.cancel()
    clears the active attempt before awaiting the task.
    """
    from vibe.setup.auth._auth_mechanism import AuthMechanism
    from vibe.setup.auth._oidc_config import OidcError
    from vibe.setup.auth._oidc_service import OidcAttempt

    notice = (
        "macOS Keychain is not available over SSH: tokens are stored in "
        "~/.vibe/oidc_tokens.json (0600). Set VIBE_TOKEN_STORE=keyring to "
        "refuse this, or memory to keep them in memory only."
    )

    class _LateCompletingService:
        def __init__(self) -> None:
            self._attempt: OidcAttempt | None = None
            self.on_attempt_started = None
            self.on_attempt_done = None
            self.on_credentials_changed = None
            self._counter = 0

        async def start(self, **_kwargs) -> OidcAttempt:
            self._counter += 1
            self._attempt = OidcAttempt(
                attempt_id=f"ssh-late-{self._counter}",
                flow="device",
                status="exchanging" if self._counter == 1 else "waiting",
            )
            return self._attempt

        def poll(self, attempt_id: str) -> OidcAttempt:
            if self._attempt is None or self._attempt.attempt_id != attempt_id:
                raise OidcError("Unknown OIDC sign-in attempt")
            return self._attempt

        async def cancel(self, attempt_id: str | None = None) -> None:
            attempt = self._attempt
            if attempt is None or (
                attempt_id is not None and attempt.attempt_id != attempt_id
            ):
                return
            # Mirror OidcService.cancel(): clear active attempt before finishing.
            self._attempt = None
            if attempt.status == "exchanging":
                attempt.storage_notice = notice
                attempt.status = "completed"
                if self.on_attempt_done is not None:
                    self.on_attempt_done(attempt, "success")
            elif self.on_attempt_done is not None:
                self.on_attempt_done(attempt, "cancelled")

    service = _LateCompletingService()
    handler = SetupOidcHandler(on_auth_mechanism_selected=lambda mech: mech)
    handler._service = service  # type: ignore[assignment]

    started = await handler.dispatch("setup/oidc-start", {})
    attempt_id = started.model_dump(by_alias=True)["attemptId"]
    cancelled = await handler.dispatch("setup/oidc-cancel", {"attemptId": attempt_id})
    assert cancelled.model_dump(mode="json", by_alias=True) == {
        "cliAuthMechanism": AuthMechanism.OIDC.value,
        "storageNotice": notice,
    }

    # A fresh attempt cancelled while still waiting does not leak the prior notice.
    started_next = await handler.dispatch("setup/oidc-start", {})
    next_id = started_next.model_dump(by_alias=True)["attemptId"]
    cancelled_next = await handler.dispatch("setup/oidc-cancel", {"attemptId": next_id})
    assert cancelled_next.model_dump(mode="json", by_alias=True) == {}


@pytest.mark.asyncio
async def test_setup_oidc_omits_storage_notice_on_account_mismatch_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When migration cleanup rolls back on account_mismatch and clears the
    mismatched OIDC session, neither poll nor cancel reports storageNotice.
    """
    from vibe.app_server.protocol import ClientInfo
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_migration import OidcMigrationEligibility
    from vibe.setup.auth._oidc_service import OidcAttempt

    write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
    notice = (
        "macOS Keychain is not available over SSH: tokens are stored in "
        "~/.vibe/oidc_tokens.json (0600). Set VIBE_TOKEN_STORE=keyring to "
        "refuse this, or memory to keep them in memory only."
    )
    attempt = OidcAttempt(
        attempt_id="ssh-mismatch",
        flow="device",
        status="completed",
        storage_notice=notice,
    )
    service = SimpleNamespace(
        start=AsyncMock(return_value=attempt),
        poll=lambda attempt_id: attempt,
        cancel=AsyncMock(),
        clear=AsyncMock(),
        on_attempt_started=None,
        on_attempt_done=None,
        on_credentials_changed=None,
    )
    monkeypatch.setattr(
        "vibe.app_server._setup_oidc.restore_auth_mechanism_after_mismatch", AsyncMock()
    )

    async def _eligible(_client_info: ClientInfo) -> OidcMigrationEligibility:
        return OidcMigrationEligibility(
            eligible=True, expected_customer_id="cust-expected", is_process_env=False
        )

    async def _mismatched_customer() -> str | None:
        return "cust-other"

    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=_eligible,
        fetch_oidc_customer_id=_mismatched_customer,
    )
    handler._service = service  # type: ignore[assignment]

    client_info = ClientInfo(name="vibe-cli", version="1.0", entrypoint="cli")
    await handler.dispatch(
        "setup/oidc-start", {"removeStoredApiKey": True}, client_info=client_info
    )
    polled = await handler.dispatch("setup/oidc-poll", {"attemptId": "ssh-mismatch"})
    polled_payload = polled.model_dump(mode="json", by_alias=True)
    assert polled_payload["cliAuthMechanism"] == AuthMechanism.API_KEY.value
    assert polled_payload["storedApiKeyRemoval"] == "account_mismatch"
    assert "storageNotice" not in polled_payload

    cancelled = await handler.dispatch(
        "setup/oidc-cancel", {"attemptId": "ssh-mismatch"}
    )
    cancelled_payload = cancelled.model_dump(mode="json", by_alias=True)
    assert cancelled_payload["cliAuthMechanism"] == AuthMechanism.API_KEY.value
    assert cancelled_payload["storedApiKeyRemoval"] == "account_mismatch"
    assert "storageNotice" not in cancelled_payload


@pytest.mark.asyncio
async def test_setup_status_and_store_credential_support_vscode_entrypoint(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """First-class ``entrypoint="vscode"`` receives ``oidcEnabled=True`` and
    ``allowMistralApiKeySetup=True`` on ``setup/status`` without requiring
    ``VIBE_EXTENSION_KEY_FALLBACK``, and storing a Mistral API key persists
    ``AuthMechanism.API_KEY`` and returns ``cliAuthMechanism="api_key"``.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    monkeypatch.delenv("VIBE_EXTENSION_KEY_FALLBACK", raising=False)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    client, client_transport, server_transport = await setup_client(
        process_services=process_services, entrypoint="vscode"
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw["oidcEnabled"] is True
        assert raw["allowMistralApiKeySetup"] is True
        assert raw["provider"]["allowMistralApiKeySetup"] is True
        status = validate_wire(SetupStatusResponse, raw)
        assert status.oidc_enabled is True
        assert status.allow_mistral_api_key_setup is True

        stored = await client.request(
            "setup/store-credential",
            {"provider": "mistral", "apiKey": "sk-vscode-explicit"},
        )
        assert stored["outcome"] == "completed"
        assert stored["cliAuthMechanism"] == "api_key"
        assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
    finally:
        await client_transport.close()
        await server_transport.close()

    # Electron Desktop (no VIBE_EXTENSION_KEY_FALLBACK) never receives oidcEnabled=True.
    desktop_client, desktop_ct, desktop_st = await setup_client(
        process_services=process_services, entrypoint="desktop"
    )
    try:
        desktop_raw = await desktop_client.request("setup/status", {})
        assert "oidcEnabled" not in desktop_raw
        assert validate_wire(SetupStatusResponse, desktop_raw).oidc_enabled is False
    finally:
        await desktop_ct.close()
        await desktop_st.close()


@pytest.mark.asyncio
async def test_credential_command_provider_ignores_and_preserves_cli_oidc(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """A default Mistral provider using ``credential_command`` neither reports
    an unrelated CLI OIDC session or leftover stored API key as active nor
    clears either on ``setup/sign-out``.
    """
    from unittest.mock import MagicMock

    from vibe.core.config import DEFAULT_PROVIDERS

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    provider = next(p for p in DEFAULT_PROVIDERS if p.name == "mistral").model_copy(
        update={"credential_command": ["print-token"]}
    )
    monkeypatch.setattr("vibe.app_server._setup._seed_provider", lambda _: provider)
    service = SimpleNamespace(clear=AsyncMock(), cancel=AsyncMock())
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    remove_api_key_mock = MagicMock()
    monkeypatch.setattr("vibe.app_server._setup.remove_api_key", remove_api_key_mock)

    client, client_transport, server_transport = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        raw = await client.request("setup/auth-status", {})
        status = validate_wire(SetupAuthStatusResponse, raw)
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/sign-out", {})
    finally:
        await client_transport.close()
        await server_transport.close()

    assert status.authenticated is True
    assert status.auth_state == "auth_not_required"
    assert status.auth_mechanism is None
    assert "authMechanism" not in raw
    assert status.sign_out_available is False
    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    service.clear.assert_not_called()
    remove_api_key_mock.assert_not_called()
    assert state["oidc"] == _STORED_OIDC_SESSION
    assert state["api_key"] == "keyring-api-key"


@pytest.mark.asyncio
async def test_setup_status_credential_source_aligns_with_extension_and_connection_telemetry(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """``setup/status`` reports ``active_credential_source`` aligned with the
    connection's credential selection:
    - API-key-first VS Code with stored key + dormant OIDC -> ``OS_KEYRING``;
    - explicit OIDC with missing tokens + leftover shell key -> ``None``;
    - custom ``api_base`` / ``VIBE_CUSTOM_CONSOLE_URL`` / ``VIBE_AUTH_MECHANISM=api_key``
      never reports ``CLI_OIDC``.
    """
    from vibe.core.config import DEFAULT_PROVIDERS
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    # 1. API-key-first VS Code with keyring key + dormant OIDC -> OS_KEYRING.
    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    monkeypatch.setattr(
        "vibe.app_server._provider_auth.probe_keyring",
        lambda _env: SimpleNamespace(value=state["api_key"], unavailable=False),
    )
    client, ct, st = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        status = validate_wire(
            SetupStatusResponse, await client.request("setup/status", {})
        )
    finally:
        await ct.close()
        await st.close()
    assert status.active_credential_source is ProviderCredentialSourceKind.OS_KEYRING

    # 2. Explicit OIDC with missing tokens + leftover shell key -> None.
    write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
    state["oidc"] = None
    state["api_key"] = None
    monkeypatch.setenv("MISTRAL_API_KEY", "leftover-shell-key")
    client, ct, st = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        status = validate_wire(
            SetupStatusResponse, await client.request("setup/status", {})
        )
    finally:
        await ct.close()
        await st.close()
    assert status.active_credential_source is None

    # 3. Custom api_base with stored OIDC and no API key -> None (never CLI_OIDC).
    state["oidc"] = _STORED_OIDC_SESSION
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    custom_provider = next(
        p for p in DEFAULT_PROVIDERS if p.name == "mistral"
    ).model_copy(update={"api_base": "https://api.corp.internal/v1"})
    monkeypatch.setattr(
        "vibe.app_server._setup.configured_active_provider_or_reason",
        lambda _config: (custom_provider, None),
    )
    client, ct, st = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        status = validate_wire(
            SetupStatusResponse, await client.request("setup/status", {})
        )
    finally:
        await ct.close()
        await st.close()
    assert status.active_credential_source is None

    # 4. VIBE_AUTH_MECHANISM=api_key with stored OIDC and no API key -> None.
    monkeypatch.undo()
    state = _mock_stored_cli_oidc_session(monkeypatch, api_key=None)
    monkeypatch.setenv("VIBE_AUTH_MECHANISM", "api_key")
    monkeypatch.setattr(
        "vibe.app_server._provider_auth.probe_keyring",
        lambda _env: SimpleNamespace(value=None, unavailable=False),
    )
    client, ct, st = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        status = validate_wire(
            SetupStatusResponse, await client.request("setup/status", {})
        )
    finally:
        await ct.close()
        await st.close()
    assert status.active_credential_source is None

    # 5. VIBE_CUSTOM_CONSOLE_URL with stored OIDC and no API key -> None.
    monkeypatch.delenv("VIBE_AUTH_MECHANISM", raising=False)
    monkeypatch.setenv("VIBE_CUSTOM_CONSOLE_URL", "https://console.corp.internal")
    client, ct, st = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        status = validate_wire(
            SetupStatusResponse, await client.request("setup/status", {})
        )
    finally:
        await ct.close()
        await st.close()
    assert status.active_credential_source is None


@pytest.mark.asyncio
async def test_auth_status_honors_pinned_console_url_from_session_environment(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """``_pinned_console_url()`` reads ``session_variables()`` so a client-only
    ``VIBE_CUSTOM_CONSOLE_URL`` locks the custom domain and refuses OIDC.
    """
    _mock_stored_cli_oidc_session(monkeypatch, api_key=None)
    monkeypatch.delenv("VIBE_CUSTOM_CONSOLE_URL", raising=False)
    client, _ = await _setup_client_with_server(
        entrypoint="vscode",
        process_services=process_services,
        environment=ConnectionEnvironment(
            vars={"VIBE_CUSTOM_CONSOLE_URL": "https://console.corp.internal"}
        ),
    )
    try:
        response = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
    finally:
        await client.close()

    assert response.authenticated is False
    assert response.auth_state == "signed_out"
    assert response.custom_domain == "https://console.corp.internal"
    assert response.custom_domain_locked is True


@pytest.mark.asyncio
async def test_extension_sign_out_clears_dormant_oidc_before_active_api_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """When API key is active and OIDC is dormant, ``setup/sign-out`` clears
    dormant OIDC *before* removing the active API key so a storage failure
    leaves the active API key intact and sign-out retryable.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_credentials import OidcStorageError

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    order: list[str] = []
    fail_oidc = True

    async def fake_clear() -> None:
        order.append("clear_oidc")
        if fail_oidc:
            raise OidcStorageError("OIDC keyring locked")
        state["oidc"] = None
        service.on_credentials_changed()

    def fake_remove(_provider: object, **_kwargs: object) -> None:
        order.append("remove_api_key")
        state["api_key"] = None

    service = SimpleNamespace(clear=fake_clear, cancel=AsyncMock())
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    monkeypatch.setattr("vibe.app_server._setup.remove_api_key", fake_remove)
    client, ct, st = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        # First attempt fails clearing dormant OIDC -> active API key untouched.
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/sign-out", {})
        assert exc_info.value.error.code is ProtocolErrorCode.INTERNAL_ERROR
        assert state["api_key"] == "keyring-api-key"
        assert order == ["clear_oidc"]

        # Retry succeeds: dormant OIDC cleared first, then active API key removed.
        fail_oidc = False
        await client.request("setup/sign-out", {})
    finally:
        await ct.close()
        await st.close()

    assert order == ["clear_oidc", "clear_oidc", "remove_api_key"]
    assert state == {"oidc": None, "api_key": None}


@pytest.mark.asyncio
async def test_windows_extension_sign_out_retries_pending_oidc_cleanup_before_removing_api_key(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    respx_mock: respx.MockRouter,
) -> None:
    """On Windows, when a first ``setup/sign-out`` removes the primary OIDC
    session but fails to clear a legacy Credential Manager copy, the pending
    marker hides that copy from ``credential_presence()``. Retrying
    ``setup/sign-out`` while VS Code still uses a stored API key must retry
    OIDC cleanup (revoking and deleting the legacy copy and clearing the
    marker) before removing the stored API key.
    """
    import time

    import httpx
    from keyring.errors import KeyringError, PasswordDeleteError
    from pydantic import SecretStr

    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        clear_auth_mechanism_cache,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcTokens,
        clear_oidc_token_cache,
    )
    from vibe.utils.keyring import API_KEY_KEYRING_SERVICE, clear_api_key_keyring_cache
    from vibe.utils.token_store import reset_token_store_state

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.mistral.ai")

    leftover_slot = ("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")
    api_key_slot = (API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")
    keyring_data: dict[tuple[str, str], str] = {api_key_slot: "example-vscode-api-key"}
    fail_leftover_reads = True

    def _flaky_get(service: str, username: str) -> str | None:
        if (service, username) == leftover_slot and fail_leftover_reads:
            raise KeyringError("transient Credential Manager read error")
        return keyring_data.get((service, username))

    def _set(service: str, username: str, secret: str) -> None:
        keyring_data[(service, username)] = secret

    def _delete(service: str, username: str) -> None:
        if (service, username) not in keyring_data:
            raise PasswordDeleteError()
        del keyring_data[(service, username)]

    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)
    monkeypatch.setattr("vibe.utils.token_store.has_keyring_backend", lambda: True)
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_credentials.has_keyring_backend", lambda: True
    )
    monkeypatch.setattr("vibe.setup.auth._oidc_credentials.is_windows", lambda: True)
    monkeypatch.setattr(keyring, "get_password", _flaky_get)
    monkeypatch.setattr(keyring, "set_password", _set)
    monkeypatch.setattr(keyring, "delete_password", _delete)

    clear_api_key_keyring_cache()
    clear_oidc_token_cache()
    clear_auth_mechanism_cache()
    reset_token_store_state()

    respx_mock.get("https://issuer.example/.well-known/openid-configuration").mock(
        return_value=httpx.Response(
            200,
            json={
                "issuer": "https://issuer.example",
                "authorization_endpoint": "https://issuer.example/authorize",
                "token_endpoint": "https://issuer.example/token",
                "jwks_uri": "https://issuer.example/jwks",
                "revocation_endpoint": "https://issuer.example/revoke",
            },
        )
    )
    revoke_route = respx_mock.post("https://issuer.example/revoke").mock(
        return_value=httpx.Response(200)
    )

    def _tokens(refresh_token: str, session_id: str) -> OidcTokens:
        return OidcTokens(
            issuer="https://issuer.example",
            client_id="vibe-cli",
            audience="https://api.mistral.ai",
            subject="user-123",
            access_token=SecretStr("example-access-token"),
            refresh_token=SecretStr(refresh_token),
            id_token=SecretStr("example-id-token"),
            expires_at=time.time() + 3600,
            session_id=session_id,
        )

    store = OidcCredentialStore()
    await store.save(_tokens("rt1", "sess-1"))
    keyring_data[leftover_slot] = _tokens("rt2", "sess-2").model_dump_json()
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    client, ct, st = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        # Attempt 1 removes primary OIDC session but fails on legacy Credential
        # Manager slot -> marker written and active API key left untouched.
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/sign-out", {})
        assert exc_info.value.error.code is ProtocolErrorCode.INTERNAL_ERROR

        marker = _oidc_credentials._sign_out_pending_path()
        assert revoke_route.call_count == 1
        assert b"rt1" in revoke_route.calls[0].request.content
        assert leftover_slot in keyring_data
        assert marker.is_file()
        assert api_key_slot in keyring_data

        clear_oidc_token_cache()
        assert await store.load() is None

        # Attempt 2 retries pending OIDC cleanup even though the marker hides
        # the legacy copy from credential_presence(), then removes the API key.
        fail_leftover_reads = False
        await client.request("setup/sign-out", {})
    finally:
        await ct.close()
        await st.close()
        clear_api_key_keyring_cache()
        clear_oidc_token_cache()
        clear_auth_mechanism_cache()
        reset_token_store_state()

    assert revoke_route.call_count == 2
    assert b"rt2" in revoke_route.calls[1].request.content
    assert leftover_slot not in keyring_data
    assert not marker.exists()
    assert api_key_slot not in keyring_data
    assert await store.load() is None


@pytest.mark.asyncio
async def test_windows_cli_sign_out_retries_pending_oidc_cleanup_after_api_key_rebind(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    respx_mock: respx.MockRouter,
) -> None:
    """On Windows, when an incomplete CLI OIDC sign-out rebinds the connection
    to a usable fallback API key and writes the pending marker, the next
    ``setup/sign-out`` must still retry pending OIDC cleanup before removing
    the API key: failing closed while Credential Manager still fails, then
    revoking/deleting the legacy copy, clearing the marker, and removing the
    API key once Credential Manager recovers.
    """
    import time

    import httpx
    from keyring.errors import KeyringError, PasswordDeleteError
    from pydantic import SecretStr

    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        clear_auth_mechanism_cache,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcTokens,
        clear_oidc_token_cache,
    )
    from vibe.utils.keyring import API_KEY_KEYRING_SERVICE, clear_api_key_keyring_cache
    from vibe.utils.token_store import reset_token_store_state

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.mistral.ai")

    leftover_slot = ("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")
    api_key_slot = (API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")
    keyring_data: dict[tuple[str, str], str] = {api_key_slot: "example-cli-api-key"}
    fail_leftover_reads = True

    def _flaky_get(service: str, username: str) -> str | None:
        if (service, username) == leftover_slot and fail_leftover_reads:
            raise KeyringError("transient Credential Manager read error")
        return keyring_data.get((service, username))

    def _set(service: str, username: str, secret: str) -> None:
        keyring_data[(service, username)] = secret

    def _delete(service: str, username: str) -> None:
        if (service, username) not in keyring_data:
            raise PasswordDeleteError()
        del keyring_data[(service, username)]

    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)
    monkeypatch.setattr("vibe.utils.token_store.has_keyring_backend", lambda: True)
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_credentials.has_keyring_backend", lambda: True
    )
    monkeypatch.setattr("vibe.setup.auth._oidc_credentials.is_windows", lambda: True)
    monkeypatch.setattr(keyring, "get_password", _flaky_get)
    monkeypatch.setattr(keyring, "set_password", _set)
    monkeypatch.setattr(keyring, "delete_password", _delete)

    clear_api_key_keyring_cache()
    clear_oidc_token_cache()
    clear_auth_mechanism_cache()
    reset_token_store_state()

    respx_mock.get("https://issuer.example/.well-known/openid-configuration").mock(
        return_value=httpx.Response(
            200,
            json={
                "issuer": "https://issuer.example",
                "authorization_endpoint": "https://issuer.example/authorize",
                "token_endpoint": "https://issuer.example/token",
                "jwks_uri": "https://issuer.example/jwks",
                "revocation_endpoint": "https://issuer.example/revoke",
            },
        )
    )
    revoke_route = respx_mock.post("https://issuer.example/revoke").mock(
        return_value=httpx.Response(200)
    )

    def _tokens(refresh_token: str, session_id: str) -> OidcTokens:
        return OidcTokens(
            issuer="https://issuer.example",
            client_id="vibe-cli",
            audience="https://api.mistral.ai",
            subject="user-123",
            access_token=SecretStr("example-access-token"),
            refresh_token=SecretStr(refresh_token),
            id_token=SecretStr("example-id-token"),
            expires_at=time.time() + 3600,
            session_id=session_id,
        )

    store = OidcCredentialStore()
    await store.save(_tokens("rt1", "sess-1"))
    keyring_data[leftover_slot] = _tokens("rt2", "sess-2").model_dump_json()
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    client, server = await _setup_client_with_server(
        entrypoint="cli", process_services=process_services
    )
    try:
        selection = server._server._credential_selection
        assert selection is not None
        assert selection.cli_mechanism is AuthMechanism.OIDC

        # Attempt 1 removes primary OIDC session but fails on legacy Credential
        # Manager slot -> marker written, CLI rebounds to fallback API_KEY, and
        # the API key stays intact.
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/sign-out", {})
        assert exc_info.value.error.code is ProtocolErrorCode.INTERNAL_ERROR

        marker = _oidc_credentials._sign_out_pending_path()
        assert selection.cli_mechanism is AuthMechanism.API_KEY
        assert revoke_route.call_count == 1
        assert b"rt1" in revoke_route.calls[0].request.content
        assert leftover_slot in keyring_data
        assert marker.is_file()
        assert api_key_slot in keyring_data

        clear_oidc_token_cache()
        assert await store.load() is None

        status_after_attempt_1 = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
        assert status_after_attempt_1.authenticated is True
        assert status_after_attempt_1.auth_state == "os_keyring"
        assert status_after_attempt_1.auth_mechanism == "api_key"
        assert status_after_attempt_1.sign_out_available is True

        # Attempt 2 retries pending OIDC cleanup on the API_KEY-bound CLI
        # connection and fails closed while Credential Manager still fails,
        # preserving the active API key for another retry.
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/sign-out", {})
        assert exc_info.value.error.code is ProtocolErrorCode.INTERNAL_ERROR
        assert selection.cli_mechanism is AuthMechanism.API_KEY
        assert revoke_route.call_count == 1
        assert leftover_slot in keyring_data
        assert marker.is_file()
        assert api_key_slot in keyring_data

        # Attempt 3 succeeds once Credential Manager recovers: revokes and
        # removes the legacy copy, clears the pending marker, removes the API
        # key, and settles in the signed-out state.
        fail_leftover_reads = False
        await client.request("setup/sign-out", {})
        status_after_attempt_3 = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
        assert selection.cli_mechanism is AuthMechanism.OIDC
    finally:
        await client.close()
        clear_api_key_keyring_cache()
        clear_oidc_token_cache()
        clear_auth_mechanism_cache()
        reset_token_store_state()

    assert revoke_route.call_count == 2
    assert b"rt2" in revoke_route.calls[1].request.content
    assert leftover_slot not in keyring_data
    assert not marker.exists()
    assert api_key_slot not in keyring_data
    assert await store.load() is None
    assert status_after_attempt_3.authenticated is False
    assert status_after_attempt_3.auth_state == "signed_out"


@pytest.mark.asyncio
@pytest.mark.parametrize("desktop_credentials", [False, True])
async def test_windows_desktop_sign_out_never_touches_pending_cli_oidc_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    desktop_credentials: bool,
) -> None:
    """Electron Desktop connections (with or without host credentials) remain
    isolated from pending Windows CLI OIDC sign-out cleanup.
    """
    from vibe.app_server.protocol import (
        ClientCapabilities,
        PlatformCredentialsCapability,
    )

    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.mistral.ai")
    monkeypatch.setattr(
        "vibe.app_server._setup._has_pending_oidc_sign_out", lambda: True
    )
    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    monkeypatch.delenv("VIBE_EXTENSION_KEY_FALLBACK", raising=False)
    state["oidc"] = None
    removed: list[bool] = []
    monkeypatch.setattr(
        "vibe.app_server._setup.remove_api_key",
        lambda _p, **_k: (removed.append(True), state.__setitem__("api_key", None)),
    )
    service = SimpleNamespace(clear=AsyncMock(), cancel=AsyncMock())
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    capabilities = (
        ClientCapabilities(
            platform_credentials=PlatformCredentialsCapability(
                version=1, kind="oidc_id_token"
            )
        )
        if desktop_credentials
        else ClientCapabilities()
    )
    await client.initialize(
        ClientInfo(name="desktop", version="1", entrypoint="desktop"),
        capabilities=capabilities,
    )
    await client.notify("initialized")
    try:
        await client.request("setup/sign-out", {})
    finally:
        await client.close()

    service.clear.assert_not_called()
    assert removed == [True]
    assert state["api_key"] is None


@pytest.mark.asyncio
async def test_sign_out_clears_dormant_oidc_when_oidc_env_override_is_invalid(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """An invalid ``VIBE_CLI_OIDC_*`` env override must not block sign-out from
    clearing dormant OIDC tokens via ``clear_for_logout``.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "http://insecure.example")
    monkeypatch.setattr(
        CliOidcPlatformCredentialProvider, "credential_presence", lambda _self: None
    )

    taken_calls: list[bool] = []

    async def fake_take_all(_self: OidcCredentialStore) -> list[object]:
        taken_calls.append(True)
        state["oidc"] = None
        return [object()]

    def fake_remove(_provider: object, **_kwargs: object) -> None:
        state["api_key"] = None

    monkeypatch.setattr(OidcCredentialStore, "take_all", fake_take_all)
    monkeypatch.setattr("vibe.app_server._setup.remove_api_key", fake_remove)
    client, ct, st = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        await client.request("setup/sign-out", {})
    finally:
        await ct.close()
        await st.close()

    assert taken_calls == [True]
    assert state == {"oidc": None, "api_key": None}
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
async def test_api_key_only_sign_out_refreshes_experiments_and_announces_change(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """API-key-only ``setup/sign-out`` refreshes experiments and announces
    credential changes to subscribers.
    """
    from vibe.app_server.server import AppServer
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    state["oidc"] = None
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    events: list[str] = []
    orig_refresh = AppServer._refresh_experiments
    orig_announce = AppServer._announce_credential_change

    def record_refresh(self: AppServer) -> None:
        events.append("refresh")
        orig_refresh(self)

    def record_announce(self: AppServer) -> None:
        events.append("announce")
        orig_announce(self)

    monkeypatch.setattr(AppServer, "_refresh_experiments", record_refresh)
    monkeypatch.setattr(AppServer, "_announce_credential_change", record_announce)
    monkeypatch.setattr(
        "vibe.app_server._setup.remove_api_key",
        lambda _p, **_k: state.__setitem__("api_key", None),
    )
    client, ct, st = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    events.clear()
    try:
        await client.request("setup/sign-out", {})
    finally:
        await ct.close()
        await st.close()

    assert state["api_key"] is None
    assert "refresh" in events
    assert "announce" in events


@pytest.mark.asyncio
async def test_incomplete_oidc_sign_out_still_rebinds_and_announces(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """When ``OidcSignOutIncompleteError`` already deleted primary local OIDC
    tokens, ``setup/sign-out`` still rebinds/refreshes/announces before raising
    ``INTERNAL_ERROR``.
    """
    from vibe.app_server.server import AppServer
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        clear_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_credentials import OidcSignOutIncompleteError

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    announcements: list[bool] = []
    orig_announce = AppServer._announce_credential_change

    def record_announce(self: AppServer) -> None:
        announcements.append(True)
        orig_announce(self)

    async def incomplete_clear() -> None:
        state["oidc"] = None
        clear_persisted_auth_mechanism()
        raise OidcSignOutIncompleteError(
            [], "Could not remove old OIDC credentials from keyring"
        )

    service = SimpleNamespace(clear=incomplete_clear, cancel=AsyncMock())
    monkeypatch.setattr(AppServer, "_announce_credential_change", record_announce)
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    client, server = await _setup_client_with_server(
        entrypoint="cli", process_services=process_services
    )
    announcements.clear()
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/sign-out", {})
        assert exc_info.value.error.code is ProtocolErrorCode.INTERNAL_ERROR
        selection = server._server._credential_selection
        assert selection is not None
        assert selection.cli_mechanism is AuthMechanism.API_KEY
    finally:
        await client.close()

    assert announcements


@pytest.mark.asyncio
async def test_desktop_with_platform_credentials_is_not_exposed_to_extension_fallback_env(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """A host-authenticated Desktop connection keeps Desktop isolation even if
    ``VIBE_EXTENSION_KEY_FALLBACK=true`` is set in the process environment.
    """
    from vibe.app_server.protocol import (
        ClientCapabilities,
        PlatformCredentialsCapability,
    )
    from vibe.utils.api_keys import is_cli_oidc_allowed, resolve_api_key

    monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "ambient-shell-key")
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(
        ClientInfo(name="desktop", version="1", entrypoint="desktop"),
        capabilities=ClientCapabilities(
            platform_credentials=PlatformCredentialsCapability(
                version=1, kind="oidc_id_token"
            )
        ),
    )
    await client.notify("initialized")
    try:
        with server._server._api_key_policy():
            assert is_cli_oidc_allowed() is False
            assert resolve_api_key("MISTRAL_API_KEY") is None
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {"trigger": "login"},
        {"trigger": "migration"},
        {"trigger": "recovery"},
        {"removeStoredApiKey": True},
        {"remove_stored_api_key": True},
    ],
)
async def test_setup_oidc_start_gates_pinned_console_and_custom_config_pre_session(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    params: dict[str, object],
) -> None:
    """Defense-in-depth: pre-session ``setup/oidc-start`` rejects login,
    migration, recovery, and ``removeStoredApiKey`` under
    ``VIBE_CUSTOM_CONSOLE_URL`` or custom provider configs.
    """
    from vibe.setup.auth._oidc_recovery import cli_login_unavailable_reason

    # cli_login_unavailable_reason checks VIBE_CUSTOM_CONSOLE_URL even when config is None.
    assert (
        cli_login_unavailable_reason(
            config=None,
            environ={"VIBE_CUSTOM_CONSOLE_URL": "https://console.corp.internal"},
        )
        is not None
    )

    monkeypatch.setenv("VIBE_CUSTOM_CONSOLE_URL", "https://console.corp.internal")
    service = SimpleNamespace(start=AsyncMock(), cancel=AsyncMock())
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    client, ct, st = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/oidc-start", params)
    finally:
        await ct.close()
        await st.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    service.start.assert_not_called()


@pytest.mark.asyncio
async def test_setup_oidc_start_pre_session_falls_back_to_setup_config_for_custom_provider(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """When no session is attached (``_root is None``), ``_check_cli_login_supported``
    loads pre-session ``setup_config()`` and rejects ``setup/oidc-start`` for a
    custom Mistral provider.
    """
    from vibe.app_server._host import HostRequestHandler
    from vibe.core.config import DEFAULT_PROVIDERS, VibeConfigSchema

    monkeypatch.delenv("VIBE_CUSTOM_CONSOLE_URL", raising=False)
    custom_provider = next(
        p for p in DEFAULT_PROVIDERS if p.name == "mistral"
    ).model_copy(update={"api_base": "https://api.corp.internal/v1"})
    custom_config = VibeConfigSchema(providers=[custom_provider])
    monkeypatch.setattr(
        HostRequestHandler, "setup_config", AsyncMock(return_value=custom_config)
    )
    service = SimpleNamespace(start=AsyncMock(), cancel=AsyncMock())
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    client, ct, st = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/oidc-start", {"trigger": "login"})
    finally:
        await ct.close()
        await st.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    service.start.assert_not_called()


@pytest.mark.asyncio
async def test_cli_sign_out_with_invalid_oidc_config_and_no_tokens_removes_fallback_api_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """When CLI is bound to OIDC under an invalid ``VIBE_CLI_OIDC_*`` override,
    no OIDC tokens exist, and a removable fallback API key is stored,
    ``setup/sign-out`` removes that API key instead of succeeding as a no-op.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    state["oidc"] = None
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "http://insecure.example")
    monkeypatch.setattr(
        CliOidcPlatformCredentialProvider, "credential_presence", lambda _self: None
    )

    async def empty_take_all(_self: OidcCredentialStore) -> list[object]:
        return []

    removed: list[bool] = []

    def fake_remove(_provider: object, **_kwargs: object) -> None:
        removed.append(True)
        state["api_key"] = None

    monkeypatch.setattr(OidcCredentialStore, "take_all", empty_take_all)
    monkeypatch.setattr("vibe.app_server._setup.remove_api_key", fake_remove)
    client, server = await _setup_client_with_server(
        entrypoint="cli", process_services=process_services
    )
    try:
        await client.request("setup/sign-out", {})
        selection = server._server._credential_selection
        assert selection is not None
        assert selection.cli_mechanism is AuthMechanism.OIDC
    finally:
        await client.close()

    assert removed == [True]
    assert state["api_key"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entrypoint", "provider_update"),
    [
        ("cli", {"api_base": "https://api.corp.internal/v1"}),
        ("vscode", {"browser_auth_base_url": "https://console.corp.internal"}),
    ],
)
async def test_custom_mistral_provider_ignores_and_preserves_cli_oidc(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    entrypoint: AgentEntrypoint,
    provider_update: dict[str, str],
) -> None:
    """Custom Mistral ``api_base`` (on CLI) and custom ``browser_auth_base_url``
    (on VS Code) must never report or delete an unrelated SaaS CLI OIDC session.
    """
    from vibe.core.config import DEFAULT_PROVIDERS

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key=None)
    custom_provider = next(
        p for p in DEFAULT_PROVIDERS if p.name == "mistral"
    ).model_copy(update=provider_update)
    monkeypatch.setattr(
        "vibe.app_server._setup._seed_provider", lambda _: custom_provider
    )
    service = SimpleNamespace(clear=AsyncMock(), cancel=AsyncMock())
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    client, ct, st = await setup_client(
        entrypoint=entrypoint, process_services=process_services
    )
    try:
        auth_status = validate_wire(
            SetupAuthStatusResponse, await client.request("setup/auth-status", {})
        )
        assert auth_status.authenticated is False
        assert auth_status.auth_state == "signed_out"
        assert auth_status.sign_out_available is False

        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/sign-out", {})
        assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    finally:
        await ct.close()
        await st.close()

    service.clear.assert_not_called()
    assert state["oidc"] == _STORED_OIDC_SESSION


@pytest.mark.asyncio
async def test_api_key_bound_cli_keeps_cli_oidc_disabled_under_extension_fallback_env(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Ambient ``VIBE_EXTENSION_KEY_FALLBACK=true`` must not override an
    API-key-bound CLI connection's ``allow_cli_oidc=False`` policy.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.utils.api_keys import is_cli_oidc_allowed

    monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", "true")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    client, server = await _setup_client_with_server(
        entrypoint="cli", process_services=process_services
    )
    try:
        with server._server._api_key_policy():
            assert is_cli_oidc_allowed() is False
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_auth_status_wire_reports_oidc_mechanism_for_vscode_oidc_session(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """VS Code OIDC-authenticated ``setup/auth-status`` keeps ``authState`` at
    ``"os_keyring"`` and adds ``authMechanism: "oidc"`` on the JSON-RPC wire.
    """
    _mock_stored_cli_oidc_session(monkeypatch)
    client, ct, st = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        raw = await client.request("setup/auth-status", {})
    finally:
        await ct.close()
        await st.close()

    assert raw["authenticated"] is True
    assert raw["authState"] == "os_keyring"
    assert raw["authMechanism"] == "oidc"
    assert raw["signOutAvailable"] is True
    response = validate_wire(SetupAuthStatusResponse, raw)
    assert response.auth_mechanism == "oidc"


@pytest.mark.asyncio
@pytest.mark.parametrize("dormant_oidc", [False, True])
async def test_auth_status_wire_reports_api_key_mechanism_for_vscode_keyring_key(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    dormant_oidc: bool,
) -> None:
    """VS Code authenticated via a stored keyring API key emits
    ``authMechanism: "api_key"`` (never ``"oidc"``), even when a dormant OIDC
    session exists alongside it.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    if not dormant_oidc:
        state["oidc"] = None
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    client, ct, st = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        raw = await client.request("setup/auth-status", {})
    finally:
        await ct.close()
        await st.close()

    assert raw["authenticated"] is True
    assert raw["authState"] == "os_keyring"
    assert raw["authMechanism"] == "api_key"
    assert raw["signOutAvailable"] is True
    response = validate_wire(SetupAuthStatusResponse, raw)
    assert response.auth_mechanism == "api_key"


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["vibe_home_env_file", "process_env"])
async def test_auth_status_wire_reports_api_key_mechanism_for_env_sources(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, source: str
) -> None:
    """VS Code API keys from ``~/.vibe/.env`` or process env emit
    ``authMechanism: "api_key"`` on the JSON-RPC wire.
    """
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    state = _mock_stored_cli_oidc_session(monkeypatch, api_key=None)
    state["oidc"] = None
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    env_vars: dict[str, str] = {}
    if source == "vibe_home_env_file":
        GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
        GLOBAL_ENV_FILE.path.write_text("MISTRAL_API_KEY=env-file-key\n")
    else:
        env_vars["MISTRAL_API_KEY"] = "process-env-key"

    client, _server = await _setup_client_with_server(
        entrypoint="vscode",
        process_services=process_services,
        environment=ConnectionEnvironment(vars=env_vars),
    )
    try:
        raw = await client.request("setup/auth-status", {})
    finally:
        await client.close()

    assert raw["authenticated"] is True
    assert raw["authState"] == source
    assert raw["authMechanism"] == "api_key"
    response = validate_wire(SetupAuthStatusResponse, raw)
    assert response.auth_mechanism == "api_key"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected_authenticated", "expected_state"),
    [
        ("signed_out", False, "signed_out"),
        ("expired_oidc", False, "signed_out"),
        ("auth_not_required", True, "auth_not_required"),
        ("unsupported_provider", True, "unsupported_provider"),
    ],
)
async def test_auth_status_wire_omits_auth_mechanism_when_not_applicable(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    scenario: str,
    expected_authenticated: bool,
    expected_state: str,
) -> None:
    """Signed-out, expired/missing OIDC (even with a fallback API key),
    ``auth_not_required``, and ``unsupported_provider`` omit ``authMechanism``
    from the JSON-RPC wire payload.
    """
    from vibe.core.config import DEFAULT_PROVIDERS

    if scenario == "signed_out":
        state = _mock_stored_cli_oidc_session(monkeypatch, api_key=None)
        state["oidc"] = None
    elif scenario == "expired_oidc":
        state = _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
        state["oidc"] = None
    elif scenario == "auth_not_required":
        _mock_stored_cli_oidc_session(monkeypatch, api_key=None)
        provider = next(p for p in DEFAULT_PROVIDERS if p.name == "mistral").model_copy(
            update={"api_key_env_var": ""}
        )
        monkeypatch.setattr("vibe.app_server._setup._seed_provider", lambda _: provider)
    else:
        _mock_stored_cli_oidc_session(monkeypatch, api_key=None)
        provider = next(p for p in DEFAULT_PROVIDERS if p.name == "mistral").model_copy(
            update={"api_key_env_var": "CUSTOM_PROVIDER_API_KEY"}
        )
        monkeypatch.setattr("vibe.app_server._setup._seed_provider", lambda _: provider)
        monkeypatch.setenv("CUSTOM_PROVIDER_API_KEY", "custom-provider-key")

    client, ct, st = await setup_client(
        entrypoint="vscode", process_services=process_services
    )
    try:
        raw = await client.request("setup/auth-status", {})
    finally:
        await ct.close()
        await st.close()

    assert raw["authenticated"] is expected_authenticated
    assert raw["authState"] == expected_state
    assert "authMechanism" not in raw
    response = validate_wire(SetupAuthStatusResponse, raw)
    assert response.auth_mechanism is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    ["custom_domain", "pinned_console", "credential_command", "electron_desktop"],
)
async def test_auth_status_wire_never_emits_oidc_for_non_oidc_targets_or_desktop(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, scenario: str
) -> None:
    """Custom-domain, pinned-console, ``credential_command``, and Electron
    Desktop connections must never emit ``authMechanism: "oidc"`` even when an
    unrelated SaaS CLI OIDC session exists in the keyring.
    """
    from vibe.app_server.protocol import (
        ClientCapabilities,
        PlatformCredentialsCapability,
    )
    from vibe.core.config import DEFAULT_PROVIDERS

    if scenario in {"custom_domain", "pinned_console", "credential_command"}:
        _mock_stored_cli_oidc_session(monkeypatch, api_key="keyring-api-key")
    else:
        _mock_stored_cli_oidc_session(monkeypatch, api_key=None)

    if scenario == "custom_domain":
        provider = next(p for p in DEFAULT_PROVIDERS if p.name == "mistral").model_copy(
            update={"browser_auth_base_url": "https://console.corp.internal"}
        )
        monkeypatch.setattr("vibe.app_server._setup._seed_provider", lambda _: provider)
    elif scenario == "pinned_console":
        monkeypatch.setenv("VIBE_CUSTOM_CONSOLE_URL", "https://console.corp.internal")
    elif scenario == "credential_command":
        provider = next(p for p in DEFAULT_PROVIDERS if p.name == "mistral").model_copy(
            update={"credential_command": ["print-token"]}
        )
        monkeypatch.setattr("vibe.app_server._setup._seed_provider", lambda _: provider)

    if scenario == "electron_desktop":
        client_transport, server_transport = memory_transport_pair()
        server = await create_harness_server(
            server_transport,
            transport_kind="in_process",
            process=HarnessProcess(services=process_services),
        )
        client = AppServerClient(client_transport, run_peer=server.serve)
        await client.initialize(
            ClientInfo(name="desktop", version="1", entrypoint="desktop"),
            capabilities=ClientCapabilities(
                platform_credentials=PlatformCredentialsCapability(
                    version=1, kind="oidc_id_token"
                )
            ),
        )
        await client.notify("initialized")
        try:
            raw = await client.request("setup/auth-status", {})
        finally:
            await client.close()
    else:
        client, ct, st = await setup_client(
            entrypoint="vscode", process_services=process_services
        )
        try:
            raw = await client.request("setup/auth-status", {})
        finally:
            await ct.close()
            await st.close()

    assert raw.get("authMechanism") != "oidc"
    if scenario in {"custom_domain", "pinned_console"}:
        assert raw["authenticated"] is True
        assert raw["authState"] == "os_keyring"
        assert raw["authMechanism"] == "api_key"
    elif scenario == "credential_command":
        assert raw["authenticated"] is True
        assert raw["authState"] == "auth_not_required"
        assert raw["signOutAvailable"] is False
        assert "authMechanism" not in raw
    else:
        assert raw["authenticated"] is False
        assert raw["authState"] == "signed_out"
        assert "authMechanism" not in raw
