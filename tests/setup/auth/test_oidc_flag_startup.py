from __future__ import annotations

import asyncio

import httpx
import httpx2
import pytest
import respx

from tests.conftest import build_test_vibe_config
from vibe.core.platform_auth import (
    MistralPlatformHTTPClient,
    PlatformCredentialRequired,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
)
from vibe.core.platform_auth._mistral import default_platform_credentials
from vibe.setup.auth._cli_oidc_platform_credentials import (
    CliOidcPlatformCredentialProvider,
)
from vibe.setup.auth._oidc_config import OidcConfig
from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTenant
from vibe.setup.auth._oidc_tenant import OidcTenantResolver
from vibe.utils.http import VibeAsyncHTTPClient

_API = PlatformCredentialTarget(base_url="https://api.mistral.ai")


@pytest.fixture
def stored(monkeypatch, tokens):
    """The credential slot, holding what discovery saves with the session."""
    slot = [tokens]
    monkeypatch.setattr(OidcCredentialStore, "_load", lambda self: slot[0])
    monkeypatch.setattr(
        OidcCredentialStore, "_save", lambda self, value: slot.__setitem__(0, value)
    )
    return slot


@pytest.fixture
def discovery(monkeypatch, tokens, stored):
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    requests = []
    original = VibeAsyncHTTPClient.__init__

    def reply(request):
        requests.append(request)
        if request.url.path == "/v1/users/me/workspaces":
            assert "x-external-organization-id" not in request.headers
            assert (
                request.headers["Authorization"]
                == f"Bearer {tokens.id_token.get_secret_value()}"
            )
            # Producer: dashboard/dashboard/users/public/routes.py:list_workspaces.
            return httpx2.Response(
                200,
                json={
                    "workspaces": [
                        {
                            "id": "workspace-a",
                            "organization_id": "org-a",
                            "name": "Default",
                        },
                        {
                            "id": "workspace-b",
                            "organization_id": "org-b",
                            "name": "Team",
                        },
                    ]
                },
            )
        return httpx2.Response(200, json={"ok": True})

    def init(self, **kwargs):
        kwargs["transport"] = httpx2.MockTransport(reply)
        original(self, **kwargs)

    monkeypatch.setattr(VibeAsyncHTTPClient, "__init__", init)
    return requests


@pytest.mark.asyncio
async def test_flag_alone_matches_production_defaults_and_discovers_tenant(
    tokens, discovery
):
    config = OidcConfig.from_env()
    provider = build_test_vibe_config().get_active_provider()
    assert provider.api_base == f"{config.audience}/v1"
    async with MistralPlatformHTTPClient(
        base_url=provider.api_base,
        credentials=default_platform_credentials("MISTRAL_API_KEY"),
    ) as client:
        await client.get("users/me")
    request = discovery[-1]
    assert request.url.path == "/v1/users/me"
    assert (
        request.headers["Authorization"]
        == f"Bearer {tokens.id_token.get_secret_value()}"
    )
    assert request.headers["x-external-organization-id"] == "org-a"
    assert request.headers["x-external-workspace-id"] == "workspace-a"


@pytest.mark.asyncio
async def test_concurrent_requests_discover_workspace_once(tokens, discovery):
    provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    results = await asyncio.gather(*(provider.resolve(_API) for _ in range(4)))
    assert all(
        isinstance(value, PlatformCredentialSnapshot)
        and value.headers["x-external-organization-id"] == "org-a"
        for value in results
    )
    assert len(discovery) == 1


@pytest.mark.asyncio
async def test_discovered_tenant_is_stored_and_survives_restart(
    tokens, discovery, stored
):
    first_provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    first = await first_provider.resolve(_API)
    assert isinstance(first, PlatformCredentialSnapshot)
    assert stored[0].tenant == OidcTenant(
        selection="", organization_id="org-a", workspace_id="workspace-a"
    )
    # A fresh provider with an empty resolver simulates an app-server restart:
    # both cached_principal() and resolve() reuse the persisted tenant without
    # a second discovery request.
    restarted = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    assert restarted.cached_principal() == first.principal
    second = await restarted.resolve(_API)
    assert isinstance(second, PlatformCredentialSnapshot)
    assert second.headers["x-external-organization-id"] == "org-a"
    assert second.headers["x-external-workspace-id"] == "workspace-a"
    assert second.principal == first.principal
    assert len(discovery) == 1


@pytest.mark.asyncio
async def test_workspace_override_resolves_its_organization(
    monkeypatch, tokens, discovery
):
    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "workspace-b")
    provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    resolved = await provider.resolve(_API)
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["x-external-organization-id"] == "org-b"
    assert resolved.headers["x-external-workspace-id"] == "workspace-b"


@pytest.mark.asyncio
async def test_explicit_organization_bypasses_discovery(monkeypatch, tokens, discovery):
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "explicit-org")
    provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    resolved = await provider.resolve(_API)
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["x-external-organization-id"] == "explicit-org"
    assert discovery == []


@pytest.mark.asyncio
async def test_missing_selected_workspace_does_not_choose_another(
    monkeypatch, tokens, discovery
):
    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "missing-workspace")
    provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    resolved = await provider.resolve(_API)
    assert resolved == PlatformCredentialRequired(reason="reauthentication_required")


@pytest.mark.asyncio
async def test_empty_workspace_list_does_not_send_tenant_request(
    monkeypatch, tokens, discovery, stored
):
    original = VibeAsyncHTTPClient.__init__

    def init(self, **kwargs):
        original(self, **kwargs)
        self._transport = httpx2.MockTransport(
            lambda request: httpx2.Response(200, json={"workspaces": []})
        )

    monkeypatch.setattr(VibeAsyncHTTPClient, "__init__", init)
    provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    resolved = await provider.resolve(_API)
    assert resolved == PlatformCredentialRequired(reason="reauthentication_required")
    assert stored[0].tenant is None


@pytest.mark.asyncio
async def test_workspace_override_searches_next_page(monkeypatch, tokens, discovery):
    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "chosen")
    original = VibeAsyncHTTPClient.__init__
    offsets = []

    def reply(request):
        offset = int(request.url.params["offset"])
        offsets.append(offset)
        if offset == 0:
            workspaces = [
                {"id": f"other-{index}", "organization_id": "other-org"}
                for index in range(100)
            ]
        else:
            workspaces = [{"id": "chosen", "organization_id": "chosen-org"}]
        return httpx2.Response(200, json={"workspaces": workspaces})

    def init(self, **kwargs):
        original(self, **kwargs)
        self._transport = httpx2.MockTransport(reply)

    monkeypatch.setattr(VibeAsyncHTTPClient, "__init__", init)
    provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    resolved = await provider.resolve(_API)
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["x-external-workspace-id"] == "chosen"
    assert resolved.headers["x-external-organization-id"] == "chosen-org"
    assert offsets == [0, 100]


@pytest.mark.asyncio
async def test_discovery_failure_is_safe_and_not_cached(
    monkeypatch, tokens, discovery, stored, respx_mock: respx.MockRouter
):
    issuer_discovery = respx_mock.get(
        f"{tokens.issuer}/.well-known/openid-configuration"
    ).mock(return_value=httpx.Response(503))
    original = VibeAsyncHTTPClient.__init__

    def init(self, **kwargs):
        original(self, **kwargs)
        self._transport = httpx2.MockTransport(
            lambda request: httpx2.Response(401, json={"secret": "token-secret"})
        )

    monkeypatch.setattr(VibeAsyncHTTPClient, "__init__", init)
    provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    resolved = await provider.resolve(_API)
    assert issuer_discovery.called
    assert resolved == PlatformCredentialRequired(reason="transient")
    assert "token-secret" not in repr(resolved)
    assert stored[0].tenant is None
