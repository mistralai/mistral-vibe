from __future__ import annotations

import sys
import time
from typing import Any
from unittest.mock import AsyncMock

from pydantic import SecretStr
import pytest

from vibe.app_server import _credential_selection
from vibe.app_server._connection_protocol import (
    ClientCapabilities,
    ClientInfo,
    InitializeResponse,
    PlatformCredentialsCapability,
)
from vibe.app_server._credential_selection import (
    ConnectionCredentialSelection,
    DesktopCredentialUnavailable,
    ExtensionCredentialProvider,
    select_platform_credentials,
)
from vibe.app_server._platform_credentials import ConnectionPlatformCredentialProvider
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server

_REAL_START_CONNECTOR_WARM_UP = HarnessProcess.start_connector_warm_up
from vibe.app_server.client import AppServerClient
from vibe.app_server.transport import memory_transport_pair
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    PlatformCredentialRequired,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
)
from vibe.setup.auth._auth_mechanism import (
    AUTH_MECHANISM_ENV_VAR,
    AuthMechanism,
    AuthMechanismSource,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth._cli_oidc_platform_credentials import (
    CliOidcPlatformCredentialProvider,
)
from vibe.setup.auth._oidc_credentials import OidcTokens
from vibe.setup.auth._oidc_tenant import OidcTenantResolver
from vibe.utils import AgentEntrypoint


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
def test_cli_clients_use_the_cli_session_by_default(monkeypatch, entrypoint):
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    assert isinstance(_select(entrypoint), CliOidcPlatformCredentialProvider)
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    assert isinstance(_select(entrypoint), ApiKeyPlatformCredentialProvider)


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["unknown", None])
async def test_other_clients_never_borrow_the_cli_session(monkeypatch, entrypoint):
    # A stored CLI sign-in and the flag leaked into a non-CLI connection's
    # environment: the API-key fallback must not borrow the CLI user's ID token.
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.read_stored_oidc_tokens",
        lambda: pytest.fail("the CLI session was read"),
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
@pytest.mark.parametrize("entrypoint", ["unknown", None])
async def test_other_clients_still_resolve_their_own_api_key_under_oidc_flag(
    monkeypatch, entrypoint
):
    """Non-CLI/non-Desktop connections set ``bypass_oidc=True`` so CLI OIDC
    being enabled neither borrows the CLI session nor blocks reading their own
    API key.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "non-cli-key")
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.read_stored_oidc_tokens",
        lambda: pytest.fail("the CLI session was read"),
    )
    provider = _select(entrypoint)
    assert isinstance(provider, ApiKeyPlatformCredentialProvider)

    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["Authorization"] == "Bearer non-cli-key"


@pytest.mark.asyncio
async def test_a_desktop_without_its_sign_in_borrows_neither_the_cli_session_nor_a_key(
    monkeypatch,
):
    monkeypatch.setenv("MISTRAL_API_KEY", "api-key-of-another-environment")
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.read_stored_oidc_tokens",
        lambda: pytest.fail("the CLI session was read"),
    )
    provider = _select("desktop")
    assert isinstance(provider, DesktopCredentialUnavailable)

    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert resolved == PlatformCredentialRequired(reason="credential_unavailable")
    assert not provider.has_credential()
    assert provider.cached_principal() is None


def test_the_extension_oidc_pair_uses_the_extensions_own_key_first(monkeypatch):
    # The Vibe extension spawns its app server with the CLI OIDC flow on and
    # its own key-fallback gate: the pair nothing else sets. Its connection
    # authenticates with its own persisted API key — the method the old ACP
    # agent used — and only falls to the borrowed OIDC session when no key
    # resolves.
    monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", "true")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    assert isinstance(_select("desktop"), ExtensionCredentialProvider)


@pytest.mark.asyncio
async def test_the_extension_pair_prefers_the_stored_key_while_unmigrated(monkeypatch):
    # While unmigrated (no explicit persisted OIDC — e.g. inferred or absent),
    # the persisted API key wins so a stale or rotated OIDC snapshot never
    # shadows the working key.
    monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", "true")
    write_persisted_auth_mechanism(
        AuthMechanism.OIDC, source=AuthMechanismSource.INFERRED
    )
    monkeypatch.setenv("MISTRAL_API_KEY", "stored-key")
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    provider = _select("desktop")
    assert isinstance(provider, ExtensionCredentialProvider)

    resolved = await provider.resolve(
        PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")
    )
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.kind == "api_key"
    assert resolved.headers == {"Authorization": "Bearer stored-key"}
    assert provider.has_credential()


@pytest.mark.asyncio
async def test_the_extension_pair_falls_to_the_oidc_session_when_no_key_resolves(
    monkeypatch,
):
    # OIDC-only sign-in stores the marker, which the key provider refuses to
    # send; the borrowed OIDC session answers instead. With the store empty
    # (keyring disabled in tests) that is the sign-in-again reason.
    monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", "true")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    provider = _select("desktop")
    assert isinstance(provider, ExtensionCredentialProvider)

    resolved = await provider.resolve(
        PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")
    )
    assert resolved == PlatformCredentialRequired(reason="reauthentication_required")


@pytest.mark.asyncio
async def test_the_extension_pair_survives_an_api_key_persisted_mechanism(monkeypatch):
    # Regression: with a MISTRAL_API_KEY in .env — the extension's own setup,
    # e2e harness included — the persisted CLI mechanism is inferred as
    # api_key. The extension's spawned app-server must still authenticate with
    # its own key, not be refused as a Desktop connection without its sign-in.
    monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", "true")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    monkeypatch.setenv("MISTRAL_API_KEY", "extension-key")
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    provider = _select("desktop")
    assert isinstance(provider, ExtensionCredentialProvider)

    resolved = await provider.resolve(
        PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")
    )
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.kind == "api_key"
    assert resolved.headers == {"Authorization": "Bearer extension-key"}


def test_the_extension_key_fallback_gate_requires_registered_oidc_issuer(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", "true")
    assert isinstance(_select("desktop"), DesktopCredentialUnavailable)


def test_the_oidc_flag_without_the_extension_gate_still_refuses_desktop(monkeypatch):
    monkeypatch.delenv("VIBE_EXTENSION_KEY_FALLBACK", raising=False)
    assert isinstance(_select("desktop"), DesktopCredentialUnavailable)


@pytest.mark.asyncio
async def test_default_platform_credentials_uses_cli_oidc_provider_under_flag(
    monkeypatch,
):
    # Callers outside any connection (the default factory) resolve CLI OIDC
    # through ``CliOidcPlatformCredentialProvider``, never an API-key marker.
    from vibe.core.platform_auth._mistral import default_platform_credentials

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    _signed_in_cli(monkeypatch)

    provider = default_platform_credentials("MISTRAL_API_KEY")
    assert isinstance(provider, CliOidcPlatformCredentialProvider)
    assert provider.auth_telemetry().auth_mechanism_source == "explicit"
    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["Authorization"] == "Bearer cli-id-token"


def test_a_connection_provider_wins_over_the_cli_session(monkeypatch):

    async def unused(_: object) -> object:
        raise AssertionError

    connection = ConnectionPlatformCredentialProvider(
        unused,  # type: ignore[arg-type]
        tenants=OidcTenantResolver(),
    )
    assert _select("cli", connection=connection) is connection


def test_other_providers_keep_their_api_key(monkeypatch):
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


def _cli_tokens() -> OidcTokens:
    from vibe.setup.auth._oidc_config import OidcConfig

    config = OidcConfig.from_env()
    return OidcTokens(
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


def _signed_in_cli(monkeypatch) -> None:
    """A stored CLI sign-in with an explicit organization: no network."""
    from vibe.setup.auth import _cli_oidc_platform_credentials as cli_oidc
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org")
    tokens = _cli_tokens()
    monkeypatch.setattr(cli_oidc, "_fresh_id_token", lambda: "cli-id-token")
    monkeypatch.setattr(cli_oidc, "_stored_tokens", lambda: tokens)


async def _cli_connection(
    process: HarnessProcess, *, entrypoint: AgentEntrypoint = "cli"
) -> tuple[Any, AppServerClient]:
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(_client(entrypoint), ClientCapabilities())
    await client.notify("initialized")
    return server, client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entrypoint", "scenario"),
    [
        ("cli", "new_sign_in"),
        ("cli", "locked"),
        ("cli", "already_signed_in"),
        ("vscode", "new_sign_in"),
        ("vscode", "api_key"),
        ("acp", "new_sign_in"),
    ],
)
async def test_session_start_rechecks_only_cached_signed_out_answers(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    entrypoint: AgentEntrypoint,
    scenario: str,
) -> None:
    import asyncio
    import threading

    from tests.stubs.slow_oidc_keyring import SlowOidcKeyring
    from vibe.app_server.protocol import (
        AppServerResponseError,
        SessionStartParams,
        SessionStartResponse,
    )
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._oidc_runtime import read_stored_oidc_tokens
    from vibe.utils.api_keys import process_keyring_reads
    from vibe.utils.keyring_reads import after_keyring_reads

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
    tokens = _cli_tokens()
    if scenario == "api_key":
        monkeypatch.setenv(AUTH_MECHANISM_ENV_VAR, "api_key")
        monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    initial = tokens if scenario == "already_signed_in" else None
    keyring = SlowOidcKeyring(initial, delay_s=0).install(monkeypatch)
    with process_keyring_reads().off_loop(on_read=lambda: None):
        assert await asyncio.to_thread(read_stored_oidc_tokens) == initial
        keyring.store(tokens)
        keyring.failing = scenario == "locked"
        assert await after_keyring_reads(read_stored_oidc_tokens) == initial
        assert len(keyring.read_threads) == 1

        _, client = await _cli_connection(
            HarnessProcess(services=process_services), entrypoint=entrypoint
        )
        try:
            if scenario == "locked":
                for _ in range(2):
                    with pytest.raises(
                        AppServerResponseError, match="Unlock the system keyring"
                    ):
                        await client.request("session/start", SessionStartParams())
            else:
                started = await client.request("session/start", SessionStartParams())
                assert SessionStartResponse.model_validate(started).state.session.id
        finally:
            await client.close()

    expected_reads = 1 if scenario in {"already_signed_in", "api_key"} else 2
    assert len(keyring.read_threads) == expected_reads
    assert threading.current_thread() not in keyring.read_threads


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [False, True])
async def test_session_start_reads_a_new_file_sign_in_off_the_loop(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, invalid: bool
) -> None:
    import threading

    from vibe.app_server.protocol import (
        AppServerResponseError,
        SessionStartParams,
        SessionStartResponse,
    )
    from vibe.setup.auth import _oidc_credentials
    from vibe.utils.api_keys import process_keyring_reads

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org")
    monkeypatch.setenv("VIBE_TOKEN_STORE", "file")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    file = _oidc_credentials._OIDC_LOCAL_STORE.file
    if invalid:
        file.set(_oidc_credentials._KEYRING_ENTRY, "invalid")
    reads: list[threading.Thread] = []
    get = file.get

    def record_read(key: str, *, warn_fallback: bool = False) -> str | None:
        reads.append(threading.current_thread())
        return get(key, warn_fallback=warn_fallback)

    monkeypatch.setattr(file, "get", record_read)
    with process_keyring_reads().off_loop(on_read=lambda: None):
        _, first = await _cli_connection(HarnessProcess(services=process_services))
        try:
            expected = (
                "Stored OIDC credentials are invalid"
                if invalid
                else "sign-in has expired"
            )
            with pytest.raises(AppServerResponseError, match=expected):
                await first.request("session/start", SessionStartParams())
        finally:
            await first.close()

        file.set(_oidc_credentials._KEYRING_ENTRY, _cli_tokens().model_dump_json())
        reads.clear()
        _, client = await _cli_connection(HarnessProcess(services=process_services))
        try:
            started = await client.request("session/start", SessionStartParams())
            assert SessionStartResponse.model_validate(started).state.session.id
        finally:
            await client.close()

    assert reads and threading.current_thread() not in reads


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


def test_a_connection_keeps_its_cli_provider_across_env_changes_and_reads_api_keys_afresh(
    monkeypatch,
):
    """*Prepare*: Two CLI connections: one initialized under OIDC mode, one
      under API-key mode.
    *Do*: Ask for the Mistral credential twice, change env overrides, and ask
      again on each connection.
    *Assert*: The OIDC connection keeps its single CLI OIDC provider even
      after ``VIBE_AUTH_MECHANISM=api_key`` is set; the API-key connection
      keeps building fresh API-key providers even after the override clears.
    """
    # Prepare
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_AUTH_MECHANISM", raising=False)
    oidc_selection = ConnectionCredentialSelection(
        client=_client("cli"), connection=None, tenants=OidcTenantResolver()
    )
    monkeypatch.setenv("VIBE_AUTH_MECHANISM", "api_key")
    api_key_selection = ConnectionCredentialSelection(
        client=_client("cli"), connection=None, tenants=OidcTenantResolver()
    )

    # Do
    first_oidc = oidc_selection("MISTRAL_API_KEY")
    second_oidc = oidc_selection("MISTRAL_API_KEY")
    first_api_key = api_key_selection("MISTRAL_API_KEY")
    monkeypatch.delenv("VIBE_AUTH_MECHANISM", raising=False)
    after_override_cleared_api_key = api_key_selection("MISTRAL_API_KEY")
    monkeypatch.setenv("VIBE_AUTH_MECHANISM", "api_key")
    after_override_set_oidc = oidc_selection("MISTRAL_API_KEY")

    # Assert
    assert isinstance(first_oidc, CliOidcPlatformCredentialProvider)
    assert second_oidc is first_oidc
    assert after_override_set_oidc is first_oidc
    assert isinstance(first_api_key, ApiKeyPlatformCredentialProvider)
    assert isinstance(after_override_cleared_api_key, ApiKeyPlatformCredentialProvider)
    assert after_override_cleared_api_key is not first_api_key


def test_a_connection_caches_its_extension_provider(monkeypatch):
    """*Prepare*: An extension connection (desktop entrypoint plus the spawned
      env pair).
    *Do*: Ask for the Mistral credential twice, then invalidate.
    *Assert*: Both calls return the same provider — the borrowed OIDC session
      keeps its withheld/refreshed state instead of a fresh provider dropping
      it each call — and invalidation reaches the wrapped OIDC provider.
    """
    # Prepare
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", "true")
    selection = ConnectionCredentialSelection(
        client=_client("desktop"), connection=None, tenants=OidcTenantResolver()
    )

    # Do
    first = selection("MISTRAL_API_KEY")
    second = selection("MISTRAL_API_KEY")

    # Assert
    assert isinstance(first, ExtensionCredentialProvider)
    assert second is first

    invalidated: list[bool] = []
    monkeypatch.setattr(first._oidc, "invalidate", lambda: invalidated.append(True))
    selection.invalidate_cli_oidc()
    assert invalidated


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

    _signed_in_cli(monkeypatch)
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
    monkeypatch.setenv("MISTRAL_API_KEY", "persisted-api-key")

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
    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    _signed_in_cli(monkeypatch)
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("MISTRAL_API_KEY", "leftover-dotenv-key")
    record_env_value_origin(
        "MISTRAL_API_KEY", "leftover-dotenv-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
    )

    process = HarnessProcess(services=process_services)
    try:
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
    finally:
        forget_env_value_origin("MISTRAL_API_KEY")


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

    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_service import OidcService

    # Loaded from $VIBE_HOME/.env at start, which still holds it.
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    GLOBAL_ENV_FILE.path.write_text("MISTRAL_API_KEY=initial-key\n", encoding="utf-8")
    monkeypatch.setenv("MISTRAL_API_KEY", "initial-key")
    record_env_value_origin(
        "MISTRAL_API_KEY", "initial-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
    )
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
        attempt = SimpleNamespace(
            attempt_id="attempt-1",
            authorization_url="https://auth.mistral.ai/authorize",
            status="completed",
            detail=None,
            storage_notice=None,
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
        # Connection A still resolves its API key, never CLI OIDC.
        resolved_a = await server_a._server.platform_credentials(
            "MISTRAL_API_KEY"
        ).resolve(PlatformCredentialTarget("https://api.mistral.ai/v1"))
        assert isinstance(resolved_a, PlatformCredentialSnapshot)
        assert resolved_a.kind == "api_key"
        assert resolved_a.headers == {"Authorization": "Bearer initial-key"}

        # A brand-new connection inherits the persisted OIDC mechanism.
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
        forget_env_value_origin("MISTRAL_API_KEY")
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
    process_key = HarnessProcess(services=process_services)
    _, client_key = await _cli_connection(process_key)

    try:
        # Turn the flag back on: the API-key connection is still refused.
        with pytest.raises(Exception, match="only served to CLI OIDC clients"):
            await client_key.request(
                "platformCredentials/headers", {"url": "https://api.mistral.ai/v1"}
            )

        # Turn the flag off and leave API-key persisted: the OIDC connection still works.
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
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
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

    # Persisted OIDC + explicit shell/editor MISTRAL_API_KEY -> initialize
    # reports "api_key" without mutating auth_mechanism.json.
    from vibe.setup.auth._auth_mechanism import read_persisted_auth_mechanism

    monkeypatch.setenv("MISTRAL_API_KEY", "editor-override-key")
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        init_override = await client.initialize(_client("acp"), ClientCapabilities())
        assert init_override.cli_auth_mechanism == "api_key"
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
    finally:
        await client.close()

    # Persisted API key with rollout flag on -> initialize reports "api_key".
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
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


@pytest.mark.asyncio
@pytest.mark.parametrize("persisted_oidc", [False, True])
async def test_desktop_connection_never_touches_cli_oidc_keyring_or_ambient_mistral_key(
    monkeypatch, process_services: ProcessServices, persisted_oidc: bool
):
    """Desktop connections isolate ``resolve_api_key`` and
    ``uses_cli_oidc_credential`` from CLI OIDC and ambient ``MISTRAL_API_KEY``:
    neither startup/session open (``_completion_facts``) nor ``config/get``
    touches ``OidcCredentialStore``, persists ``auth_mechanism.json``, or borrows
    an ambient ``MISTRAL_API_KEY``, while third-party provider API keys keep
    resolving.
    """
    import asyncio
    from contextlib import suppress

    from vibe.app_server import _completion_facts
    from vibe.app_server._completion_facts import (
        _catalogue_endpoint,
        provider_catalogue_fetcher,
    )
    from vibe.app_server.protocol import (
        PlatformCredentialsResolveParams,
        PlatformCredentialsSnapshot,
        ServerRequest,
        SessionStartParams,
        SessionStartResponse,
        SessionStopParams,
    )
    from vibe.core.config import ProviderConfig
    from vibe.core.paths import AUTH_MECHANISM_FILE
    from vibe.core.types import Backend
    from vibe.setup.auth import _auth_mechanism
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore
    from vibe.utils.api_keys import resolve_api_key, uses_cli_oidc_credential

    if persisted_oidc:
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
    else:
        assert not AUTH_MECHANISM_FILE.path.exists()

    monkeypatch.setenv("MISTRAL_API_KEY", "ambient-cli-mistral-key")
    monkeypatch.setenv("CUSTOM_API_KEY", "custom-provider-key")
    # Enable the real catalogue fetcher factory (conftest clears it) to verify
    # Desktop session start never resolves CLI OIDC or ambient MISTRAL_API_KEY
    # for the Mistral model catalogue either.
    monkeypatch.setattr(
        _completion_facts, "catalogue_fetcher_factory", provider_catalogue_fetcher
    )
    monkeypatch.setattr(
        OidcCredentialStore,
        "_load",
        lambda self: pytest.fail("Desktop must never read the CLI OIDC keyring"),
    )
    monkeypatch.setattr(
        _auth_mechanism,
        "effective_cli_auth_mechanism",
        lambda *args, **kwargs: pytest.fail(
            "Desktop must never evaluate or infer the CLI auth mechanism"
        ),
    )

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)

    async def broker() -> None:
        async for message in client.incoming():
            if not isinstance(message, ServerRequest):
                continue
            if message.method != "platformCredentials/resolve":
                continue
            params = PlatformCredentialsResolveParams.model_validate(message.params)
            await client.respond(
                message.id,
                PlatformCredentialsSnapshot(
                    status="ready",
                    kind="oauth_access_token",
                    token="desktop-access-token",
                    audience=params.audience,
                    expires_at=2_000_000_000_000,
                    revision="desktop-revision-1",
                ),
            )

    broker_task: asyncio.Task[None] | None = None
    session_id: str | None = None
    try:
        await client.initialize(
            _client("desktop"),
            ClientCapabilities(
                platform_credentials=PlatformCredentialsCapability(
                    version=1, kind="oauth_access_token"
                )
            ),
        )
        await client.notify("initialized")
        broker_task = asyncio.create_task(broker())
        started = SessionStartResponse.model_validate(
            await client.request("session/start", SessionStartParams())
        )
        session_id = started.state.session.id
        assert session_id

        # Inside Desktop's connection API-key policy, Mistral helpers neither
        # consult CLI OIDC nor fall back to ambient MISTRAL_API_KEY, while
        # third-party provider keys still resolve.
        with server._server._api_key_policy():
            assert uses_cli_oidc_credential("MISTRAL_API_KEY") is False
            assert resolve_api_key("MISTRAL_API_KEY") is None
            assert resolve_api_key("CUSTOM_API_KEY") == "custom-provider-key"
            assert (
                _catalogue_endpoint(
                    ProviderConfig(
                        name="mistral",
                        api_base="https://api.mistral.ai/v1",
                        api_key_env_var="MISTRAL_API_KEY",
                        backend=Backend.MISTRAL,
                    )
                )
                is None
            )

        if not persisted_oidc:
            assert not AUTH_MECHANISM_FILE.path.exists()
    finally:
        if session_id is not None:
            with suppress(Exception):
                await client.request(
                    "session/stop", SessionStopParams(session_id=session_id)
                )
        await client.close()
        if broker_task is not None:
            broker_task.cancel()
            with suppress(asyncio.CancelledError):
                await broker_task


def test_connection_api_key_policy_isolates_cli_api_key_mode_from_cli_oidc(monkeypatch):
    """A CLI connection bound to API-key mode disables CLI OIDC checks in
    ``uses_cli_oidc_credential`` / ``resolve_api_key`` without blocking
    ambient ``MISTRAL_API_KEY`` resolution.
    """
    from vibe.setup.auth import _auth_mechanism
    from vibe.utils.api_keys import (
        connection_api_key_policy,
        resolve_api_key,
        uses_cli_oidc_credential,
    )

    monkeypatch.setenv("MISTRAL_API_KEY", "cli-env-key")
    monkeypatch.setattr(
        _auth_mechanism,
        "effective_cli_auth_mechanism",
        lambda *args, **kwargs: pytest.fail(
            "API-key-bound CLI connection must not re-check CLI OIDC mechanism"
        ),
    )

    with connection_api_key_policy(
        allow_cli_oidc=False, allow_ambient_mistral_api_key=True
    ):
        assert uses_cli_oidc_credential("MISTRAL_API_KEY") is False
        assert resolve_api_key("MISTRAL_API_KEY") == "cli-env-key"


@pytest.mark.asyncio
async def test_desktop_initialize_policy_applies_before_client_info_is_stored(
    monkeypatch, process_services: ProcessServices
):
    """``initialize`` isolates CLI OIDC even before ``_client_info`` is stored."""
    from vibe.app_server.protocol import ServerRequest
    from vibe.app_server.server import _initialize_requests_desktop_isolation
    from vibe.setup.auth import _auth_mechanism
    from vibe.utils.api_keys import resolve_api_key, uses_cli_oidc_credential

    monkeypatch.setenv("MISTRAL_API_KEY", "ambient-key")
    monkeypatch.setattr(
        _auth_mechanism,
        "effective_cli_auth_mechanism",
        lambda *args, **kwargs: pytest.fail(
            "Desktop initialize must never evaluate CLI auth mechanism"
        ),
    )

    assert _initialize_requests_desktop_isolation({
        "clientInfo": {"name": "desktop", "version": "1", "entrypoint": "desktop"},
        "capabilities": {},
    })
    assert not _initialize_requests_desktop_isolation({
        "clientInfo": {"name": "cli", "version": "1", "entrypoint": "cli"},
        "capabilities": {},
    })
    assert _initialize_requests_desktop_isolation({
        "clientInfo": {"name": "cli", "version": "1", "entrypoint": "cli"},
        "capabilities": {
            "platformCredentials": {"version": 1, "kind": "oauth_access_token"}
        },
    })

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    assert server._server._client_info is None
    assert server._server._platform_credentials is None
    request = ServerRequest(
        id=1,
        method="initialize",
        params={
            "clientInfo": {"name": "desktop", "version": "1", "entrypoint": "desktop"},
            "capabilities": {},
        },
    )
    with server._server._api_key_policy(request):
        assert uses_cli_oidc_credential("MISTRAL_API_KEY") is False
        assert resolve_api_key("MISTRAL_API_KEY") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["cli", "programmatic", "acp"])
async def test_explicit_shell_api_key_overrides_persisted_oidc_without_mutating_file(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    entrypoint: AgentEntrypoint,
) -> None:
    """An explicit process/editor ``MISTRAL_API_KEY`` binds a CLI/ACP
    connection to API-key mode using that key without modifying
    ``auth_mechanism.json`` (which remains ``oidc``).
    """
    from vibe.core.platform_auth import AuthTelemetry
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        AuthMechanismSource,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-secret-api-key")

    with caplog.at_level("INFO"):
        selection = ConnectionCredentialSelection(
            client=_client(entrypoint), connection=None, tenants=OidcTenantResolver()
        )

    assert selection.cli_mechanism is AuthMechanism.API_KEY
    assert selection.cli_mechanism_source is AuthMechanismSource.INFERRED
    assert selection.uses_cli_oidc("MISTRAL_API_KEY") is False
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
    assert "MISTRAL_API_KEY" in caplog.text
    assert "editor-secret-api-key" not in caplog.text

    provider = selection("MISTRAL_API_KEY")
    assert isinstance(provider, ApiKeyPlatformCredentialProvider)
    assert provider.auth_telemetry() == AuthTelemetry(
        auth_mechanism="api_key",
        auth_mechanism_source="inferred",
        credential_source="process_env",
    )
    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.kind == "api_key"
    assert resolved.headers == {"Authorization": "Bearer editor-secret-api-key"}
    assert resolved.source == "env var MISTRAL_API_KEY"
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC


@pytest.mark.asyncio
async def test_desktop_channel_connector_warm_up_waits_for_initialized_and_never_reads_cli_oidc(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """``create_harness_server(..., warm_connectors=True)`` (the ``_serving.py``
    startup path) defers connector warm-up until ``initialized`` so a Desktop
    channel never touches the CLI OIDC keyring before or after ``initialize``.
    """
    import asyncio
    from contextlib import suppress

    from vibe.app_server.protocol import (
        PlatformCredentialsResolveParams,
        PlatformCredentialsSnapshot,
        ServerRequest,
    )
    from vibe.setup.auth import _auth_mechanism
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_ENABLE_CONNECTORS", "true")
    monkeypatch.setattr(
        HarnessProcess, "start_connector_warm_up", _REAL_START_CONNECTOR_WARM_UP
    )
    monkeypatch.setattr(
        OidcCredentialStore,
        "_load",
        lambda self: pytest.fail("Desktop warm-up must never read CLI OIDC keyring"),
    )
    monkeypatch.setattr(
        _auth_mechanism,
        "effective_cli_auth_mechanism",
        lambda *args, **kwargs: pytest.fail(
            "Desktop warm-up must never evaluate CLI auth mechanism"
        ),
    )

    process = HarnessProcess(services=process_services)
    warmed = asyncio.Event()
    warmed_keys: list[object] = []

    async def _fake_shared_warm_up(key: object) -> object:
        warmed_keys.append(key)
        warmed.set()
        return key

    monkeypatch.setattr(
        process.connector_catalog._shared, "warm_up", _fake_shared_warm_up
    )

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport, transport_kind="stdio", process=process, warm_connectors=True
    )
    # Warm-up must not have started before initialize/initialized.
    assert process._connector_warm_up is None

    client = AppServerClient(client_transport, run_peer=server.serve)

    async def broker() -> None:
        async for message in client.incoming():
            if not isinstance(message, ServerRequest):
                continue
            if message.method != "platformCredentials/resolve":
                continue
            params = PlatformCredentialsResolveParams.model_validate(message.params)
            await client.respond(
                message.id,
                PlatformCredentialsSnapshot(
                    status="ready",
                    kind="oauth_access_token",
                    token="desktop-access-token",
                    audience=params.audience,
                    expires_at=2_000_000_000_000,
                    revision="desktop-revision-1",
                ),
            )

    broker_task: asyncio.Task[None] | None = None
    try:
        await client.initialize(
            _client("desktop"),
            ClientCapabilities(
                platform_credentials=PlatformCredentialsCapability(
                    version=1, kind="oauth_access_token"
                )
            ),
        )
        assert process._connector_warm_up is None
        broker_task = asyncio.create_task(broker())
        await client.notify("initialized")
        await asyncio.wait_for(warmed.wait(), timeout=5)
        assert len(warmed_keys) == 1
        assert process._connector_warm_up is not None
        await asyncio.wait_for(asyncio.shield(process._connector_warm_up), timeout=5)
    finally:
        await client.close()
        await process.close()
        if broker_task is not None:
            broker_task.cancel()
            with suppress(asyncio.CancelledError):
                await broker_task


@pytest.mark.asyncio
async def test_desktop_lazy_available_tools_read_no_credential(
    monkeypatch: pytest.MonkeyPatch, tmp_path, process_services: ProcessServices
) -> None:
    """The tool lists a Desktop session reads after it opens, outside any request
    ``ContextVar``, run under no API-key policy: the permission resolver's
    (``vibe_tool_names``, ``_allowlist_scopes``, ``under()``) and the catalogue
    subagent profiles are measured against. Listing them must read no credential,
    or Desktop would reach CLI OIDC or the ambient ``MISTRAL_API_KEY``.
    """
    from vibe.app_server._runtime import SessionOptions
    from vibe.setup.auth import _auth_mechanism
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore
    from vibe.utils import api_keys

    monkeypatch.setenv("MISTRAL_API_KEY", "ambient-cli-mistral-key")
    monkeypatch.setattr(
        OidcCredentialStore,
        "_load",
        lambda self: pytest.fail("Desktop permissions must never read CLI OIDC"),
    )
    monkeypatch.setattr(
        _auth_mechanism,
        "effective_cli_auth_mechanism",
        lambda *args, **kwargs: pytest.fail(
            "Desktop permissions must never evaluate CLI auth mechanism"
        ),
    )

    process = HarnessProcess(services=process_services)
    try:
        context = await process.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path)),
            entrypoint="desktop",
            require_api_key=False,
        )

        # Session start resolves keys under the policy; the lists below must not.
        # Every key lookup ends in ``resolve_api_key_with_origin``: replace it in
        # each loaded module that holds it, including those importing it by name.
        def refuse(*args: Any, **kwargs: Any) -> Any:
            pytest.fail("Listing the available tools must not resolve an API key")

        original = api_keys.resolve_api_key_with_origin
        for module in list(sys.modules.values()):
            for name, value in list(vars(module).items()):
                if value is original:
                    monkeypatch.setattr(module, name, refuse)
        assert context.permissions.vibe_tool_names("file_system.bash")
        assert context.permissions._allowlist_scopes("bash")
        child = context.permissions.under(
            context.permissions._tools, context.config_orchestrator
        )
        assert child.vibe_tool_names("file_system.bash")
        assert child._allowlist_scopes("bash")
        agent_tools = context.plugin_provider._agent_tools
        assert agent_tools is not None
        assert "bash" in agent_tools().available
    finally:
        await process.close()


@pytest.mark.asyncio
async def test_mcp_keeps_the_cli_connections_bound_sign_in(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from vibe.core.config import MCPHttp, MCPStaticAuth
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.api_keys import current_api_key_policy, using_api_key_policy

    for name in (
        "MISTRAL_API_KEY",
        "VIBE_EXTENSION_KEY_FALLBACK",
        AUTH_MECHANISM_ENV_VAR,
    ):
        monkeypatch.delenv(name, raising=False)
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    process = HarnessProcess(services=process_services)
    _, client = await _cli_connection(process)
    try:
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        GLOBAL_ENV_FILE.path.write_text(
            "MISTRAL_API_KEY=other-connection\n", encoding="utf-8"
        )
        server = MCPHttp(
            name="mistral",
            transport="http",
            url="https://api.mistral.ai/mcp",
            auth=MCPStaticAuth(api_key_env="MISTRAL_API_KEY"),
        )
        with process._session_api_key_policy("cli"):
            policy = current_api_key_policy()
        with using_api_key_policy(policy):
            assert server.http_headers() == {}
    finally:
        await client.close()
        await process.close()


@pytest.mark.asyncio
async def test_bound_api_key_cli_runtime_policy_disables_cli_oidc_off_request_context(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """``create_harness_server`` binds the connection's API-key policy onto
    ``HarnessProcess`` so API-key-bound CLI connections stay isolated from CLI
    OIDC even when runtime callbacks execute off a request's ``ContextVar``.
    """
    from vibe.setup.auth import _auth_mechanism
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.utils.api_keys import resolve_api_key, uses_cli_oidc_credential

    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    monkeypatch.setenv("MISTRAL_API_KEY", "cli-env-key")

    process = HarnessProcess(services=process_services)
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        await client.initialize(_client("cli"), ClientCapabilities())
        # Even if persisted mechanism flips to OIDC later, the bound runtime
        # policy keeps this CLI connection on API-key mode.
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        monkeypatch.setattr(
            _auth_mechanism,
            "effective_cli_auth_mechanism",
            lambda *args, **kwargs: pytest.fail(
                "API-key-bound runtime policy must not re-check CLI OIDC"
            ),
        )
        with process._session_api_key_policy("cli"):
            assert uses_cli_oidc_credential("MISTRAL_API_KEY") is False
            assert resolve_api_key("MISTRAL_API_KEY") == "cli-env-key"
    finally:
        await client.close()
        await process.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("process_key", "client_key", "expected"),
    [
        pytest.param(None, "client-key", "api_key", id="client-key-binds-api-key"),
        pytest.param("process-key", None, "oidc", id="process-key-is-not-the-client"),
    ],
)
async def test_a_cli_connection_binds_its_mechanism_from_the_environment_it_sent(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    process_key: str | None,
    client_key: str | None,
    expected: str,
) -> None:
    """*Prepare*: OIDC persisted, and a ``MISTRAL_API_KEY`` in either the
      process's environment or the one the client sends, not both.
    *Do*: Initialize a CLI connection that sends its environment.
    *Assert*: The bound mechanism follows the client's environment: its key
      binds API-key mode, and the process's key does not.
    """
    from vibe.app_server.protocol import ConnectionEnvironment
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    # Prepare
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    if process_key is None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    else:
        monkeypatch.setenv("MISTRAL_API_KEY", process_key)
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        # Do
        response = await client.initialize(
            _client("cli"),
            ClientCapabilities(),
            environment=ConnectionEnvironment(
                vars={} if client_key is None else {"MISTRAL_API_KEY": client_key}
            ),
        )

        # Assert
        assert response.cli_auth_mechanism == expected
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_ignore_shell_api_key_binds_oidc_for_interactive_and_api_key_for_programmatic_ci_and_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When explicit OIDC persists ``ignore_shell_api_key=True``:
    - Interactive ``cli`` and ``acp`` bind OIDC despite shell ``MISTRAL_API_KEY``.
    - ``programmatic`` (``vibe -p``), ``CI=1``, and ``VIBE_AUTH_MECHANISM=api_key``
      still bind API-key mode using the shell ``MISTRAL_API_KEY``.
    """
    from vibe.setup.auth._auth_mechanism import (
        AUTH_MECHANISM_ENV_VAR,
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    for var in (
        "CI",
        "GITHUB_ACTIONS",
        "BUILDKITE",
        "GITLAB_CI",
        "JENKINS_URL",
        "CIRCLECI",
        "TF_BUILD",
        AUTH_MECHANISM_ENV_VAR,
    ):
        monkeypatch.delenv(var, raising=False)

    write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")

    for ep in ("cli", "acp"):
        sel = ConnectionCredentialSelection(
            client=_client(ep), connection=None, tenants=OidcTenantResolver()
        )
        assert sel.cli_mechanism is AuthMechanism.OIDC
        assert isinstance(sel("MISTRAL_API_KEY"), CliOidcPlatformCredentialProvider)

    prog = ConnectionCredentialSelection(
        client=_client("programmatic"), connection=None, tenants=OidcTenantResolver()
    )
    assert prog.cli_mechanism is AuthMechanism.API_KEY
    assert isinstance(prog("MISTRAL_API_KEY"), ApiKeyPlatformCredentialProvider)

    with monkeypatch.context() as mp:
        mp.setenv("CI", "1")
        ci_sel = ConnectionCredentialSelection(
            client=_client("cli"), connection=None, tenants=OidcTenantResolver()
        )
        assert ci_sel.cli_mechanism is AuthMechanism.API_KEY

    with monkeypatch.context() as mp:
        mp.setenv(AUTH_MECHANISM_ENV_VAR, "api_key")
        override_sel = ConnectionCredentialSelection(
            client=_client("cli"), connection=None, tenants=OidcTenantResolver()
        )
        assert override_sel.cli_mechanism is AuthMechanism.API_KEY


@pytest.mark.asyncio
async def test_expired_oidc_with_ignore_shell_api_key_never_falls_back_in_cli_and_programmatic_stays_on_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When OIDC tokens are missing/expired with ``ignore_shell_api_key=True``
    and ``MISTRAL_API_KEY`` is still exported in the shell:
    - Interactive CLI surfaces expired OIDC (never silently falls back to shell key).
    - Desktop stays completely unaffected by CLI's ``ignore_shell_api_key`` and
      ``VIBE_AUTH_MECHANISM``.
    - ``programmatic`` / ``connection_api_key_policy(allow_cli_oidc=False)`` keeps
      ``default_platform_credentials``, ``uses_cli_oidc_credential``, and OTel
      tracing on the shell API key.
    - Per-connection ``SessionEnvironment`` isolates ``VIBE_AUTH_MECHANISM=api_key``
      and ``programmatic`` vs interactive ``cli`` inside a shared app server.
    """
    from tests.conftest import build_test_vibe_config
    from vibe.app_server._otel import _resolve_export_target
    from vibe.app_server._runtime import _require_active_provider_credential
    from vibe.core.config.models import MissingAPIKeyError
    from vibe.core.config.otel import OtelConfig
    from vibe.core.platform_auth._mistral import default_platform_credentials
    from vibe.setup.auth._auth_mechanism import (
        AUTH_MECHANISM_ENV_VAR,
        AuthMechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.utils.api_keys import connection_api_key_policy, uses_cli_oidc_credential
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    for var in (
        "CI",
        "GITHUB_ACTIONS",
        "BUILDKITE",
        "GITLAB_CI",
        "JENKINS_URL",
        "CIRCLECI",
        "TF_BUILD",
        AUTH_MECHANISM_ENV_VAR,
    ):
        monkeypatch.delenv(var, raising=False)

    write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
    monkeypatch.setenv("VIBE_TOKEN_STORE", "file")
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")

    # 1. Interactive CLI with missing/expired OIDC tokens raises oidc_expired,
    # never falling back to the exported shell key.
    cli_sel = ConnectionCredentialSelection(
        client=_client("cli"), connection=None, tenants=OidcTenantResolver()
    )
    assert cli_sel.cli_mechanism is AuthMechanism.OIDC
    config = build_test_vibe_config()
    with pytest.raises(MissingAPIKeyError) as exc_info:
        _require_active_provider_credential(config, cli_sel, run_keys=None)
    assert exc_info.value.oidc_expired is True
    assert "VIBE_AUTH_MECHANISM=api_key" in str(exc_info.value)
    assert "/logout" in str(exc_info.value)
    assert "export MISTRAL_API_KEY" not in str(exc_info.value)

    # 2. Desktop connection is unaffected by CLI ignore_shell_api_key or VIBE_AUTH_MECHANISM.
    desktop_sel = ConnectionCredentialSelection(
        client=_client("desktop"), connection=None, tenants=OidcTenantResolver()
    )
    assert desktop_sel.cli_mechanism is None
    assert isinstance(desktop_sel("MISTRAL_API_KEY"), DesktopCredentialUnavailable)

    # 3. Programmatic / allow_cli_oidc=False contexts stay on shell API key across
    # default_platform_credentials, uses_cli_oidc_credential, and OTel tracing.
    assert (
        uses_cli_oidc_credential("MISTRAL_API_KEY", entrypoint="programmatic") is False
    )
    assert isinstance(
        default_platform_credentials("MISTRAL_API_KEY", entrypoint="programmatic"),
        ApiKeyPlatformCredentialProvider,
    )
    otel_cfg = OtelConfig(
        enable_otel=True, mistral_provider=config.get_mistral_provider()
    )
    assert _resolve_export_target(otel_cfg) is None

    with connection_api_key_policy(allow_cli_oidc=False):
        assert uses_cli_oidc_credential("MISTRAL_API_KEY") is False
        assert isinstance(
            default_platform_credentials("MISTRAL_API_KEY"),
            ApiKeyPlatformCredentialProvider,
        )
        otel_policy = _resolve_export_target(otel_cfg)
        assert otel_policy is not None
        assert otel_policy.use_cli_oidc is False
        assert otel_policy.headers == {"Authorization": "Bearer shell-key"}

    # 4. Per-connection SessionEnvironment isolates VIBE_AUTH_MECHANISM=api_key
    # and programmatic vs interactive CLI in a shared app server.
    interactive_env = SessionEnvironment.from_client({"MISTRAL_API_KEY": "shell-a"})
    override_env = SessionEnvironment.from_client({
        "MISTRAL_API_KEY": "shell-b",
        AUTH_MECHANISM_ENV_VAR: "api_key",
    })
    with using_session_environment(interactive_env):
        sel_a = ConnectionCredentialSelection(
            client=_client("cli"), connection=None, tenants=OidcTenantResolver()
        )
        sel_prog = ConnectionCredentialSelection(
            client=_client("programmatic"),
            connection=None,
            tenants=OidcTenantResolver(),
        )
    with using_session_environment(override_env):
        sel_b = ConnectionCredentialSelection(
            client=_client("cli"), connection=None, tenants=OidcTenantResolver()
        )
    assert sel_a.cli_mechanism is AuthMechanism.OIDC
    assert sel_prog.cli_mechanism is AuthMechanism.API_KEY
    assert sel_b.cli_mechanism is AuthMechanism.API_KEY


def test_cli_oidc_error_messages_mention_override_when_shell_key_ignored() -> None:
    """When ``ignore_shell_api_key=True`` is active alongside an exported shell
    ``MISTRAL_API_KEY``, expired/invalid/rejected OIDC errors point to
    ``VIBE_AUTH_MECHANISM=api_key`` and ``/logout`` instead of telling the user
    to export ``MISTRAL_API_KEY`` again. Without an ignored shell key, existing
    wording stays unchanged.
    """
    from tests.conftest import build_test_vibe_config
    from vibe.app_server._provider_credentials import _credential_required
    from vibe.core.config.models import (
        CLI_OIDC_SIGN_IN_EXPIRED_MESSAGE,
        MissingAPIKeyError,
    )
    from vibe.core.platform_auth import PlatformCredentialRequired

    provider = build_test_vibe_config().get_mistral_provider()
    assert provider is not None

    expired_ignored = _credential_required(
        provider,
        PlatformCredentialRequired(reason="expired"),
        user_token=True,
        cli_oidc=True,
        shell_api_key_ignored=True,
    )
    assert expired_ignored is not None
    assert "VIBE_AUTH_MECHANISM=api_key" in expired_ignored.message
    assert "/logout" in expired_ignored.message
    assert "export MISTRAL_API_KEY" not in expired_ignored.message

    expired_plain = _credential_required(
        provider,
        PlatformCredentialRequired(reason="expired"),
        user_token=True,
        cli_oidc=True,
        shell_api_key_ignored=False,
    )
    assert expired_plain is not None
    assert expired_plain.message == CLI_OIDC_SIGN_IN_EXPIRED_MESSAGE

    invalid_ignored = _credential_required(
        provider,
        PlatformCredentialRequired(reason="invalid"),
        user_token=True,
        cli_oidc=True,
        shell_api_key_ignored=True,
    )
    assert invalid_ignored is not None
    assert "VIBE_AUTH_MECHANISM=api_key" in invalid_ignored.message
    assert "/logout" in invalid_ignored.message
    assert "or set MISTRAL_API_KEY" not in invalid_ignored.message

    invalid_plain = _credential_required(
        provider,
        PlatformCredentialRequired(reason="invalid"),
        user_token=True,
        cli_oidc=True,
        shell_api_key_ignored=False,
    )
    assert invalid_plain is not None
    assert "or set MISTRAL_API_KEY" in invalid_plain.message

    rejected_ignored = _credential_required(
        provider,
        PlatformCredentialRequired(reason="rejected"),
        user_token=True,
        cli_oidc=True,
        shell_api_key_ignored=True,
    )
    assert rejected_ignored is not None
    assert "VIBE_AUTH_MECHANISM=api_key" in rejected_ignored.message
    assert "/logout" in rejected_ignored.message

    unreadable_ignored = MissingAPIKeyError(
        "MISTRAL_API_KEY",
        "mistral",
        oidc_unreadable="locked",
        shell_api_key_ignored=True,
    )
    assert "VIBE_AUTH_MECHANISM=api_key" in str(unreadable_ignored)
    assert "/logout" in str(unreadable_ignored)
    assert "export MISTRAL_API_KEY" not in str(unreadable_ignored)

    config_err_ignored = MissingAPIKeyError(
        "MISTRAL_API_KEY",
        "mistral",
        oidc_config_error="bad issuer",
        shell_api_key_ignored=True,
    )
    assert "VIBE_AUTH_MECHANISM=api_key" in str(config_err_ignored)
    assert "/logout" in str(config_err_ignored)
    assert "export MISTRAL_API_KEY" not in str(config_err_ignored)


async def _initialize_cli_on_a_cold_legacy_keyring(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    *,
    keyring_delay_s: float = 0.5,
) -> tuple[InitializeResponse, float]:
    """A legacy setup (no mechanism chosen yet) with a ``MISTRAL_API_KEY`` and
    a CLI sign-in, both only in a keyring that takes ``keyring_delay_s`` and
    that nothing has read yet; a CLI connection initialized on the loop the
    reads are kept off.
    What it answered, and how long it took.
    """
    import asyncio
    import os

    from tests.stubs.slow_keyring import SlowKeyring
    from tests.stubs.slow_oidc_keyring import SlowOidcKeyring
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.utils.api_keys import process_keyring_reads

    for name in list(os.environ):
        if name.startswith("VIBE_CLI_OIDC_"):
            monkeypatch.delenv(name)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    config = OidcConfig.from_env()
    signed_in = OidcTokens(
        issuer=config.issuer,
        client_id=config.client_id,
        audience=config.audience,
        subject="subject-1",
        access_token=SecretStr("access-secret"),
        refresh_token=SecretStr("refresh-secret"),
        id_token=SecretStr("id-secret"),
        expires_at=time.time() + 3600,
        id_token_expires_at=time.time() + 3600,
    )
    SlowOidcKeyring(signed_in, delay_s=keyring_delay_s).install(monkeypatch)
    SlowKeyring("MISTRAL_API_KEY", "sk-legacy", delay_s=keyring_delay_s).install(
        monkeypatch
    )
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        with process_keyring_reads().off_loop(on_read=lambda: None):
            started = time.monotonic()
            initialized = await client.initialize(_client("cli"), ClientCapabilities())
            took = time.monotonic() - started
            # No read left running into the next test.
            assert await asyncio.to_thread(process_keyring_reads().wait_for_reads, 5)
    finally:
        await client.close()
    return initialized, took


@pytest.mark.asyncio
async def test_a_cli_connection_on_a_cold_keyring_binds_what_the_keyring_holds(
    monkeypatch, process_services: ProcessServices
):
    """*Prepare*: A legacy setup (no mechanism chosen yet) with a
        ``MISTRAL_API_KEY`` and a CLI sign-in, both only in a keyring that
        takes 0.5 s and that nothing has read yet.
    *Do*: Initialize a CLI connection on the loop the reads are kept off.
    *Assert*: It binds OIDC, as the stored sign-in decides: the connection
        keeps it for its lifetime, so it never binds the API key the loop's
        cold answer would guess.
    """
    # Do
    initialized, _took = await _initialize_cli_on_a_cold_legacy_keyring(
        monkeypatch, process_services
    )

    # Assert
    assert initialized.cli_auth_mechanism == "oidc"


@pytest.mark.asyncio
async def test_a_cli_connection_waits_for_the_keyring_no_longer_than_its_cap(
    monkeypatch, process_services: ProcessServices
):
    """*Prepare*: The same cold legacy keyring, at 2 s per read, and the wait
        for it capped at 0.05 s, as 15 s keeps it under the CLI's 30 s
        deadline for a shared server.
    *Do*: Initialize a CLI connection.
    *Assert*: ``initialize`` answers once the cap ran out, before the keyring.
    """
    # Prepare
    monkeypatch.setattr(_credential_selection, "CLI_MECHANISM_WAIT_SECONDS", 0.05)

    # Do
    _initialized, took = await _initialize_cli_on_a_cold_legacy_keyring(
        monkeypatch, process_services, keyring_delay_s=2.0
    )

    # Assert
    assert took < 1.0


def test_vscode_entrypoint_selects_extension_provider_without_env_gate(monkeypatch):
    """First-class ``entrypoint="vscode"`` selects ``ExtensionCredentialProvider``
    without requiring ``VIBE_EXTENSION_KEY_FALLBACK``, falls back to API-key
    provider when OIDC is disabled or for non-Mistral providers, and never
    affects Electron Desktop (``entrypoint="desktop"`` without the env gate).
    """
    monkeypatch.delenv("VIBE_EXTENSION_KEY_FALLBACK", raising=False)
    assert isinstance(_select("vscode"), ExtensionCredentialProvider)
    assert isinstance(
        _select("vscode", env_var="GATEWAY_API_KEY"), ApiKeyPlatformCredentialProvider
    )
    assert isinstance(_select("desktop"), DesktopCredentialUnavailable)

    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    assert isinstance(_select("vscode"), ApiKeyPlatformCredentialProvider)
    assert isinstance(_select("desktop"), DesktopCredentialUnavailable)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entrypoint", "fallback_env"), [("vscode", None), ("desktop", "true")]
)
async def test_extension_prefers_oidc_first_after_explicit_migration_on_public_saas(
    monkeypatch, entrypoint: AgentEntrypoint, fallback_env: str | None
):
    """After explicit OIDC migration on public Mistral SaaS, a leftover shell
    or unremovable API key cannot hijack a VS Code connection back to API-key
    mode — both with valid OIDC tokens and when OIDC requires re-auth.
    """
    if fallback_env is None:
        monkeypatch.delenv("VIBE_EXTENSION_KEY_FALLBACK", raising=False)
    else:
        monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", fallback_env)
    monkeypatch.delenv(AUTH_MECHANISM_ENV_VAR, raising=False)
    monkeypatch.delenv("VIBE_CUSTOM_CONSOLE_URL", raising=False)

    _signed_in_cli(monkeypatch)
    monkeypatch.setenv("MISTRAL_API_KEY", "leftover-shell-key")

    provider = _select(entrypoint)
    assert isinstance(provider, ExtensionCredentialProvider)
    assert provider.prefers_oidc_for("https://api.mistral.ai/v1")

    resolved = await provider.resolve(
        PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")
    )
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.kind == "oidc_id_token"
    assert resolved.headers["Authorization"] == "Bearer cli-id-token"
    principal = provider.cached_principal()
    assert principal is not None and principal.startswith("oidc:v1:")
    telemetry = provider.auth_telemetry()
    assert telemetry is not None
    assert telemetry.auth_mechanism == "oidc"
    assert telemetry.auth_mechanism_source == "explicit"
    assert telemetry.credential_source == "cli_oidc"

    # Explicit VIBE_AUTH_MECHANISM=api_key override restores API-key precedence
    # for connections initialized under that override, without flipping an
    # already-bound provider.
    monkeypatch.setenv(AUTH_MECHANISM_ENV_VAR, "api_key")
    assert provider.prefers_oidc_for("https://api.mistral.ai/v1")
    overridden_provider = _select(entrypoint)
    assert isinstance(overridden_provider, ExtensionCredentialProvider)
    assert not overridden_provider.prefers_oidc_for("https://api.mistral.ai/v1")
    overridden = await overridden_provider.resolve(
        PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")
    )
    assert isinstance(overridden, PlatformCredentialSnapshot)
    assert overridden.kind == "api_key"
    assert overridden.headers == {"Authorization": "Bearer leftover-shell-key"}

    # Custom/on-prem/MAIS console URL keeps API-key precedence even with
    # explicit OIDC persisted and no env override — and target-aware identity
    # and telemetry report the API key (matching resolve), never the OIDC user.
    monkeypatch.delenv(AUTH_MECHANISM_ENV_VAR, raising=False)
    assert not provider.prefers_oidc_for("https://api.corp.internal/v1")
    custom = await provider.resolve(
        PlatformCredentialTarget(base_url="https://api.corp.internal/v1")
    )
    assert isinstance(custom, PlatformCredentialSnapshot)
    assert custom.kind == "api_key"
    assert custom.headers == {"Authorization": "Bearer leftover-shell-key"}
    from vibe.core.platform_auth import auth_telemetry_for, cached_principal_for
    from vibe.setup.auth.whoami import credential_principal

    saas_principal = cached_principal_for(provider, "https://api.mistral.ai/v1")
    custom_principal = cached_principal_for(provider, "https://api.corp.internal/v1")
    assert saas_principal is not None and saas_principal.startswith("oidc:v1:")
    assert custom_principal == custom.principal
    assert (
        await credential_principal(provider, "https://api.corp.internal/v1")
        == custom.principal
    )
    saas_telemetry = auth_telemetry_for(provider, "https://api.mistral.ai/v1")
    custom_telemetry = auth_telemetry_for(provider, "https://api.corp.internal/v1")
    assert saas_telemetry is not None and saas_telemetry.auth_mechanism == "oidc"
    assert custom_telemetry is not None and custom_telemetry.auth_mechanism == "api_key"

    # Admin-pinned custom console keeps API-key precedence.
    monkeypatch.setenv("VIBE_CUSTOM_CONSOLE_URL", "https://console.corp.internal")
    assert not provider.prefers_oidc_for("https://api.mistral.ai/v1")
    pinned = await provider.resolve(
        PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")
    )
    assert isinstance(pinned, PlatformCredentialSnapshot)
    assert pinned.kind == "api_key"
    assert pinned.headers == {"Authorization": "Bearer leftover-shell-key"}


@pytest.mark.asyncio
async def test_extension_explicit_oidc_does_not_fall_back_to_leftover_key_when_oidc_missing(
    monkeypatch,
):
    """Once migrated (explicit persisted OIDC on public SaaS), missing/expired
    OIDC tokens return ``reauthentication_required`` instead of silently falling
    back to a leftover shell or unremovable API key.
    """
    monkeypatch.delenv("VIBE_EXTENSION_KEY_FALLBACK", raising=False)
    monkeypatch.delenv(AUTH_MECHANISM_ENV_VAR, raising=False)
    monkeypatch.delenv("VIBE_CUSTOM_CONSOLE_URL", raising=False)
    write_persisted_auth_mechanism(
        AuthMechanism.OIDC, source=AuthMechanismSource.EXPLICIT
    )
    monkeypatch.setenv("MISTRAL_API_KEY", "leftover-shell-key")
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")

    provider = _select("vscode")
    assert isinstance(provider, ExtensionCredentialProvider)
    resolved = await provider.resolve(
        PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")
    )
    assert resolved == PlatformCredentialRequired(reason="reauthentication_required")


def test_connection_credential_selection_rebinds_and_caches_for_vscode(monkeypatch):
    """A ``vscode`` connection caches its ``ExtensionCredentialProvider``,
    exposes its OIDC principals, and resets its cached provider on
    ``select_mechanism`` while Electron Desktop still ignores it.
    """
    monkeypatch.delenv("VIBE_EXTENSION_KEY_FALLBACK", raising=False)
    _signed_in_cli(monkeypatch)
    selection = ConnectionCredentialSelection(
        client=_client("vscode"), connection=None, tenants=OidcTenantResolver()
    )
    first = selection("MISTRAL_API_KEY")
    second = selection("MISTRAL_API_KEY")
    assert isinstance(first, ExtensionCredentialProvider)
    assert second is first
    assert selection.known_cli_oidc_principals()

    assert selection.select_mechanism(AuthMechanism.OIDC) is AuthMechanism.OIDC
    third = selection("MISTRAL_API_KEY")
    assert isinstance(third, ExtensionCredentialProvider)
    assert third is not first

    # Rebinding on logout also drops the cached ExtensionCredentialProvider.
    assert selection.rebind_cli_mechanism() is None
    fourth = selection("MISTRAL_API_KEY")
    assert isinstance(fourth, ExtensionCredentialProvider)
    assert fourth is not third

    # Explicit environ={} never inherits ambient VIBE_EXTENSION_KEY_FALLBACK.
    monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", "true")
    from vibe.app_server._credential_selection import is_vscode_extension_connection

    assert not is_vscode_extension_connection(_client("desktop"), environ={})
    assert is_vscode_extension_connection(
        _client("desktop"), environ={"VIBE_EXTENSION_KEY_FALLBACK": "true"}
    )
    monkeypatch.delenv("VIBE_EXTENSION_KEY_FALLBACK", raising=False)

    # Electron Desktop remains completely unaffected.
    desktop = ConnectionCredentialSelection(
        client=_client("desktop"), connection=None, tenants=OidcTenantResolver()
    )
    assert desktop.select_mechanism(AuthMechanism.OIDC) is None
    assert isinstance(desktop("MISTRAL_API_KEY"), DesktopCredentialUnavailable)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entrypoint", "fallback_env"), [("vscode", None), ("desktop", "true")]
)
async def test_extension_oidc_precedence_is_bound_at_init_and_rebinds_only_explicitly(
    monkeypatch, entrypoint: AgentEntrypoint, fallback_env: str | None
):
    """VS Code extension OIDC-first precedence is bound once at connection /
    provider construction:
    1. A connection initialized on API-key precedence (no explicit OIDC) is not
       flipped mid-session when another process writes explicit ``oidc`` to
       ``auth_mechanism.json`` — even before its first provider lookup.
    2. Conversely, a connection initialized on explicit OIDC is not flipped
       mid-session when another process writes ``api_key`` to
       ``auth_mechanism.json``.
    3. Explicit ``select_mechanism(OIDC)``, ``select_mechanism(API_KEY)``, and
       ``rebind_cli_mechanism(...)`` on the connection rebind immediately.
    """
    from vibe.setup.auth._auth_mechanism import ResolvedAuthMechanism

    if fallback_env is None:
        monkeypatch.delenv("VIBE_EXTENSION_KEY_FALLBACK", raising=False)
    else:
        monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", fallback_env)
    monkeypatch.delenv(AUTH_MECHANISM_ENV_VAR, raising=False)
    monkeypatch.delenv("VIBE_CUSTOM_CONSOLE_URL", raising=False)

    _signed_in_cli(monkeypatch)
    monkeypatch.setenv("MISTRAL_API_KEY", "vscode-api-key")
    target = PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")

    # 1. Initialized on API-key precedence (inferred / non-explicit OIDC or API key).
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    api_key_selection = ConnectionCredentialSelection(
        client=_client(entrypoint), connection=None, tenants=OidcTenantResolver()
    )
    # Another CLI process signs into OIDC and persists explicit "oidc" before
    # the open VS Code connection even resolves its first credential.
    write_persisted_auth_mechanism(
        AuthMechanism.OIDC, source=AuthMechanismSource.EXPLICIT
    )
    api_key_provider = api_key_selection("MISTRAL_API_KEY")
    assert isinstance(api_key_provider, ExtensionCredentialProvider)
    assert not api_key_provider.prefers_oidc_for(target.base_url)
    resolved_key = await api_key_provider.resolve(target)
    assert isinstance(resolved_key, PlatformCredentialSnapshot)
    assert resolved_key.kind == "api_key"
    assert resolved_key.headers == {"Authorization": "Bearer vscode-api-key"}
    api_key_telemetry = api_key_provider.auth_telemetry()
    assert api_key_telemetry is not None
    assert api_key_telemetry.auth_mechanism == "api_key"

    # 2. Initialized on explicit OIDC; another process writes "api_key".
    oidc_selection = ConnectionCredentialSelection(
        client=_client(entrypoint), connection=None, tenants=OidcTenantResolver()
    )
    oidc_provider = oidc_selection("MISTRAL_API_KEY")
    assert isinstance(oidc_provider, ExtensionCredentialProvider)
    assert oidc_provider.prefers_oidc_for(target.base_url)

    write_persisted_auth_mechanism(
        AuthMechanism.API_KEY, source=AuthMechanismSource.EXPLICIT
    )
    assert oidc_provider.prefers_oidc_for(target.base_url)
    resolved_oidc = await oidc_provider.resolve(target)
    assert isinstance(resolved_oidc, PlatformCredentialSnapshot)
    assert resolved_oidc.kind == "oidc_id_token"
    assert resolved_oidc.headers["Authorization"] == "Bearer cli-id-token"
    oidc_telemetry = oidc_provider.auth_telemetry()
    assert oidc_telemetry is not None
    assert oidc_telemetry.auth_mechanism == "oidc"

    # 3a. Explicit select_mechanism(OIDC) on the API-key connection rebinds
    # immediately — even while auth_mechanism.json holds "api_key".
    assert api_key_selection.select_mechanism(AuthMechanism.OIDC) is AuthMechanism.OIDC
    rebound_oidc = api_key_selection("MISTRAL_API_KEY")
    assert isinstance(rebound_oidc, ExtensionCredentialProvider)
    assert rebound_oidc is not api_key_provider
    assert rebound_oidc.prefers_oidc_for(target.base_url)
    resolved_after_oidc = await rebound_oidc.resolve(target)
    assert isinstance(resolved_after_oidc, PlatformCredentialSnapshot)
    assert resolved_after_oidc.kind == "oidc_id_token"

    # 3b. Explicit select_mechanism(API_KEY) on the OIDC connection rebinds
    # immediately — even before auth_mechanism.json is updated on disk.
    write_persisted_auth_mechanism(
        AuthMechanism.OIDC, source=AuthMechanismSource.EXPLICIT
    )
    assert (
        oidc_selection.select_mechanism(AuthMechanism.API_KEY) is AuthMechanism.API_KEY
    )
    rebound_key = oidc_selection("MISTRAL_API_KEY")
    assert isinstance(rebound_key, ExtensionCredentialProvider)
    assert rebound_key is not oidc_provider
    assert not rebound_key.prefers_oidc_for(target.base_url)
    resolved_after_key = await rebound_key.resolve(target)
    assert isinstance(resolved_after_key, PlatformCredentialSnapshot)
    assert resolved_after_key.kind == "api_key"
    assert resolved_after_key.headers == {"Authorization": "Bearer vscode-api-key"}

    # 3c. Explicit rebind_cli_mechanism (e.g., setup/logout post-logout binding)
    # switches an OIDC-preferring connection off OIDC immediately, while
    # rebind_cli_mechanism() with no argument re-reads the current persisted state.
    assert rebound_oidc.prefers_oidc_for(target.base_url)
    assert (
        api_key_selection.rebind_cli_mechanism(
            ResolvedAuthMechanism(
                mechanism=AuthMechanism.OIDC, source=AuthMechanismSource.DEFAULT
            )
        )
        is None
    )
    after_logout = api_key_selection("MISTRAL_API_KEY")
    assert isinstance(after_logout, ExtensionCredentialProvider)
    assert not after_logout.prefers_oidc_for(target.base_url)
    resolved_after_logout = await after_logout.resolve(target)
    assert isinstance(resolved_after_logout, PlatformCredentialSnapshot)
    assert resolved_after_logout.kind == "api_key"

    # With explicit OIDC on disk, rebind_cli_mechanism() without args picks it up.
    assert api_key_selection.rebind_cli_mechanism() is None
    rebound_from_disk = api_key_selection("MISTRAL_API_KEY")
    assert isinstance(rebound_from_disk, ExtensionCredentialProvider)
    assert rebound_from_disk.prefers_oidc_for(target.base_url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_var", "env_value"),
    [
        (AUTH_MECHANISM_ENV_VAR, "api_key"),
        ("VIBE_CUSTOM_CONSOLE_URL", "https://console.corp.internal"),
    ],
)
async def test_extension_refuses_oidc_fallback_under_api_key_override_or_pinned_console(
    monkeypatch: pytest.MonkeyPatch, env_var: str, env_value: str
) -> None:
    """Neither ``VIBE_AUTH_MECHANISM=api_key`` nor ``VIBE_CUSTOM_CONSOLE_URL``
    may fall back to a stored CLI OIDC session across resolve, has_credential,
    telemetry, snapshot, or principal lookups — including via SessionEnvironment.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv(AUTH_MECHANISM_ENV_VAR, raising=False)
    monkeypatch.delenv("VIBE_CUSTOM_CONSOLE_URL", raising=False)
    _signed_in_cli(monkeypatch)
    write_persisted_auth_mechanism(
        AuthMechanism.API_KEY, source=AuthMechanismSource.EXPLICIT
    )

    target = PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")
    with using_session_environment(SessionEnvironment(vars={env_var: env_value})):
        provider = _select("vscode")
        assert isinstance(provider, ExtensionCredentialProvider)
        assert not provider.prefers_oidc_for(target.base_url)
        assert provider.has_credential() is False
        assert provider.auth_telemetry() is None
        assert provider.auth_telemetry_for(target.base_url) is None
        assert provider.cached_principal() is None
        assert provider.cached_principal_for(target.base_url) is None
        snapshot = provider.auth_telemetry_snapshot(target.base_url)
        assert snapshot.telemetry is None
        assert snapshot.selected_credential_presence is False
        assert snapshot.oidc_presence_applicable is False
        resolved = await provider.resolve(target)
        assert resolved == PlatformCredentialRequired(reason="missing")


@pytest.mark.asyncio
async def test_extension_auth_telemetry_snapshot_respects_custom_api_base_when_api_key_preferred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``self._prefer_oidc`` is False (unmigrated or API-key-preferred
    VS Code) and no API key exists, ``auth_telemetry_snapshot`` for a custom
    ``api_base`` must not falsely report stored SaaS OIDC as authenticated.
    """
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv(AUTH_MECHANISM_ENV_VAR, raising=False)
    monkeypatch.delenv("VIBE_CUSTOM_CONSOLE_URL", raising=False)
    _signed_in_cli(monkeypatch)
    write_persisted_auth_mechanism(
        AuthMechanism.API_KEY, source=AuthMechanismSource.EXPLICIT
    )

    provider = _select("vscode")
    assert isinstance(provider, ExtensionCredentialProvider)
    custom_url = "https://api.corp.internal/v1"
    snapshot = provider.auth_telemetry_snapshot(custom_url)
    assert snapshot.telemetry is None
    assert snapshot.selected_credential_presence is False
    assert snapshot.oidc_presence_applicable is False
    assert provider.auth_telemetry_for(custom_url) is None
    assert provider.cached_principal_for(custom_url) is None
    resolved = await provider.resolve(PlatformCredentialTarget(base_url=custom_url))
    assert resolved == PlatformCredentialRequired(reason="missing")


@pytest.mark.asyncio
async def test_extension_invalid_oidc_config_disables_fallback_even_without_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid ``VIBE_CLI_OIDC_*`` override disables OIDC fallback even for
    ``base_url=None`` (consistent with explicit targets).
    """
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv(AUTH_MECHANISM_ENV_VAR, raising=False)
    monkeypatch.delenv("VIBE_CUSTOM_CONSOLE_URL", raising=False)
    _signed_in_cli(monkeypatch)
    write_persisted_auth_mechanism(
        AuthMechanism.API_KEY, source=AuthMechanismSource.EXPLICIT
    )

    provider = _select("vscode")
    assert isinstance(provider, ExtensionCredentialProvider)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "http://insecure.example")
    snapshot_none = provider.auth_telemetry_snapshot(None)
    assert snapshot_none.telemetry is None
    assert snapshot_none.oidc_presence_applicable is False
    assert provider.has_credential() is False
