from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock

from pydantic import SecretStr
import pytest

from vibe.app_server._connection_protocol import (
    ClientCapabilities,
    ClientInfo,
    PlatformCredentialsCapability,
)
from vibe.app_server._credential_selection import (
    ConnectionCredentialSelection,
    DesktopCredentialUnavailable,
    select_platform_credentials,
)
from vibe.app_server._platform_credentials import ConnectionPlatformCredentialProvider
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.transport import memory_transport_pair
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    PlatformCredentialRequired,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
)
from vibe.setup.auth._cli_oidc_platform_credentials import (
    CliOidcPlatformCredentialProvider,
)
from vibe.setup.auth._oidc_credentials import OidcTokens
from vibe.setup.auth._oidc_tenant import OidcTenantResolver
from vibe.utils import AgentEntrypoint
from vibe.utils.oidc_marker import OIDC_API_KEY


def _client(entrypoint: AgentEntrypoint) -> ClientInfo:
    return ClientInfo(name="test", version="1", entrypoint=entrypoint)


def _select(
    entrypoint: AgentEntrypoint | None,
    *,
    env_var: str = "MISTRAL_API_KEY",
    connection: ConnectionPlatformCredentialProvider | None = None,
) -> object:
    return select_platform_credentials(
        client=None if entrypoint is None else _client(entrypoint),
        connection=connection,
        tenants=OidcTenantResolver(),
        api_key_env_var=env_var,
    )


@pytest.mark.parametrize("entrypoint", ["cli", "programmatic", "acp"])
def test_cli_clients_use_the_cli_session_under_the_flag(monkeypatch, entrypoint):
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    assert isinstance(_select(entrypoint), CliOidcPlatformCredentialProvider)
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED")
    assert isinstance(_select(entrypoint), ApiKeyPlatformCredentialProvider)


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["unknown", None])
async def test_other_clients_never_borrow_the_cli_session(monkeypatch, entrypoint):
    # A stored CLI sign-in and the flag leaked into a non-CLI connection's
    # environment: the API-key fallback must not turn the marker into the CLI
    # user's ID token.
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.stored_oidc_credential", lambda: OIDC_API_KEY
    )
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.oidc_headers",
        AsyncMock(side_effect=AssertionError("the CLI session was read")),
    )
    provider = _select(entrypoint)
    assert isinstance(provider, ApiKeyPlatformCredentialProvider)

    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert resolved == PlatformCredentialRequired(reason="missing")
    assert not provider.has_credential()
    assert provider.cached_principal() is None


@pytest.mark.asyncio
async def test_a_desktop_without_its_sign_in_borrows_neither_the_cli_session_nor_a_key(
    monkeypatch,
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "api-key-of-another-environment")
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.stored_oidc_credential", lambda: OIDC_API_KEY
    )
    provider = _select("desktop")
    assert isinstance(provider, DesktopCredentialUnavailable)

    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert resolved == PlatformCredentialRequired(reason="credential_unavailable")
    assert not provider.has_credential()
    assert provider.cached_principal() is None


@pytest.mark.asyncio
async def test_the_cli_process_api_key_provider_still_resolves_the_marker(monkeypatch):
    # Callers outside any connection (the default factory) keep the CLI
    # session the marker stands for.
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.stored_oidc_credential", lambda: OIDC_API_KEY
    )
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.stored_oidc_cache_key", lambda: None
    )
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.oidc_headers",
        AsyncMock(return_value={"Authorization": "Bearer cli-id-token"}),
    )

    resolved = await ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY").resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["Authorization"] == "Bearer cli-id-token"


def test_a_connection_provider_wins_over_the_cli_session(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")

    async def unused(_: object) -> object:
        raise AssertionError

    connection = ConnectionPlatformCredentialProvider(
        unused,  # type: ignore[arg-type]
        tenants=OidcTenantResolver(),
    )
    assert _select("cli", connection=connection) is connection


def test_other_providers_keep_their_api_key(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    assert isinstance(
        _select("cli", env_var="GATEWAY_API_KEY"), ApiKeyPlatformCredentialProvider
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entrypoint", "desktop_broker", "expected"),
    [
        ("cli", False, CliOidcPlatformCredentialProvider),
        ("desktop", False, DesktopCredentialUnavailable),
        ("desktop", True, ConnectionPlatformCredentialProvider),
    ],
)
async def test_each_connection_selects_its_own_provider(
    monkeypatch, process_services: ProcessServices, entrypoint, desktop_broker, expected
):
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    capabilities = ClientCapabilities(
        platform_credentials=PlatformCredentialsCapability(
            version=1, kind="oauth_access_token"
        )
        if desktop_broker
        else None
    )
    await client.initialize(_client(entrypoint), capabilities)
    await client.notify("initialized")
    try:
        provider = server._server.platform_credentials("MISTRAL_API_KEY")
        assert isinstance(provider, expected)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_the_bound_selection_reaches_host_reads(
    monkeypatch, process_services: ProcessServices
):
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    process = HarnessProcess(services=process_services)
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(_client("cli"), ClientCapabilities())
    await client.notify("initialized")
    try:
        assert isinstance(
            process.credentials("MISTRAL_API_KEY"), CliOidcPlatformCredentialProvider
        )
        assert isinstance(
            process.credentials("GATEWAY_API_KEY"), ApiKeyPlatformCredentialProvider
        )
    finally:
        await client.close()


def _signed_in_cli(monkeypatch) -> None:
    """A stored CLI sign-in with an explicit organization: no network."""
    from vibe.setup.auth import _cli_oidc_platform_credentials as cli_oidc
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_config import OidcConfig

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org")
    config = OidcConfig.from_env()
    tokens = OidcTokens(
        issuer=config.issuer,
        client_id=config.client_id,
        audience=config.audience,
        subject="user",
        access_token=SecretStr("access"),
        refresh_token=SecretStr("refresh"),
        id_token=SecretStr("cli-id-token"),
        id_token_expires_at=time.time() + 3600,
        expires_at=time.time() + 3600,
    )
    monkeypatch.setattr(cli_oidc, "_fresh_id_token", lambda: "cli-id-token")
    monkeypatch.setattr(cli_oidc, "_stored_tokens", lambda: tokens)


async def _cli_connection(process: HarnessProcess) -> tuple[Any, AppServerClient]:
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(_client("cli"), ClientCapabilities())
    await client.notify("initialized")
    return server, client


@pytest.mark.asyncio
async def test_a_token_the_platform_rejected_stays_withheld_on_the_connection(
    monkeypatch, process_services: ProcessServices
):
    """*Prepare*: A CLI connection signed in under the OIDC flag.
    *Do*: Send its token, have the platform refuse it (401), then ask the
      connection for its credential again; then reconnect.
    *Assert*: The connection withholds the refused token with "rejected"
      rather than re-sending it; a new connection starts afresh.
    """
    # Prepare
    _signed_in_cli(monkeypatch)
    process = HarnessProcess(services=process_services)
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")
    server, client = await _cli_connection(process)
    try:
        sent = await process.credentials("MISTRAL_API_KEY").resolve(target)
        assert isinstance(sent, PlatformCredentialSnapshot)

        # Do
        await server._server.platform_credentials("MISTRAL_API_KEY").reject(
            target, observed=sent.identity, reason="http_unauthorized"
        )
        again = await process.credentials("MISTRAL_API_KEY").resolve(target)

        # Assert
        assert again == PlatformCredentialRequired(
            reason="rejected", observed_revision=sent.revision
        )
    finally:
        await client.close()

    server, client = await _cli_connection(process)
    try:
        fresh = await process.credentials("MISTRAL_API_KEY").resolve(target)
        assert isinstance(fresh, PlatformCredentialSnapshot)
    finally:
        await client.close()


def test_a_connection_keeps_its_cli_provider_across_flag_changes_and_reads_api_keys_afresh(
    monkeypatch,
):
    """*Prepare*: Two CLI connections: one initialized under OIDC mode, one
      under API-key mode.
    *Do*: Ask for the Mistral credential twice, flip the rollout flag, and ask
      again on each connection.
    *Assert*: The OIDC connection keeps its single CLI OIDC provider even
      after the flag turns off; the API-key connection keeps building fresh
      API-key providers even after the flag turns on.
    """
    # Prepare
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    oidc_selection = ConnectionCredentialSelection(
        client=_client("cli"), connection=None, tenants=OidcTenantResolver()
    )
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED")
    api_key_selection = ConnectionCredentialSelection(
        client=_client("cli"), connection=None, tenants=OidcTenantResolver()
    )

    # Do
    first_oidc = oidc_selection("MISTRAL_API_KEY")
    second_oidc = oidc_selection("MISTRAL_API_KEY")
    first_api_key = api_key_selection("MISTRAL_API_KEY")
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    after_flag_on_api_key = api_key_selection("MISTRAL_API_KEY")
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED")
    after_flag_off_oidc = oidc_selection("MISTRAL_API_KEY")

    # Assert
    assert isinstance(first_oidc, CliOidcPlatformCredentialProvider)
    assert second_oidc is first_oidc
    assert after_flag_off_oidc is first_oidc
    assert isinstance(first_api_key, ApiKeyPlatformCredentialProvider)
    assert isinstance(after_flag_on_api_key, ApiKeyPlatformCredentialProvider)
    assert after_flag_on_api_key is not first_api_key


@pytest.mark.asyncio
async def test_persisted_api_key_selection_survives_restart_and_flag_enablement(
    monkeypatch, process_services: ProcessServices
):
    """*Prepare*: Setup persists an API key for Mistral, then the rollout flag
      turns on and a new connection (simulating restart) connects.
    *Do*: Resolve credentials on the new CLI connection.
    *Assert*: The connection uses API-key mode with the API key, never silently
      switching to OIDC despite the flag and stored OIDC tokens.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "persisted-api-key")
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.stored_oidc_credential", lambda: OIDC_API_KEY
    )

    process = HarnessProcess(services=process_services)
    server, client = await _cli_connection(process)
    try:
        provider = server._server.platform_credentials("MISTRAL_API_KEY")
        assert isinstance(provider, ApiKeyPlatformCredentialProvider)
        resolved = await provider.resolve(
            PlatformCredentialTarget("https://api.mistral.ai/v1")
        )
        assert isinstance(resolved, PlatformCredentialSnapshot)
        assert resolved.kind == "api_key"
        assert resolved.headers == {"Authorization": "Bearer persisted-api-key"}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_persisted_oidc_selection_survives_restart_and_flag_disablement(
    monkeypatch, process_services: ProcessServices
):
    """*Prepare*: Setup persisted OIDC mode and tokens; then the rollout flag
      is turned off and a new connection (simulating restart) connects.
    *Do*: Resolve credentials on the new CLI connection.
    *Assert*: The connection keeps using OIDC with the stored ID token, never
      silently falling back to an ambient MISTRAL_API_KEY.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    _signed_in_cli(monkeypatch)
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    monkeypatch.setenv("MISTRAL_API_KEY", "ambient-api-key")

    process = HarnessProcess(services=process_services)
    server, client = await _cli_connection(process)
    try:
        provider = server._server.platform_credentials("MISTRAL_API_KEY")
        assert isinstance(provider, CliOidcPlatformCredentialProvider)
        resolved = await provider.resolve(
            PlatformCredentialTarget("https://api.mistral.ai/v1")
        )
        assert isinstance(resolved, PlatformCredentialSnapshot)
        assert resolved.kind == "oidc_id_token"
        assert resolved.headers["Authorization"] == "Bearer cli-id-token"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_another_cli_setup_does_not_switch_existing_connection_but_applies_to_its_own(
    monkeypatch, process_services: ProcessServices
):
    """*Prepare*: Connection A initialized in API-key mode; Connection B runs
      OIDC setup (or vice versa) on the same machine.
    *Do*: Complete OIDC setup on Connection B, then complete API-key setup on
      a new Connection C.
    *Assert*:
      - Connection A stays on API-key mode throughout (never silently switched
        by another CLI's setup).
      - Connection B explicitly switches to OIDC mode on its own connection.
      - New Connection D sees the persisted OIDC mechanism after B's setup,
        and after C explicitly stores an API key (with flag off), C switches
        to API-key while B stays on OIDC.
    """
    from types import SimpleNamespace

    import keyring

    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_service import OidcService

    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    monkeypatch.setenv("MISTRAL_API_KEY", "initial-key")
    monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)

    process_a = HarnessProcess(services=process_services)
    server_a, client_a = await _cli_connection(process_a)

    process_b = HarnessProcess(services=process_services)
    server_b, client_b = await _cli_connection(process_b)

    try:
        assert isinstance(
            server_a._server.platform_credentials("MISTRAL_API_KEY"),
            ApiKeyPlatformCredentialProvider,
        )
        assert isinstance(
            server_b._server.platform_credentials("MISTRAL_API_KEY"),
            ApiKeyPlatformCredentialProvider,
        )

        # Connection B explicitly runs OIDC setup.
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
        attempt = SimpleNamespace(
            attempt_id="attempt-1",
            authorization_url="https://auth.mistral.ai/authorize",
            status="completed",
            detail=None,
        )
        service = SimpleNamespace(
            start=AsyncMock(return_value=attempt),
            poll=lambda _: attempt,
            cancel=AsyncMock(),
            probe=AsyncMock(),
            clear=AsyncMock(),
        )
        monkeypatch.setattr(OidcService, "from_env", lambda: service)

        await client_b.request("setup/oidc-start", {})
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        poll = await client_b.request("setup/oidc-poll", {"attemptId": "attempt-1"})
        assert poll["status"] == "completed"
        assert poll["cliAuthMechanism"] == "oidc"

        # Explicit setup applied to Connection B, not Connection A.
        assert isinstance(
            server_b._server.platform_credentials("MISTRAL_API_KEY"),
            CliOidcPlatformCredentialProvider,
        )
        assert isinstance(
            server_a._server.platform_credentials("MISTRAL_API_KEY"),
            ApiKeyPlatformCredentialProvider,
        )
        # Connection A still resolves its API key, never the OIDC marker.
        resolved_a = await server_a._server.platform_credentials(
            "MISTRAL_API_KEY"
        ).resolve(PlatformCredentialTarget("https://api.mistral.ai/v1"))
        assert isinstance(resolved_a, PlatformCredentialSnapshot)
        assert resolved_a.kind == "api_key"
        assert resolved_a.headers == {"Authorization": "Bearer initial-key"}

        # A brand-new connection inherits the persisted OIDC mechanism.
        monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
        process_c = HarnessProcess(services=process_services)
        server_c, client_c = await _cli_connection(process_c)
        try:
            assert isinstance(
                server_c._server.platform_credentials("MISTRAL_API_KEY"),
                CliOidcPlatformCredentialProvider,
            )

            # Explicit switch back to API-key on Connection C via setup/store-credential
            # (with the rollout flag off, setup switches persisted mechanism and rebinds C).
            stored = await client_c.request(
                "setup/store-credential",
                {"provider": "mistral", "apiKey": "switched-key"},
            )
            assert stored["outcome"] == "completed"
            assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY

            # Connection C switched deliberately; Connection B stays on OIDC.
            assert isinstance(
                server_c._server.platform_credentials("MISTRAL_API_KEY"),
                ApiKeyPlatformCredentialProvider,
            )
            assert isinstance(
                server_b._server.platform_credentials("MISTRAL_API_KEY"),
                CliOidcPlatformCredentialProvider,
            )
        finally:
            await client_c.close()
    finally:
        await client_a.close()
        await client_b.close()


@pytest.mark.asyncio
async def test_desktop_keeps_its_own_oidc_source_regardless_of_cli_persisted_mechanism(
    monkeypatch, process_services: ProcessServices
):
    """Desktop connections always use Desktop's own OIDC credential source,
    even when CLI has persisted API-key mode or OIDC mode.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    for mechanism in (AuthMechanism.API_KEY, AuthMechanism.OIDC):
        write_persisted_auth_mechanism(mechanism)
        monkeypatch.setenv("MISTRAL_API_KEY", "cli-api-key")
        client_transport, server_transport = memory_transport_pair()
        server = await create_harness_server(
            server_transport,
            transport_kind="in_process",
            process=HarnessProcess(services=process_services),
        )
        client = AppServerClient(client_transport, run_peer=server.serve)
        await client.initialize(
            _client("desktop"),
            ClientCapabilities(
                platform_credentials=PlatformCredentialsCapability(
                    version=1, kind="oidc_id_token"
                )
            ),
        )
        await client.notify("initialized")
        try:
            assert isinstance(
                server._server.platform_credentials("MISTRAL_API_KEY"),
                ConnectionPlatformCredentialProvider,
            )
        finally:
            await client.close()


@pytest.mark.asyncio
async def test_platform_credential_headers_follows_connections_bound_mechanism(
    monkeypatch, process_services: ProcessServices
):
    """``platformCredentials/headers`` checks the connection's bound mechanism,
    not the live rollout flag, so flag changes cannot open or close it mid-connection.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    _signed_in_cli(monkeypatch)
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    process_oidc = HarnessProcess(services=process_services)
    _, client_oidc = await _cli_connection(process_oidc)

    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    process_key = HarnessProcess(services=process_services)
    _, client_key = await _cli_connection(process_key)

    try:
        # Turn the flag back on: the API-key connection is still refused.
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
        with pytest.raises(Exception, match="only served to CLI OIDC clients"):
            await client_key.request(
                "platformCredentials/headers", {"url": "https://api.mistral.ai/v1"}
            )

        # Turn the flag off and leave API-key persisted: the OIDC connection still works.
        monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
        response = await client_oidc.request(
            "platformCredentials/headers", {"url": "https://api.mistral.ai/v1"}
        )
        assert response["headers"]["Authorization"] == "Bearer cli-id-token"
    finally:
        await client_oidc.close()
        await client_key.close()


@pytest.mark.asyncio
async def test_initialize_exposes_bound_cli_auth_mechanism_and_omits_for_desktop(
    monkeypatch, process_services: ProcessServices
):
    """``initialize`` reports ``cliAuthMechanism`` for CLI connections according
    to the bound mechanism (not the raw flag) and omits it for Desktop.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    # Persisted OIDC with rollout flag off -> initialize reports "oidc".
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        init_oidc = await client.initialize(_client("cli"), ClientCapabilities())
        assert init_oidc.cli_auth_mechanism == "oidc"
    finally:
        await client.close()

    # Persisted API key with rollout flag on -> initialize reports "api_key".
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        init_key = await client.initialize(_client("cli"), ClientCapabilities())
        assert init_key.cli_auth_mechanism == "api_key"
    finally:
        await client.close()

    # Desktop connection -> cliAuthMechanism is omitted on the wire.
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        raw = await client.request(
            "initialize",
            {
                "clientInfo": {
                    "name": "desktop",
                    "version": "1",
                    "entrypoint": "desktop",
                },
                "capabilities": {
                    "platformCredentials": {"version": 1, "kind": "oidc_id_token"}
                },
            },
        )
        assert "cliAuthMechanism" not in raw
    finally:
        await client.close()
