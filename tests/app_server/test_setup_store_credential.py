"""Session-less ``setup/store-credential`` wire tests."""

from __future__ import annotations

import os
from pathlib import Path
import stat
from typing import Any

from dotenv import dotenv_values
import keyring
from keyring.errors import KeyringError
import pytest
import tomli_w

from tests.app_server._helpers import setup_client
from tests.conftest import get_base_config
from vibe.app_server._model import validate_wire
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolErrorCode,
    SetupStoreCredentialParams,
    SetupStoreCredentialResponse,
    SetupSubmitChoicesParams,
)
from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.setup.auth import api_key_persistence
from vibe.utils.api_keys import held_process_api_key, resolve_api_key
from vibe.utils.keyring import clear_api_key_keyring_cache


async def _store(
    client: AppServerClient,
    *,
    provider: str = "mistral",
    api_key: str = "new-key",
    custom_domain: bool = False,
) -> SetupStoreCredentialResponse:
    return validate_wire(
        SetupStoreCredentialResponse,
        await client.request(
            "setup/store-credential",
            SetupStoreCredentialParams(
                provider=provider, api_key=api_key, custom_domain=custom_domain
            ),
        ),
    )


def _write_custom_provider_config(config_file: Path, *, api_key_env_var: str) -> None:
    base = get_base_config()
    base["providers"].append({
        "name": "custom",
        "api_base": "https://custom.example/v1",
        "api_key_env_var": api_key_env_var,
    })
    base["models"].append({
        "name": "custom-model",
        "provider": "custom",
        "alias": "custom-model",
    })
    base["active_model"] = "custom-model"
    config_file.write_text(tomli_w.dumps(base), encoding="utf-8")


@pytest.mark.asyncio
async def test_store_credential_completed_writes_keyring_never_the_process_env(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.setenv("MISTRAL_API_KEY", "placeholder")
    written: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        keyring, "set_password", lambda s, u, p: written.append((s, u, p))
    )
    clear_api_key_keyring_cache()
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _store(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "completed"
    assert response.detail is None
    assert os.environ["MISTRAL_API_KEY"] == "placeholder"
    assert written == [("ai.mistral.vibe", "MISTRAL_API_KEY", "new-key")]
    # The keyring write succeeded, so no plaintext .env fallback is created.
    assert not GLOBAL_ENV_FILE.path.exists()


@pytest.mark.asyncio
async def test_store_credential_env_var_error_for_invalid_env_var_name(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, process_services: ProcessServices
) -> None:
    _write_custom_provider_config(
        config_dir / "config.toml", api_key_env_var="BAD=NAME"
    )
    monkeypatch.setenv("MISTRAL_API_KEY", "placeholder")

    def _fail(service: str, username: str, password: str) -> None:
        raise AssertionError("keyring must not be used on env_var_error")

    monkeypatch.setattr(keyring, "set_password", _fail)
    clear_api_key_keyring_cache()
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _store(client, provider="custom")
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "env_var_error"
    assert response.detail == "BAD=NAME"
    assert not GLOBAL_ENV_FILE.path.exists()


@pytest.mark.asyncio
async def test_store_credential_empty_env_var_falls_back_to_mistral_var(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, process_services: ProcessServices
) -> None:
    # Python parity (resolve_api_key_provider): the default Mistral env var.
    _write_custom_provider_config(config_dir / "config.toml", api_key_env_var="")
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.setenv("MISTRAL_API_KEY", "placeholder")
    written: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        keyring, "set_password", lambda s, u, p: written.append((s, u, p))
    )
    clear_api_key_keyring_cache()
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _store(client, provider="custom")
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "completed"
    assert written == [("ai.mistral.vibe", "MISTRAL_API_KEY", "new-key")]


@pytest.mark.asyncio
async def test_store_credential_save_error_when_keyring_and_env_file_both_fail(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.setenv("MISTRAL_API_KEY", "placeholder")

    def _unavailable(service: str, username: str, password: str) -> None:
        raise KeyringError("no keyring")

    monkeypatch.setattr(keyring, "set_password", _unavailable)
    clear_api_key_keyring_cache()
    # A directory where the .env file belongs makes the write fail itself.
    GLOBAL_ENV_FILE.path.mkdir(parents=True, exist_ok=True)
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _store(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "save_error"
    assert response.detail is not None
    # The server holds the key in memory for its lifetime, never in its
    # environment, and ranks it after the key the parent environment exports.
    assert os.environ["MISTRAL_API_KEY"] == "placeholder"
    assert held_process_api_key("MISTRAL_API_KEY") == "new-key"
    assert resolve_api_key("MISTRAL_API_KEY", allow_oidc=False) == "placeholder"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
async def test_store_credential_env_file_fallback_is_owner_only(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.setenv("MISTRAL_API_KEY", "placeholder")

    def _unavailable(service: str, username: str, password: str) -> None:
        raise KeyringError("no keyring")

    monkeypatch.setattr(keyring, "set_password", _unavailable)
    clear_api_key_keyring_cache()
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _store(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "completed"
    assert stat.S_IMODE(os.lstat(GLOBAL_ENV_FILE.path).st_mode) == 0o600
    assert dotenv_values(GLOBAL_ENV_FILE.path)["MISTRAL_API_KEY"] == "new-key"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
async def test_store_credential_tightens_existing_env_file_to_owner_only(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "placeholder")

    def _unavailable(service: str, username: str, password: str) -> None:
        raise KeyringError("no keyring")

    monkeypatch.setattr(keyring, "set_password", _unavailable)
    clear_api_key_keyring_cache()
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    GLOBAL_ENV_FILE.path.write_text("MISTRAL_API_KEY=stale\n", encoding="utf-8")
    os.chmod(GLOBAL_ENV_FILE.path, 0o644)
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _store(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "completed"
    assert stat.S_IMODE(os.lstat(GLOBAL_ENV_FILE.path).st_mode) == 0o600
    assert dotenv_values(GLOBAL_ENV_FILE.path)["MISTRAL_API_KEY"] == "new-key"


@pytest.mark.asyncio
async def test_store_credential_unknown_provider_is_rejected_as_invalid_params(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "placeholder")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await _store(client, provider="unknown-provider")
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS


class _FakeTelemetry:
    def __init__(self, *, launch_context: Any = None, **_kwargs: Any) -> None:
        self.launch_context = launch_context
        self.sent = False
        self.custom_domain: bool | None = None

    def send_onboarding_api_key_added(self, *, custom_domain: bool = False) -> None:
        self.sent = True
        self.custom_domain = custom_domain


def _capture_telemetry(monkeypatch: pytest.MonkeyPatch) -> list[_FakeTelemetry]:
    captured: list[_FakeTelemetry] = []

    def _factory(**kwargs: Any) -> _FakeTelemetry:
        captured.append(client := _FakeTelemetry(**kwargs))
        return client

    monkeypatch.setattr(api_key_persistence, "TelemetryClient", _factory)
    monkeypatch.setattr(keyring, "set_password", lambda *args: None)
    return captured


@pytest.mark.asyncio
async def test_store_credential_emits_onboarding_telemetry_once(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Python timing: fired at store time, with the wizard's custom-domain
    flag and the launch context built from the handshake.
    """
    captured = _capture_telemetry(monkeypatch)
    monkeypatch.setenv("VIBE_ENABLE_TELEMETRY", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "placeholder")
    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        response = await _store(client, custom_domain=True)
        # submit-choices never emits: only the credential store does.
        await client.request("setup/submit-choices", SetupSubmitChoicesParams())
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "completed"
    assert len(captured) == 1
    assert captured[0].sent is True
    assert captured[0].custom_domain is True
    assert captured[0].launch_context is not None
    assert captured[0].launch_context.agent_entrypoint == "cli"
    assert captured[0].launch_context.client_name == "setup-test"


@pytest.mark.asyncio
async def test_store_credential_persists_api_key_mechanism_only_for_mistral_provider(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, process_services: ProcessServices
) -> None:
    """Storing a third-party provider key does not overwrite the persisted
    Mistral auth mechanism; storing a Mistral key persists ``api_key``.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    _write_custom_provider_config(
        config_dir / "config.toml", api_key_env_var="CUSTOM_API_KEY"
    )
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
    clear_api_key_keyring_cache()
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        custom_resp = await _store(client, provider="custom", api_key="custom-key")
        assert custom_resp.outcome == "completed"
        assert custom_resp.cli_auth_mechanism is None
        # Third-party key storage leaves Mistral's persisted mechanism intact.
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC

        # Explicit Mistral key setup switches the persisted mechanism to api_key.
        mistral_resp = await _store(client, provider="mistral", api_key="mistral-key")
        assert mistral_resp.outcome == "completed"
        assert mistral_resp.cli_auth_mechanism == "api_key"
        assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_store_credential_custom_mistral_gateway_env_var_keeps_oidc_mechanism(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, process_services: ProcessServices
) -> None:
    """A Mistral-backend gateway using a custom env var (not MISTRAL_API_KEY)
    must not overwrite the persisted first-party CLI OIDC mechanism.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    base = get_base_config()
    base["providers"].append({
        "name": "mistral-gateway",
        "api_base": "https://gateway.example/v1",
        "api_key_env_var": "GATEWAY_API_KEY",
        "backend": "mistral",
    })
    (config_dir / "config.toml").write_text(tomli_w.dumps(base), encoding="utf-8")
    monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
    clear_api_key_keyring_cache()
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        resp = await _store(client, provider="mistral-gateway", api_key="gw-key")
        assert resp.outcome == "completed"
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_store_credential_save_error_does_not_rebind_oidc_connection(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """When ``persist_api_key`` fails with ``save_error`` (neither keyring nor
    ``.env`` writable), the connection must NOT be rebound from OIDC to API-key.
    """
    from vibe.app_server._connection_protocol import ClientCapabilities, ClientInfo
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server.transport import memory_transport_pair
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    def _unavailable(service: str, username: str, password: str) -> None:
        raise KeyringError("no keyring")

    monkeypatch.setattr(keyring, "set_password", _unavailable)
    clear_api_key_keyring_cache()
    # A directory where .env belongs causes the .env fallback write to fail.
    GLOBAL_ENV_FILE.path.mkdir(parents=True, exist_ok=True)

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(
        ClientInfo(name="setup-test", version="1", entrypoint="cli"),
        ClientCapabilities(),
    )
    await client.notify("initialized")
    try:
        assert isinstance(
            server._server.platform_credentials("MISTRAL_API_KEY"),
            CliOidcPlatformCredentialProvider,
        )
        response = await _store(client, provider="mistral", api_key="unsaved-key")
        assert response.outcome == "save_error"
        assert isinstance(
            server._server.platform_credentials("MISTRAL_API_KEY"),
            CliOidcPlatformCredentialProvider,
        )
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_store_credential_cancels_in_flight_oidc_only_when_mistral_api_key_succeeds(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, process_services: ProcessServices
) -> None:
    """In-flight OIDC sign-in is left alone when ``setup/store-credential``
    stores a third-party key, fails with ``save_error``, or is rejected; it is
    cancelled only when a Mistral API-key write actually succeeds.
    """
    from unittest.mock import AsyncMock

    from vibe.app_server._connection_protocol import ClientCapabilities, ClientInfo
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server.transport import memory_transport_pair
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    _write_custom_provider_config(
        config_dir / "config.toml", api_key_env_var="CUSTOM_API_KEY"
    )
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
    clear_api_key_keyring_cache()
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    cancel_mock = AsyncMock()
    monkeypatch.setattr(server._server._setup_oidc, "cancel_in_flight", cancel_mock)

    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(
        ClientInfo(name="setup-test", version="1", entrypoint="cli"),
        ClientCapabilities(),
    )
    await client.notify("initialized")
    try:
        # 1. Third-party provider store must NOT cancel in-flight OIDC.
        custom_resp = await _store(client, provider="custom", api_key="custom-key")
        assert custom_resp.outcome == "completed"
        cancel_mock.assert_not_awaited()

        # 2. Rejected Mistral write (while OIDC is active) must NOT cancel in-flight OIDC.
        with pytest.raises(AppServerResponseError) as exc_info:
            await _store(client, provider="mistral", api_key="rejected-key")
        assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
        cancel_mock.assert_not_awaited()

        # 3. Failed Mistral write (save_error) must NOT cancel in-flight OIDC.
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        monkeypatch.setattr(
            keyring,
            "set_password",
            lambda s, u, p: (_ for _ in ()).throw(KeyringError("no keyring")),
        )
        GLOBAL_ENV_FILE.path.mkdir(parents=True, exist_ok=True)
        save_err_resp = await _store(client, provider="mistral", api_key="unsaved-key")
        assert save_err_resp.outcome == "save_error"
        cancel_mock.assert_not_awaited()

        # 4. Successful Mistral API-key write DOES cancel in-flight OIDC and
        # keeps API_KEY persisted even if the cancelled attempt had just written OIDC.
        async def _simulate_late_oidc_write() -> None:
            write_persisted_auth_mechanism(AuthMechanism.OIDC)

        cancel_mock.side_effect = _simulate_late_oidc_write
        monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
        clear_api_key_keyring_cache()
        ok_resp = await _store(client, provider="mistral", api_key="good-key")
        assert ok_resp.outcome == "completed"
        cancel_mock.assert_awaited_once()
        assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_store_credential_omits_cli_auth_mechanism_for_desktop_connection(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Desktop connections do not rebind a CLI auth mechanism, so
    ``setup/store-credential`` omits ``cliAuthMechanism`` on the wire.
    """
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
    clear_api_key_keyring_cache()
    client, client_transport, server_transport = await setup_client(
        entrypoint="desktop", process_services=process_services
    )
    try:
        raw = await client.request(
            "setup/store-credential",
            SetupStoreCredentialParams(
                provider="mistral", api_key="desktop-key", custom_domain=False
            ),
        )
        assert raw["outcome"] == "completed"
        assert "cliAuthMechanism" not in raw
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_store_credential_rejects_mistral_key_when_persisted_oidc_overridden_by_shell_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """With ``VIBE_CLI_OIDC_ENABLED=true`` and persisted ``oidc``, an exported
    shell ``MISTRAL_API_KEY`` must not let ``setup/store-credential`` store a
    Mistral API key or overwrite ``auth_mechanism.json`` to ``api_key``.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-key")
    written: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        keyring, "set_password", lambda s, u, p: written.append((s, u, p))
    )
    clear_api_key_keyring_cache()

    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await _store(client, provider="mistral", api_key="new-key")
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert written == []
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC


@pytest.mark.asyncio
async def test_store_credential_rejects_mistral_key_on_fresh_flag_on_with_shell_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """On a fresh install (no ``auth_mechanism.json``) with
    ``VIBE_CLI_OIDC_ENABLED=true``, an exported shell ``MISTRAL_API_KEY`` must
    not let ``setup/store-credential`` store a Mistral API key or write
    ``auth_mechanism.json = api_key``.
    """
    from vibe.setup.auth._auth_mechanism import read_persisted_auth_mechanism

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-key")
    written: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        keyring, "set_password", lambda s, u, p: written.append((s, u, p))
    )
    clear_api_key_keyring_cache()

    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await _store(client, provider="mistral", api_key="new-key")
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert written == []
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
async def test_store_credential_allows_custom_domain_and_pinned_console_under_oidc(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """With OIDC enabled, custom/on-prem consoles (explicit
    ``custom_domain=True`` or ``VIBE_CUSTOM_CONSOLE_URL``) can still store a
    Mistral API key and bind the connection to ``api_key``.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
    )

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    written: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        keyring, "set_password", lambda s, u, p: written.append((s, u, p))
    )
    clear_api_key_keyring_cache()

    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        resp = await _store(
            client, provider="mistral", api_key="onprem-key", custom_domain=True
        )
        assert resp.outcome == "completed"
        assert resp.cli_auth_mechanism == "api_key"
        assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
    finally:
        await client_transport.close()
        await server_transport.close()

    assert written == [("ai.mistral.vibe", "MISTRAL_API_KEY", "onprem-key")]


@pytest.mark.asyncio
async def test_store_credential_allows_custom_console_base_url_under_oidc(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, process_services: ProcessServices
) -> None:
    base = get_base_config()
    base["console_base_url"] = "https://console.acme.internal"
    (config_dir / "config.toml").write_text(tomli_w.dumps(base), encoding="utf-8")
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    written: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        keyring, "set_password", lambda s, u, p: written.append((s, u, p))
    )
    clear_api_key_keyring_cache()

    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        resp = await _store(
            client, provider="mistral", api_key="console-key", custom_domain=False
        )
        assert resp.outcome == "completed"
        assert resp.cli_auth_mechanism == "api_key"
    finally:
        await client_transport.close()
        await server_transport.close()

    assert written == [("ai.mistral.vibe", "MISTRAL_API_KEY", "console-key")]


@pytest.mark.asyncio
async def test_store_credential_rejects_desktop_connection_under_oidc(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Desktop connections are subject to the OIDC gate in
    ``setup/store-credential`` so they cannot write into the shared CLI
    keyring / ``os.environ`` ``MISTRAL_API_KEY`` slot while CLI OIDC is active.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    written: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        keyring, "set_password", lambda s, u, p: written.append((s, u, p))
    )
    clear_api_key_keyring_cache()

    client, client_transport, server_transport = await setup_client(
        entrypoint="desktop", process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await _store(
                client, provider="mistral", api_key="desktop-key", custom_domain=False
            )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert written == []
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC


@pytest.mark.asyncio
async def test_platform_credentials_connection_isolated_from_cli_oidc_setup(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """A host-authenticated connection (negotiated ``platformCredentials``)
    keeps ``oidcEnabled`` hidden in ``setup/status`` while still reporting
    ``allowMistralApiKeySetup=False`` to match ``setup/store-credential``'s
    rejection under OIDC even when ``clientInfo.entrypoint`` is not
    ``"desktop"``.
    """
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server.client import AppServerClient
    from vibe.app_server.transport import memory_transport_pair
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    written: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        keyring, "set_password", lambda s, u, p: written.append((s, u, p))
    )
    clear_api_key_keyring_cache()

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        await client.request(
            "initialize",
            {
                "clientInfo": {"name": "host-app", "version": "1", "entrypoint": "cli"},
                "capabilities": {
                    "platformCredentials": {"version": 1, "kind": "oidc_id_token"}
                },
            },
        )
        await client.notify("initialized")
        status_raw = await client.request("setup/status", {})
        assert "oidcEnabled" not in status_raw
        assert status_raw["allowMistralApiKeySetup"] is False
        assert status_raw["provider"]["allowMistralApiKeySetup"] is False

        with pytest.raises(AppServerResponseError) as exc_info:
            await _store(
                client, provider="mistral", api_key="host-key", custom_domain=False
            )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert written == []
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC


@pytest.mark.asyncio
async def test_store_credential_unknown_entrypoint_skips_cli_mechanism_and_oidc_cancel(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """For non-CLI, non-Desktop clients (``entrypoint="unknown"``),
    ``persist_api_key`` and ``select_mechanism``/server hook agree: storing a
    Mistral API key leaves ``auth_mechanism.json`` untouched, omits
    ``cliAuthMechanism``, and does not cancel an in-flight OIDC attempt.
    """
    from unittest.mock import AsyncMock

    from vibe.app_server._connection_protocol import ClientCapabilities, ClientInfo
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server.transport import memory_transport_pair
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    written: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        keyring, "set_password", lambda s, u, p: written.append((s, u, p))
    )
    clear_api_key_keyring_cache()

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    cancel_mock = AsyncMock()
    monkeypatch.setattr(server._server._setup_oidc, "cancel_in_flight", cancel_mock)

    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(
        ClientInfo(name="other-client", version="1", entrypoint="unknown"),
        ClientCapabilities(),
    )
    await client.notify("initialized")
    try:
        resp = await _store(
            client, provider="mistral", api_key="unknown-key", custom_domain=False
        )
        assert resp.outcome == "completed"
        assert resp.cli_auth_mechanism is None
        cancel_mock.assert_not_awaited()
    finally:
        await client.close()

    assert written == [("ai.mistral.vibe", "MISTRAL_API_KEY", "unknown-key")]
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
