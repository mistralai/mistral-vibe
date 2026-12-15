from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tests.stubs.fake_account_gateway import FakeAccountGateway
from tests.stubs.fake_platform_credentials import FakePlatformCredentials
from vibe.app_server.models import AccountPlanKind
from vibe.core.config import DEFAULT_PROVIDERS, ProviderConfig
from vibe.core.paths import WHOAMI_CACHE_FILE
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider
from vibe.core.platform_auth._api_key import api_key_principal
from vibe.setup.auth.whoami import (
    _WHOAMI_CACHE_TTL_SECONDS,
    UNKNOWN_API_KEY_SCOPE,
    AccountGatewayUnauthorized,
    AccountGatewayUnavailable,
    HttpAccountGateway,
    SharedAccountGateway,
    WhoAmICache,
    WhoAmIResult,
    fetch_whoami,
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
    result = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT, plan_name="TEAM", api_key_scope="vibe"
    )

    store_cached_whoami("secret", result)

    loaded = load_cached_whoami("secret")
    assert loaded == result
    assert loaded is not None
    assert loaded.api_key_scope == "vibe"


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
