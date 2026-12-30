from __future__ import annotations

import asyncio
import base64
import time
from typing import cast
from unittest.mock import AsyncMock

import httpx2
from joserfc import jwt
from joserfc.jwk import RSAKey
from pydantic import SecretStr
import pytest

from tests.conftest import build_test_vibe_config
from vibe.app_server.config import AudioProviderView, TTSModelConfigView
from vibe.cli.tts import MistralTTSClient
from vibe.core.platform_auth import (
    MistralPlatformHTTPClient,
    PlatformCredentialRequired,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
)
from vibe.core.platform_auth._mistral import default_platform_credentials
from vibe.setup.auth import _oidc_runtime
from vibe.setup.auth._cli_oidc_platform_credentials import (
    CliOidcPlatformCredentialProvider,
)
from vibe.setup.auth._oidc_config import OidcError
from vibe.setup.auth._oidc_credentials import OidcCredentialStore
from vibe.setup.auth._oidc_service import OidcService
from vibe.setup.auth._oidc_tenant import OidcTenant, OidcTenantResolver
from vibe.utils.api_keys import (
    resolve_api_key,
    resolve_api_key_with_origin,
    session_credentials,
)
from vibe.utils.http import (
    VibeAsyncHTTPClient,
    build_ssl_context,
    configure_ssl_context,
)


def test_oidc_ignores_every_api_key_source(monkeypatch, tokens):
    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin

    monkeypatch.setenv("MISTRAL_API_KEY", "env-key")
    record_env_value_origin(
        "MISTRAL_API_KEY", "env-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
    )
    monkeypatch.setattr(
        "vibe.utils.keyring_reads.get_api_key_from_keyring",
        lambda _: pytest.fail("API keyring read"),
    )
    try:
        with session_credentials({"MISTRAL_API_KEY": "session-key"}):
            assert resolve_api_key_with_origin("MISTRAL_API_KEY") is None
        assert isinstance(
            default_platform_credentials("MISTRAL_API_KEY"),
            CliOidcPlatformCredentialProvider,
        )
    finally:
        forget_env_value_origin("MISTRAL_API_KEY")


@pytest.fixture
def extension_fallback(monkeypatch):
    """The VS Code extension's app-server context: its spawn sets
    VIBE_EXTENSION_KEY_FALLBACK, so its process serves stored keys where
    the CLI's contract would refuse them.
    """
    monkeypatch.setenv("VIBE_EXTENSION_KEY_FALLBACK", "1")


@pytest.mark.parametrize("missing", [True, False])
def test_oidc_without_a_stored_session_falls_back_to_the_api_key(
    monkeypatch, tokens, missing, extension_fallback
):
    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("MISTRAL_API_KEY", "env-key")
    record_env_value_origin(
        "MISTRAL_API_KEY", "env-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
    )
    if missing:
        monkeypatch.setattr(OidcCredentialStore, "_load", lambda self: None)
    else:
        monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "different-client")
    try:
        assert resolve_api_key("MISTRAL_API_KEY") is None
        assert _oidc_runtime.has_stored_oidc_session() is False
    finally:
        forget_env_value_origin("MISTRAL_API_KEY")


@pytest.mark.parametrize(
    "mismatch",
    [
        {"issuer": "https://other-issuer.example"},
        {"client_id": "other-client"},
        {"audience": "https://other-audience.example"},
    ],
    ids=["issuer", "client_id", "audience"],
)
def test_stored_oidc_callers_agree_on_issuer_client_and_audience_mismatch(
    monkeypatch, tokens, mismatch
):
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        _probe_stored_oidc_session,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._cli_oidc_platform_credentials import _stored_tokens

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    assert _oidc_runtime.read_stored_oidc_tokens() == tokens
    assert _oidc_runtime.has_stored_oidc_session() is True
    assert _stored_tokens() == tokens
    assert _probe_stored_oidc_session() is True

    mismatched = tokens.model_copy(update=mismatch)
    monkeypatch.setattr(OidcCredentialStore, "_load", lambda self: mismatched)
    assert _oidc_runtime.read_stored_oidc_tokens() is None
    assert _oidc_runtime.has_stored_oidc_session() is False
    assert _stored_tokens() is None
    assert _probe_stored_oidc_session() is None


def test_unreadable_oidc_storage_falls_back_to_the_api_key(
    monkeypatch, tokens, extension_fallback
):
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_credentials import OidcStorageError

    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    def unreadable(self):
        raise OidcStorageError("Could not read OIDC credentials from keyring")

    monkeypatch.setattr(OidcCredentialStore, "_load", unreadable)
    assert resolve_api_key("MISTRAL_API_KEY") is None
    assert _oidc_runtime.has_stored_oidc_session() is False


def test_invalid_oidc_configuration_falls_back_to_the_api_key(
    monkeypatch, tokens, extension_fallback
):
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "http://issuer.example")
    assert resolve_api_key("MISTRAL_API_KEY") is None
    assert _oidc_runtime.has_stored_oidc_session() is False


@pytest.mark.asyncio
async def test_expired_oidc_session_requires_platform_reauthentication(
    monkeypatch, tokens
):
    def refused() -> str:
        raise OidcError("OIDC re-login required: refresh token rejected")

    monkeypatch.setattr(_oidc_runtime, "_resolve_id_token", refused)
    target = PlatformCredentialTarget(base_url="https://api.mistral.ai")
    result = await default_platform_credentials("MISTRAL_API_KEY").resolve(target)
    assert result == PlatformCredentialRequired(reason="reauthentication_required")


def test_api_key_mode_does_not_read_oidc(monkeypatch, tokens):
    monkeypatch.setenv("MISTRAL_API_KEY", "env-key")
    monkeypatch.setattr(
        OidcCredentialStore, "_load", lambda self: pytest.fail("OIDC read")
    )
    assert resolve_api_key("MISTRAL_API_KEY") == "env-key"


def test_other_providers_keep_their_credentials(monkeypatch, tokens):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    assert resolve_api_key("ANTHROPIC_API_KEY") == "anthropic-key"


@pytest.mark.asyncio
async def test_platform_client_resolves_rotating_id_token_and_tenant(
    monkeypatch, tokens
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org")
    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "workspace")
    current = [tokens]
    monkeypatch.setattr(OidcCredentialStore, "_load", lambda self: current[0])
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: current[0].id_token.get_secret_value(),
    )
    requests = []
    async with MistralPlatformHTTPClient(
        base_url="https://api.mistral.ai/v1",
        credentials=default_platform_credentials("MISTRAL_API_KEY"),
        transport=httpx2.MockTransport(
            lambda request: requests.append(request) or httpx2.Response(200)
        ),
    ) as client:
        await client.get("models")
        current[0] = tokens.model_copy(
            update={"id_token": SecretStr("renewed-id-token")}
        )
        await client.get("models")
    assert [r.headers["Authorization"] for r in requests] == [
        f"Bearer {tokens.id_token.get_secret_value()}",
        "Bearer renewed-id-token",
    ]
    for request in requests:
        assert request.headers["x-external-organization-id"] == "org"
        assert request.headers["x-external-workspace-id"] == "workspace"
        assert "access-secret" not in str(request.headers)


@pytest.mark.asyncio
async def test_mistral_sdk_request_uses_id_token(monkeypatch, tokens):
    requests = []
    original = VibeAsyncHTTPClient.__init__

    def init(self, **kwargs):
        kwargs["transport"] = httpx2.MockTransport(
            lambda request: (
                requests.append(request)
                or httpx2.Response(
                    200, json={"audio_data": base64.b64encode(b"audio").decode()}
                )
            )
        )
        original(self, **kwargs)

    monkeypatch.setattr(VibeAsyncHTTPClient, "__init__", init)
    client = MistralTTSClient(
        AudioProviderView(
            api_base="https://api.mistral.ai",
            api_key_env_var="MISTRAL_API_KEY",
            client="mistral",
        ),
        TTSModelConfigView(name="model", voice="voice", response_format="wav"),
    )
    try:
        result = await client.speak("hello")
    finally:
        await client.close()
    assert result.audio_data == b"audio"
    assert (
        requests[0].headers["Authorization"]
        == f"Bearer {tokens.id_token.get_secret_value()}"
    )


@pytest.mark.asyncio
async def test_unrelated_bearer_credentials_are_not_rewritten(monkeypatch, tokens):
    monkeypatch.setattr(
        _oidc_runtime, "_resolve_id_token", lambda: pytest.fail("OIDC resolution")
    )
    async with VibeAsyncHTTPClient(
        transport=httpx2.MockTransport(lambda r: httpx2.Response(200))
    ) as client:
        response = await client.get(
            "https://other.example", headers={"Authorization": "Bearer custom-key"}
        )
    assert response.request.headers["Authorization"] == "Bearer custom-key"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://other.example",
        "https://api.example.com/v1/models",
        "http://api.mistral.ai/v1/models",
        "https://api.mistral.ai:8443/v1/models",
    ],
)
async def test_oidc_cannot_authorize_an_untrusted_destination(monkeypatch, tokens, url):
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: pytest.fail("token resolved before origin check"),
    )
    provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    result = await provider.resolve(PlatformCredentialTarget(base_url=url))
    assert result == PlatformCredentialRequired(reason="invalid")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://api.mistral.ai:443/v1/models",
        "wss://api.mistral.ai:443/v1/audio",
        "wss://api.mistral.ai/v1/audio",
        "https://chat.mistral.ai:443/api",
    ],
)
async def test_oidc_destination_treats_explicit_default_port_as_same_origin(
    monkeypatch, tokens, url
):
    # httpx2.URL drops a scheme-default port (port is None for :443 on https
    # and wss), so an explicit default port is the audience's origin.
    from vibe.core.platform_auth._mistral import resolve_snapshot

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(),
        id_token=lambda: tokens.id_token.get_secret_value(),
        stored_tokens=lambda: tokens,
    )
    result = await resolve_snapshot(provider, url)
    assert isinstance(result, PlatformCredentialSnapshot)
    assert (
        result.headers["Authorization"]
        == f"Bearer {tokens.id_token.get_secret_value()}"
    )


@pytest.mark.asyncio
async def test_oidc_does_not_follow_redirects(tokens):
    requests = []
    async with MistralPlatformHTTPClient(
        base_url="https://api.mistral.ai/v1",
        credentials=default_platform_credentials("MISTRAL_API_KEY"),
        transport=httpx2.MockTransport(
            lambda r: (
                requests.append(r)
                or httpx2.Response(302, headers={"Location": "https://other.example"})
            )
        ),
    ) as client:
        response = await client.get("models")
    assert response.status_code == 302
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_at", [None, float("nan"), 0.0])
async def test_id_token_expiry_forces_refresh(monkeypatch, tokens, expires_at):
    expired = jwt.encode(
        {"alg": "RS256"}, {"exp": time.time() - 60}, RSAKey.generate_key(2048)
    )
    # OidcClient.validated_tokens stores the verified exp; older bundles lack it.
    old = tokens.model_copy(
        update={"id_token": SecretStr(expired), "id_token_expires_at": expires_at}
    )
    refresh = AsyncMock(side_effect=[old, tokens])
    monkeypatch.setattr(OidcService, "access_tokens", refresh)
    assert (
        await asyncio.to_thread(_oidc_runtime._resolve_id_token)
        == tokens.id_token.get_secret_value()
    )
    assert refresh.call_args_list[1].kwargs == {"force_refresh": True}


@pytest.mark.asyncio
async def test_refresh_without_a_new_id_token_requires_login(monkeypatch, tokens):
    expired = jwt.encode(
        {"alg": "RS256"}, {"exp": time.time() - 60}, RSAKey.generate_key(2048)
    )
    old = tokens.model_copy(
        update={"id_token": SecretStr(expired), "id_token_expires_at": time.time() - 60}
    )
    monkeypatch.setattr(OidcService, "access_tokens", AsyncMock(return_value=old))
    with pytest.raises(OidcError, match="not renewed"):
        await asyncio.to_thread(_oidc_runtime._resolve_id_token)


@pytest.mark.asyncio
async def test_oidc_failure_does_not_expose_token_payload(monkeypatch, tokens):
    monkeypatch.setattr(
        OidcService,
        "access_tokens",
        AsyncMock(side_effect=RuntimeError("access-secret refresh-secret")),
    )
    with pytest.raises(OidcError) as caught:
        await asyncio.to_thread(_oidc_runtime._resolve_id_token)
    assert "access-secret" not in str(caught.value)
    assert "refresh-secret" not in str(caught.value)


@pytest.mark.asyncio
async def test_unified_provider_resolves_rotating_id_tokens(monkeypatch, tokens):
    from mistralai_vibe_local_harness.vibe import ProviderCredentialSnapshot
    from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
    from vibe.app_server._provider_credentials import ProviderCredentialService
    from vibe.core.config import EnvValueOrigin, record_env_value_origin

    # Leftover key from ~/.vibe/.env (not an explicit per-run shell export).
    monkeypatch.setenv("MISTRAL_API_KEY", "ignored-api-key")
    record_env_value_origin(
        "MISTRAL_API_KEY", "ignored-api-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
    )
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org")
    current = [tokens]
    monkeypatch.setattr(OidcCredentialStore, "_load", lambda self: current[0])
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: current[0].id_token.get_secret_value(),
    )
    service = ProviderCredentialService(
        FakeConfigOrchestrator(build_test_vibe_config())
    )
    first = await service.resolve()
    assert isinstance(first, ProviderCredentialSnapshot)
    assert first.token == current[0].id_token.get_secret_value()
    assert first.headers["x-external-organization-id"] == "org"
    assert first.api_key_source == "the CLI OIDC session"
    assert first.follow_redirects is False
    current[0] = tokens.model_copy(update={"id_token": SecretStr("renewed-id-token")})
    second = await service.resolve()
    assert isinstance(second, ProviderCredentialSnapshot)
    assert second.token == "renewed-id-token"
    assert second.revision != first.revision
    assert second.follow_redirects is False


@pytest.mark.asyncio
@pytest.mark.parametrize("rotated", [False, True])
async def test_unified_oidc_rejection_compares_the_sent_token(
    monkeypatch, tokens, rotated
):
    from mistralai_vibe_local_harness.vibe import (
        ProviderAuthRequired,
        ProviderCredentialSnapshot,
    )
    from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
    from vibe.app_server._provider_credentials import ProviderCredentialService

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    current = [tokens]
    monkeypatch.setattr(OidcCredentialStore, "_load", lambda self: current[0])
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: current[0].id_token.get_secret_value(),
    )

    def fail_refresh(_rejected_revision: str) -> str:
        raise OidcError("OIDC re-login required: refresh token rejected")

    monkeypatch.setattr(_oidc_runtime, "_refresh_id_token", fail_refresh)
    service = ProviderCredentialService(
        FakeConfigOrchestrator(build_test_vibe_config())
    )
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)
    if rotated:
        current[0] = tokens.model_copy(
            update={"id_token": SecretStr("renewed-id-token")}
        )
    await service.reject(observed_revision=sent.revision, reason="http_unauthorized")
    result = await service.resolve()
    if rotated:
        assert isinstance(result, ProviderCredentialSnapshot)
        assert result.token == "renewed-id-token"
        assert result.revision != sent.revision
    else:
        assert isinstance(result, ProviderAuthRequired)
        assert result.reason == "rejected"
        current[0] = tokens.model_copy(
            update={"id_token": SecretStr("renewed-id-token")}
        )
        recovered = await service.resolve()
        assert isinstance(recovered, ProviderCredentialSnapshot)
        assert recovered.revision != sent.revision


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_oidc_rejection_keeps_original_failure_when_refresh_fails(
    monkeypatch, tokens, cancelled
):
    from mistralai_vibe_local_harness.vibe import (
        ProviderAuthRequired,
        ProviderCredentialSnapshot,
    )
    from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
    from vibe.app_server._provider_credentials import ProviderCredentialService

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    token = tokens.id_token.get_secret_value()
    monkeypatch.setattr(_oidc_runtime, "_resolve_id_token", lambda: token)
    service = ProviderCredentialService(
        FakeConfigOrchestrator(build_test_vibe_config())
    )
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)

    def fail_refresh(_rejected_revision: str) -> str:
        if cancelled:
            raise asyncio.CancelledError
        raise OidcError("OIDC refresh rejected; re-login required")

    monkeypatch.setattr(_oidc_runtime, "_refresh_id_token", fail_refresh)
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await service.reject(
                observed_revision=sent.revision, reason="http_unauthorized"
            )
        assert service._rejected == {}
        return
    await service.reject(observed_revision=sent.revision, reason="http_unauthorized")
    rejected = await service.resolve()
    assert isinstance(rejected, ProviderAuthRequired)
    assert rejected.reason == "rejected"


@pytest.mark.asyncio
async def test_unified_api_key_provider_keeps_redirects_with_oidc_flag_enabled(
    monkeypatch, tokens
):
    """*Prepare*: OIDC is enabled and an independent gateway has its own API key.
    *Do*: Resolve the gateway's model credential.
    *Assert*: Its API-key redirect policy is unchanged.
    """
    from mistralai_vibe_local_harness.vibe import ProviderCredentialSnapshot
    from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
    from vibe.app_server._provider_credentials import ProviderCredentialService

    # Prepare
    monkeypatch.setenv("GATEWAY_API_KEY", "gateway-key")
    config = build_test_vibe_config(
        providers=[
            {
                "name": "mistral",
                "api_base": "https://gateway.example/v1",
                "api_key_env_var": "GATEWAY_API_KEY",
                "backend": "mistral",
            }
        ]
    )
    service = ProviderCredentialService(FakeConfigOrchestrator(config))

    # Do
    credential = await service.resolve()

    # Assert
    assert isinstance(credential, ProviderCredentialSnapshot)
    assert credential.token == "gateway-key"
    assert credential.headers == {"Authorization": "Bearer gateway-key"}
    assert credential.follow_redirects is True


@pytest.mark.asyncio
async def test_realtime_transcription_gets_oidc_headers(monkeypatch, tokens):
    from unittest.mock import MagicMock

    from vibe.app_server.config import AudioProviderView, TranscribeModelConfigView
    from vibe.cli.transcribe import MistralTranscribeClient

    calls = []

    async def stream(**kwargs):
        calls.append(kwargs)
        return
        yield

    async def audio():
        return
        yield b""

    client = MistralTranscribeClient(
        AudioProviderView(
            api_base="wss://api.mistral.ai",
            api_key_env_var="MISTRAL_API_KEY",
            client="mistral",
        ),
        TranscribeModelConfigView(
            name="model",
            encoding="pcm_s16le",
            sample_rate=16000,
            language="en",
            target_streaming_delay_ms=200,
        ),
    )
    sdk = MagicMock()
    sdk.audio.realtime.transcribe_stream = stream
    client._client = sdk
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org")
    events = [event async for event in client.transcribe(audio())]
    assert events == []
    assert (
        calls[0]["http_headers"]["Authorization"]
        == f"Bearer {tokens.id_token.get_secret_value()}"
    )
    assert calls[0]["http_headers"]["x-external-organization-id"] == "org"


@pytest.mark.asyncio
async def test_concurrent_requests_share_token_rotation(monkeypatch, tokens):
    active = 0
    maximum = 0

    async def resolve(self, **kwargs):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0.01)
        active -= 1
        return tokens

    monkeypatch.setattr(OidcService, "access_tokens", resolve)
    resolved = await asyncio.gather(
        *(asyncio.to_thread(_oidc_runtime._resolve_id_token) for _ in range(4))
    )
    assert maximum == 1
    assert all(value == tokens.id_token.get_secret_value() for value in resolved)


def test_oidc_uses_effective_tls_policy(monkeypatch, tokens):
    configure_ssl_context(enable_system_trust_store=True)
    session = cast(httpx2.AsyncClient, OidcService.from_env().client.session())
    transport = cast(httpx2.AsyncHTTPTransport, session._transport)
    assert transport._pool._ssl_context is build_ssl_context()
    asyncio.run(session.aclose())


@pytest.mark.parametrize("path", ["resolve", "refresh"])
def test_generation_bump_after_refresh_commit_before_take_rejects_stale_token(
    monkeypatch, tokens, path
):
    """If ``clear()`` bumps ``_slot_generation`` right after ``save_if_current``
    commits (before ``take()`` clears ``_cached``), ``_resolve_id_token`` and
    ``_refresh_id_token`` must reject the token instead of returning it via a
    cached-token match.
    """
    from vibe.setup.auth._oidc_credentials import (
        bump_oidc_slot_generation,
        oidc_session_generation,
    )

    refreshed = tokens.model_copy(
        update={
            "id_token": SecretStr("fresh-id-token"),
            "id_token_expires_at": time.time() + 3600,
        }
    )

    async def fake_access_tokens_with_generation(
        self: OidcService, *, force_refresh: bool = False
    ) -> tuple[object, int]:
        del self, force_refresh
        committed = oidc_session_generation()
        # Simulate ``OidcService.clear()`` bumping generation right after
        # commit, while ``store._load()`` still returns the committed tokens.
        bump_oidc_slot_generation()
        return refreshed, committed

    monkeypatch.setattr(OidcCredentialStore, "_load", lambda self: refreshed)
    monkeypatch.setattr(
        OidcService,
        "_access_tokens_with_generation",
        fake_access_tokens_with_generation,
    )

    with pytest.raises(OidcError, match="changed during refresh"):
        if path == "resolve":
            _oidc_runtime._resolve_id_token()
        else:
            _oidc_runtime._refresh_id_token("rejected-old-revision")


@pytest.mark.asyncio
async def test_logout_during_workspace_discovery_rejects_stale_tenant_and_skips_save(
    monkeypatch, tokens
):
    """If logout advances the session generation while tenant discovery is in
    flight (even before storage is cleared), resolution must not return stale
    tenant headers or persist the tenant.
    """
    from vibe.setup.auth._oidc_credentials import bump_oidc_slot_generation

    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    saved_tenants: list[object] = []
    monkeypatch.setattr(
        OidcCredentialStore,
        "save_tenant",
        lambda self, *args, **kwargs: saved_tenants.append((args, kwargs)),
    )

    async def discover_with_intervening_logout(audience, token, workspace):
        del audience, token, workspace
        bump_oidc_slot_generation()
        return OidcTenant(organization_id="org-stale", workspace_id="ws-stale")

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(discover_with_intervening_logout)
    )
    result = await provider.resolve(PlatformCredentialTarget("https://api.mistral.ai"))
    assert result == PlatformCredentialRequired(reason="reauthentication_required")
    assert saved_tenants == []


@pytest.mark.asyncio
async def test_benign_same_session_refresh_during_workspace_discovery_succeeds_and_relogin_is_rejected(
    monkeypatch, tokens
):
    """A concurrent same-session token refresh (``save_if_current``) while
    tenant discovery is running must not cause a false failure, whereas an
    interactive re-login (``save()``) during discovery must reject the stale
    snapshot without saving the stale tenant.
    """
    import keyring

    from vibe.setup.auth import _oidc_credentials

    stored: dict[tuple[str, str], str] = {}
    monkeypatch.undo()
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setattr(keyring, "get_password", lambda s, u: stored.get((s, u)))
    monkeypatch.setattr(
        keyring, "set_password", lambda s, u, v: stored.__setitem__((s, u), v)
    )
    _oidc_credentials.clear_oidc_token_cache()

    store = OidcCredentialStore()
    initial = tokens.model_copy(update={"session_id": "s1"})
    await store.save(initial)

    # Case 1: benign same-session refresh via save_if_current during discovery.
    async def discover_during_refresh(audience, token, workspace):
        del audience, token, workspace
        rotated = initial.model_copy(
            update={"access_token": SecretStr("rotated-access")}
        )
        assert await store.save_if_current(rotated, expected=initial)
        return OidcTenant(organization_id="org-1", workspace_id="ws-1")

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(discover_during_refresh)
    )
    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai")
    )
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["x-external-organization-id"] == "org-1"
    assert resolved.headers["x-external-workspace-id"] == "ws-1"
    reloaded = await store.reload()
    assert reloaded is not None and reloaded.tenant is not None
    assert reloaded.tenant.organization_id == "org-1"

    # Case 2: interactive re-login via store.save() during discovery rejects stale result.
    fresh_login = tokens.model_copy(update={"session_id": "s2", "tenant": None})
    await store.save(fresh_login)

    async def discover_during_relogin(audience, token, workspace):
        del audience, token, workspace
        newer_login = fresh_login.model_copy(update={"session_id": "s3"})
        await store.save(newer_login)
        return OidcTenant(organization_id="org-stale", workspace_id="ws-stale")

    relogin_provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(discover_during_relogin)
    )
    result = await relogin_provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai")
    )
    assert result == PlatformCredentialRequired(reason="transient")
    latest = await store.reload()
    assert latest is not None and latest.session_id == "s3"
    assert latest.tenant is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        httpx2.ConnectError(
            "offline", request=httpx2.Request("POST", "https://auth.mistral.ai/token")
        ),
        TimeoutError("timed out"),
        httpx2.HTTPStatusError(
            "service unavailable",
            request=httpx2.Request("POST", "https://auth.mistral.ai/token"),
            response=httpx2.Response(
                503, request=httpx2.Request("POST", "https://auth.mistral.ai/token")
            ),
        ),
        httpx2.HTTPStatusError(
            "too many requests",
            request=httpx2.Request("POST", "https://auth.mistral.ai/token"),
            response=httpx2.Response(
                429, request=httpx2.Request("POST", "https://auth.mistral.ai/token")
            ),
        ),
    ],
)
async def test_offline_refresh_classifies_as_transient(monkeypatch, tokens, exc):
    class _OfflineService(OidcService):
        async def _access_tokens_with_generation(self, **_kwargs):
            raise exc

    monkeypatch.setattr(
        OidcService,
        "from_env",
        classmethod(lambda cls, **_kwargs: _OfflineService.__new__(_OfflineService)),
    )
    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1", "ws-1")))
    )
    result = await provider.resolve(PlatformCredentialTarget("https://api.mistral.ai"))
    assert result == PlatformCredentialRequired(reason="transient")


@pytest.mark.asyncio
@pytest.mark.parametrize("oauth_error", ["temporarily_unavailable", "server_error"])
async def test_transient_oauth_refresh_error_classifies_as_transient(
    monkeypatch, tokens, oauth_error
):
    from authlib.integrations.base_client.errors import OAuthError

    from vibe.setup.auth._oidc_client import OidcMetadata

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def refresh_token(self, *_args, **_kwargs):
            raise OAuthError(error=oauth_error, description="try again")

    class _FakeClient:
        def session(self):
            return _FakeSession()

        async def discover(self, _session):
            return OidcMetadata(
                issuer="https://auth.mistral.ai",
                authorization_endpoint="https://auth.mistral.ai/authorize",
                token_endpoint="https://auth.mistral.ai/token",
                jwks_uri="https://auth.mistral.ai/jwks",
            )

    service = OidcService.__new__(OidcService)
    service.client = cast(object, _FakeClient())  # type: ignore[assignment]
    with pytest.raises(OidcError) as exc_info:
        await service._exchange_refresh_token(tokens)
    assert exc_info.value.reason == "network_error"


@pytest.mark.asyncio
async def test_non_transient_refresh_exception_requires_reauthentication(
    monkeypatch, tokens
):
    class _BrokenService(OidcService):
        async def _access_tokens_with_generation(self, **_kwargs):
            raise RuntimeError("corrupt response")

    monkeypatch.setattr(
        OidcService,
        "from_env",
        classmethod(lambda cls, **_kwargs: _BrokenService.__new__(_BrokenService)),
    )
    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1", "ws-1")))
    )
    result = await provider.resolve(PlatformCredentialTarget("https://api.mistral.ai"))
    assert result == PlatformCredentialRequired(reason="reauthentication_required")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "audience",
    [
        "",
        "   ",
        "vibe-cli",
        "http://api.acme.example",
        "https://api.acme.example?",
        "https://api.acme.example#",
    ],
)
async def test_discover_workspace_rejects_invalid_audience_without_http(
    audience: str,
) -> None:
    import respx

    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_runtime import _discover_workspace

    config = OidcConfig(
        issuer="https://auth.acme.example/realms/mistral",
        client_id="vibe-cli",
        audience=audience,
        redirect_uri="http://127.0.0.1:8766/callback",
    )
    with respx.mock(assert_all_mocked=True) as router:
        with pytest.raises(
            OidcError, match="VIBE_CLI_OIDC_AUDIENCE.*VIBE_CLI_OIDC_ORGANIZATION_ID"
        ):
            await _discover_workspace(config, "id-token", "")
        assert len(router.calls) == 0


@pytest.mark.asyncio
async def test_oidc_headers_delegates_to_destination_allowed(monkeypatch) -> None:
    from vibe.setup.auth import _oidc_runtime

    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://auth.acme.example/realms/main")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.delenv("VIBE_CLI_OIDC_AUDIENCE", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WEB_ORIGINS", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_REGIONAL_API_ORIGINS", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "acme-org")
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token_with_generation",
        lambda: ("acme-id-token", None),
    )

    # Empty audience must never match relative URLs or the issuer origin.
    for disallowed in (
        "/relative/path",
        "https://auth.acme.example/api",
        "https://evil.example/api",
    ):
        with pytest.raises(OidcError, match="destination does not match"):
            await _oidc_runtime.oidc_headers(disallowed)

    # Configured audience, web origins (including wss), and regional API origins are allowed.
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.acme.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_WEB_ORIGINS", "https://chat.acme.example")
    monkeypatch.setenv(
        "VIBE_CLI_OIDC_REGIONAL_API_ORIGINS", "https://api.eu.acme.example"
    )
    expected = {
        "Authorization": "Bearer acme-id-token",
        "x-external-organization-id": "acme-org",
    }
    for allowed in (
        "https://api.acme.example/v1",
        "https://chat.acme.example/api",
        "wss://chat.acme.example/ws",
        "https://api.eu.acme.example/v1",
    ):
        assert await _oidc_runtime.oidc_headers(allowed) == expected

    for disallowed in (
        "https://auth.acme.example/api",
        "https://evil.example/api",
        "https://chat.mistral.ai/api",
    ):
        with pytest.raises(OidcError, match="destination does not match"):
            await _oidc_runtime.oidc_headers(disallowed)
