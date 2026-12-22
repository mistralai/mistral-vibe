"""Session-less ``setup/logout`` wire tests."""

from __future__ import annotations

import json
import time

from dotenv import dotenv_values, set_key
import httpx
from pydantic import SecretStr
import pytest
import respx

from tests.app_server._helpers import setup_client
from vibe.app_server._model import validate_wire
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ClientInfo,
    PlatformCredentialsCapability,
    ProtocolErrorCode,
    SetupLogoutResponse,
)
from vibe.app_server.transport import memory_transport_pair
from vibe.core.config import load_dotenv_values, vibe_schema
from vibe.core.paths import (
    AUTH_MECHANISM_FILE,
    GLOBAL_ENV_FILE,
    VIBE_HOME,
    WHOAMI_CACHE_FILE,
)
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
from vibe.utils.keyring import clear_api_key_keyring_cache
from vibe.utils.token_store import reset_token_store_state


@pytest.fixture(autouse=True)
def _reset_caches():
    vibe_schema._ENV_VALUE_ORIGINS.clear()
    clear_api_key_keyring_cache()
    clear_oidc_token_cache()
    clear_auth_mechanism_cache()
    reset_token_store_state()
    yield
    vibe_schema._ENV_VALUE_ORIGINS.clear()
    clear_api_key_keyring_cache()
    clear_oidc_token_cache()
    clear_auth_mechanism_cache()
    reset_token_store_state()


@pytest.mark.asyncio
async def test_setup_logout_clears_oidc_tokens_mechanism_and_whoami_cache(
    monkeypatch: pytest.MonkeyPatch,
    respx_mock: respx.MockRouter,
    process_services: ProcessServices,
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.setenv("VIBE_TOKEN_STORE", "file")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.mistral.ai")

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

    store = OidcCredentialStore()
    await store.save(
        OidcTokens(
            issuer="https://issuer.example",
            client_id="vibe-cli",
            audience="https://api.mistral.ai",
            subject="user-1",
            access_token=SecretStr("at"),
            refresh_token=SecretStr("rt"),
            id_token=SecretStr("id"),
            expires_at=time.time() + 3600,
            session_id="s-1",
        )
    )
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    WHOAMI_CACHE_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    WHOAMI_CACHE_FILE.path.write_text(json.dumps({"p": {"format": 3}}))

    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        response = validate_wire(
            SetupLogoutResponse, await client.request("setup/logout", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.signed_out is True
    assert response.cleared_oidc is True
    assert response.cleared_api_key is False
    assert response.env_var_still_set is None
    assert revoke_route.called
    assert await store.reload() is None
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert not WHOAMI_CACHE_FILE.path.exists()


@pytest.mark.asyncio
async def test_setup_logout_clears_dotenv_api_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    # load_dotenv_values sets it and sign-out never writes the environment
    # back: registered so teardown removes it.
    monkeypatch.setenv("MISTRAL_API_KEY", "")
    monkeypatch.delenv("MISTRAL_API_KEY")
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "MISTRAL_API_KEY", "sk-stored")
    load_dotenv_values(env_path=GLOBAL_ENV_FILE.path)
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        response = validate_wire(
            SetupLogoutResponse, await client.request("setup/logout", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.signed_out is True
    assert response.cleared_api_key is True
    assert response.env_var_still_set is None
    assert "MISTRAL_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)
    assert not AUTH_MECHANISM_FILE.path.exists()


@pytest.mark.asyncio
async def test_setup_logout_reports_shell_env_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.setenv("MISTRAL_API_KEY", "sk-shell")

    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        response = validate_wire(
            SetupLogoutResponse, await client.request("setup/logout", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.signed_out is False
    assert response.env_var_still_set == "MISTRAL_API_KEY"


@pytest.mark.asyncio
async def test_setup_logout_refuses_desktop_entrypoint_without_touching_files(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "MISTRAL_API_KEY", "sk-keep")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    WHOAMI_CACHE_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    WHOAMI_CACHE_FILE.path.write_text(json.dumps({"p": {"format": 3}}))

    client, client_transport, server_transport = await setup_client(
        entrypoint="desktop", process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/logout", {})
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_REQUEST
    assert dotenv_values(GLOBAL_ENV_FILE.path).get("MISTRAL_API_KEY") == "sk-keep"
    assert AUTH_MECHANISM_FILE.path.exists()
    assert WHOAMI_CACHE_FILE.path.exists()


@pytest.mark.asyncio
async def test_setup_logout_when_already_signed_out(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")

    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        raw = await client.request("setup/logout", {})
        response = validate_wire(SetupLogoutResponse, raw)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.signed_out is False
    assert response.cleared_oidc is False
    assert response.cleared_api_key is False
    assert response.env_var_still_set is None
    assert "envVarStillSet" not in raw


@pytest.mark.asyncio
async def test_setup_logout_refuses_platform_credentials_connection_without_touching_files(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "MISTRAL_API_KEY", "sk-keep")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(
        ClientInfo(name="broker-test", version="1", entrypoint="cli"),
        ClientCapabilities(
            platform_credentials=PlatformCredentialsCapability(
                version=1, kind="oauth_access_token"
            )
        ),
    )
    await client.notify("initialized")
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/logout", {})
    finally:
        await client.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_REQUEST
    assert dotenv_values(GLOBAL_ENV_FILE.path).get("MISTRAL_API_KEY") == "sk-keep"
    assert AUTH_MECHANISM_FILE.path.exists()


@pytest.mark.asyncio
async def test_setup_logout_succeeds_with_broken_config_and_rebinds_cli_mechanism(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.setenv("VIBE_TOKEN_STORE", "file")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "not-a-valid-url")
    config_path = VIBE_HOME.path / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("active_model = [broken toml\n")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    store = OidcCredentialStore()
    await store.save(
        OidcTokens(
            issuer="https://issuer.example",
            client_id="vibe-cli",
            audience="https://api.mistral.ai",
            subject="user-1",
            access_token=SecretStr("at"),
            refresh_token=SecretStr("rt"),
            id_token=SecretStr("id"),
            expires_at=time.time() + 3600,
            session_id="s-1",
        )
    )

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(ClientInfo(name="cli-test", version="1", entrypoint="cli"))
    await client.notify("initialized")
    try:
        assert server._server._credential_selection is not None
        assert server._server._credential_selection.cli_mechanism is AuthMechanism.OIDC

        response = validate_wire(
            SetupLogoutResponse, await client.request("setup/logout", {})
        )
        assert (
            server._server._credential_selection.cli_mechanism is AuthMechanism.API_KEY
        )
    finally:
        await client.close()

    assert response.signed_out is True
    assert response.cleared_oidc is True
    assert not AUTH_MECHANISM_FILE.path.exists()


_CI_AND_MECHANISM_OVERRIDE_ENV_VARS = (
    "CI",
    "GITHUB_ACTIONS",
    "BUILDKITE",
    "GITLAB_CI",
    "JENKINS_URL",
    "CIRCLECI",
    "TF_BUILD",
    "VIBE_AUTH_MECHANISM",
)


def _clear_ci_and_mechanism_override_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _CI_AND_MECHANISM_OVERRIDE_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.mark.asyncio
async def test_setup_logout_rebinds_cli_mechanism_even_on_partial_sign_out_error(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    import keyring
    from keyring.errors import KeyringError

    _clear_ci_and_mechanism_override_env(monkeypatch)
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)
    monkeypatch.setattr("vibe.utils.token_store.has_keyring_backend", lambda: False)
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_credentials.has_keyring_backend", lambda: False
    )

    def _boom(service: str, username: str) -> None:
        raise KeyringError("locked")

    monkeypatch.setattr(keyring, "delete_password", _boom)
    write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(ClientInfo(name="cli-test", version="1", entrypoint="cli"))
    await client.notify("initialized")
    try:
        assert server._server._credential_selection is not None
        assert server._server._credential_selection.cli_mechanism is AuthMechanism.OIDC

        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/logout", {})
        assert exc_info.value.error.code is ProtocolErrorCode.INTERNAL_ERROR
        assert (
            server._server._credential_selection.cli_mechanism is AuthMechanism.API_KEY
        )
    finally:
        await client.close()

    assert not AUTH_MECHANISM_FILE.path.exists()


@pytest.mark.asyncio
async def test_setup_logout_clears_ignore_shell_api_key_and_restores_shell_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    _clear_ci_and_mechanism_override_env(monkeypatch)
    monkeypatch.setenv("MISTRAL_API_KEY", "sk-shell")
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.setenv("VIBE_TOKEN_STORE", "file")

    write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
    store = OidcCredentialStore()
    await store.save(
        OidcTokens(
            issuer="https://auth.mistral.ai",
            client_id="829da7e7-628f-4795-829a-8cca609c76d4",
            audience="https://api.mistral.ai",
            subject="user-1",
            access_token=SecretStr("at"),
            refresh_token=None,
            id_token=SecretStr("id"),
            expires_at=time.time() + 3600,
            session_id="s-1",
        )
    )

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(ClientInfo(name="cli-test", version="1", entrypoint="cli"))
    await client.notify("initialized")
    try:
        assert server._server._credential_selection is not None
        assert server._server._credential_selection.cli_mechanism is AuthMechanism.OIDC

        response = validate_wire(
            SetupLogoutResponse, await client.request("setup/logout", {})
        )
        assert response.signed_out is True
        assert response.cleared_oidc is True
        assert response.env_var_still_set == "MISTRAL_API_KEY"
        assert (
            server._server._credential_selection.cli_mechanism is AuthMechanism.API_KEY
        )
    finally:
        await client.close()

    assert not AUTH_MECHANISM_FILE.path.exists()
