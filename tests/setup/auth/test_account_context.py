from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from tests.conftest import build_test_vibe_config
from vibe.app_server._account import AccountController
from vibe.core.paths import WHOAMI_CACHE_FILE
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider
from vibe.setup.auth._cli_oidc_platform_credentials import (
    CliOidcPlatformCredentialProvider,
)
from vibe.setup.auth._oidc_credentials import OidcTokens
from vibe.setup.auth._oidc_tenant import OidcTenantResolver
from vibe.setup.auth.whoami import (
    HttpAccountGateway,
    WhoAmICache,
    WhoAmIResult,
    load_cached_whoami,
    store_cached_whoami,
)

# Producer: dashboard/dashboard/users/services/vibe_account_context.py:resolve_vibe_account_context.
_CONTEXT = {
    "organization_id": "org",
    "organization_name": "Personal",
    "workspace_id": "workspace",
    "workspace_name": "Personal Default",
    "plan_type": "CHAT",
    "plan_name": "TEAM",
    "has_paid_vibe_entitlement": True,
    "organization_kind": "S",
    "customer_id": "customer",
    "api_base": "https://api.mistral.ai",
    "vibe_base": "https://chat.mistral.ai",
    "can_access_private_resources": True,
}


def _oidc(tokens: OidcTokens) -> CliOidcPlatformCredentialProvider:
    return CliOidcPlatformCredentialProvider(
        OidcTenantResolver(),
        id_token=lambda: tokens.id_token.get_secret_value(),
        stored_tokens=lambda: tokens,
    )


@pytest.mark.asyncio
async def test_oidc_session_reads_account_context(monkeypatch, tokens, respx_mock):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-api-key")
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org")
    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "workspace")
    whoami = respx_mock.get("https://console.mistral.ai/api/vibe/whoami")
    route = respx_mock.get("https://console.mistral.ai/api/vibe/account-context").mock(
        return_value=httpx.Response(200, json=_CONTEXT)
    )
    result = await HttpAccountGateway().read(
        base_url="https://console.mistral.ai", credentials=_oidc(tokens)
    )
    assert result.plan_name == "TEAM"
    assert result.organization_id == "org"
    assert result.organization_name == "Personal"
    assert result.workspace_id == "workspace"
    assert result.workspace_name == "Personal Default"
    assert result.has_paid_vibe_entitlement
    assert result.can_access_private_resources
    assert result.api_key_scope is None
    headers = route.calls.last.request.headers
    assert headers["Authorization"] == f"Bearer {tokens.id_token.get_secret_value()}"
    assert headers["x-external-organization-id"] == "org"
    assert headers["x-external-workspace-id"] == "workspace"
    assert not whoami.called


@pytest.mark.asyncio
async def test_api_key_reads_whoami(monkeypatch, respx_mock):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-api-key")
    account_context = respx_mock.get(
        "https://console.mistral.ai/api/vibe/account-context"
    )
    # Producer: dashboard/dashboard/users/code/vibe_routes.py:whoami.
    route = respx_mock.get("https://console.mistral.ai/api/vibe/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "plan_type": "API",
                "plan_name": "PAY_AS_YOU_GO",
                "prompt_switching_to_pro_plan": True,
                "organization_kind": "S",
                "customer_id": "customer",
                "api_base": "https://api.mistral.ai",
                "vibe_base": "https://chat.mistral.ai",
                "primitive_access_scope": "personal_and_shared",
                "api_key_scope": "workspace",
            },
        )
    )
    result = await HttpAccountGateway().read(
        base_url="https://console.mistral.ai",
        credentials=ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY"),
    )
    assert result.plan_name == "PAY_AS_YOU_GO"
    assert result.organization_id is None
    assert result.organization_name is None
    assert result.workspace_id is None
    assert result.workspace_name is None
    assert result.prompt_switching_to_pro_plan
    assert not result.has_paid_vibe_entitlement
    assert result.can_access_private_resources
    assert result.api_key_scope == "workspace"
    headers = route.calls.last.request.headers
    assert headers["Authorization"] == "Bearer test-api-key"
    assert "x-external-organization-id" not in headers
    assert not account_context.called


@pytest.mark.asyncio
async def test_oidc_account_cache_does_not_reuse_another_tenant(
    monkeypatch, tokens, respx_mock
):
    route = respx_mock.get("https://console.mistral.ai/api/vibe/account-context").mock(
        return_value=httpx.Response(200, json=_CONTEXT)
    )
    cache = WhoAmICache()
    credentials = _oidc(tokens)
    await cache.resolve(base_url="https://console.mistral.ai", credentials=credentials)
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "other-org")
    route.mock(
        return_value=httpx.Response(
            200,
            json={
                **_CONTEXT,
                "organization_id": "other-org",
                "plan_name": "FREE",
                "has_paid_vibe_entitlement": False,
            },
        )
    )
    second = await cache.resolve(
        base_url="https://console.mistral.ai", credentials=credentials
    )
    assert second is not None
    assert second.plan_name == "FREE"
    assert route.call_count == 2


@pytest.mark.asyncio
async def test_oidc_account_view_has_no_api_key_preview(tokens):
    config = build_test_vibe_config()
    host = MagicMock(
        config=config,
        config_orchestrator=MagicMock(config=config),
        apply_account_whoami=AsyncMock(),
    )
    gateway = MagicMock(
        read=AsyncMock(return_value=WhoAmIResult.model_validate(_CONTEXT))
    )
    controller = AccountController(host, gateway, credentials=lambda _: _oidc(tokens))
    view = await controller.read()
    assert view.status.value == "ready"
    assert view.api_key is None
    assert view.plan is not None
    assert view.plan.name == "TEAM"
    assert view.plan_offer is None
    assert view.organization_id == "org"
    assert view.organization_name == "Personal"
    assert view.workspace_id == "workspace"
    assert view.workspace_name == "Personal Default"
    wire = view.model_dump(mode="json", by_alias=True)
    assert wire["organizationId"] == "org"
    assert wire["organizationName"] == "Personal"
    assert wire["workspaceId"] == "workspace"
    assert wire["workspaceName"] == "Personal Default"


@pytest.mark.asyncio
async def test_account_view_omits_tenant_fields_when_absent(tokens):
    config = build_test_vibe_config()
    host = MagicMock(
        config=config,
        config_orchestrator=MagicMock(config=config),
        apply_account_whoami=AsyncMock(),
    )
    legacy_context = {
        k: v
        for k, v in _CONTEXT.items()
        if k
        not in {
            "organization_id",
            "organization_name",
            "workspace_id",
            "workspace_name",
        }
    }
    gateway = MagicMock(
        read=AsyncMock(return_value=WhoAmIResult.model_validate(legacy_context))
    )
    controller = AccountController(host, gateway, credentials=lambda _: _oidc(tokens))
    view = await controller.read()
    wire = view.model_dump(mode="json", by_alias=True)
    for key in ("organizationId", "organizationName", "workspaceId", "workspaceName"):
        assert key not in wire


@pytest.mark.asyncio
async def test_oidc_account_context_without_tenant_names_parses_ids_only(
    monkeypatch, tokens, respx_mock
):
    """ADR 0014: older backends return organization_id/workspace_id without
    organization_name/workspace_name.
    """
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org")
    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "workspace")
    older_context = {
        k: v
        for k, v in _CONTEXT.items()
        if k not in {"organization_name", "workspace_name"}
    }
    respx_mock.get("https://console.mistral.ai/api/vibe/account-context").mock(
        return_value=httpx.Response(200, json=older_context)
    )
    result = await HttpAccountGateway().read(
        base_url="https://console.mistral.ai", credentials=_oidc(tokens)
    )
    assert result.organization_id == "org"
    assert result.workspace_id == "workspace"
    assert result.organization_name is None
    assert result.workspace_name is None

    config = build_test_vibe_config()
    host = MagicMock(
        config=config,
        config_orchestrator=MagicMock(config=config),
        apply_account_whoami=AsyncMock(),
    )
    gateway = MagicMock(read=AsyncMock(return_value=result))
    view = await AccountController(
        host, gateway, credentials=lambda _: _oidc(tokens)
    ).read()
    wire = view.model_dump(mode="json", by_alias=True)
    assert wire["organizationId"] == "org"
    assert wire["workspaceId"] == "workspace"
    assert "organizationName" not in wire
    assert "workspaceName" not in wire


def test_resolve_tenant_ids_never_mixes_mismatched_tenants():
    from vibe.app_server.models import AccountPlanKind
    from vibe.setup.auth.whoami import resolve_tenant_ids

    both = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="FREE",
        organization_id="org-personal",
        workspace_id="ws-personal",
    )
    assert resolve_tenant_ids(
        both, fallback_organization_id="org-browser", fallback_workspace_id="ws-browser"
    ) == ("org-personal", "ws-personal")

    # Partial whoami with mismatched fallback must not pair org A with org B's workspace.
    org_only = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT, plan_name="FREE", organization_id="org-personal"
    )
    assert resolve_tenant_ids(
        org_only,
        fallback_organization_id="org-browser",
        fallback_workspace_id="ws-browser",
    ) == ("org-personal", None)
    assert resolve_tenant_ids(
        org_only,
        fallback_organization_id="org-personal",
        fallback_workspace_id="ws-personal",
    ) == ("org-personal", "ws-personal")

    ws_only = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT, plan_name="FREE", workspace_id="ws-personal"
    )
    assert resolve_tenant_ids(
        ws_only,
        fallback_organization_id="org-browser",
        fallback_workspace_id="ws-browser",
    ) == (None, "ws-personal")
    assert resolve_tenant_ids(
        ws_only,
        fallback_organization_id="org-personal",
        fallback_workspace_id="ws-personal",
    ) == ("org-personal", "ws-personal")

    neither = WhoAmIResult(plan_type=AccountPlanKind.API, plan_name="PAY_AS_YOU_GO")
    assert resolve_tenant_ids(
        neither, fallback_organization_id="org-api", fallback_workspace_id="ws-api"
    ) == ("org-api", "ws-api")


@pytest.mark.asyncio
async def test_oidc_account_context_never_rewrites_tenant_domains(monkeypatch, tokens):
    """A dedicated api_base would fail every OIDC request (the registration
    allows only its own hosts) and persist across restarts.
    """
    from vibe.app_server import _account as account_module

    reconcile = AsyncMock()
    monkeypatch.setattr(account_module, "reconcile_tenant_domains", reconcile)
    config = build_test_vibe_config()
    host = MagicMock(
        config=config,
        config_orchestrator=MagicMock(config=config),
        apply_account_whoami=AsyncMock(),
    )
    dedicated = WhoAmIResult.model_validate({
        **_CONTEXT,
        "api_base": "https://api.tenant.example",
        "vibe_base": "https://chat.tenant.example",
    })
    gateway = MagicMock(read=AsyncMock(return_value=dedicated))
    view = await AccountController(host, gateway).read()
    assert view.status.value == "ready"
    reconcile.assert_not_awaited()


@pytest.mark.parametrize("legacy_format", [2, 3])
def test_account_context_cache_invalidates_legacy_format(legacy_format: int):
    import json

    store_cached_whoami("principal", WhoAmIResult.model_validate(_CONTEXT))
    loaded = load_cached_whoami("principal")
    assert loaded is not None
    assert loaded.organization_id == "org"
    assert loaded.organization_name == "Personal"
    assert loaded.workspace_id == "workspace"
    assert loaded.workspace_name == "Personal Default"
    entries = json.loads(WHOAMI_CACHE_FILE.path.read_text())
    for entry in entries.values():
        entry["format"] = legacy_format
    WHOAMI_CACHE_FILE.path.write_text(json.dumps(entries))
    assert load_cached_whoami("principal") is None


@pytest.mark.asyncio
async def test_account_context_403_does_not_reject_or_refresh_oidc_credentials(
    monkeypatch, tokens, respx_mock
):
    """HTTP 403 on /api/vibe/account-context must not invalidate the OIDC
    credential or trigger a token refresh.
    """
    from vibe.setup.auth.whoami import AccountGatewayForbidden

    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org")
    refresh_calls = 0

    def unexpected_refresh(rejected_revision: str) -> str:
        nonlocal refresh_calls
        del rejected_revision
        refresh_calls += 1
        return "must-not-refresh"

    credentials = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(),
        id_token=lambda: tokens.id_token.get_secret_value(),
        refresh_id_token=unexpected_refresh,
        stored_tokens=lambda: tokens,
    )
    route = respx_mock.get("https://console.mistral.ai/api/vibe/account-context").mock(
        return_value=httpx.Response(403)
    )

    with pytest.raises(AccountGatewayForbidden):
        await HttpAccountGateway().read(
            base_url="https://console.mistral.ai", credentials=credentials
        )

    assert route.call_count == 1
    assert refresh_calls == 0
    # The credential must still resolve cleanly afterwards.
    from vibe.core.platform_auth import (
        PlatformCredentialSnapshot,
        PlatformCredentialTarget,
    )

    still_valid = await credentials.resolve(
        PlatformCredentialTarget("https://console.mistral.ai")
    )
    assert isinstance(still_valid, PlatformCredentialSnapshot)


@pytest.mark.asyncio
async def test_account_controller_403_maps_to_unavailable_without_clearing_whoami(
    tokens,
):
    """AccountController maps HTTP 403 (AccountGatewayForbidden) to UNAVAILABLE
    without clearing cached whoami or prompting re-authentication.
    """
    from vibe.app_server.models import AccountStatus
    from vibe.setup.auth.whoami import AccountGatewayForbidden

    config = build_test_vibe_config()
    host = MagicMock(
        config=config,
        config_orchestrator=MagicMock(config=config),
        apply_account_whoami=AsyncMock(),
        clear_account_whoami=AsyncMock(),
    )
    gateway = MagicMock(read=AsyncMock(side_effect=AccountGatewayForbidden()))
    controller = AccountController(host, gateway, credentials=lambda _: _oidc(tokens))

    view = await controller.read()

    assert view.status is AccountStatus.UNAVAILABLE
    host.clear_account_whoami.assert_not_awaited()


@pytest.mark.asyncio
async def test_trusts_identity_tenant_allows_api_keys_only(tokens):
    from typing import Literal

    from vibe.core.platform_auth import (
        AuthTelemetry,
        PlatformCredentialIdentity,
        PlatformCredentialRequired,
        PlatformCredentialResult,
        PlatformCredentialSnapshot,
        PlatformCredentialTarget,
        ResolvedCredentialProvider,
    )
    from vibe.setup.auth.whoami import trusts_identity_tenant

    base_url = "https://console.mistral.ai"
    assert (
        await trusts_identity_tenant(
            ApiKeyPlatformCredentialProvider.from_api_key("sk-test"), base_url=base_url
        )
        is True
    )
    assert await trusts_identity_tenant(_oidc(tokens), base_url=base_url) is False

    class _SnapshotProvider:
        def __init__(self, result: PlatformCredentialResult) -> None:
            self._result = result

        async def resolve(
            self, target: PlatformCredentialTarget
        ) -> PlatformCredentialResult:
            del target
            return self._result

        async def reject(
            self,
            target: PlatformCredentialTarget,
            *,
            observed: PlatformCredentialIdentity,
            reason: Literal["http_unauthorized"],
        ) -> PlatformCredentialResult:
            del target, observed, reason
            raise AssertionError("not called")

    class _RaisingProvider(_SnapshotProvider):
        async def resolve(
            self, target: PlatformCredentialTarget
        ) -> PlatformCredentialResult:
            del target
            raise RuntimeError("credential backend unavailable")

    class _TelemetryApiKeyProvider(_SnapshotProvider):
        def auth_telemetry(self) -> AuthTelemetry:
            return AuthTelemetry(auth_mechanism="api_key")

    class _NullTelemetryProvider(_SnapshotProvider):
        def auth_telemetry(self) -> None:
            return None

    oauth_snapshot = PlatformCredentialSnapshot(
        kind="oauth_access_token",
        headers={"Authorization": "Bearer token"},
        cache_namespace="oidc:test",
        revision="rev-1",
    )
    api_key_snapshot = PlatformCredentialSnapshot(
        kind="api_key",
        headers={"Authorization": "Bearer <SECRET>"},
        cache_namespace="api_key:test",
        revision="rev-2",
    )
    oidc_provider = _SnapshotProvider(oauth_snapshot)
    api_key_provider = _SnapshotProvider(api_key_snapshot)
    missing_provider = _SnapshotProvider(PlatformCredentialRequired(reason="missing"))
    raising_provider = _RaisingProvider(PlatformCredentialRequired(reason="missing"))

    # Known API-key credentials trust /v1/users/me tenant fields.
    assert await trusts_identity_tenant(api_key_provider, base_url=base_url) is True
    assert (
        await trusts_identity_tenant(
            _TelemetryApiKeyProvider(PlatformCredentialRequired(reason="missing")),
            base_url=base_url,
        )
        is True
    )
    assert (
        await trusts_identity_tenant(
            ResolvedCredentialProvider(
                target=PlatformCredentialTarget(base_url),
                snapshot=api_key_snapshot,
                source=api_key_provider,
            ),
            base_url=base_url,
        )
        is True
    )

    # OIDC / OAuth credentials never trust /v1/users/me tenant fields.
    assert await trusts_identity_tenant(oidc_provider, base_url=base_url) is False
    assert (
        await trusts_identity_tenant(
            oidc_provider, base_url=base_url, principal="oidc:v1:user-1:personal"
        )
        is False
    )
    assert (
        await trusts_identity_tenant(
            ResolvedCredentialProvider(
                target=PlatformCredentialTarget(base_url),
                snapshot=oauth_snapshot,
                source=oidc_provider,
            ),
            base_url=base_url,
        )
        is False
    )

    # Unknown, unrecognized, or unresolved credentials fail closed (False).
    assert await trusts_identity_tenant(missing_provider, base_url=base_url) is False
    assert await trusts_identity_tenant(raising_provider, base_url=base_url) is False
    assert (
        await trusts_identity_tenant(
            missing_provider,
            base_url=base_url,
            principal="future-auth:v2:opaque-principal",
        )
        is False
    )
    assert (
        await trusts_identity_tenant(
            _NullTelemetryProvider(PlatformCredentialRequired(reason="transient")),
            base_url=base_url,
        )
        is False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_key_scope", "expected_scope"),
    [
        ("workspace", "workspace"),
        ("future_scope", "future_scope"),
        (None, "vibe"),
        ("", "vibe"),
        # Malformed non-string wire values normalize to UNKNOWN_API_KEY_SCOPE for
        # fail-closed eligibility, while /whoami display falls back to plan scope
        # instead of rendering literal "unknown".
        (123, "vibe"),
        (True, "vibe"),
        (["vibe"], "vibe"),
        ({}, "vibe"),
    ],
)
async def test_account_view_api_key_scope_prefers_explicit_field_with_legacy_fallback(
    monkeypatch, api_key_scope: object, expected_scope: str
):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-api-key")
    config = build_test_vibe_config()
    host = MagicMock(
        config=config,
        config_orchestrator=MagicMock(config=config),
        apply_account_whoami=AsyncMock(),
    )
    whoami = WhoAmIResult.model_validate({
        "plan_type": "CHAT",
        "plan_name": "INDIVIDUAL",
        "api_key_scope": api_key_scope,
    })
    gateway = MagicMock(read=AsyncMock(return_value=whoami))
    controller = AccountController(
        host,
        gateway,
        credentials=lambda _: ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY"),
    )

    view = await controller.read()

    assert view.status.value == "ready"
    assert view.api_key is not None
    assert view.api_key.scope == expected_scope


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plan_type", "is_vibe_api_key", "api_key_scope", "expected_scope"),
    [
        ("CHAT", True, None, "vibe"),
        ("API", True, None, "vibe"),
        ("API", True, "workspace", "vibe"),
        ("API", False, None, "workspace"),
        ("MISTRAL_CODE", False, None, "codestral"),
        ("API", False, "vibe", "workspace"),
        ("CHAT", False, "workspace", "workspace"),
        ("CHAT", "true", None, "vibe"),
    ],
)
async def test_account_view_api_key_scope_handles_is_vibe_api_key(
    monkeypatch,
    plan_type: str,
    is_vibe_api_key: object,
    api_key_scope: str | None,
    expected_scope: str,
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-api-key")
    config = build_test_vibe_config()
    host = MagicMock(
        config=config,
        config_orchestrator=MagicMock(config=config),
        apply_account_whoami=AsyncMock(),
    )
    whoami = WhoAmIResult.from_whoami({
        "plan_type": plan_type,
        "plan_name": "INDIVIDUAL" if plan_type == "CHAT" else "PAY_AS_YOU_GO",
        "is_vibe_api_key": is_vibe_api_key,
        "api_key_scope": api_key_scope,
    })
    gateway = MagicMock(read=AsyncMock(return_value=whoami))
    controller = AccountController(
        host,
        gateway,
        credentials=lambda _: ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY"),
    )

    view = await controller.read()

    assert view.status.value == "ready"
    assert view.api_key is not None
    assert view.api_key.scope == expected_scope
