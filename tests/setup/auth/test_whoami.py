from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from tests.stubs.fake_account_gateway import FakeAccountGateway
from tests.stubs.fake_platform_credentials import FakePlatformCredentials
from vibe.app_server.models import AccountPlanKind
from vibe.core.config import DEFAULT_PROVIDERS, ProviderConfig
from vibe.core.paths import API_KEY_SCOPE_CACHE_FILE, WHOAMI_CACHE_FILE
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider
from vibe.core.platform_auth._api_key import api_key_principal
from vibe.setup.auth.whoami import (
    _API_KEY_SCOPE_MAX_ENTRIES,
    _WHOAMI_CACHE_TTL_SECONDS,
    UNKNOWN_API_KEY_SCOPE,
    AccountGatewayUnauthorized,
    AccountGatewayUnavailable,
    ApiKeyScopeClassification,
    HttpAccountGateway,
    SharedAccountGateway,
    WhoAmICache,
    WhoAmIResult,
    clear_all_cached_whoami,
    clear_api_key_scope,
    clear_api_key_scope_if_different,
    clear_cached_whoami,
    fetch_whoami,
    load_api_key_scope,
    load_cached_whoami,
    resolve_tenant_domains,
    store_cached_whoami,
)


def _key(api_key: str) -> ApiKeyPlatformCredentialProvider:
    return ApiKeyPlatformCredentialProvider.from_api_key(api_key)


def _mistral_provider() -> ProviderConfig:
    return DEFAULT_PROVIDERS[0]


@pytest.mark.asyncio
async def test_fetch_whoami_returns_result_on_success(respx_mock) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "API",
                "plan_name": "FREE",
                "api_base": "https://api.acme",
                "vibe_base": "https://chat.acme",
            },
        )
    )

    result = await fetch_whoami("https://console.test", _key("secret"))

    assert result == WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="FREE",
        api_base="https://api.acme",
        vibe_base="https://chat.acme",
    )
    assert result is not None
    assert result.can_access_private_resources is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "expected"),
    [("shared_only", False), ("personal_and_shared", True), ("future_scope", None)],
)
async def test_fetch_whoami_maps_primitive_access_scope(
    respx_mock, scope: str, expected: bool | None
) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "API",
                "plan_name": "FREE",
                "primitive_access_scope": scope,
            },
        )
    )

    result = await fetch_whoami("https://console.test", _key("secret"))

    assert result is not None
    assert result.can_access_private_resources is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_scope", "expected"),
    [
        ("vibe", "vibe"),
        (" VIBE ", "vibe"),
        ("workspace", "workspace"),
        ("codestral", "codestral"),
        ("future_scope", "future_scope"),
        # Absent / null / blank normalize to None (legacy backend fallback).
        ("", None),
        ("   ", None),
        (None, None),
        # Present-but-malformed non-string values map to the fail-closed sentinel.
        (123, UNKNOWN_API_KEY_SCOPE),
        (True, UNKNOWN_API_KEY_SCOPE),
        (["vibe"], UNKNOWN_API_KEY_SCOPE),
        ({"scope": "vibe"}, UNKNOWN_API_KEY_SCOPE),
    ],
)
async def test_fetch_whoami_parses_api_key_scope(
    respx_mock, raw_scope: object, expected: str | None
) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "CHAT",
                "plan_name": "INDIVIDUAL",
                "api_key_scope": raw_scope,
            },
        )
    )

    result = await fetch_whoami("https://console.test", _key("secret"))

    assert result is not None
    assert result.api_key_scope == expected


@pytest.mark.asyncio
async def test_fetch_whoami_tolerates_missing_api_key_scope_from_older_backend(
    respx_mock,
) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200, json={"plan_type": "CHAT", "plan_name": "INDIVIDUAL"}
        )
    )

    result = await fetch_whoami("https://console.test", _key("secret"))

    assert result is not None
    assert result.api_key_scope is None
    assert result.is_vibe_api_key is None
    assert result.is_vibe_api_key_malformed is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_value", "expected_value", "expected_malformed"),
    [
        (True, True, False),
        (False, False, False),
        (None, None, False),
        ("true", False, True),
        ("false", False, True),
        ("vibe", False, True),
        ("", False, True),
        (1, False, True),
        (0, False, True),
        ([], False, True),
        ([True], False, True),
        ({}, False, True),
    ],
)
async def test_fetch_whoami_parses_is_vibe_api_key_strictly(
    respx_mock, raw_value: object, expected_value: bool | None, expected_malformed: bool
) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "CHAT",
                "plan_name": "INDIVIDUAL",
                "is_vibe_api_key": raw_value,
            },
        )
    )

    result = await fetch_whoami("https://console.test", _key("secret"))

    assert result is not None
    assert result.is_vibe_api_key is expected_value
    assert result.is_vibe_api_key_malformed is expected_malformed


@pytest.mark.asyncio
async def test_fetch_whoami_ignores_account_context_field_on_whoami(respx_mock) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "API",
                "plan_name": "FREE",
                "can_access_private_resources": True,
            },
        )
    )

    result = await fetch_whoami("https://console.test", _key("secret"))

    assert result is not None
    assert result.can_access_private_resources is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403])
async def test_fetch_whoami_returns_none_on_unauthorized(
    respx_mock, status_code: int
) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(status_code)
    )

    assert await fetch_whoami("https://console.test", _key("bad")) is None


@pytest.mark.asyncio
async def test_fetch_whoami_returns_none_on_server_error(respx_mock) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(500)
    )

    assert await fetch_whoami("https://console.test", _key("secret")) is None


@pytest.mark.asyncio
async def test_fetch_whoami_returns_none_on_invalid_json(respx_mock) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(200, text="not-json")
    )

    assert await fetch_whoami("https://console.test", _key("secret")) is None


@pytest.mark.asyncio
async def test_fetch_whoami_returns_none_on_network_error(respx_mock) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        side_effect=httpx.ConnectError("boom")
    )

    assert await fetch_whoami("https://console.test", _key("secret")) is None


@pytest.mark.asyncio
async def test_http_account_gateway_maps_network_error(respx_mock) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        side_effect=httpx.ConnectError("boom")
    )

    with pytest.raises(AccountGatewayUnavailable):
        await HttpAccountGateway().read(
            base_url="https://console.test", credentials=_key("secret")
        )


@pytest.mark.asyncio
async def test_http_account_gateway_raises_unauthorized_for_401(respx_mock) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(401)
    )

    with pytest.raises(AccountGatewayUnauthorized):
        await HttpAccountGateway().read(
            base_url="https://console.test", credentials=_key("secret")
        )


@pytest.mark.asyncio
async def test_http_account_gateway_raises_unauthorized_for_a_non_ascii_key(
    respx_mock,
) -> None:
    route = respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(200)
    )

    with pytest.raises(AccountGatewayUnauthorized):
        await HttpAccountGateway().read(
            base_url="https://console.test", credentials=_key("clé-secret")
        )
    assert not route.called


@pytest.mark.asyncio
async def test_resolve_tenant_domains_returns_inputs_when_whoami_unreachable(
    respx_mock,
) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(500)
    )
    provider = _mistral_provider()

    new_provider, new_vibe = await resolve_tenant_domains(
        provider, "https://console.test", "secret", "https://vibe.old"
    )

    assert new_provider is provider
    assert new_vibe == "https://vibe.old"


@pytest.mark.asyncio
async def test_resolve_tenant_domains_returns_inputs_when_domains_missing(
    respx_mock,
) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(200, json={"plan_type": "API", "plan_name": "FREE"})
    )
    provider = _mistral_provider()

    new_provider, new_vibe = await resolve_tenant_domains(
        provider, "https://console.test", "secret", "https://vibe.old"
    )

    assert new_provider is provider
    assert new_vibe == "https://vibe.old"


@pytest.mark.asyncio
async def test_resolve_tenant_domains_applies_api_and_chat(respx_mock) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "API",
                "plan_name": "FREE",
                "api_base": "https://api.tenant.corp/",
                "vibe_base": "https://chat.tenant.corp/",
            },
        )
    )
    provider = _mistral_provider()

    new_provider, new_vibe = await resolve_tenant_domains(
        provider, "https://console.test", "secret", "https://vibe.old"
    )

    assert new_provider.api_base == "https://api.tenant.corp/v1"
    assert new_vibe == "https://chat.tenant.corp"


@pytest.mark.asyncio
async def test_resolve_tenant_domains_ignores_only_chat_when_api_missing(
    respx_mock,
) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "API",
                "plan_name": "FREE",
                "vibe_base": "https://chat.tenant.corp",
            },
        )
    )
    provider = _mistral_provider()

    new_provider, new_vibe = await resolve_tenant_domains(
        provider, "https://console.test", "secret", "https://vibe.old"
    )

    assert new_provider is provider  # untouched
    assert new_vibe == "https://chat.tenant.corp"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.tenant.corp",  # non-https
        "ftp://api.tenant.corp",  # wrong scheme
        "https://good.corp/../evil.corp",  # path traversal
        "not-a-url",  # missing scheme + host
        "https://",  # empty netloc
    ],
)
async def test_resolve_tenant_domains_rejects_hostile_api_url(
    respx_mock, bad_url: str
) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "API",
                "plan_name": "FREE",
                "api_base": bad_url,
                "vibe_base": "https://chat.tenant.corp",
            },
        )
    )
    provider = _mistral_provider()

    new_provider, new_vibe = await resolve_tenant_domains(
        provider, "https://console.test", "secret", "https://vibe.old"
    )

    # api_base was rejected → provider unchanged, but valid vibe_base still applies
    assert new_provider.api_base == provider.api_base
    assert new_vibe == "https://chat.tenant.corp"


@pytest.mark.asyncio
async def test_resolve_tenant_domains_rejects_hostile_chat_url(respx_mock) -> None:
    respx_mock.get("https://console.test/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "API",
                "plan_name": "FREE",
                "api_base": "https://api.tenant.corp",
                "vibe_base": "http://chat.tenant.corp",  # non-https
            },
        )
    )
    provider = _mistral_provider()

    new_provider, new_vibe = await resolve_tenant_domains(
        provider, "https://console.test", "secret", "https://vibe.old"
    )

    assert new_provider.api_base == "https://api.tenant.corp/v1"
    assert new_vibe == "https://vibe.old"  # vibe_base rejected → unchanged


@pytest.mark.asyncio
async def test_resolve_tenant_domains_adopts_whoami_hosts_with_origin_rewrite_on(
    respx_mock,
) -> None:
    # Contract: /whoami (dashboard/users/code/vibe_routes.py) returns the
    # tenant's own API/chat hosts from dedicated-deployment routing, not a
    # public default. The origin-rewrite flag only re-homes the browser
    # sign-in URL; it must not suppress adoption of whoami's api_base/vibe_base.
    # Regression: a prior flag-based skip discarded real tenant data here.
    respx_mock.get("https://connector.acme:443/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "API",
                "plan_name": "FREE",
                "api_base": "https://api.tenant.acme",
                "vibe_base": "https://chat.tenant.acme",
            },
        )
    )
    provider = _mistral_provider().model_copy(
        update={
            "api_base": "https://connector.acme:443/v1",
            "browser_auth_allow_origin_rewrite": True,
        }
    )

    new_provider, new_vibe = await resolve_tenant_domains(
        provider, "https://connector.acme:443", "secret", "https://vibe.configured"
    )

    assert new_provider.api_base == "https://api.tenant.acme/v1"
    assert new_vibe == "https://chat.tenant.acme"


@pytest.mark.asyncio
async def test_resolve_tenant_domains_adopts_only_api_base_with_origin_rewrite_on(
    respx_mock,
) -> None:
    # Per-field contract: whoami may advertise only api_base (vibe_base absent).
    # Adoption is per-field — api_base is updated, vibe_base_url is returned
    # unchanged (not defaulted). Pins the partial-response shape under the
    # origin-rewrite flag so the skip cannot reappear for a subset of fields.
    respx_mock.get("https://connector.acme:443/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "API",
                "plan_name": "FREE",
                "api_base": "https://api.tenant.acme",
            },
        )
    )
    provider = _mistral_provider().model_copy(
        update={
            "api_base": "https://connector.acme:443/v1",
            "browser_auth_allow_origin_rewrite": True,
        }
    )

    new_provider, new_vibe = await resolve_tenant_domains(
        provider, "https://connector.acme:443", "secret", "https://vibe.configured"
    )

    assert new_provider.api_base == "https://api.tenant.acme/v1"
    assert new_vibe == "https://vibe.configured"


@pytest.mark.asyncio
async def test_resolve_tenant_domains_preserves_api_base_when_opted_in(
    respx_mock,
) -> None:
    # Split-horizon opt-out: the configured api_base is a proxy the CLI must
    # keep using even though whoami advertises the tenant's public host. The
    # chat URL is still adopted.
    respx_mock.get("https://connector.acme:443/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "API",
                "plan_name": "FREE",
                "api_base": "https://api.tenant.acme",
                "vibe_base": "https://chat.tenant.acme",
            },
        )
    )
    provider = _mistral_provider().model_copy(
        update={"api_base": "https://connector.acme:443/v1", "preserve_api_base": True}
    )

    new_provider, new_vibe = await resolve_tenant_domains(
        provider, "https://connector.acme:443", "secret", "https://vibe.configured"
    )

    assert new_provider.api_base == "https://connector.acme:443/v1"
    assert new_vibe == "https://chat.tenant.acme"


@pytest.mark.asyncio
async def test_resolve_tenant_domains_preserve_flag_keeps_provider_untouched(
    respx_mock,
) -> None:
    # Per-field contract: with the flag on and only api_base advertised, the
    # provider object comes back unchanged (no partial update, no defaulting).
    respx_mock.get("https://connector.acme:443/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "API",
                "plan_name": "FREE",
                "api_base": "https://api.tenant.acme",
            },
        )
    )
    provider = _mistral_provider().model_copy(
        update={"api_base": "https://connector.acme:443/v1", "preserve_api_base": True}
    )

    new_provider, new_vibe = await resolve_tenant_domains(
        provider, "https://connector.acme:443", "secret", "https://vibe.configured"
    )

    assert new_provider == provider  # untouched
    assert new_vibe == "https://vibe.configured"


def test_derive_user_plan_maps_known_plans() -> None:
    from vibe.setup.auth.whoami import derive_user_plan

    assert derive_user_plan(None) is None
    assert (
        derive_user_plan(
            WhoAmIResult(
                plan_type=AccountPlanKind.CHAT,
                plan_name="free",
                prompt_switching_to_pro_plan=False,
            )
        )
        == "Free"
    )
    assert (
        derive_user_plan(
            WhoAmIResult(
                plan_type=AccountPlanKind.CHAT,
                plan_name="individual",
                prompt_switching_to_pro_plan=False,
            )
        )
        == "Pro"
    )
    assert (
        derive_user_plan(
            WhoAmIResult(
                plan_type=AccountPlanKind.MISTRAL_CODE,
                plan_name="E",
                prompt_switching_to_pro_plan=False,
            )
        )
        == "Code Enterprise"
    )
    assert (
        derive_user_plan(
            WhoAmIResult(
                plan_type=AccountPlanKind.API,
                plan_name="free",
                prompt_switching_to_pro_plan=False,
            )
        )
        == "Free API"
    )
    assert (
        derive_user_plan(
            WhoAmIResult(
                plan_type=AccountPlanKind.API,
                plan_name="scale",
                prompt_switching_to_pro_plan=False,
            )
        )
        == "PAYG API"
    )


def test_derive_user_plan_returns_none_for_unknown_plan() -> None:
    from vibe.setup.auth.whoami import derive_user_plan

    assert (
        derive_user_plan(
            WhoAmIResult(
                plan_type=AccountPlanKind.CHAT,
                plan_name="unknown",
                prompt_switching_to_pro_plan=False,
            )
        )
        is None
    )


def test_store_and_load_cached_whoami_round_trips() -> None:
    for result in (
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="TEAM",
            api_key_scope="vibe",
            is_vibe_api_key=True,
        ),
        WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAY_AS_YOU_GO",
            is_vibe_api_key=False,
        ),
        WhoAmIResult.from_whoami({
            "plan_type": "CHAT",
            "plan_name": "TEAM",
            "is_vibe_api_key": "true",
        }),
    ):
        store_cached_whoami("secret", result)

        loaded = load_cached_whoami("secret")
        assert loaded == result
        assert loaded is not None
        assert loaded.is_vibe_api_key is result.is_vibe_api_key
        assert loaded.is_vibe_api_key_malformed is result.is_vibe_api_key_malformed


def test_load_cached_whoami_reads_pre_existing_format_4_without_is_vibe_api_key() -> (
    None
):
    store_cached_whoami(
        "secret",
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT, plan_name="TEAM", api_key_scope="vibe"
        ),
    )

    path = WHOAMI_CACHE_FILE.path
    entries = json.loads(path.read_text())
    entries["secret"]["payload"].pop("is_vibe_api_key", None)
    entries["secret"]["payload"].pop("is_vibe_api_key_malformed", None)
    path.write_text(json.dumps(entries))

    loaded = load_cached_whoami("secret")
    assert loaded is not None
    assert loaded.api_key_scope == "vibe"
    assert loaded.is_vibe_api_key is None
    assert loaded.is_vibe_api_key_malformed is False


def test_load_cached_whoami_invalidates_format_3_entries() -> None:
    store_cached_whoami(
        "secret",
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT, plan_name="TEAM", api_key_scope="vibe"
        ),
    )

    path = WHOAMI_CACHE_FILE.path
    entries = json.loads(path.read_text())
    entries["secret"]["format"] = 3
    entries["secret"]["payload"].pop("api_key_scope", None)
    path.write_text(json.dumps(entries))

    assert load_cached_whoami("secret") is None


def test_load_cached_whoami_returns_none_when_missing() -> None:
    assert load_cached_whoami("secret") is None


def test_load_cached_whoami_is_keyed_by_api_key() -> None:
    store_cached_whoami(
        "secret-one", WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="TEAM")
    )

    assert load_cached_whoami("secret-two") is None


def test_load_cached_whoami_returns_none_when_stale() -> None:
    store_cached_whoami(
        "secret", WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="TEAM")
    )

    path = WHOAMI_CACHE_FILE.path
    entries = json.loads(path.read_text())
    entries["secret"]["stored_at_timestamp"] -= _WHOAMI_CACHE_TTL_SECONDS + 1
    path.write_text(json.dumps(entries))

    assert load_cached_whoami("secret") is None


def test_load_cached_whoami_ignores_entries_from_an_older_format() -> None:
    store_cached_whoami(
        "secret", WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="TEAM")
    )

    path = WHOAMI_CACHE_FILE.path
    entries = json.loads(path.read_text())
    del entries["secret"]["format"]
    path.write_text(json.dumps(entries))

    assert load_cached_whoami("secret") is None


def test_load_cached_whoami_fails_open_on_corrupt_file() -> None:
    path = WHOAMI_CACHE_FILE.path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ not valid json")

    assert load_cached_whoami("secret") is None


def test_non_utf8_whoami_cache_is_ignored_and_overwritten() -> None:
    path = WHOAMI_CACHE_FILE.path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"k": "\xff"}')

    assert load_cached_whoami("secret") is None

    result = WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="TEAM")
    store_cached_whoami("secret", result)
    assert load_cached_whoami("secret") == result


@pytest.mark.asyncio
async def test_whoami_cache_resolve_reads_through_disk() -> None:
    # A brand-new cache instance (empty in-memory) must serve from the
    # cross-session on-disk cache without a second network fetch.
    result = WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL")
    warm_gateway = FakeAccountGateway(result)
    first = await WhoAmICache().resolve(
        base_url="https://console.test",
        credentials=_key("secret"),
        gateway=warm_gateway,
    )
    assert first == result
    assert len(warm_gateway.calls) == 1

    cold_gateway = FakeAccountGateway(result)
    second = await WhoAmICache().resolve(
        base_url="https://console.test",
        credentials=_key("secret"),
        gateway=cold_gateway,
    )
    assert second == result
    assert cold_gateway.calls == []


@pytest.mark.asyncio
async def test_whoami_cache_resolve_persists_to_disk() -> None:
    result = WhoAmIResult(plan_type=AccountPlanKind.API, plan_name="PAY_AS_YOU_GO")

    await WhoAmICache().resolve(
        base_url="https://console.test",
        credentials=_key("secret"),
        gateway=FakeAccountGateway(result),
    )

    assert load_cached_whoami(api_key_principal("secret")) == result


@pytest.mark.asyncio
async def test_whoami_cache_resolve_does_not_persist_failures() -> None:
    resolved = await WhoAmICache().resolve(
        base_url="https://console.test",
        credentials=_key("secret"),
        gateway=FakeAccountGateway(unavailable=True),
    )

    assert resolved is None
    assert load_cached_whoami(api_key_principal("secret")) is None


@pytest.mark.parametrize(
    ("plan_type", "plan_name", "expected"),
    [
        ("chat", "FREE", "Free"),
        ("chat", "INDIVIDUAL", "Pro"),
        ("chat", "MAX", "Max"),
        ("chat", "EDU", "Student"),
        ("chat", "TEAM", "Team"),
        ("chat", "team", "Team"),  # case-insensitive
        ("chat", "UNKNOWN", None),
        ("api", "FREE", "Free API"),
        ("api", "PAY_AS_YOU_GO", "PAYG API"),
        ("api", "", None),
        ("mistral_code", "F", "Free Codestral"),
        ("mistral_code", "E", "Code Enterprise"),
        (AccountPlanKind.CHAT, "TEAM", "Team"),  # enum accepted too
        (None, "TEAM", None),
        ("bogus", "TEAM", None),
    ],
)
def test_resolve_user_plan(
    plan_type: AccountPlanKind | str | None, plan_name: str, expected: str | None
) -> None:
    from vibe.setup.auth.whoami import resolve_user_plan

    assert resolve_user_plan(plan_type, plan_name) == expected


def test_resolve_user_plan_passes_through_sentinel() -> None:
    from vibe.setup.auth.whoami import NO_PLAN_DATA, resolve_user_plan

    assert resolve_user_plan(NO_PLAN_DATA, NO_PLAN_DATA) == NO_PLAN_DATA
    assert resolve_user_plan(NO_PLAN_DATA, "FREE") == NO_PLAN_DATA


def test_derive_user_plan_delegates_to_resolve() -> None:
    from vibe.setup.auth.whoami import derive_user_plan

    assert derive_user_plan(None) is None
    assert (
        derive_user_plan(WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="TEAM"))
        == "Team"
    )


_PLAN = WhoAmIResult(
    plan_type=AccountPlanKind.CHAT, plan_name="free", prompt_switching_to_pro_plan=False
)


@pytest.mark.asyncio
async def test_shared_account_reads_of_one_key_send_one_request_until_it_goes_stale() -> (
    None
):
    gateway = FakeAccountGateway(_PLAN)
    now = 0.0
    shared = SharedAccountGateway(gateway, reuse_seconds=10, clock=lambda: now)

    burst = await asyncio.gather(
        *(
            shared.read(base_url="https://console.test", credentials=_key("k"))
            for _ in range(5)
        )
    )
    now = 9.0
    reused = await shared.read(base_url="https://console.test", credentials=_key("k"))
    other_key = await shared.read(
        base_url="https://console.test", credentials=_key("j")
    )
    now = 11.0
    stale = await shared.read(base_url="https://console.test", credentials=_key("k"))

    assert burst == [_PLAN] * 5
    assert reused == other_key == stale == _PLAN
    assert gateway.calls == [
        ("https://console.test", "k"),
        ("https://console.test", "j"),
        ("https://console.test", "k"),
    ]


@pytest.mark.asyncio
async def test_shared_account_reads_of_two_organizations_with_one_id_token_are_apart() -> (
    None
):
    gateway = FakeAccountGateway(_PLAN)
    shared = SharedAccountGateway(gateway, clock=lambda: 0.0)
    team_plan = WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="team")

    first_org = await shared.read(
        base_url="https://console.test",
        credentials=FakePlatformCredentials("oidc:v1:user-a:org-1"),
    )
    gateway.result = team_plan
    second_org = await shared.read(
        base_url="https://console.test",
        credentials=FakePlatformCredentials("oidc:v1:user-a:org-2"),
    )

    assert first_org == _PLAN
    assert second_org == team_plan


@pytest.mark.asyncio
async def test_a_shared_account_read_sends_the_credential_it_is_kept_under(
    respx_mock,
) -> None:
    route = respx_mock.get("https://console.test/api/vibe/account-context").mock(
        return_value=httpx.Response(200, json=_PLAN.model_dump(mode="json"))
    )
    shared = SharedAccountGateway(HttpAccountGateway(), clock=lambda: 0.0)

    # Account B signs in between the read's keying resolve and its request.
    first = await shared.read(
        base_url="https://console.test",
        credentials=FakePlatformCredentials("oidc:v1:a", switch_to="oidc:v1:b"),
    )
    again = await shared.read(
        base_url="https://console.test",
        credentials=FakePlatformCredentials("oidc:v1:a"),
    )

    assert first == again == _PLAN
    assert [call.request.headers["Authorization"] for call in route.calls] == [
        "Bearer fake-id-token:oidc:v1:a"
    ]


def test_api_key_scope_persists_non_secret_and_outlives_ttl_and_401_clear() -> None:
    import stat
    import sys

    principal = api_key_principal("sk-legacy-vibe")
    result = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        api_key_scope="vibe",
        organization_kind="B",
        organization_id="org-123",
        workspace_id="ws-123",
        customer_id="cust-123",
        has_paid_vibe_entitlement=True,
    )

    store_cached_whoami(principal, result)

    scope_path = API_KEY_SCOPE_CACHE_FILE.path
    assert scope_path.exists()
    if sys.platform != "win32":
        assert stat.S_IMODE(scope_path.stat().st_mode) == 0o600
    raw = json.loads(scope_path.read_text(encoding="utf-8"))
    assert raw == {
        "format": 1,
        "entries": {
            principal: {
                "api_key_scope": "vibe",
                "is_vibe_api_key": None,
                "plan_type": "chat",
                "organization_kind": "B",
                "api_base": None,
                "vibe_base": None,
            }
        },
    }
    assert "sk-legacy-vibe" not in scope_path.read_text(encoding="utf-8")
    for forbidden in (
        "plan_name",
        "customer_id",
        "organization_id",
        "workspace_id",
        "has_paid_vibe_entitlement",
    ):
        assert forbidden not in raw
        assert forbidden not in raw["entries"][principal]

    expected = ApiKeyScopeClassification(
        api_key_scope="vibe", plan_type=AccountPlanKind.CHAT, organization_kind="B"
    )
    assert load_api_key_scope(principal) == expected

    # Outlives the 6-hour whoami TTL.
    whoami_path = WHOAMI_CACHE_FILE.path
    entries = json.loads(whoami_path.read_text(encoding="utf-8"))
    entries[principal]["stored_at_timestamp"] -= _WHOAMI_CACHE_TTL_SECONDS + 3600
    whoami_path.write_text(json.dumps(entries), encoding="utf-8")
    assert load_cached_whoami(principal) is None
    assert load_api_key_scope(principal) == expected

    # Survives per-principal 401 whoami clear.
    clear_cached_whoami(principal)
    assert load_cached_whoami(principal) is None
    assert load_api_key_scope(principal) == expected

    # Cleared on sign-out (clear_all_cached_whoami).
    assert clear_all_cached_whoami() is True
    assert not scope_path.exists()
    assert load_api_key_scope(principal) is None


def test_api_key_scope_principal_isolation_lifecycle_and_corruption() -> None:
    principal_a = api_key_principal("sk-key-a")
    principal_b = api_key_principal("sk-key-b")
    oidc_principal = "oidc:v1:user-1:org-1"

    store_cached_whoami(
        principal_a,
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL", api_key_scope="vibe"
        ),
    )
    # OIDC user principals neither overwrite nor read the API-key scope file.
    store_cached_whoami(
        oidc_principal,
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT, plan_name="TEAM", api_key_scope="vibe"
        ),
    )
    assert load_api_key_scope(oidc_principal) is None
    assert load_api_key_scope(principal_a) == ApiKeyScopeClassification(
        api_key_scope="vibe", plan_type=AccountPlanKind.CHAT
    )

    # A different API-key principal does not inherit principal_a's classification.
    assert load_api_key_scope(principal_b) is None

    # clear_api_key_scope(other) leaves principal_a intact.
    assert clear_api_key_scope(principal_b) is False
    assert load_api_key_scope(principal_a) is not None

    # clear_api_key_scope_if_different keeps same principal, drops different one.
    assert clear_api_key_scope_if_different(principal_a) is False
    assert load_api_key_scope(principal_a) is not None
    assert clear_api_key_scope_if_different(principal_b) is True
    assert load_api_key_scope(principal_a) is None

    # Storing principal_b keeps principal_a intact so one-off keys do not evict
    # the stored credential's remembered classification.
    store_cached_whoami(
        principal_a,
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL", api_key_scope="vibe"
        ),
    )
    store_cached_whoami(
        principal_b,
        WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAY_AS_YOU_GO",
            api_key_scope="workspace",
        ),
    )
    assert load_api_key_scope(principal_a) == ApiKeyScopeClassification(
        api_key_scope="vibe", plan_type=AccountPlanKind.CHAT
    )
    assert load_api_key_scope(principal_b) == ApiKeyScopeClassification(
        api_key_scope="workspace", plan_type=AccountPlanKind.API
    )

    # clear_api_key_scope(principal_b) removes only principal_b, keeping principal_a.
    assert clear_api_key_scope(principal_b) is True
    assert load_api_key_scope(principal_b) is None
    assert load_api_key_scope(principal_a) == ApiKeyScopeClassification(
        api_key_scope="vibe", plan_type=AccountPlanKind.CHAT
    )

    # Re-add principal_b: clear_api_key_scope_if_different(principal_a) drops
    # principal_b and keeps principal_a; a second call is a no-op.
    store_cached_whoami(
        principal_b,
        WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAY_AS_YOU_GO",
            api_key_scope="workspace",
        ),
    )
    assert clear_api_key_scope_if_different(principal_a) is True
    assert load_api_key_scope(principal_b) is None
    assert load_api_key_scope(principal_a) == ApiKeyScopeClassification(
        api_key_scope="vibe", plan_type=AccountPlanKind.CHAT
    )
    assert clear_api_key_scope_if_different(principal_a) is False

    # Corrupt, wrong-format, invalid-plan, non-dict entries, legacy flat shape,
    # and non-UTF8 files fail closed.
    scope_path = API_KEY_SCOPE_CACHE_FILE.path
    scope_path.write_text("{not valid json", encoding="utf-8")
    assert load_api_key_scope(principal_b) is None

    scope_path.write_bytes(b'{"entries": "\xff"}')
    assert load_api_key_scope(principal_b) is None

    scope_path.write_text(
        json.dumps({"format": 999, "entries": {principal_b: {"plan_type": "chat"}}}),
        encoding="utf-8",
    )
    assert load_api_key_scope(principal_b) is None

    scope_path.write_text(
        json.dumps({"format": True, "entries": {principal_b: {"plan_type": "chat"}}}),
        encoding="utf-8",
    )
    assert load_api_key_scope(principal_b) is None

    scope_path.write_text(
        json.dumps({"format": 1, "entries": [principal_b]}), encoding="utf-8"
    )
    assert load_api_key_scope(principal_b) is None

    scope_path.write_text(
        json.dumps({"format": 1, "principal": principal_b, "plan_type": "chat"}),
        encoding="utf-8",
    )
    assert load_api_key_scope(principal_b) is None

    scope_path.write_text(
        json.dumps({
            "format": 1,
            "entries": {
                principal_b: {"plan_type": "chat", "api_key_scope": ["malformed"]}
            },
        }),
        encoding="utf-8",
    )
    loaded = load_api_key_scope(principal_b)
    assert loaded is not None
    assert loaded.api_key_scope == UNKNOWN_API_KEY_SCOPE


def test_api_key_scope_persists_is_vibe_api_key_and_tolerates_legacy_entries() -> None:
    from vibe.setup.auth.whoami import load_stale_whoami_api_key_scope

    principal_true = api_key_principal("sk-vibe-bool-true")
    principal_false = api_key_principal("sk-vibe-bool-false")
    principal_malformed = api_key_principal("sk-vibe-bool-malformed")
    principal_legacy = api_key_principal("sk-vibe-legacy-disk")

    store_cached_whoami(
        principal_true,
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL", is_vibe_api_key=True
        ),
    )
    store_cached_whoami(
        principal_false,
        WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAY_AS_YOU_GO",
            is_vibe_api_key=False,
        ),
    )
    store_cached_whoami(
        principal_malformed,
        WhoAmIResult.from_whoami({
            "plan_type": "CHAT",
            "plan_name": "INDIVIDUAL",
            "is_vibe_api_key": "true",
        }),
    )

    assert load_api_key_scope(principal_true) == ApiKeyScopeClassification(
        api_key_scope=None, plan_type=AccountPlanKind.CHAT, is_vibe_api_key=True
    )
    assert load_api_key_scope(principal_false) == ApiKeyScopeClassification(
        api_key_scope=None, plan_type=AccountPlanKind.API, is_vibe_api_key=False
    )
    assert load_api_key_scope(principal_malformed) == ApiKeyScopeClassification(
        api_key_scope=None,
        plan_type=AccountPlanKind.CHAT,
        is_vibe_api_key=False,
        is_vibe_api_key_malformed=True,
    )

    # Pre-existing api_key_scope.json entries omitting is_vibe_api_key still load cleanly.
    API_KEY_SCOPE_CACHE_FILE.path.write_text(
        json.dumps({
            "format": 1,
            "entries": {
                principal_legacy: {"plan_type": "chat", "api_key_scope": "vibe"},
                principal_malformed: {"plan_type": "chat", "is_vibe_api_key": 1},
            },
        }),
        encoding="utf-8",
    )
    assert load_api_key_scope(principal_legacy) == ApiKeyScopeClassification(
        api_key_scope="vibe", plan_type=AccountPlanKind.CHAT, is_vibe_api_key=None
    )
    assert load_api_key_scope(principal_malformed) == ApiKeyScopeClassification(
        api_key_scope=None,
        plan_type=AccountPlanKind.CHAT,
        is_vibe_api_key=False,
        is_vibe_api_key_malformed=True,
    )

    # Stale whoami fallback preserves is_vibe_api_key and malformed state.
    API_KEY_SCOPE_CACHE_FILE.path.unlink()
    assert load_stale_whoami_api_key_scope(principal_true) == ApiKeyScopeClassification(
        api_key_scope=None, plan_type=AccountPlanKind.CHAT, is_vibe_api_key=True
    )
    assert load_stale_whoami_api_key_scope(
        principal_false
    ) == ApiKeyScopeClassification(
        api_key_scope=None, plan_type=AccountPlanKind.API, is_vibe_api_key=False
    )
    assert load_stale_whoami_api_key_scope(
        principal_malformed
    ) == ApiKeyScopeClassification(
        api_key_scope=None,
        plan_type=AccountPlanKind.CHAT,
        is_vibe_api_key=False,
        is_vibe_api_key_malformed=True,
    )


def test_api_key_scope_overwrites_stale_classification_and_fails_closed_on_corrupt_malformed_flag() -> (
    None
):
    principal = api_key_principal("sk-vibe-overwrite-principal")

    # Seed pre-upgrade legacy api_key_scope="vibe" entry.
    store_cached_whoami(
        principal,
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL", api_key_scope="vibe"
        ),
    )
    assert load_api_key_scope(principal) == ApiKeyScopeClassification(
        api_key_scope="vibe", plan_type=AccountPlanKind.CHAT, is_vibe_api_key=None
    )

    # Fresh is_vibe_api_key=False response cleanly replaces stale api_key_scope="vibe".
    store_cached_whoami(
        principal,
        WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAY_AS_YOU_GO",
            is_vibe_api_key=False,
        ),
    )
    assert load_api_key_scope(principal) == ApiKeyScopeClassification(
        api_key_scope=None, plan_type=AccountPlanKind.API, is_vibe_api_key=False
    )
    cached_false = load_cached_whoami(principal)
    assert cached_false is not None
    assert cached_false.api_key_scope is None
    assert cached_false.is_vibe_api_key is False
    assert cached_false.is_vibe_api_key_malformed is False

    # Malformed response persists fail-closed, then a valid True response clears malformed.
    store_cached_whoami(
        principal,
        WhoAmIResult.from_whoami({
            "plan_type": "CHAT",
            "plan_name": "INDIVIDUAL",
            "is_vibe_api_key": "true",
        }),
    )
    assert load_api_key_scope(principal) == ApiKeyScopeClassification(
        api_key_scope=None,
        plan_type=AccountPlanKind.CHAT,
        is_vibe_api_key=False,
        is_vibe_api_key_malformed=True,
    )
    store_cached_whoami(
        principal,
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL", is_vibe_api_key=True
        ),
    )
    assert load_api_key_scope(principal) == ApiKeyScopeClassification(
        api_key_scope=None,
        plan_type=AccountPlanKind.CHAT,
        is_vibe_api_key=True,
        is_vibe_api_key_malformed=False,
    )

    # Corrupt non-bool is_vibe_api_key_malformed flags fail closed on wire and disk.
    for raw_malformed in ("true", "false", 1, 0, [], {}):
        parsed = WhoAmIResult.from_whoami({
            "plan_type": "CHAT",
            "plan_name": "INDIVIDUAL",
            "is_vibe_api_key": True,
            "is_vibe_api_key_malformed": raw_malformed,
        })
        assert parsed.is_vibe_api_key is False
        assert parsed.is_vibe_api_key_malformed is True

        API_KEY_SCOPE_CACHE_FILE.path.write_text(
            json.dumps({
                "format": 1,
                "entries": {
                    principal: {
                        "plan_type": "chat",
                        "is_vibe_api_key": True,
                        "is_vibe_api_key_malformed": raw_malformed,
                    }
                },
            }),
            encoding="utf-8",
        )
        loaded = load_api_key_scope(principal)
        assert loaded == ApiKeyScopeClassification(
            api_key_scope=None,
            plan_type=AccountPlanKind.CHAT,
            is_vibe_api_key=False,
            is_vibe_api_key_malformed=True,
        )


def test_api_key_scope_map_is_bounded_and_evicts_oldest_principals() -> None:
    principals = [
        api_key_principal(f"sk-bounded-{index}")
        for index in range(_API_KEY_SCOPE_MAX_ENTRIES + 3)
    ]
    for index, principal in enumerate(principals[:_API_KEY_SCOPE_MAX_ENTRIES]):
        store_cached_whoami(
            principal,
            WhoAmIResult(
                plan_type=AccountPlanKind.CHAT if index == 0 else AccountPlanKind.API,
                plan_name="INDIVIDUAL" if index == 0 else "PAY_AS_YOU_GO",
                api_key_scope="vibe" if index == 0 else "workspace",
            ),
        )

    # Refresh principals[0] so it becomes most recently seen and survives eviction.
    store_cached_whoami(
        principals[0],
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL", api_key_scope="vibe"
        ),
    )

    # Store 3 additional principals past the cap: principals[1..3] are evicted,
    # while refreshed principals[0] and the newest principals remain.
    for principal in principals[_API_KEY_SCOPE_MAX_ENTRIES:]:
        store_cached_whoami(
            principal,
            WhoAmIResult(
                plan_type=AccountPlanKind.API,
                plan_name="PAY_AS_YOU_GO",
                api_key_scope="workspace",
            ),
        )

    raw = json.loads(API_KEY_SCOPE_CACHE_FILE.path.read_text(encoding="utf-8"))
    assert len(raw["entries"]) == _API_KEY_SCOPE_MAX_ENTRIES
    assert load_api_key_scope(principals[0]) == ApiKeyScopeClassification(
        api_key_scope="vibe", plan_type=AccountPlanKind.CHAT
    )
    for evicted in principals[1:4]:
        assert load_api_key_scope(evicted) is None
    for retained in principals[4:]:
        assert load_api_key_scope(retained) == ApiKeyScopeClassification(
            api_key_scope="workspace", plan_type=AccountPlanKind.API
        )


def test_api_key_scope_rejects_symlinks_and_stale_whoami_fallback_respects_presence(
    tmp_path: Path,
) -> None:
    import sys

    from vibe.setup.auth.whoami import load_stale_whoami_api_key_scope

    principal = api_key_principal("sk-upgrade-vibe")
    oidc_principal = "oidc:v1:user-upgrade:org-1"
    store_cached_whoami(
        principal,
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="INDIVIDUAL",
            api_key_scope="vibe",
            organization_kind="B",
            api_base="https://api.mistral.ai",
            vibe_base="https://chat.mistral.ai",
        ),
    )
    # Simulate an expired pre-upgrade whoami_cache.json with no api_key_scope.json.
    whoami_path = WHOAMI_CACHE_FILE.path
    entries = json.loads(whoami_path.read_text(encoding="utf-8"))
    entries[principal]["stored_at_timestamp"] -= _WHOAMI_CACHE_TTL_SECONDS + 7200
    whoami_path.write_text(json.dumps(entries), encoding="utf-8")
    API_KEY_SCOPE_CACHE_FILE.path.unlink()

    assert load_cached_whoami(principal) is None
    assert load_api_key_scope(principal) is None
    assert load_stale_whoami_api_key_scope(oidc_principal) is None
    expected_stale = ApiKeyScopeClassification(
        api_key_scope="vibe",
        plan_type=AccountPlanKind.CHAT,
        organization_kind="B",
        api_base="https://api.mistral.ai",
        vibe_base="https://chat.mistral.ai",
    )
    assert load_stale_whoami_api_key_scope(principal) == expected_stale

    # Another key creating a valid api_key_scope.json after upgrade must not
    # block pre-upgrade stale whoami fallback for an unrecorded principal.
    other_principal = api_key_principal("sk-post-upgrade-other")
    store_cached_whoami(
        other_principal,
        WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAY_AS_YOU_GO",
            api_key_scope="workspace",
        ),
    )
    assert load_api_key_scope(principal) is None
    assert load_api_key_scope(other_principal) == ApiKeyScopeClassification(
        api_key_scope="workspace", plan_type=AccountPlanKind.API
    )
    assert load_stale_whoami_api_key_scope(principal) == expected_stale

    # A corrupt entry for ``principal`` inside an otherwise valid map fails
    # closed for ``principal`` (without breaking valid sibling entries).
    API_KEY_SCOPE_CACHE_FILE.path.write_text(
        json.dumps({
            "format": 1,
            "entries": {
                principal: "malformed",
                other_principal: {"plan_type": "api", "api_key_scope": "workspace"},
            },
        }),
        encoding="utf-8",
    )
    assert load_api_key_scope(other_principal) == ApiKeyScopeClassification(
        api_key_scope="workspace", plan_type=AccountPlanKind.API
    )
    assert load_api_key_scope(principal) is None
    assert load_stale_whoami_api_key_scope(principal) is None

    # Corrupt api_key_scope.json fails closed for stale whoami fallback.
    API_KEY_SCOPE_CACHE_FILE.path.write_text("{corrupt", encoding="utf-8")
    assert load_api_key_scope(principal) is None
    assert load_stale_whoami_api_key_scope(principal) is None

    if sys.platform != "win32":
        target = tmp_path / "outside.json"
        target.write_text(
            json.dumps({
                "format": 1,
                "entries": {principal: {"plan_type": "chat", "api_key_scope": "vibe"}},
            }),
            encoding="utf-8",
        )
        API_KEY_SCOPE_CACHE_FILE.path.unlink()
        API_KEY_SCOPE_CACHE_FILE.path.symlink_to(target)
        assert load_api_key_scope(principal) is None
        assert load_stale_whoami_api_key_scope(principal) is None
