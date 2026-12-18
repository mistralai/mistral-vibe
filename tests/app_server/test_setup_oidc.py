from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import keyring
import pytest

from tests.app_server._helpers import setup_client
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._model import validate_wire
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._setup_oidc import SetupOidcHandler
from vibe.app_server.protocol import SetupStatusResponse
from vibe.app_server.provider_auth import ProviderCredentialSourceKind
from vibe.setup.auth._oidc_service import OidcService


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["start", "poll", "cancel", "probe", "clear"])
async def test_disabled_oidc_never_constructs_service(monkeypatch, method):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.setattr(OidcService, "from_env", lambda: pytest.fail("OIDC was loaded"))
    with pytest.raises(RequestFailure, match="disabled"):
        await SetupOidcHandler().dispatch(f"setup/oidc-{method}", {})


@pytest.mark.asyncio
async def test_oidc_rpc_projects_only_nonsecret_results(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
async def test_setup_status_omits_allow_mistral_api_key_setup_when_flag_off(
    monkeypatch, process_services: ProcessServices
):
    """When ``VIBE_CLI_OIDC_ENABLED`` is off, ``allowMistralApiKeySetup`` and
    ``oidcFlow`` are omitted on the wire so the default wire shape stays
    backward compatible.
    """
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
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

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-key")

    config = OidcConfig.from_env(require_flag=False)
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
    seen_require_flag: list[bool] = []
    stub_service = SimpleNamespace(clear=AsyncMock())

    def _from_env(*, require_flag: bool = True):
        seen_require_flag.append(require_flag)
        return stub_service

    monkeypatch.setattr(OidcService, "from_env", _from_env)
    await SetupOidcHandler().dispatch("setup/oidc-clear", {})
    assert seen_require_flag == [False]
    stub_service.clear.assert_awaited_once()
    assert read_persisted_auth_mechanism() is None

    # 2. OidcService.clear() with require_flag=True succeeds too.
    class _EmptyStore(OidcCredentialStore):
        async def take_all(self) -> list:
            return []

    real_service = OidcService(OidcClient(config), _EmptyStore(), require_flag=True)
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
async def test_oidc_clear_allowed_for_dormant_oidc_under_api_key_mechanism_with_flag_off(
    monkeypatch, mismatch: dict[str, str]
):
    """Flag-off ``setup/oidc-clear`` and ``OidcService.clear()`` still clear any
    dormant stored OIDC bundle (matching or for other issuer/client/audience
    settings) while ``auth_mechanism.json`` is ``api_key``.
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

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    config = OidcConfig.from_env(require_flag=False)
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

    seen_require_flag: list[bool] = []
    stub_service = SimpleNamespace(clear=AsyncMock())

    def _from_env(*, require_flag: bool = True):
        seen_require_flag.append(require_flag)
        return stub_service

    monkeypatch.setattr(OidcService, "from_env", _from_env)
    await SetupOidcHandler().dispatch("setup/oidc-clear", {})
    assert seen_require_flag == [False]
    stub_service.clear.assert_awaited_once()
    assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY

    real_service = OidcService(
        OidcClient(config), OidcCredentialStore(), require_flag=True
    )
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-key")
    assert effective_cli_auth_mechanism() is AuthMechanism.API_KEY

    seen_require_flag: list[bool] = []

    async def fake_clear() -> None:
        clear_persisted_auth_mechanism()

    service = SimpleNamespace(
        start=AsyncMock(),
        poll=lambda _: None,
        cancel=AsyncMock(),
        probe=AsyncMock(),
        clear=AsyncMock(side_effect=fake_clear),
    )

    def _from_env(*, require_flag: bool = True):
        seen_require_flag.append(require_flag)
        return service

    monkeypatch.setattr(OidcService, "from_env", _from_env)
    handler = SetupOidcHandler()
    await handler.dispatch("setup/oidc-clear", {})
    assert seen_require_flag == [False]
    service.clear.assert_awaited_once()
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
async def test_oidc_service_clear_works_with_flag_off_and_clears_mechanism(monkeypatch):
    """``OidcService.clear()`` removes tokens and ``auth_mechanism.json`` even
    when ``VIBE_CLI_OIDC_ENABLED`` has been turned off.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")

    class _EmptyStore(OidcCredentialStore):
        async def take_all(self) -> list:
            return []

    service = OidcService(
        OidcClient(OidcConfig.from_env(require_flag=False)),
        _EmptyStore(),
        require_flag=True,
    )
    await service.clear()
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
async def test_oidc_service_clear_works_with_flag_off_and_explicit_shell_api_key(
    monkeypatch,
):
    """Flag-off ``OidcService.clear()`` still clears persisted OIDC even when
    an explicit shell/editor ``MISTRAL_API_KEY`` overrides the effective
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-key")
    assert effective_cli_auth_mechanism() is AuthMechanism.API_KEY

    class _EmptyStore(OidcCredentialStore):
        async def take_all(self) -> list:
            return []

    service = OidcService(
        OidcClient(OidcConfig.from_env(require_flag=False)),
        _EmptyStore(),
        require_flag=True,
    )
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")

    class _EmptyStore(OidcCredentialStore):
        async def take_all(self) -> list:
            return []

    service = OidcService(
        OidcClient(OidcConfig.from_env(require_flag=False)),
        _EmptyStore(),
        require_flag=True,
    )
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

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")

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

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")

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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
async def test_staging_eu_regional_host_enables_oidc_under_staging_issuer(
    monkeypatch: pytest.MonkeyPatch, config_dir, process_services: ProcessServices
) -> None:
    import tomli_w

    from tests.conftest import get_base_config

    base = get_base_config()
    for provider in base["providers"]:
        if provider["name"] == "mistral":
            provider["api_base"] = "https://api.eu.globalaegis.net/v1"
    (config_dir / "config.toml").write_text(tomli_w.dumps(base), encoding="utf-8")
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://auth.globalaegis.net")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw["provider"]["apiBase"] == "https://api.eu.globalaegis.net/v1"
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
