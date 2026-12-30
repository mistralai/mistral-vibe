from __future__ import annotations

import asyncio
from hashlib import sha256
import threading
import time
from unittest.mock import AsyncMock

from pydantic import SecretStr
import pytest

from vibe.core.platform_auth import (
    PlatformCredentialRequired,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
)
from vibe.setup.auth._cli_oidc_platform_credentials import (
    CliOidcPlatformCredentialProvider,
    destination_allowed,
)
from vibe.setup.auth._oidc_config import OidcConfig, OidcError
from vibe.setup.auth._oidc_credentials import OidcTokens, bump_oidc_slot_generation
from vibe.setup.auth._oidc_tenant import (
    OidcTenant,
    OidcTenantResolver,
    OidcUnauthorized,
    TenantSelection,
)

API = PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")


def _provider(
    tokens: OidcTokens,
    discover: AsyncMock | None = None,
    *,
    refresh_succeeds: bool = False,
    clock: list[float] | None = None,
) -> tuple[CliOidcPlatformCredentialProvider, list[OidcTokens]]:
    """The provider over a stored session ``current[0]``. Its refresh fails
    (revoked refresh token) unless ``refresh_succeeds``, when each refresh
    stores ``refreshed-id-<n>``.
    """
    current = [tokens]
    refreshes = [0]
    resolver = OidcTenantResolver(
        discover or AsyncMock(side_effect=AssertionError("discovery"))
    )

    def refresh(rejected_revision: str) -> str:
        del rejected_revision
        if not refresh_succeeds:
            raise OidcError("OIDC re-login required: refresh token rejected")
        refreshes[0] += 1
        current[0] = current[0].model_copy(
            update={"id_token": SecretStr(f"refreshed-id-{refreshes[0]}")}
        )
        return current[0].id_token.get_secret_value()

    provider = CliOidcPlatformCredentialProvider(
        resolver,
        id_token=lambda: current[0].id_token.get_secret_value(),
        refresh_id_token=refresh,
        stored_tokens=lambda: current[0],
        clock=(lambda: clock[0]) if clock is not None else time.monotonic,
    )
    return provider, current


@pytest.mark.asyncio
async def test_resolves_the_id_token_with_tenant_headers(tokens):
    provider, _ = _provider(tokens)
    resolved = await provider.resolve(API)
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.kind == "oidc_id_token"
    assert resolved.headers == {
        "Authorization": f"Bearer {tokens.id_token.get_secret_value()}",
        "x-external-organization-id": "test-org",
    }
    assert resolved.follows_redirects is False
    assert resolved.source == "the CLI OIDC session"
    assert tokens.id_token.get_secret_value() not in repr(resolved)
    assert resolved.principal is not None
    for private in ("user", "test-org", tokens.id_token.get_secret_value()):
        assert private not in resolved.principal


@pytest.mark.asyncio
async def test_principal_survives_token_rotation_but_not_a_user_change(tokens):
    provider, current = _provider(tokens)
    first = await provider.resolve(API)
    current[0] = tokens.model_copy(update={"id_token": SecretStr("rotated-id")})
    rotated = await provider.resolve(API)
    current[0] = tokens.model_copy(update={"subject": "other-user"})
    other = await provider.resolve(API)
    assert isinstance(first, PlatformCredentialSnapshot)
    assert isinstance(rotated, PlatformCredentialSnapshot)
    assert isinstance(other, PlatformCredentialSnapshot)
    assert rotated.revision != first.revision
    assert rotated.cache_key == first.cache_key
    assert other.cache_key != first.cache_key


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/v1",
        "http://api.mistral.ai/v1",
        "https://api.mistral.ai:8443/v1",
        "https://api.ap.mistral.ai/v1",
        "https://api.acme.mistral.ai/v1",
        "https://api.custom.example/v1",
        "https://api.eu.acme.example/v1",
        "http://api.eu.mistral.ai/v1",
        "https://api.eu.mistral.ai:8443/v1",
        "http://api.us.mistral.ai/v1",
        "https://api.us.mistral.ai:8443/v1",
    ],
)
async def test_untrusted_destination_never_reads_a_token(tokens, url):
    def unreachable() -> str:
        raise AssertionError("token read")

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(), id_token=unreachable, stored_tokens=lambda: tokens
    )
    result = await provider.resolve(PlatformCredentialTarget(base_url=url))
    assert result == PlatformCredentialRequired(reason="invalid")


@pytest.mark.asyncio
async def test_web_origins_and_websocket_audience_are_trusted(tokens):
    provider, _ = _provider(tokens)
    for url in (
        "https://chat.mistral.ai",
        "https://console.mistral.ai/api",
        "https://api.eu.mistral.ai/v1",
        "https://api.us.mistral.ai/v1",
    ):
        target = PlatformCredentialTarget(base_url=url)
        resolved = await provider.resolve(target)
        assert isinstance(resolved, PlatformCredentialSnapshot)
        assert resolved.headers == {
            "Authorization": f"Bearer {tokens.id_token.get_secret_value()}",
            "x-external-organization-id": "test-org",
        }


def test_destination_allowed_handles_regional_hosts_and_audience_overrides(monkeypatch):
    prod_config = OidcConfig.from_env()
    for allowed_url in (
        "https://api.eu.mistral.ai",
        "https://api.eu.mistral.ai/",
        "https://api.eu.mistral.ai/v1",
        "https://api.eu.mistral.ai/v1/chat/completions",
        "https://api.eu.mistral.ai:443/v1",
        "HTTPS://API.EU.MISTRAL.AI:443/v1",
        "wss://api.eu.mistral.ai/v1/realtime",
        "wss://api.eu.mistral.ai:443/v1/realtime",
        "https://api.us.mistral.ai",
        "https://api.us.mistral.ai/",
        "https://api.us.mistral.ai/v1",
        "https://api.us.mistral.ai/v1/chat/completions",
        "https://api.us.mistral.ai:443/v1",
        "HTTPS://API.US.MISTRAL.AI:443/v1",
        "wss://api.us.mistral.ai/v1/realtime",
        "wss://api.us.mistral.ai:443/v1/realtime",
    ):
        assert destination_allowed(prod_config, allowed_url) is True

    for disallowed_url in (
        "https://api.ap.mistral.ai/v1",
        "https://api.acme.mistral.ai/v1",
        "https://api.custom.example/v1",
        "https://api.eu.acme.example/v1",
        "ws://api.eu.mistral.ai/v1/realtime",
        "ws://api.us.mistral.ai/v1/realtime",
        "https://user:pass@api.eu.mistral.ai/v1",
        "https://user:pass@api.us.mistral.ai/v1",
        "https://@api.eu.mistral.ai/v1",
        "https://evil.example\\@api.eu.mistral.ai/v1",
        "https://api.eu.mistral.ai\n/v1",
        "https://api.eu.mistral.ai:99999/v1",
        "https://[::1/v1",
    ):
        assert destination_allowed(prod_config, disallowed_url) is False

    # Explicit custom VIBE_CLI_OIDC_AUDIENCE must not inherit prod regional or web origins.
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.custom.example")
    custom_config = OidcConfig.from_env()
    assert destination_allowed(custom_config, "https://api.custom.example/v1") is True
    assert destination_allowed(custom_config, "https://api.eu.mistral.ai/v1") is False
    assert destination_allowed(custom_config, "https://api.us.mistral.ai/v1") is False
    assert destination_allowed(custom_config, "https://chat.mistral.ai/api") is False
    assert destination_allowed(custom_config, "https://console.mistral.ai/api") is False

    # An issuer with no built-in registration allows the origins configured for
    # it, and neither unconfigured regional origins nor prod ones.
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://auth.acme.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "acme-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.acme.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_WEB_ORIGINS", "https://chat.acme.example")
    monkeypatch.setenv(
        "VIBE_CLI_OIDC_REGIONAL_API_ORIGINS", "https://api.eu.acme.example"
    )
    acme_config = OidcConfig.from_env()
    assert destination_allowed(acme_config, "https://api.acme.example/v1") is True
    assert destination_allowed(acme_config, "https://api.eu.acme.example/v1") is True
    assert destination_allowed(acme_config, "https://chat.acme.example/api") is True
    assert destination_allowed(acme_config, "https://api.us.acme.example/v1") is False
    assert destination_allowed(acme_config, "https://api.eu.mistral.ai/v1") is False
    assert destination_allowed(acme_config, "https://api.us.mistral.ai/v1") is False


@pytest.mark.asyncio
async def test_discovers_the_tenant_once_for_concurrent_requests(monkeypatch, tokens):
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")

    async def slow(*_: str) -> OidcTenant:
        await asyncio.sleep(0.01)
        return OidcTenant("org-a", "workspace-a")

    discover = AsyncMock(side_effect=slow)
    provider, current = _provider(tokens, discover)
    results = await asyncio.gather(*(provider.resolve(API) for _ in range(4)))
    assert all(isinstance(result, PlatformCredentialSnapshot) for result in results)
    first = results[0]
    assert isinstance(first, PlatformCredentialSnapshot)
    assert first.headers["x-external-organization-id"] == "org-a"
    assert first.headers["x-external-workspace-id"] == "workspace-a"
    current[0] = tokens.model_copy(update={"id_token": SecretStr("rotated-id")})
    assert isinstance(await provider.resolve(API), PlatformCredentialSnapshot)
    discover.assert_awaited_once()
    assert discover.await_args is not None
    assert discover.await_args.args == (
        "https://api.mistral.ai",
        tokens.id_token.get_secret_value(),
        "",
    )


@pytest.mark.asyncio
async def test_discovery_failure_requires_sign_in_without_leaking(monkeypatch, tokens):
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    discover = AsyncMock(side_effect=RuntimeError(tokens.id_token.get_secret_value()))
    provider, _ = _provider(tokens, discover)
    assert await provider.resolve(API) == PlatformCredentialRequired(
        reason="reauthentication_required"
    )
    resolver = OidcTenantResolver(discover)
    with pytest.raises(OidcError) as caught:
        await resolver.resolve(
            "https://api.mistral.ai",
            "user",
            tokens.id_token.get_secret_value(),
            TenantSelection(),
        )
    assert tokens.id_token.get_secret_value() not in str(caught.value)


@pytest.mark.asyncio
async def test_refresh_failure_requires_sign_in(tokens):
    def refused() -> str:
        raise OidcError("OIDC re-login required: refresh token rejected")

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(), id_token=refused, stored_tokens=lambda: tokens
    )
    assert await provider.resolve(API) == PlatformCredentialRequired(
        reason="reauthentication_required"
    )


@pytest.mark.asyncio
async def test_a_login_between_reads_is_transient(tokens):
    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(), id_token=lambda: "old-id", stored_tokens=lambda: tokens
    )
    assert await provider.resolve(API) == PlatformCredentialRequired(reason="transient")


@pytest.mark.asyncio
@pytest.mark.parametrize("rotated", [False, True])
async def test_rejection_compares_the_sent_token(tokens, rotated):
    provider, current = _provider(tokens)
    sent = await provider.resolve(API)
    assert isinstance(sent, PlatformCredentialSnapshot)
    if rotated:
        current[0] = tokens.model_copy(update={"id_token": SecretStr("rotated-id")})
    result = await provider.reject(
        API, observed=sent.identity, reason="http_unauthorized"
    )
    if rotated:
        assert isinstance(result, PlatformCredentialSnapshot)
        assert result.revision != sent.revision
        return
    assert result == PlatformCredentialRequired(
        reason="rejected", observed_revision=sent.revision
    )
    assert await provider.resolve(API) == result
    current[0] = tokens.model_copy(update={"id_token": SecretStr("rotated-id")})
    assert isinstance(await provider.resolve(API), PlatformCredentialSnapshot)


def test_cached_principal_never_discovers(monkeypatch, tokens):
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    provider, _ = _provider(tokens)
    assert provider.cached_principal() is None
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "test-org")
    assert provider.cached_principal() is not None


@pytest.mark.asyncio
async def test_a_401_after_a_successful_refresh_asks_to_update_or_sign_in(tokens):
    """401 -> refresh succeeds -> 401 again: the mixed reason, no other refresh."""
    provider, current = _provider(tokens, refresh_succeeds=True)
    sent = await provider.resolve(API)
    assert isinstance(sent, PlatformCredentialSnapshot)

    refreshed = await provider.reject(
        API, observed=sent.identity, reason="http_unauthorized"
    )
    assert isinstance(refreshed, PlatformCredentialSnapshot)
    assert refreshed.revision != sent.revision

    refused_again = await provider.reject(
        API, observed=refreshed.identity, reason="http_unauthorized"
    )
    expected = PlatformCredentialRequired(
        reason="unauthorized_after_refresh", observed_revision=refreshed.revision
    )
    assert refused_again == expected
    assert await provider.resolve(API) == expected
    assert current[0].id_token.get_secret_value() == "refreshed-id-1"


@pytest.mark.asyncio
async def test_a_401_whose_refresh_fails_keeps_asking_to_sign_in(tokens):
    """401 -> refresh fails: the existing sign-in-again reason."""
    provider, _ = _provider(tokens)
    sent = await provider.resolve(API)
    assert isinstance(sent, PlatformCredentialSnapshot)

    result = await provider.reject(
        API, observed=sent.identity, reason="http_unauthorized"
    )

    expected = PlatformCredentialRequired(
        reason="rejected", observed_revision=sent.revision
    )
    assert result == expected
    assert await provider.resolve(API) == expected


@pytest.mark.asyncio
async def test_a_refreshed_token_that_is_accepted_shows_no_message(tokens):
    """401 -> refresh succeeds -> 200: the refreshed token keeps being sent."""
    provider, _ = _provider(tokens, refresh_succeeds=True)
    sent = await provider.resolve(API)
    assert isinstance(sent, PlatformCredentialSnapshot)

    refreshed = await provider.reject(
        API, observed=sent.identity, reason="http_unauthorized"
    )

    assert isinstance(refreshed, PlatformCredentialSnapshot)
    assert await provider.resolve(API) == refreshed


@pytest.mark.asyncio
async def test_a_401_from_workspace_discovery_refreshes_once(monkeypatch, tokens):
    """Discovery is a session's first request: the same rule applies there."""
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    discover = AsyncMock(side_effect=OidcUnauthorized("refused"))
    provider, _ = _provider(tokens, discover, refresh_succeeds=True)

    result = await provider.resolve(API)

    assert result == PlatformCredentialRequired(
        reason="unauthorized_after_refresh",
        observed_revision=sha256(b"refreshed-id-1").hexdigest(),
    )
    assert discover.await_count == 2


@pytest.mark.asyncio
async def test_a_workspace_discovery_401_recovers_after_refresh(monkeypatch, tokens):
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    discover = AsyncMock(
        side_effect=[OidcUnauthorized("refused"), OidcTenant("org-1", "ws-1")]
    )
    provider, _ = _provider(tokens, discover, refresh_succeeds=True)

    result = await provider.resolve(API)

    assert isinstance(result, PlatformCredentialSnapshot)
    assert result.headers["Authorization"] == "Bearer refreshed-id-1"


@pytest.mark.asyncio
async def test_a_refreshed_token_refused_much_later_is_refreshed_again(tokens):
    """A refreshed token that worked for a while, then gets a 401: an ordinary
    401, so it is refreshed, not reported as refused after a refresh.
    """
    now = [1_000.0]
    provider, _ = _provider(tokens, refresh_succeeds=True, clock=now)
    sent = await provider.resolve(API)
    assert isinstance(sent, PlatformCredentialSnapshot)
    refreshed = await provider.reject(
        API, observed=sent.identity, reason="http_unauthorized"
    )
    assert isinstance(refreshed, PlatformCredentialSnapshot)

    now[0] += 40 * 60
    replacement = await provider.reject(
        API, observed=refreshed.identity, reason="http_unauthorized"
    )

    assert isinstance(replacement, PlatformCredentialSnapshot)
    assert replacement.headers["Authorization"] == "Bearer refreshed-id-2"


@pytest.mark.asyncio
async def test_refresh_and_resolve_continue_with_bound_oidc_provider(
    monkeypatch, tokens
):
    """Once OIDC is bound on a connection, credential resolution and token
    refresh work cleanly even if ``VIBE_AUTH_MECHANISM=api_key`` is set later.
    """
    provider, _ = _provider(tokens, refresh_succeeds=True)
    monkeypatch.setenv("VIBE_AUTH_MECHANISM", "api_key")

    sent = await provider.resolve(API)
    assert isinstance(sent, PlatformCredentialSnapshot)
    assert sent.kind == "oidc_id_token"

    refreshed = await provider.reject(
        API, observed=sent.identity, reason="http_unauthorized"
    )
    assert isinstance(refreshed, PlatformCredentialSnapshot)
    assert refreshed.kind == "oidc_id_token"
    assert refreshed.headers["Authorization"] == "Bearer refreshed-id-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["logout", "account_change"])
async def test_logout_or_account_change_during_discovery_discards_stale_snapshot(
    monkeypatch, tokens, change
):
    """If logout or a new account sign-in lands while workspace discovery is in
    flight, the old snapshot is never returned: logout requires re-auth while
    an interactive account switch reports ``transient`` so callers retry with
    the new session rather than showing "sign-in expired".
    """
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    started = asyncio.Event()
    release = asyncio.Event()
    current: list[OidcTokens | None] = [tokens.model_copy(update={"session_id": "s1"})]

    async def slow_discover(
        audience: str, id_token: str, workspace_id: str
    ) -> OidcTenant:
        del audience, id_token, workspace_id
        started.set()
        await release.wait()
        return OidcTenant("stale-org", "stale-ws")

    resolver = OidcTenantResolver(slow_discover)
    provider = CliOidcPlatformCredentialProvider(
        resolver,
        id_token=lambda: (
            current[0].id_token.get_secret_value()
            if current[0] is not None
            else (_ for _ in ()).throw(OidcError("signed out"))
        ),
        stored_tokens=lambda: current[0],
    )
    pending = asyncio.create_task(provider.resolve(API))
    await asyncio.wait_for(started.wait(), 2)
    if change == "logout":
        current[0] = None
    else:
        current[0] = tokens.model_copy(
            update={
                "subject": "other-user",
                "session_id": "s2",
                "id_token": SecretStr("other-id"),
            }
        )
    bump_oidc_slot_generation()
    provider.invalidate()
    release.set()

    expected_reason = "reauthentication_required" if change == "logout" else "transient"
    assert await asyncio.wait_for(pending, 2) == PlatformCredentialRequired(
        reason=expected_reason
    )
    assert (
        resolver.cached(
            "https://api.mistral.ai",
            f"{tokens.issuer}\0{tokens.client_id}\0{tokens.subject}",
            TenantSelection(),
        )
        is None
    )


@pytest.mark.asyncio
async def test_generation_bump_before_storage_clear_fences_discovery_and_401_retry(
    monkeypatch, tokens
):
    """``OidcService.clear()`` bumps ``_slot_generation`` before acquiring
    ``_lock`` and calling ``store.take()``, so storage still holds the old
    tokens during that window. Both a completing discovery and a 401 discovery
    retry must return ``reauthentication_required`` without returning stale
    tokens or triggering a refresh.
    """
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    old_tokens = tokens.model_copy(update={"session_id": "s1"})

    # Case 1: discovery succeeds after generation bump while storage still holds old_tokens.
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_discover(
        audience: str, id_token: str, workspace_id: str
    ) -> OidcTenant:
        del audience, id_token, workspace_id
        started.set()
        await release.wait()
        return OidcTenant("stale-org", "stale-ws")

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(slow_discover),
        id_token=lambda: old_tokens.id_token.get_secret_value(),
        stored_tokens=lambda: old_tokens,
    )
    pending = asyncio.create_task(provider.resolve(API))
    await asyncio.wait_for(started.wait(), 2)
    # Storage still returns ``old_tokens`` (pre-take() window).
    bump_oidc_slot_generation()
    release.set()

    assert await asyncio.wait_for(pending, 2) == PlatformCredentialRequired(
        reason="reauthentication_required"
    )

    # Case 2: discovery raises 401 after generation bump while storage still holds old_tokens.
    started_401 = asyncio.Event()
    release_401 = asyncio.Event()
    refresh_calls = 0

    async def slow_401_discover(
        audience: str, id_token: str, workspace_id: str
    ) -> OidcTenant:
        del audience, id_token, workspace_id
        started_401.set()
        await release_401.wait()
        raise OidcUnauthorized("refused")

    def unexpected_refresh(rejected_revision: str) -> str:
        nonlocal refresh_calls
        del rejected_revision
        refresh_calls += 1
        return "must-not-run"

    provider_401 = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(slow_401_discover),
        id_token=lambda: old_tokens.id_token.get_secret_value(),
        refresh_id_token=unexpected_refresh,
        stored_tokens=lambda: old_tokens,
    )
    pending_401 = asyncio.create_task(provider_401.resolve(API))
    await asyncio.wait_for(started_401.wait(), 2)
    bump_oidc_slot_generation()
    release_401.set()

    assert await asyncio.wait_for(pending_401, 2) == PlatformCredentialRequired(
        reason="reauthentication_required"
    )
    assert refresh_calls == 0


@pytest.mark.asyncio
async def test_benign_same_session_refresh_during_discovery_does_not_fail_snapshot(
    monkeypatch, tokens
):
    """A concurrent same-session token refresh (``save_if_current``) bumps the
    slot generation but NOT the session-invalidation generation, so an in-flight
    ``_snapshot`` workspace discovery succeeds rather than spuriously returning
    ``reauthentication_required``. An interactive re-login (``save()``) DOES
    bump the session generation and still fails the stale discovery.
    """
    import keyring

    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        clear_oidc_token_cache,
    )

    monkeypatch.undo()
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    stored: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(keyring, "get_password", lambda s, u: stored.get((s, u)))
    monkeypatch.setattr(
        keyring, "set_password", lambda s, u, v: stored.__setitem__((s, u), v)
    )
    clear_oidc_token_cache()
    store = OidcCredentialStore()
    initial = tokens.model_copy(update={"session_id": "s1"})
    await store.save(initial)

    # Case 1: benign same-session refresh via save_if_current during discovery.
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_discover(
        audience: str, id_token: str, workspace_id: str
    ) -> OidcTenant:
        del audience, id_token, workspace_id
        started.set()
        await release.wait()
        return OidcTenant("org-1", "ws-1")

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(slow_discover),
        id_token=lambda: initial.id_token.get_secret_value(),
        stored_tokens=lambda: initial,
    )
    pending = asyncio.create_task(provider.resolve(API))
    await asyncio.wait_for(started.wait(), 2)

    rotated = initial.model_copy(update={"access_token": SecretStr("rotated-access")})
    assert await store.save_if_current(rotated, expected=initial)
    release.set()

    resolved = await asyncio.wait_for(pending, 2)
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["x-external-organization-id"] == "org-1"

    # Case 2: interactive re-login via store.save() during discovery discards
    # the stale snapshot and returns ``transient`` (not ``reauthentication_required``)
    # when the new session is stored, so callers retry with the new session.
    started_relogin = asyncio.Event()
    release_relogin = asyncio.Event()

    async def slow_discover_relogin(
        audience: str, id_token: str, workspace_id: str
    ) -> OidcTenant:
        del audience, id_token, workspace_id
        started_relogin.set()
        await release_relogin.wait()
        return OidcTenant("org-stale", "ws-stale")

    provider_relogin = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(slow_discover_relogin),
        id_token=lambda: initial.id_token.get_secret_value(),
        stored_tokens=lambda: store._load(),
    )
    pending_relogin = asyncio.create_task(provider_relogin.resolve(API))
    await asyncio.wait_for(started_relogin.wait(), 2)

    newer_login = initial.model_copy(
        update={"session_id": "s2", "id_token": SecretStr("newer-id")}
    )
    await store.save(newer_login)
    release_relogin.set()

    assert await asyncio.wait_for(pending_relogin, 2) == PlatformCredentialRequired(
        reason="transient"
    )


@pytest.mark.asyncio
async def test_relogin_during_discovery_401_returns_transient_without_refreshing(
    monkeypatch, tokens
):
    """If a newer interactive sign-in lands while workspace discovery is in
    flight and the old discovery returns 401, ``_recover_unauthorized`` must
    not refresh the superseded session and must return ``transient`` rather
    than ``reauthentication_required``.
    """
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    old_tokens = tokens.model_copy(update={"session_id": "s1"})
    new_tokens = tokens.model_copy(
        update={"session_id": "s2", "id_token": SecretStr("newer-id")}
    )
    current: list[OidcTokens | None] = [old_tokens]
    started = asyncio.Event()
    release = asyncio.Event()
    refresh_calls = 0

    async def slow_401_discover(
        audience: str, id_token: str, workspace_id: str
    ) -> OidcTenant:
        del audience, id_token, workspace_id
        started.set()
        await release.wait()
        raise OidcUnauthorized("refused")

    def unexpected_refresh(rejected_revision: str) -> str:
        nonlocal refresh_calls
        del rejected_revision
        refresh_calls += 1
        return "must-not-run"

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(slow_401_discover),
        id_token=lambda: old_tokens.id_token.get_secret_value(),
        refresh_id_token=unexpected_refresh,
        stored_tokens=lambda: current[0],
    )
    pending = asyncio.create_task(provider.resolve(API))
    await asyncio.wait_for(started.wait(), 2)

    current[0] = new_tokens
    bump_oidc_slot_generation()
    release.set()

    assert await asyncio.wait_for(pending, 2) == PlatformCredentialRequired(
        reason="transient"
    )
    assert refresh_calls == 0


@pytest.mark.asyncio
async def test_concurrent_401_rejections_trigger_a_single_refresh(tokens):
    """Concurrent 401s for the same token revision must serialize behind the
    rejection lock and perform at most one refresh, returning the refreshed
    token to every caller without tripping the refresh loop guard.
    """
    current = [tokens]
    refresh_calls = 0
    refresh_started = threading.Event()
    release_refresh = threading.Event()

    def slow_refresh(rejected_revision: str) -> str:
        nonlocal refresh_calls
        del rejected_revision
        refresh_calls += 1
        refresh_started.set()
        release_refresh.wait(timeout=5.0)
        current[0] = current[0].model_copy(
            update={"id_token": SecretStr(f"refreshed-id-{refresh_calls}")}
        )
        return current[0].id_token.get_secret_value()

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(AsyncMock(side_effect=AssertionError("discovery"))),
        id_token=lambda: current[0].id_token.get_secret_value(),
        refresh_id_token=slow_refresh,
        stored_tokens=lambda: current[0],
    )
    sent = await provider.resolve(API)
    assert isinstance(sent, PlatformCredentialSnapshot)

    first = asyncio.create_task(
        provider.reject(API, observed=sent.identity, reason="http_unauthorized")
    )
    await asyncio.to_thread(refresh_started.wait, 2.0)
    assert refresh_started.is_set()
    others = [
        asyncio.create_task(
            provider.reject(API, observed=sent.identity, reason="http_unauthorized")
        )
        for _ in range(4)
    ]
    await asyncio.sleep(0.02)
    release_refresh.set()

    results = await asyncio.wait_for(asyncio.gather(first, *others), 5)
    assert refresh_calls == 1
    assert all(isinstance(r, PlatformCredentialSnapshot) for r in results)
    assert {
        r.headers["Authorization"]
        for r in results
        if isinstance(r, PlatformCredentialSnapshot)
    } == {"Bearer refreshed-id-1"}


@pytest.mark.asyncio
async def test_delayed_401_for_older_revision_after_rotation_does_not_invalidate_new_token(
    tokens,
):
    """A delayed 401 naming the pre-rotation revision must never refresh again
    or withhold the newly rotated token.
    """
    current = [tokens]
    refresh_calls = 0

    def refresh(rejected_revision: str) -> str:
        nonlocal refresh_calls
        del rejected_revision
        refresh_calls += 1
        current[0] = current[0].model_copy(
            update={"id_token": SecretStr(f"refreshed-id-{refresh_calls}")}
        )
        return current[0].id_token.get_secret_value()

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(AsyncMock(side_effect=AssertionError("discovery"))),
        id_token=lambda: current[0].id_token.get_secret_value(),
        refresh_id_token=refresh,
        stored_tokens=lambda: current[0],
    )
    old = await provider.resolve(API)
    assert isinstance(old, PlatformCredentialSnapshot)

    # First 401 rotates to refreshed-id-1.
    refreshed = await provider.reject(
        API, observed=old.identity, reason="http_unauthorized"
    )
    assert isinstance(refreshed, PlatformCredentialSnapshot)
    assert refresh_calls == 1

    # A late 401 still naming ``old`` arrives after rotation.
    late = await provider.reject(API, observed=old.identity, reason="http_unauthorized")
    assert late == refreshed
    assert refresh_calls == 1
    assert await provider.resolve(API) == refreshed


@pytest.mark.asyncio
async def test_unauthorized_after_refresh_stops_sending_across_all_targets(tokens):
    """When a refreshed token is refused with 401 on endpoint A, endpoint B must
    also receive ``unauthorized_after_refresh`` instead of sending the refused
    token or triggering another refresh.
    """
    chat = PlatformCredentialTarget(base_url="https://chat.mistral.ai")
    console = PlatformCredentialTarget(base_url="https://console.mistral.ai")
    provider, current = _provider(tokens, refresh_succeeds=True)

    sent = await provider.resolve(API)
    assert isinstance(sent, PlatformCredentialSnapshot)
    refreshed = await provider.reject(
        API, observed=sent.identity, reason="http_unauthorized"
    )
    assert isinstance(refreshed, PlatformCredentialSnapshot)

    # Endpoint A rejects the refreshed token.
    refused = await provider.reject(
        API, observed=refreshed.identity, reason="http_unauthorized"
    )
    expected = PlatformCredentialRequired(
        reason="unauthorized_after_refresh", observed_revision=refreshed.revision
    )
    assert refused == expected

    # Endpoints B and C also refuse to send the token and never trigger another refresh.
    assert await provider.resolve(chat) == expected
    assert await provider.resolve(console) == expected
    assert (
        await provider.reject(
            chat, observed=refreshed.identity, reason="http_unauthorized"
        )
        == expected
    )
    assert current[0].id_token.get_secret_value() == "refreshed-id-1"


@pytest.mark.asyncio
async def test_stale_401_does_not_reset_unauthorized_after_refresh_guard(tokens):
    """If the refreshed token has already been refused (``unauthorized_after_refresh``),
    a late 401 for the pre-refresh revision must not trigger another refresh or
    clear the loop guard.
    """
    provider, current = _provider(tokens, refresh_succeeds=True)
    old = await provider.resolve(API)
    assert isinstance(old, PlatformCredentialSnapshot)

    refreshed = await provider.reject(
        API, observed=old.identity, reason="http_unauthorized"
    )
    assert isinstance(refreshed, PlatformCredentialSnapshot)

    refused = await provider.reject(
        API, observed=refreshed.identity, reason="http_unauthorized"
    )
    expected = PlatformCredentialRequired(
        reason="unauthorized_after_refresh", observed_revision=refreshed.revision
    )
    assert refused == expected

    # Late 401 for the older revision must keep the refused-after-refresh state.
    late = await provider.reject(API, observed=old.identity, reason="http_unauthorized")
    assert late == expected
    assert await provider.resolve(API) == expected
    assert current[0].id_token.get_secret_value() == "refreshed-id-1"


@pytest.mark.asyncio
async def test_concurrent_401s_on_refreshed_token_never_trigger_second_refresh(tokens):
    """Concurrent 401s for the refreshed token must all see
    ``unauthorized_after_refresh`` and never start a second refresh.
    """
    provider, current = _provider(tokens, refresh_succeeds=True)
    old = await provider.resolve(API)
    assert isinstance(old, PlatformCredentialSnapshot)
    refreshed = await provider.reject(
        API, observed=old.identity, reason="http_unauthorized"
    )
    assert isinstance(refreshed, PlatformCredentialSnapshot)

    results = await asyncio.gather(
        *(
            provider.reject(
                API, observed=refreshed.identity, reason="http_unauthorized"
            )
            for _ in range(5)
        )
    )
    expected = PlatformCredentialRequired(
        reason="unauthorized_after_refresh", observed_revision=refreshed.revision
    )
    assert results == [expected] * 5
    assert current[0].id_token.get_secret_value() == "refreshed-id-1"


@pytest.mark.asyncio
async def test_concurrent_401s_trigger_single_refresh_when_refresh_fails(tokens):
    """When N concurrent 401s arrive for the same revision and refresh fails
    with ``OidcError``, queued callers must see the withheld ``rejected``
    result directly without re-calling ``_refresh()``.
    """
    refresh_calls = 0
    refresh_started = threading.Event()
    release_refresh = threading.Event()

    def failing_refresh(rejected_revision: str) -> str:
        nonlocal refresh_calls
        del rejected_revision
        refresh_calls += 1
        refresh_started.set()
        release_refresh.wait(timeout=5.0)
        raise OidcError("OIDC re-login required: refresh token revoked")

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(AsyncMock(side_effect=AssertionError("discovery"))),
        id_token=lambda: tokens.id_token.get_secret_value(),
        refresh_id_token=failing_refresh,
        stored_tokens=lambda: tokens,
    )
    sent = await provider.resolve(API)
    assert isinstance(sent, PlatformCredentialSnapshot)

    first = asyncio.create_task(
        provider.reject(API, observed=sent.identity, reason="http_unauthorized")
    )
    await asyncio.to_thread(refresh_started.wait, 2.0)
    assert refresh_started.is_set()
    others = [
        asyncio.create_task(
            provider.reject(API, observed=sent.identity, reason="http_unauthorized")
        )
        for _ in range(4)
    ]
    await asyncio.sleep(0.02)
    release_refresh.set()

    results = await asyncio.wait_for(asyncio.gather(first, *others), 5)
    expected = PlatformCredentialRequired(
        reason="rejected", observed_revision=sent.revision
    )
    assert results == [expected] * 5
    assert refresh_calls == 1


@pytest.mark.asyncio
async def test_session_generation_advance_clears_stale_withholding_without_invalidate(
    tokens, monkeypatch
):
    """Standalone ``CliOidcPlatformCredentialProvider`` instances auto-clear
    stale ``_withheld``, ``_withheld_after_refresh``, ``_refreshed``, and cached
    tenants when ``oidc_session_generation()`` advances (e.g. logout/re-login).
    """
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    discoveries = 0

    async def discover(_audience: str, _token: str, selection: TenantSelection):
        nonlocal discoveries
        discoveries += 1
        return OidcTenant(
            organization_id=f"org-{discoveries}", workspace_id=f"ws-{discoveries}"
        )

    provider, _ = _provider(
        tokens, refresh_succeeds=True, discover=AsyncMock(side_effect=discover)
    )
    old = await provider.resolve(API)
    assert isinstance(old, PlatformCredentialSnapshot)
    assert old.headers["x-external-organization-id"] == "org-1"
    refreshed = await provider.reject(
        API, observed=old.identity, reason="http_unauthorized"
    )
    assert isinstance(refreshed, PlatformCredentialSnapshot)
    refused = await provider.reject(
        API, observed=refreshed.identity, reason="http_unauthorized"
    )
    assert refused == PlatformCredentialRequired(
        reason="unauthorized_after_refresh", observed_revision=refreshed.revision
    )
    assert await provider.resolve(API) == refused

    # Advance session generation without explicitly calling provider.invalidate().
    bump_oidc_slot_generation()

    resolved = await provider.resolve(API)
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.revision == refreshed.revision
    assert resolved.headers["x-external-organization-id"] == "org-2"
    assert discoveries == 2


@pytest.mark.asyncio
async def test_session_generation_sync_only_invalidates_cli_users_tenant_on_shared_resolver(
    tokens, monkeypatch
):
    """Advancing ``oidc_session_generation()`` on a CLI provider sharing an
    ``OidcTenantResolver`` with another connection (e.g. Desktop) must
    invalidate only the CLI user's cached tenant, leaving unrelated users'
    cached tenants untouched.
    """
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    discover = AsyncMock(
        side_effect=[
            OidcTenant("desktop-org", "desktop-ws"),
            OidcTenant("cli-org-1", "cli-ws-1"),
            OidcTenant("cli-org-2", "cli-ws-2"),
        ]
    )
    shared_tenants = OidcTenantResolver(discover)
    desktop_principal = "https://auth.mistral.ai\0desktop\0desktop-user"
    cli_principal = f"{tokens.issuer}\0{tokens.client_id}\0{tokens.subject}"

    # Populate an unrelated Desktop user's tenant in the shared resolver.
    await shared_tenants.resolve(
        "https://api.mistral.ai", desktop_principal, "desktop-token", TenantSelection()
    )
    assert shared_tenants.cached(
        "https://api.mistral.ai", desktop_principal, TenantSelection()
    ) == OidcTenant("desktop-org", "desktop-ws")

    provider = CliOidcPlatformCredentialProvider(
        shared_tenants,
        id_token=lambda: tokens.id_token.get_secret_value(),
        stored_tokens=lambda: tokens,
    )
    first = await provider.resolve(API)
    assert isinstance(first, PlatformCredentialSnapshot)
    assert first.headers["x-external-organization-id"] == "cli-org-1"

    # CLI session generation advances (e.g. CLI logout/re-login).
    bump_oidc_slot_generation()
    second = await provider.resolve(API)
    assert isinstance(second, PlatformCredentialSnapshot)
    assert second.headers["x-external-organization-id"] == "cli-org-2"

    # CLI user's tenant was re-discovered, while Desktop user's cache stayed intact.
    assert shared_tenants.cached(
        "https://api.mistral.ai", desktop_principal, TenantSelection()
    ) == OidcTenant("desktop-org", "desktop-ws")
    assert shared_tenants.cached(
        "https://api.mistral.ai", cli_principal, TenantSelection()
    ) == OidcTenant("cli-org-2", "cli-ws-2")
    assert discover.await_count == 3


@pytest.mark.asyncio
async def test_default_resolver_invalidates_on_generation_advance_even_without_last_user(
    tokens, monkeypatch
):
    from vibe.setup.auth import _oidc_tenant
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        default_cli_tenant_resolver,
    )

    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    discover = AsyncMock(
        side_effect=[OidcTenant("org-1", "ws-1"), OidcTenant("org-2", "ws-2")]
    )
    monkeypatch.setattr(_oidc_tenant, "discover_tenant", discover)

    resolver = default_cli_tenant_resolver()
    provider_a = CliOidcPlatformCredentialProvider(
        resolver,
        id_token=lambda: tokens.id_token.get_secret_value(),
        stored_tokens=lambda: tokens,
    )
    # Constructed before logout, never resolved yet (_last_user is None).
    provider_b = CliOidcPlatformCredentialProvider(
        resolver,
        id_token=lambda: tokens.id_token.get_secret_value(),
        stored_tokens=lambda: tokens,
    )
    first = await provider_a.resolve(API)
    assert isinstance(first, PlatformCredentialSnapshot)
    assert first.headers["x-external-organization-id"] == "org-1"

    bump_oidc_slot_generation()
    # provider_b has _last_user is None, yet must still invalidate the default resolver.
    second = await provider_b.resolve(API)
    assert isinstance(second, PlatformCredentialSnapshot)
    assert second.headers["x-external-organization-id"] == "org-2"
    assert discover.await_count == 2


@pytest.mark.asyncio
async def test_snapshot_leaves_principal_none_when_subject_is_empty(tokens):
    no_subject = tokens.model_copy(update={"subject": ""})
    provider, _ = _provider(no_subject)
    resolved = await provider.resolve(API)
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.principal is None


@pytest.mark.asyncio
async def test_offline_discovery_failure_is_transient(monkeypatch, tokens):
    import httpx2

    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    discover = AsyncMock(
        side_effect=httpx2.ConnectError(
            "offline", request=httpx2.Request("GET", "https://api.mistral.ai")
        )
    )
    provider, _ = _provider(tokens, discover)
    assert await provider.resolve(API) == PlatformCredentialRequired(reason="transient")


@pytest.mark.asyncio
async def test_transient_refresh_failure_in_resolve_is_transient(tokens):
    def offline() -> str:
        raise OidcError(
            "OIDC credential resolution temporarily unavailable; retry later",
            reason="network_error",
        )

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(), id_token=offline, stored_tokens=lambda: tokens
    )
    assert await provider.resolve(API) == PlatformCredentialRequired(reason="transient")


@pytest.mark.asyncio
async def test_transient_refresh_failure_in_reject_is_transient_without_withholding(
    tokens,
):
    first_token = tokens.id_token.get_secret_value()
    current = [tokens]
    fail_refresh = [True]
    now = [100.0]
    refresh_calls = 0

    def refresh(_rejected_revision: str) -> str:
        nonlocal refresh_calls
        refresh_calls += 1
        if fail_refresh[0]:
            raise OidcError(
                "OIDC credential resolution temporarily unavailable; retry later",
                reason="network_error",
            )
        refreshed = tokens.model_copy(update={"id_token": SecretStr("fresh-id-token")})
        current[0] = refreshed
        return refreshed.id_token.get_secret_value()

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1", "ws-1"))),
        id_token=lambda: current[0].id_token.get_secret_value(),
        refresh_id_token=refresh,
        stored_tokens=lambda: current[0],
        clock=lambda: now[0],
    )
    snap = await provider.resolve(API)
    assert isinstance(snap, PlatformCredentialSnapshot)
    assert snap.revision == sha256(first_token.encode()).hexdigest()

    transient = await provider.reject(
        API, observed=snap.identity, reason="http_unauthorized"
    )
    assert transient == PlatformCredentialRequired(
        reason="transient", observed_revision=snap.revision
    )
    assert refresh_calls == 1

    # Within the retry cooldown, resolve() returns transient without another
    # network refresh or returning the refused token unchanged.
    still_offline = await provider.resolve(API)
    assert still_offline == PlatformCredentialRequired(
        reason="transient", observed_revision=snap.revision
    )
    assert refresh_calls == 1

    # Once back online and past the cooldown, resolve() retries and recovers.
    fail_refresh[0] = False
    now[0] += 10.0
    recovered = await provider.resolve(API)
    assert isinstance(recovered, PlatformCredentialSnapshot)
    assert recovered.headers["Authorization"] == "Bearer fresh-id-token"
    assert refresh_calls == 2


@pytest.mark.asyncio
async def test_concurrent_offline_rejects_and_resolves_trigger_a_single_refresh(tokens):
    now = [100.0]
    refresh_calls = 0
    refresh_started = threading.Event()
    release_refresh = threading.Event()

    def slow_offline_refresh(_rejected_revision: str) -> str:
        nonlocal refresh_calls
        refresh_calls += 1
        refresh_started.set()
        release_refresh.wait(timeout=5.0)
        raise OidcError(
            "OIDC credential resolution temporarily unavailable; retry later",
            reason="network_error",
        )

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1", "ws-1"))),
        id_token=lambda: tokens.id_token.get_secret_value(),
        refresh_id_token=slow_offline_refresh,
        stored_tokens=lambda: tokens,
        clock=lambda: now[0],
    )
    snap = await provider.resolve(API)
    assert isinstance(snap, PlatformCredentialSnapshot)
    expected = PlatformCredentialRequired(
        reason="transient", observed_revision=snap.revision
    )

    # 3 concurrent 401s while offline must share one refresh attempt.
    first = asyncio.create_task(
        provider.reject(API, observed=snap.identity, reason="http_unauthorized")
    )
    await asyncio.to_thread(refresh_started.wait, 2.0)
    assert refresh_started.is_set()
    others = [
        asyncio.create_task(
            provider.reject(API, observed=snap.identity, reason="http_unauthorized")
        )
        for _ in range(2)
    ]
    await asyncio.sleep(0.02)
    release_refresh.set()

    reject_results = await asyncio.wait_for(asyncio.gather(first, *others), 5)
    assert reject_results == [expected] * 3
    assert refresh_calls == 1

    # Even after the cooldown passes, 10 concurrent resolve() calls for the
    # pending revision must trigger exactly one refresh attempt.
    now[0] += 10.0
    refresh_started.clear()
    release_refresh.clear()

    first_resolve = asyncio.create_task(provider.resolve(API))
    await asyncio.to_thread(refresh_started.wait, 2.0)
    assert refresh_started.is_set()
    other_resolves = [asyncio.create_task(provider.resolve(API)) for _ in range(9)]
    await asyncio.sleep(0.02)
    release_refresh.set()

    resolve_results = await asyncio.wait_for(
        asyncio.gather(first_resolve, *other_resolves), 5
    )
    assert resolve_results == [expected] * 10
    assert refresh_calls == 2


@pytest.mark.asyncio
async def test_pending_refresh_is_scoped_per_target(tokens):
    console = PlatformCredentialTarget(base_url="https://console.mistral.ai")
    fail_mode = ["transient"]
    now = [100.0]

    def refresh(_rejected_revision: str) -> str:
        if fail_mode[0] == "transient":
            raise OidcError(
                "OIDC credential resolution temporarily unavailable; retry later",
                reason="network_error",
            )
        raise OidcError("OIDC re-login required: refresh token rejected")

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1", "ws-1"))),
        id_token=lambda: tokens.id_token.get_secret_value(),
        refresh_id_token=refresh,
        stored_tokens=lambda: tokens,
        clock=lambda: now[0],
    )
    snap = await provider.resolve(API)
    assert isinstance(snap, PlatformCredentialSnapshot)

    # API target rejects while offline -> pending refresh recorded for API only.
    assert await provider.reject(
        API, observed=snap.identity, reason="http_unauthorized"
    ) == PlatformCredentialRequired(reason="transient", observed_revision=snap.revision)

    # Another target (console) is unaffected and does not clear API's pending
    # refresh or leave API un-withheld.
    console_snap = await provider.resolve(console)
    assert isinstance(console_snap, PlatformCredentialSnapshot)

    # When API retries after cooldown and refresh permanently fails, API is
    # withheld as rejected.
    fail_mode[0] = "permanent"
    now[0] += 10.0
    assert await provider.resolve(API) == PlatformCredentialRequired(
        reason="rejected", observed_revision=snap.revision
    )
    assert await provider.resolve(API) == PlatformCredentialRequired(
        reason="rejected", observed_revision=snap.revision
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "env_vars",
    [
        {"VIBE_CLI_OIDC_ORGANIZATION_ID": "env-org"},
        {"VIBE_CLI_OIDC_WORKSPACE_ID": "env-ws"},
        {
            "VIBE_CLI_OIDC_ORGANIZATION_ID": "env-org",
            "VIBE_CLI_OIDC_WORKSPACE_ID": "env-ws",
        },
    ],
)
async def test_env_override_does_not_overwrite_persisted_tenant(
    monkeypatch, tokens, env_vars
):
    from vibe.setup.auth._oidc_credentials import OidcTenant as StoredOidcTenant

    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    for k, v in env_vars.items():
        monkeypatch.setenv(k, v)

    existing = StoredOidcTenant(
        selection="", organization_id="persisted-org", workspace_id="persisted-ws"
    )
    stored = tokens.model_copy(update={"tenant": existing})
    saved: list[StoredOidcTenant] = []
    discover = AsyncMock(return_value=OidcTenant("discovered-org", "env-ws"))
    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(discover),
        id_token=lambda: stored.id_token.get_secret_value(),
        stored_tokens=lambda: stored,
        save_tenant=lambda _t, tenant, _gen: saved.append(tenant),
    )

    resolved = await provider.resolve(API)
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert saved == []
    assert stored.tenant == existing


def test_save_tenant_bump_session_generation_advances_session_generation(monkeypatch):
    import time

    from pydantic import SecretStr

    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcTenant as StoredOidcTenant,
        OidcTokens,
        oidc_session_generation,
    )

    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    fresh_tokens = OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="client-id",
        audience="https://api.mistral.ai",
        subject="user",
        access_token=SecretStr("access-secret"),
        refresh_token=SecretStr("refresh-secret"),
        id_token=SecretStr("id-token"),
        id_token_expires_at=time.time() + 3600,
        expires_at=time.time() + 3600,
    )
    store = OidcCredentialStore()
    store._save_locked(fresh_tokens)
    before = oidc_session_generation()

    assert (
        store.save_tenant(
            fresh_tokens,
            StoredOidcTenant(
                selection="", organization_id="org-1", workspace_id="ws-1"
            ),
        )
        is True
    )
    assert oidc_session_generation() == before

    assert (
        store.save_tenant(
            fresh_tokens,
            StoredOidcTenant(
                selection="", organization_id="org-2", workspace_id="ws-2"
            ),
            bump_session_generation=True,
        )
        is True
    )
    assert oidc_session_generation() == before + 1
    reloaded = store._reload()
    assert reloaded is not None
    assert reloaded.tenant == StoredOidcTenant(
        selection="", organization_id="org-2", workspace_id="ws-2"
    )
    store._clear_locked()
    assert (
        store.save_tenant(
            fresh_tokens,
            StoredOidcTenant(
                selection="", organization_id="org-3", workspace_id="ws-3"
            ),
            bump_session_generation=True,
        )
        is False
    )


@pytest.mark.asyncio
async def test_tenant_switch_during_discovery_returns_transient_instead_of_reauth(
    monkeypatch, tokens
):
    from vibe.setup.auth._oidc_credentials import (
        OidcTenant as StoredOidcTenant,
        bump_oidc_slot_generation,
    )

    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    current = [tokens]

    async def discover(_aud: str, _tok: str, _ws: str) -> OidcTenant:
        # Simulate explicit tenant switch on the same session while discovery ran.
        current[0] = current[0].model_copy(
            update={
                "tenant": StoredOidcTenant(
                    selection="", organization_id="org-new", workspace_id="ws-new"
                )
            }
        )
        bump_oidc_slot_generation()
        return OidcTenant("org-old", "ws-old")

    provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(discover),
        id_token=lambda: current[0].id_token.get_secret_value(),
        stored_tokens=lambda: current[0],
    )
    assert await provider.resolve(API) == PlatformCredentialRequired(reason="transient")


@pytest.mark.asyncio
async def test_custom_issuer_id_token_attaches_only_to_configured_origins(
    monkeypatch, tokens
):
    import respx

    from vibe.core.platform_auth import (
        MistralPlatformHTTPClient,
        PlatformCredentialUnavailable,
        is_mistral_platform_host,
    )

    issuer = "https://auth.acme.example/realms/mistral"
    audience = "https://api.acme.example"
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", issuer)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", audience)
    monkeypatch.setenv(
        "VIBE_CLI_OIDC_WEB_ORIGINS",
        "https://chat.acme.example, https://console.acme.example:8443",
    )
    monkeypatch.setenv(
        "VIBE_CLI_OIDC_REGIONAL_API_ORIGINS", "https://api.eu.acme.example"
    )
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "acme-org")

    custom_tokens = tokens.model_copy(
        update={
            "issuer": issuer,
            "client_id": "vibe-cli",
            "audience": audience,
            "access_token": SecretStr("acme-access-unused"),
            "id_token": SecretStr("acme-id-token-1"),
        }
    )
    provider, _ = _provider(custom_tokens)

    assert is_mistral_platform_host("https://chat.acme.example/api") is True
    assert is_mistral_platform_host("https://api.eu.acme.example/v1") is True
    assert is_mistral_platform_host("https://auth.acme.example/api") is False

    with respx.mock(assert_all_called=False) as router:
        chat_route = router.get("https://chat.acme.example/api/ping").respond(200)
        regional_route = router.get("https://api.eu.acme.example/v1/ping").respond(200)
        issuer_route = router.get("https://auth.acme.example/api/ping").respond(200)

        for base_url, route in (
            ("https://chat.acme.example/api", chat_route),
            ("https://api.eu.acme.example/v1", regional_route),
        ):
            async with MistralPlatformHTTPClient(
                base_url=base_url, credentials=provider
            ) as client:
                resp = await client.get("/ping")
                assert resp.status_code == 200
            assert route.called
            assert route.calls.last.request.headers["Authorization"] == (
                "Bearer acme-id-token-1"
            )
            assert (
                route.calls.last.request.headers["x-external-organization-id"]
                == "acme-org"
            )

        async with MistralPlatformHTTPClient(
            base_url="https://auth.acme.example/api", credentials=provider
        ) as client:
            with pytest.raises(PlatformCredentialUnavailable) as exc_info:
                await client.get("/ping")
            assert exc_info.value.required == PlatformCredentialRequired(
                reason="invalid"
            )
        assert not issuer_route.called

    # Empty audience without configured origins rejects every destination with no HTTP.
    monkeypatch.delenv("VIBE_CLI_OIDC_AUDIENCE", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WEB_ORIGINS", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_REGIONAL_API_ORIGINS", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    with respx.mock(assert_all_mocked=True) as router:
        result = await provider.resolve(
            PlatformCredentialTarget(base_url="https://auth.acme.example/api")
        )
        assert result == PlatformCredentialRequired(reason="invalid")
        assert len(router.calls) == 0
