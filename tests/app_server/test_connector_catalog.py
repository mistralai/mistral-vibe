from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import logging
import os
from pathlib import Path
import threading
from threading import Event
import time
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
import respx

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.app_server._dispatch import DispatchResult, RequestFailure
from vibe.app_server._session_backend_port import (
    ConnectorAuthRequest,
    ConnectorConnectRequest,
    ResolvedConnector,
    ResolvedConnectorCatalog,
    ResolvedConnectorSelection,
    ResolvedConnectorTool,
    SessionBackend,
    SessionBackendError,
    SessionConnectorSourceState,
    SessionConnectorState,
)
import vibe.app_server.connector_catalog as connector_catalog
from vibe.app_server.connector_catalog import (
    ConnectorCatalogCache,
    ConnectorCatalogService,
    ConnectorCatalogUnavailableError,
    ConnectorCatalogValidationError,
    SharedConnectorCatalog,
    connector_cache_fingerprint,
    connector_source_enabled,
    connector_tool_enabled,
    resolve_connector_selection,
)
from vibe.app_server.models import AccountPlanKind
from vibe.app_server.protocol import ConnectorAuthRequiredParams, ProtocolErrorCode
from vibe.core.config import (
    ConnectorConfig,
    ProviderConfig,
    VibeConfigSchema,
    build_default_orchestrator,
)
from vibe.core.config.layers.growthbook import GrowthbookLayer
from vibe.core.experiments.active import ExperimentName
from vibe.core.identity import IdentityResult
from vibe.core.identity_cache import IdentityCache
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    PlatformCredentialProvider,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
)
from vibe.core.platform_auth._api_key import api_key_principal
from vibe.core.types import Backend
from vibe.setup.auth._auth_mechanism import AuthMechanism
from vibe.setup.auth.whoami import (
    HttpAccountGateway,
    SharedAccountGateway,
    WhoAmIResult,
    store_cached_whoami,
)


def _service(
    *,
    implicit_source_enabled: bool = False,
    cache_path: Path | None = None,
    fetch_bootstrap: connector_catalog.BootstrapFetcher | None = None,
    clock: Callable[[], float] | None = None,
) -> ConnectorCatalogService:
    """A channel's service over a process catalog of its own."""
    shared = SharedConnectorCatalog(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
        cache_path=cache_path,
        fetch_bootstrap=fetch_bootstrap,
        clock=clock or time.time,
    )
    return ConnectorCatalogService(
        shared, implicit_source_enabled=implicit_source_enabled
    )


def _key(api_key: str) -> ApiKeyPlatformCredentialProvider:
    return ApiKeyPlatformCredentialProvider.from_api_key(api_key)


async def _sent_api_key(credentials: PlatformCredentialProvider, base_url: str) -> str:
    """The API key a fetch with ``credentials`` sends."""
    snapshot = await credentials.resolve(PlatformCredentialTarget(base_url))
    assert isinstance(snapshot, PlatformCredentialSnapshot)
    return snapshot.headers["Authorization"].removeprefix("Bearer ")


def _account_reads(whoami: WhoAmIResult | None) -> SharedAccountGateway:
    account_reads = MagicMock(spec=SharedAccountGateway)
    account_reads.resolve_cached = AsyncMock(return_value=whoami)
    return account_reads


@pytest.mark.asyncio
async def test_manage_connectors_url_builds_console_share_link(monkeypatch) -> None:
    config = build_test_vibe_config(enable_connectors=True)
    provider = connector_catalog._ConnectorProvider(
        fingerprint="fp", base_url="https://api.mistral.ai", credentials=_key("k")
    )
    identity = IdentityResult.model_validate({
        "id": "user-1",
        "organization": {"id": "org-1", "name": "Org"},
        "workspace": {"id": "ws-1", "name": "Workspace"},
    })
    monkeypatch.setattr(
        connector_catalog,
        "_resolve_provider",
        lambda _config, _credentials=None: provider,
    )
    resolve = AsyncMock(return_value=identity)
    identity_cache = IdentityCache()
    monkeypatch.setattr(identity_cache, "resolve", resolve)

    url = await connector_catalog._manage_connectors_url(
        config, identity_cache, account_reads=_account_reads(None)
    )

    # Identity must be fetched from the versioned API base (.../v1/users/me),
    # not the bare connectors bootstrap server root.
    assert resolve.await_args is not None
    mistral_provider = config.get_mistral_provider()
    assert mistral_provider is not None
    identity_base = resolve.await_args.kwargs["base_url"]
    assert identity_base == mistral_provider.api_base
    assert identity_base.rstrip("/").endswith("/v1")

    assert url is not None
    assert url.startswith(f"{config.console_base_url}/build/connectors?shareContext=")
    from urllib.parse import parse_qs, urlsplit

    share_context = parse_qs(urlsplit(url).query)["shareContext"][0]
    assert json.loads(share_context) == {
        "organizationId": "org-1",
        "workspaceId": "ws-1",
    }


@pytest.mark.asyncio
async def test_manage_connectors_url_prefers_account_context_tenant_over_identity(
    monkeypatch,
) -> None:
    from urllib.parse import parse_qs, urlsplit

    from vibe.app_server.models import AccountPlanKind
    from vibe.setup.auth.whoami import SharedAccountGateway, WhoAmIResult

    config = build_test_vibe_config(enable_connectors=True)
    provider = connector_catalog._ConnectorProvider(
        fingerprint="fp", base_url="https://api.mistral.ai", credentials=_key("k")
    )
    monkeypatch.setattr(
        connector_catalog,
        "_resolve_provider",
        lambda _config, _credentials=None: provider,
    )
    identity_cache = IdentityCache()
    identity_resolve = AsyncMock(
        return_value=IdentityResult.model_validate({
            "id": "user-1",
            "organization": {"id": "org-browser", "name": "Domain Logic"},
            "workspace": {"id": "ws-browser", "name": "Domain Logic WS"},
        })
    )
    monkeypatch.setattr(identity_cache, "resolve", identity_resolve)
    account_reads = MagicMock(spec=SharedAccountGateway)
    account_reads.resolve_cached = AsyncMock(
        return_value=WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="FREE",
            organization_id="org-personal",
            workspace_id="ws-personal",
        )
    )

    url = await connector_catalog._manage_connectors_url(
        config, identity_cache, account_reads=account_reads
    )

    assert url is not None
    share_context = parse_qs(urlsplit(url).query)["shareContext"][0]
    assert json.loads(share_context) == {
        "organizationId": "org-personal",
        "workspaceId": "ws-personal",
    }
    identity_resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_manage_connectors_url_uses_account_context_when_fingerprint_is_none(
    monkeypatch,
) -> None:
    from urllib.parse import parse_qs, urlsplit

    from vibe.app_server.models import AccountPlanKind
    from vibe.setup.auth.whoami import SharedAccountGateway, WhoAmIResult

    config = build_test_vibe_config(enable_connectors=True)
    provider = connector_catalog._ConnectorProvider(
        fingerprint=None, base_url="https://api.mistral.ai", credentials=_key("k")
    )
    monkeypatch.setattr(
        connector_catalog,
        "_resolve_provider",
        lambda _config, _credentials=None: provider,
    )
    identity_cache = IdentityCache()
    identity_resolve = AsyncMock(
        return_value=IdentityResult.model_validate({
            "id": "user-1",
            "organization": {"id": "org-browser", "name": "Domain Logic"},
            "workspace": {"id": "ws-browser", "name": "Domain Logic WS"},
        })
    )
    monkeypatch.setattr(identity_cache, "resolve", identity_resolve)
    account_reads = MagicMock(spec=SharedAccountGateway)
    account_reads.resolve_cached = AsyncMock(
        return_value=WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="FREE",
            organization_id="org-personal",
            workspace_id="ws-personal",
        )
    )

    url = await connector_catalog._manage_connectors_url(
        config, identity_cache, account_reads=account_reads
    )

    assert url is not None
    share_context = parse_qs(urlsplit(url).query)["shareContext"][0]
    assert json.loads(share_context) == {
        "organizationId": "org-personal",
        "workspaceId": "ws-personal",
    }
    identity_resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_manage_connectors_url_never_mixes_partial_whoami_with_mismatched_identity(
    monkeypatch,
) -> None:
    from vibe.app_server.models import AccountPlanKind
    from vibe.setup.auth.whoami import SharedAccountGateway, WhoAmIResult

    config = build_test_vibe_config(enable_connectors=True)
    provider = connector_catalog._ConnectorProvider(
        fingerprint="fp", base_url="https://api.mistral.ai", credentials=_key("k")
    )
    monkeypatch.setattr(
        connector_catalog,
        "_resolve_provider",
        lambda _config, _credentials=None: provider,
    )
    identity_cache = IdentityCache()
    monkeypatch.setattr(
        identity_cache,
        "resolve",
        AsyncMock(
            return_value=IdentityResult.model_validate({
                "id": "user-1",
                "organization": {"id": "org-browser", "name": "Domain Logic"},
                "workspace": {"id": "ws-browser", "name": "Domain Logic WS"},
            })
        ),
    )
    account_reads = MagicMock(spec=SharedAccountGateway)
    account_reads.resolve_cached = AsyncMock(
        return_value=WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="FREE",
            organization_id="org-personal",
            workspace_id=None,
        )
    )

    url = await connector_catalog._manage_connectors_url(
        config, identity_cache, account_reads=account_reads
    )

    assert url is None


@pytest.mark.asyncio
async def test_manage_connectors_url_omits_link_for_oidc_when_account_context_unavailable(
    monkeypatch,
) -> None:
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    config = build_test_vibe_config(enable_connectors=True)
    oidc_credentials = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(), id_token=None, stored_tokens=lambda: None
    )
    provider = connector_catalog._ConnectorProvider(
        fingerprint="fp",
        base_url="https://api.mistral.ai",
        credentials=oidc_credentials,
        principal="oidc:v1:user-1:personal",
    )
    monkeypatch.setattr(
        connector_catalog,
        "_resolve_provider",
        lambda _config, _credentials=None: provider,
    )
    identity_cache = IdentityCache()
    identity_resolve = AsyncMock(
        return_value=IdentityResult.model_validate({
            "id": "user-1",
            "organization": {"id": "org-browser", "name": "Domain Logic"},
            "workspace": {"id": "ws-browser", "name": "Domain Logic WS"},
        })
    )
    monkeypatch.setattr(identity_cache, "resolve", identity_resolve)

    url = await connector_catalog._manage_connectors_url(
        config, identity_cache, account_reads=_account_reads(None)
    )

    assert url is None
    identity_resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_request_uses_shared_account_reads_for_oidc_manage_url(
    monkeypatch, tmp_path: Path
) -> None:
    from urllib.parse import parse_qs, urlsplit

    from vibe.app_server.protocol import ConnectorCatalogReadResponse
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    config = build_test_vibe_config(enable_connectors=True)
    orchestrator = FakeConfigOrchestrator(config)
    oidc_credentials = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(), id_token=None, stored_tokens=lambda: None
    )
    provider = connector_catalog._ConnectorProvider(
        fingerprint="fp-oidc",
        base_url="https://api.mistral.ai",
        credentials=oidc_credentials,
        principal="oidc:v1:user-1:personal",
    )
    monkeypatch.setattr(
        connector_catalog,
        "_resolve_provider",
        lambda _config, _credentials=None: provider,
    )
    identity_cache = IdentityCache()
    identity_resolve = AsyncMock(
        return_value=IdentityResult.model_validate({
            "id": "user-1",
            "organization": {"id": "org-browser", "name": "Domain Logic"},
            "workspace": {"id": "ws-browser", "name": "Domain Logic WS"},
        })
    )
    monkeypatch.setattr(identity_cache, "resolve", identity_resolve)

    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="FREE",
        organization_id="org-personal",
        workspace_id="ws-personal",
        can_access_private_resources=True,
    )
    account_reads = _account_reads(whoami)

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return {"connectors": []}

    async def sessionless_factory() -> FakeConfigOrchestrator:
        return orchestrator

    shared = SharedConnectorCatalog(
        identity=identity_cache,
        account_reads=account_reads,
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
    )
    service = ConnectorCatalogService(
        shared,
        implicit_source_enabled=False,
        sessionless_catalog_factory=sessionless_factory,
        credentials=lambda _env_var: oidc_credentials,
    )

    result = await service.dispatch(
        "connector_catalog/read", {}, root=None, notify=AsyncMock()
    )
    assert isinstance(result, DispatchResult)
    assert isinstance(result.response, ConnectorCatalogReadResponse)
    assert result.response.manage_url is not None
    share_context = parse_qs(urlsplit(result.response.manage_url).query)[
        "shareContext"
    ][0]
    assert json.loads(share_context) == {
        "organizationId": "org-personal",
        "workspaceId": "ws-personal",
    }
    identity_resolve.assert_not_awaited()

    # When account-context fails for OIDC, _read hides the manage link instead of
    # falling back to /v1/users/me's browser-session tenant.
    account_reads.resolve_cached = AsyncMock(return_value=None)
    unavailable = await service.dispatch(
        "connector_catalog/read", {}, root=None, notify=AsyncMock()
    )
    assert isinstance(unavailable, DispatchResult)
    assert isinstance(unavailable.response, ConnectorCatalogReadResponse)
    assert unavailable.response.manage_url is None
    identity_resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_manage_connectors_url_none_without_mistral_provider(monkeypatch) -> None:
    config = build_test_vibe_config(enable_connectors=True)
    monkeypatch.setattr(
        connector_catalog, "_resolve_provider", lambda _config, _credentials=None: None
    )

    assert (
        await connector_catalog._manage_connectors_url(
            config, IdentityCache(), account_reads=_account_reads(None)
        )
        is None
    )


@pytest.mark.asyncio
async def test_manage_connectors_url_none_when_identity_incomplete(monkeypatch) -> None:
    config = build_test_vibe_config(enable_connectors=True)
    provider = connector_catalog._ConnectorProvider(
        fingerprint="fp", base_url="https://api.mistral.ai", credentials=_key("k")
    )
    identity = IdentityResult.model_validate({
        "id": "user-1",
        "organization": {"id": "org-1", "name": "Org"},
    })
    monkeypatch.setattr(
        connector_catalog,
        "_resolve_provider",
        lambda _config, _credentials=None: provider,
    )
    identity_cache = IdentityCache()
    monkeypatch.setattr(identity_cache, "resolve", AsyncMock(return_value=identity))

    assert (
        await connector_catalog._manage_connectors_url(
            config, identity_cache, account_reads=_account_reads(None)
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("can_access_private_resources", "expected"),
    [(False, True), (True, False), (None, False)],
)
async def test_private_connectors_hidden_from_account_context(
    monkeypatch, can_access_private_resources: bool | None, expected: bool
) -> None:
    config = build_test_vibe_config(enable_connectors=True)
    provider = connector_catalog._ConnectorProvider(
        fingerprint="fp", base_url="https://api.mistral.ai", credentials=_key("k")
    )
    monkeypatch.setattr(
        connector_catalog,
        "_resolve_provider",
        lambda _config, _credentials=None: provider,
    )
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="FREE",
        can_access_private_resources=can_access_private_resources,
    )
    from vibe.setup.auth.whoami import SharedAccountGateway

    read = AsyncMock(return_value=whoami)

    class _FakeGateway:
        async def read(self, **kwargs: object) -> WhoAmIResult:
            return await read(**kwargs)

    account_reads = SharedAccountGateway(_FakeGateway())

    assert (
        await connector_catalog._private_connectors_hidden(
            config, account_reads=account_reads
        )
        is expected
    )
    assert read.await_args is not None
    assert read.await_args.kwargs["base_url"] == config.console_base_url
    assert read.await_args.kwargs["timeout"] == 2.0


@pytest.mark.asyncio
async def test_private_connectors_hidden_retries_whoami_only_after_cooldown(
    monkeypatch,
) -> None:
    from vibe.setup.auth.whoami import AccountGatewayUnavailable, SharedAccountGateway

    config = build_test_vibe_config(enable_connectors=True)
    provider = connector_catalog._ConnectorProvider(
        fingerprint="fp", base_url="https://api.mistral.ai", credentials=_key("k")
    )
    monkeypatch.setattr(
        connector_catalog,
        "_resolve_provider",
        lambda _config, _credentials=None: provider,
    )
    now = [1000.0]
    read = AsyncMock(side_effect=AccountGatewayUnavailable("down"))

    class _FakeGateway:
        async def read(self, **kwargs: object) -> WhoAmIResult:
            return await read(**kwargs)

    account_reads = SharedAccountGateway(_FakeGateway(), clock=lambda: now[0])

    assert (
        await connector_catalog._private_connectors_hidden(
            config, account_reads=account_reads
        )
        is False
    )
    assert (
        await connector_catalog._private_connectors_hidden(
            config, account_reads=account_reads
        )
        is False
    )
    assert read.await_count == 1

    # Keyed by the account's cache identity, never by the key itself.
    key = (config.console_base_url, api_key_principal("k"))
    assert "k" not in {
        part for entry in account_reads._whoami_failed_at for part in entry
    }
    now[0] += connector_catalog._WHOAMI_RETRY_SECONDS + 1
    read.side_effect = None
    read.return_value = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="FREE",
        can_access_private_resources=False,
    )

    assert (
        await connector_catalog._private_connectors_hidden(
            config, account_reads=account_reads
        )
        is True
    )
    assert read.await_count == 2
    assert key not in account_reads._whoami_failed_at


@pytest.mark.asyncio
async def test_private_connectors_hidden_reads_disk_cache_during_cooldown(
    monkeypatch,
) -> None:
    from vibe.setup.auth.whoami import AccountGatewayUnavailable, SharedAccountGateway

    config = build_test_vibe_config(enable_connectors=True)
    provider = connector_catalog._ConnectorProvider(
        fingerprint="fp", base_url="https://api.mistral.ai", credentials=_key("k")
    )
    monkeypatch.setattr(
        connector_catalog,
        "_resolve_provider",
        lambda _config, _credentials=None: provider,
    )
    read = AsyncMock(side_effect=AccountGatewayUnavailable("down"))

    class _FakeGateway:
        async def read(self, **kwargs: object) -> WhoAmIResult:
            return await read(**kwargs)

    account_reads = SharedAccountGateway(_FakeGateway())

    assert (
        await connector_catalog._private_connectors_hidden(
            config, account_reads=account_reads
        )
        is False
    )
    store_cached_whoami(
        api_key_principal("k"),
        WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="FREE",
            can_access_private_resources=False,
        ),
    )

    assert (
        await connector_catalog._private_connectors_hidden(
            config, account_reads=account_reads
        )
        is True
    )
    assert read.await_count == 1
    assert account_reads._whoami_failed_at == {}


@pytest.mark.asyncio
async def test_private_connectors_hidden_false_without_mistral_provider(
    monkeypatch,
) -> None:
    from vibe.setup.auth.whoami import HttpAccountGateway, SharedAccountGateway

    config = build_test_vibe_config(enable_connectors=True)
    monkeypatch.setattr(
        connector_catalog, "_resolve_provider", lambda _config, _credentials=None: None
    )
    account_reads = SharedAccountGateway(HttpAccountGateway())

    assert (
        await connector_catalog._private_connectors_hidden(
            config, account_reads=account_reads
        )
        is False
    )


def test_resolve_provider_gates_document_library_connector(monkeypatch) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")

    disabled = connector_catalog._resolve_provider(
        build_test_vibe_config(enable_connectors=True)
    )
    assert disabled is not None
    assert disabled.builtins == ("web_search",)

    enabled = connector_catalog._resolve_provider(
        build_test_vibe_config(
            enable_connectors=True, experimental_enable_document_library_connector=True
        )
    )
    assert enabled is not None
    assert enabled.builtins == ("web_search", "document_library")
    # The gated builtins must fold into the cache key so the two states never
    # collide on disk.
    assert disabled.fingerprint != enabled.fingerprint


def test_resolve_provider_gates_mistral_mcp_connector(monkeypatch) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")

    disabled = connector_catalog._resolve_provider(
        build_test_vibe_config(enable_connectors=True)
    )
    assert disabled is not None
    assert disabled.builtins == ("web_search",)

    enabled = connector_catalog._resolve_provider(
        build_test_vibe_config(
            enable_connectors=True, experimental_enable_mistral_mcp_connector=True
        )
    )
    assert enabled is not None
    assert enabled.builtins == ("web_search", "mistral_mcp")
    assert disabled.fingerprint != enabled.fingerprint


@pytest.mark.asyncio
@pytest.mark.usefixtures("connectors_enabled")
async def test_growthbook_variant_adds_mistral_mcp_to_resolved_builtins(
    monkeypatch,
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    orchestrator = await build_default_orchestrator()
    layer = orchestrator.get_layer(GrowthbookLayer.NAME)
    assert isinstance(layer, GrowthbookLayer)
    layer.set_variants({ExperimentName.MISTRAL_MCP_CONNECTOR.value: True})

    await orchestrator.reload()

    provider = connector_catalog._resolve_provider(orchestrator.config)
    assert provider is not None
    assert provider.builtins == ("web_search", "mistral_mcp")


def _connector(
    *,
    connector_id: str = "connector-1",
    name: str = "wiki",
    display_name: str | None = None,
    ready: bool = True,
    protocol: str | None = "mcp",
    tool_name: str = "search",
    bootstrap_errors: list[str] | None = None,
) -> dict[str, object]:
    connector: dict[str, object] = {
        "id": connector_id,
        "name": name,
        "status": {"is_ready": ready},
        "tools": [
            {
                "name": tool_name,
                "description": "Search docs",
                "inputSchema": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                },
            }
        ],
        "bootstrap_errors": bootstrap_errors,
    }
    if display_name is not None:
        connector["display_name"] = display_name
    if protocol is not None:
        connector["protocol"] = protocol
    return connector


def test_resolve_uses_backend_display_name_but_stable_alias() -> None:
    catalog = connector_catalog._resolve_catalog(
        {"connectors": [_connector(name="wiki", display_name="Company Wiki")]},
        "fingerprint",
    )

    connector = catalog.connectors[0]
    assert connector.display_name == "Company Wiki"
    # Alias stays derived from name, not the (possibly localized) display_name,
    # so connector ids/config/tool names don't churn.
    assert connector.alias == "wiki"


def test_resolve_falls_back_when_display_name_absent() -> None:
    """Older backends omit display_name; parsing tolerates it."""
    catalog = connector_catalog._resolve_catalog(
        {"connectors": [_connector(name="wiki")]}, "fingerprint"
    )

    connector = catalog.connectors[0]
    assert connector.display_name == "wiki"
    assert connector.alias == "wiki"


def test_connector_cache_round_trip_preserves_display_name() -> None:
    live = connector_catalog._resolve_catalog(
        {"connectors": [_connector(name="wiki", display_name="Company Wiki")]},
        "fingerprint",
    )
    entry = connector_catalog._cache_entry(live, stored_at=1_000)
    hit = connector_catalog._parse_cache_entry("fingerprint", entry, now=1_000)

    assert hit is not None
    cached = hit.catalog.connectors[0]
    assert cached.alias == "wiki"
    assert cached.display_name == "Company Wiki"
    assert hit.catalog.revision == live.revision


@pytest.mark.asyncio
async def test_connector_bootstrap_processing_runs_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The blocking HTTP setup and response parsing do not stall the caller's loop."""
    # Prepare
    event_loop_thread = threading.get_ident()
    construction_threads: list[int] = []
    parsing_threads: list[int] = []
    response = MagicMock()
    response.json.side_effect = lambda: (
        parsing_threads.append(threading.get_ident()),
        {"connectors": []},
    )[1]
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.request = AsyncMock(return_value=response)

    def build_client() -> MagicMock:
        construction_threads.append(threading.get_ident())
        return client

    monkeypatch.setattr(connector_catalog, "_build_bootstrap_http_client", build_client)

    # Do
    payload = await connector_catalog._fetch_bootstrap(
        "https://api.example.test", _key("secret")
    )

    # Assert
    assert payload == {"connectors": []}
    client.request.assert_awaited_once_with(
        "GET",
        "https://api.example.test/v1/connectors/bootstrap",
        follow_redirects=True,
        headers={"Authorization": "Bearer secret"},
        params={
            # Default omits the gated document_library connector.
            "include_auth_actionable_connectors": "true",
            "builtin_connectors": ("web_search",),
            "supports_mcp": "true",
        },
    )
    assert construction_threads[0] != event_loop_thread
    assert parsing_threads[0] != event_loop_thread


@pytest.mark.asyncio
async def test_connector_catalog_trusts_server_capability_filter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return {
            "connectors": [
                _connector(connector_id="mcp", name="MCP"),
                _connector(connector_id="legacy", name="Legacy", protocol=None),
                _connector(connector_id="empty", name="Empty", protocol=""),
                _connector(connector_id="http", name="HTTP", protocol="http"),
            ]
        }

    catalog = await _service(
        implicit_source_enabled=False,
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
    ).resolve_catalog(_orchestrator())

    assert catalog is not None
    assert [connector.raw_id for connector in catalog.connectors] == [
        "empty",
        "http",
        "legacy",
        "mcp",
    ]


@pytest.mark.asyncio
async def test_connector_catalog_resolution_runs_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Connector validation and projection do not stall the caller's event loop."""
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    event_loop_thread = threading.get_ident()
    resolution_threads: list[int] = []
    resolve_catalog = connector_catalog._resolve_catalog

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return {"connectors": [_connector()]}

    def record_resolution(
        payload: object, provider_fingerprint: str
    ) -> ResolvedConnectorCatalog:
        resolution_threads.append(threading.get_ident())
        return resolve_catalog(payload, provider_fingerprint)

    monkeypatch.setattr(connector_catalog, "_resolve_catalog", record_resolution)
    service = _service(
        implicit_source_enabled=False,
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
    )

    # Do
    catalog = await service.resolve_catalog(_orchestrator())

    # Assert
    assert catalog is not None
    assert resolution_threads[0] != event_loop_thread


@pytest.mark.asyncio
async def test_connector_catalog_async_read_keeps_keyring_and_disk_off_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Opening the cached catalog does not perform blocking reads on the caller's loop."""
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    event_loop_thread = threading.get_ident()
    provider_threads: list[int] = []
    cache_threads: list[int] = []
    resolve_provider = connector_catalog._resolve_provider

    def record_provider(config: VibeConfigSchema, credentials=None):
        provider_threads.append(threading.get_ident())
        return resolve_provider(config, credentials)

    def read_cache(_fingerprint: str, *, now: int):
        del now
        cache_threads.append(threading.get_ident())
        return None

    service = _service(
        implicit_source_enabled=False, cache_path=tmp_path / "connectors.json"
    )
    monkeypatch.setattr(connector_catalog, "_resolve_provider", record_provider)
    monkeypatch.setattr(
        ConnectorCatalogCache, "read", lambda _self, *a, **k: read_cache(*a, **k)
    )

    # Do
    result = await service.read_catalog(_orchestrator())

    # Assert
    assert result.catalog is None
    assert provider_threads[0] != event_loop_thread
    assert cache_threads[0] != event_loop_thread


def _orchestrator(*, connectors: list[ConnectorConfig] | None = None):
    return FakeConfigOrchestrator(
        build_test_vibe_config(enable_connectors=True, connectors=connectors or [])
    )


def _v2_entry(payload: object, *, stored_at: int = 1_000) -> dict[str, object]:
    return {"format": 3, "stored_at": stored_at, "payload": payload}


def _selection_catalog() -> ResolvedConnectorCatalog:
    return ResolvedConnectorCatalog(
        provider_fingerprint="provider",
        revision="catalog",
        connectors=(
            ResolvedConnector(
                raw_id="github/raw",
                alias="github",
                display_name="GitHub",
                ready=True,
                auth_action="none",
                tools=(
                    ResolvedConnectorTool(
                        raw_name="search", description="Search", input_schema={}
                    ),
                    ResolvedConnectorTool(
                        raw_name="write", description="Write", input_schema={}
                    ),
                    ResolvedConnectorTool(
                        raw_name="delete", description="Delete", input_schema={}
                    ),
                ),
            ),
            ResolvedConnector(
                raw_id="linear/raw",
                alias="linear",
                display_name="Linear",
                ready=True,
                auth_action="none",
                tools=(),
            ),
            ResolvedConnector(
                raw_id="slack/raw",
                alias="slack",
                display_name="Slack",
                ready=True,
                auth_action="none",
                tools=(
                    ResolvedConnectorTool(
                        raw_name="search", description="Search", input_schema={}
                    ),
                ),
            ),
        ),
    )


def _cache_catalog(fingerprint: str, alias: str) -> ResolvedConnectorCatalog:
    return ResolvedConnectorCatalog(
        provider_fingerprint=fingerprint,
        revision=f"revision-{alias}",
        connectors=(
            ResolvedConnector(
                raw_id=f"raw-{alias}",
                alias=alias,
                display_name=alias,
                ready=True,
                auth_action="none",
                tools=(),
            ),
        ),
    )


class _BusyConnectorControl:
    session_id = "session-1"

    def __init__(
        self,
        orchestrator: FakeConfigOrchestrator[VibeConfigSchema],
        state: SessionConnectorState,
    ) -> None:
        self.connector_config_orchestrator = orchestrator
        self.state = state
        self.catalog: ResolvedConnectorCatalog | None = None
        self.busy = True
        self.attempts: list[
            tuple[ResolvedConnectorCatalog, ResolvedConnectorSelection, bool]
        ] = []

    async def read_connectors(self) -> SessionConnectorState:
        return self.state

    def accepted_connector_catalog(self) -> ResolvedConnectorCatalog | None:
        return self.catalog

    async def reconfigure_connectors(
        self,
        catalog: ResolvedConnectorCatalog,
        selection: ResolvedConnectorSelection,
        *,
        force: bool,
    ) -> SessionConnectorState:
        self.attempts.append((catalog, selection, force))
        if self.busy:
            raise SessionBackendError(ProtocolErrorCode.CONFLICT, "busy")
        self.catalog = catalog
        self.state = replace(
            self.state,
            accepted_catalog_revision=catalog.revision,
            accepted_selection_revision=selection.selection_revision,
            route_revision="routes:2",
        )
        return self.state

    async def suspend_connectors(
        self, *, name: str, tool_name: str | None, reason: str
    ) -> SessionConnectorState:
        del name, tool_name, reason
        return self.state

    async def request_connector_auth(self, *, alias: str) -> ConnectorAuthRequest:
        raise NotImplementedError(alias)

    async def request_connector_connect(self, *, alias: str) -> ConnectorConnectRequest:
        source = next(item for item in self.state.sources if item.alias == alias)
        return ConnectorConnectRequest(
            session_id=self.session_id,
            raw_connector_id=source.raw_id,
            alias=alias,
            display_name=source.display_name,
        )


@pytest.mark.asyncio
async def test_opening_reads_an_expired_catalog_without_fetching(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A catalog cached an hour ago and a service that cannot fetch.
    *Do*: Read the cached catalog for opening a session, and with nothing cached.
    *Assert*: The expired catalog is returned without a fetch, and an empty
      cache answers None: opening never waits on the connector service.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    cache_path = tmp_path / "connectors.json"

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return {"connectors": [_connector()]}

    async def unreachable(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        raise AssertionError("opening a session must not fetch")

    orchestrator = _orchestrator()
    await _service(
        implicit_source_enabled=False,
        cache_path=cache_path,
        fetch_bootstrap=fetch,
        clock=lambda: 1_000,
    ).resolve_catalog(orchestrator)

    def service(path: Path) -> ConnectorCatalogService:
        return _service(
            implicit_source_enabled=False,
            cache_path=path,
            fetch_bootstrap=unreachable,
            clock=lambda: 1_000 + 3_600,
        )

    # Do
    expired = await service(cache_path).read_cached_catalog(orchestrator)
    empty = await service(tmp_path / "empty.json").read_cached_catalog(orchestrator)

    # Assert
    assert expired is not None
    assert [connector.alias for connector in expired.connectors] == ["wiki"]
    assert empty is None


@pytest.mark.asyncio
async def test_a_failed_bootstrap_answers_the_next_callers_until_it_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A connector backend that fails, with no cached catalog.
    *Do*: Resolve the catalog again inside the retry window, then after it.
    *Assert*: Callers inside the window fail at once without another fetch; the
    first one after it fetches again and recovers. Each caller would otherwise
    wait out its own bootstrap timeout against a backend that just failed.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    now = [1_000]
    fetches = 0
    backend_up = False

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        nonlocal fetches
        fetches += 1
        if not backend_up:
            raise TimeoutError("connectors backend is down")
        return {"connectors": [_connector()]}

    orchestrator = _orchestrator()
    service = _service(
        implicit_source_enabled=False,
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
        clock=lambda: now[0],
    )
    with pytest.raises(ConnectorCatalogUnavailableError):
        await service.resolve_catalog(orchestrator)

    # Do
    now[0] = 1_059
    with pytest.raises(ConnectorCatalogUnavailableError):
        await service.resolve_catalog(orchestrator)
    fetches_in_window = fetches
    backend_up = True
    now[0] = 1_060
    recovered = await service.resolve_catalog(orchestrator)

    # Assert
    assert fetches_in_window == 1
    assert recovered is not None
    assert fetches == 2


@pytest.mark.parametrize(("status", "fails"), [(404, False), (503, True)])
@pytest.mark.asyncio
async def test_a_server_without_a_connector_service_has_no_connectors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int, fails: bool
) -> None:
    """*Prepare*: A server answering the bootstrap with 404, as one without the
      connector service does (self-hosted, Private Cloud, a proxy), or 503.
    *Do*: Resolve the catalog.
    *Assert*: A 404 is an empty catalog, not a failure to warn about; a 503
      still fails.
    """
    import httpx2

    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")

    async def fetch(
        base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        request = httpx2.Request("GET", f"{base_url}/v1/connectors/bootstrap")
        response = httpx2.Response(status, request=request)
        raise httpx2.HTTPStatusError("bootstrap", request=request, response=response)

    service = _service(
        implicit_source_enabled=False,
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
        clock=lambda: 1_000,
    )

    # Do
    try:
        catalog = await service.resolve_catalog(_orchestrator())
        error = None
    except ConnectorCatalogUnavailableError as exc:
        catalog, error = None, exc

    # Assert
    if fails:
        assert error is not None
        assert "HTTP 503" in str(error)
    else:
        assert error is None
        assert catalog is not None
        assert catalog.connectors == ()


@pytest.mark.asyncio
async def test_a_failed_bootstrap_answers_another_service_in_the_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: One catalog service whose bootstrap just failed.
    *Do*: Resolve the same provider's catalog through a second service.
    *Assert*: The second fails at once without fetching: every channel of a
    multiplexed process builds its own service over the one process catalog,
    so each would otherwise wait out the same dead backend again.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    fetches = 0

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        nonlocal fetches
        fetches += 1
        raise TimeoutError("connectors backend is down")

    orchestrator = _orchestrator()
    shared = SharedConnectorCatalog(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
        clock=lambda: 1_000,
    )

    def service() -> ConnectorCatalogService:
        return ConnectorCatalogService(shared, implicit_source_enabled=False)

    with pytest.raises(ConnectorCatalogUnavailableError):
        await service().resolve_catalog(orchestrator)

    # Do
    with pytest.raises(ConnectorCatalogUnavailableError):
        await service().resolve_catalog(orchestrator)

    # Assert
    assert fetches == 1


@pytest.mark.asyncio
async def test_concurrent_first_fetches_share_one_bootstrap_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: Two channels' catalog services over one process catalog, no
      cached catalog, and a slow backend.
    *Do*: Resolve the same provider's catalog through both at once.
    *Assert*: One request answers both. Two sessions opening together in a
    shared process would otherwise each wait out the same slow request.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    fetches = 0
    release = asyncio.Event()

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        nonlocal fetches
        fetches += 1
        await release.wait()
        return {"connectors": [_connector()]}

    orchestrator = _orchestrator()

    shared = SharedConnectorCatalog(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
    )

    def service(_name: str) -> ConnectorCatalogService:
        return ConnectorCatalogService(shared, implicit_source_enabled=False)

    # Do
    first = asyncio.create_task(service("first").resolve_catalog(orchestrator))
    second = asyncio.create_task(service("second").resolve_catalog(orchestrator))
    await asyncio.sleep(0)
    release.set()
    catalogs = await asyncio.gather(first, second)

    # Assert
    assert fetches == 1
    assert all(catalog is not None for catalog in catalogs)


@pytest.mark.asyncio
async def test_a_forced_refresh_retries_a_failed_bootstrap_at_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A bootstrap that just failed and a backend that is back.
    *Do*: Force a refresh inside the retry window.
    *Assert*: It fetches and recovers. A user asking to refresh connectors
    must not be answered from the remembered failure.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    backend_up = False

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        if not backend_up:
            raise TimeoutError("connectors backend is down")
        return {"connectors": [_connector()]}

    orchestrator = _orchestrator()
    service = _service(
        implicit_source_enabled=False,
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
        clock=lambda: 1_000,
    )
    with pytest.raises(ConnectorCatalogUnavailableError):
        await service.resolve_catalog(orchestrator)
    backend_up = True

    # Do
    refreshed = await service.resolve_catalog(orchestrator, force_refresh=True)

    # Assert
    assert refreshed is not None


@pytest.mark.asyncio
async def test_connector_cache_reads_safe_legacy_record_without_rewrite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A fresh unversioned cache record written by the legacy registry.
    *Do*: Hydrate it through the host-owned catalog reader.
    *Assert*: The record is accepted, bounded in memory, and left byte-for-byte untouched.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    # Default config keeps the experimental document_library connector off, so
    # the resolved builtins — and thus the cache key — are web_search only.
    fingerprint = connector_cache_fingerprint(
        api_key_principal("test-key"), "https://api.mistral.ai", ("web_search",)
    )
    cache_path = tmp_path / "connectors.json"
    cache_path.write_text(
        json.dumps({
            fingerprint: {
                "stored_at_timestamp": 1_000,
                "payload": {
                    "connectors": [
                        _connector(
                            ready=False,
                            bootstrap_errors=["private upstream body with a token"],
                        )
                    ]
                },
            }
        }),
        encoding="utf-8",
    )
    before = cache_path.read_bytes()
    service = _service(
        implicit_source_enabled=False, cache_path=cache_path, clock=lambda: 1_100
    )

    # Do
    result = await service.read_catalog(_orchestrator())

    # Assert
    assert result.disposition == "fresh_cache"
    assert result.catalog is not None
    assert result.catalog.connectors[0].diagnostics == (
        "Connector failed to bootstrap.",
    )
    assert cache_path.read_bytes() == before


@pytest.mark.asyncio
async def test_connector_cache_round_trip_preserves_diagnostics_and_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    cache_path = tmp_path / "connectors.json"

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return {
            "connectors": [
                _connector(
                    ready=False,
                    bootstrap_errors=["oauth_failed: private provider detail"],
                )
            ]
        }

    writer = _service(
        implicit_source_enabled=False,
        cache_path=cache_path,
        fetch_bootstrap=fetch,
        clock=lambda: 1_000,
    )
    live = await writer.resolve_catalog(_orchestrator())
    reader = _service(
        implicit_source_enabled=False, cache_path=cache_path, clock=lambda: 1_001
    )

    cached = (await reader.read_catalog(_orchestrator())).catalog

    assert live is not None
    assert cached is not None
    assert cached.revision == live.revision
    assert (
        cached.connectors[0].diagnostics
        == live.connectors[0].diagnostics
        == ("Connector bootstrap issue: oauth_failed",)
    )


def test_non_utf8_connector_cache_is_ignored_and_overwritten(tmp_path: Path) -> None:
    cache_path = tmp_path / "connectors.json"
    cache_path.write_bytes(b'{"k": "\xff"}')
    cache = ConnectorCatalogCache(cache_path)

    assert cache.read("first", now=1_000) is None

    cache.write(_cache_catalog("first", "first"), stored_at=1_000)
    assert cache.read("first", now=1_000) is not None


def test_connector_cache_write_skips_rewrite_when_catalog_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A cache file already holding this account's current catalog.
    *Do*: Write the same catalog again under a later ``stored_at``.
    *Assert*: Nothing is written to the main file and no replace runs, but the
    entry's reported ``stored_at`` still advances to the later write.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    catalog = _cache_catalog("fingerprint", "alias")
    cache.write(catalog, stored_at=1_000)
    before = cache_path.read_bytes()
    rewrites: list[None] = []
    original_write_entries = ConnectorCatalogCache._write_entries

    def spy_write_entries(
        self: ConnectorCatalogCache, entries: Mapping[str, object]
    ) -> None:
        rewrites.append(None)
        original_write_entries(self, entries)

    monkeypatch.setattr(ConnectorCatalogCache, "_write_entries", spy_write_entries)

    # Do
    written = cache.write(catalog, stored_at=2_000)

    # Assert
    assert written is True
    assert rewrites == []
    assert cache_path.read_bytes() == before
    hit = cache.read("fingerprint", now=2_000)
    assert hit is not None
    assert hit.catalog.connectors[0].alias == "alias"
    assert hit.stored_at == 2_000


def test_connector_cache_write_rewrites_when_catalog_changes(tmp_path: Path) -> None:
    """*Prepare*: A cache file holding an earlier version of this account's catalog.
    *Do*: Write a catalog whose content differs for the same fingerprint.
    *Assert*: The file is rewritten and the new content is what is served back.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    fingerprint = "fingerprint"
    cache.write(_cache_catalog(fingerprint, "alias-a"), stored_at=1_000)
    before = cache_path.read_bytes()

    # Do
    written = cache.write(_cache_catalog(fingerprint, "alias-b"), stored_at=1_001)

    # Assert
    assert written is True
    assert cache_path.read_bytes() != before
    hit = cache.read(fingerprint, now=1_001)
    assert hit is not None
    assert hit.catalog.connectors[0].alias == "alias-b"


def test_connector_cache_skip_is_insensitive_to_bootstrap_wire_order(
    tmp_path: Path,
) -> None:
    """*Prepare*: Two bootstrap payloads naming the same connectors and tools
    in a different wire order.
    *Do*: Resolve and write both, back to back, for the same account.
    *Assert*: ``_resolve_catalog`` already sorts connectors by id and tools by
    name before either is cached, so the second write's equality check still
    matches and the main file is left untouched.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    fingerprint = "fingerprint"
    first_catalog = connector_catalog._resolve_catalog(
        {
            "connectors": [
                _connector(connector_id="b", name="b-connector"),
                _connector(connector_id="a", name="a-connector"),
            ]
        },
        fingerprint,
    )
    second_catalog = connector_catalog._resolve_catalog(
        {
            "connectors": [
                _connector(connector_id="a", name="a-connector"),
                _connector(connector_id="b", name="b-connector"),
            ]
        },
        fingerprint,
    )
    cache.write(first_catalog, stored_at=1_000)
    before = cache_path.read_bytes()

    # Do
    written = cache.write(second_catalog, stored_at=2_000)

    # Assert
    assert written is True
    assert cache_path.read_bytes() == before
    hit = cache.read(fingerprint, now=2_000)
    assert hit is not None
    assert hit.stored_at == 2_000


def test_a_json_type_only_change_still_rewrites_the_entry(tmp_path: Path) -> None:
    """*Prepare*: An entry whose connector is ready (``True``).
    *Do*: Write the same account again with ``ready=1`` -- a different JSON
    type that Python's ``==`` treats as equal to ``True``.
    *Assert*: The entry is rewritten with the new JSON type instead of being
    left on disk under a merely bumped freshness marker.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    bool_catalog = _cache_catalog("acct", "alias")
    cache.write(bool_catalog, stored_at=500)
    int_catalog = replace(
        bool_catalog,
        connectors=(replace(bool_catalog.connectors[0], ready=cast(bool, 1)),),
    )

    # Do
    cache.write(int_catalog, stored_at=1_000)

    # Assert
    raw = json.loads(cache_path.read_text(encoding="utf-8"))
    assert raw["acct"]["payload"]["connectors"][0]["status"]["is_ready"] == 1
    assert raw["acct"]["stored_at"] == 1_000


def test_a_clock_correction_rewrites_a_future_dated_unchanged_entry(
    tmp_path: Path,
) -> None:
    """*Prepare*: A catalog is first written with a bad clock, far in the
    future.
    *Do*: The same (unchanged) catalog is written again after the clock is
    corrected, at a much earlier timestamp.
    *Assert*: The entry's own ``stored_at`` is corrected by a full rewrite,
    not just a freshness bump: bumping freshness alone could never lower the
    entry's effective floor below its own (still future) ``stored_at``, so a
    read at the corrected time would otherwise stay an unservable miss.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    catalog = _cache_catalog("acct", "alias")
    future_stored_at = 10_000_000
    corrected_stored_at = 1_000
    cache.write(catalog, stored_at=future_stored_at)

    # Do
    cache.write(catalog, stored_at=corrected_stored_at)

    # Assert
    raw = json.loads(cache_path.read_text(encoding="utf-8"))
    assert raw["acct"]["stored_at"] == corrected_stored_at
    hit = cache.read("acct", now=corrected_stored_at)
    assert hit is not None
    assert hit.stored_at == corrected_stored_at


def test_a_malformed_stored_at_on_an_unchanged_entry_is_healed_by_a_rewrite(
    tmp_path: Path,
) -> None:
    """*Prepare*: An unchanged entry whose own ``stored_at`` was somehow
    corrupted to a non-integer value on disk.
    *Do*: Write the same (unchanged) catalog again.
    *Assert*: The entry is rewritten with a valid integer ``stored_at``
    instead of being left corrupted under a bumped freshness marker --
    `_cache_entry_header` rejects a non-integer outright, so no freshness
    value could ever heal it.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    catalog = _cache_catalog("acct", "alias")
    cache.write(catalog, stored_at=500)
    raw = json.loads(cache_path.read_text(encoding="utf-8"))
    raw["acct"]["stored_at"] = "corrupted"
    cache_path.write_text(json.dumps(raw), encoding="utf-8")

    # Do
    cache.write(catalog, stored_at=1_000)

    # Assert
    healed = json.loads(cache_path.read_text(encoding="utf-8"))
    assert healed["acct"]["stored_at"] == 1_000
    hit = cache.read("acct", now=1_000)
    assert hit is not None


def _write_entry_without_freshness(
    cache_path: Path, catalog: ResolvedConnectorCatalog, *, stored_at: int
) -> None:
    entries = json.loads(cache_path.read_text(encoding="utf-8"))
    entries[catalog.provider_fingerprint] = connector_catalog._cache_entry(
        catalog, stored_at=stored_at
    )
    cache_path.write_text(json.dumps(entries), encoding="utf-8")


def test_an_old_writers_older_entry_is_not_served_under_a_newer_confirmation(
    tmp_path: Path,
) -> None:
    """*Prepare*: Catalog v1 is written at 500 and confirmed unchanged at 1_000.
    *Do*: A Vibe that predates the freshness marker saves v2 with an older
    ``stored_at`` of 990, rewriting the main file without touching the marker.
    *Assert*: The read serves v2 at its own 990, not at v1's confirmation.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    cache.write(_cache_catalog("acct", "v1"), stored_at=500)
    cache.write(_cache_catalog("acct", "v1"), stored_at=1_000)

    # Do
    _write_entry_without_freshness(
        cache_path, _cache_catalog("acct", "v2"), stored_at=990
    )

    # Assert
    hit = cache.read("acct", now=1_000)
    assert hit is not None
    assert hit.catalog.connectors[0].alias == "v2"
    assert hit.stored_at == 990


def test_a_confirmation_for_other_content_with_the_same_stored_at_is_ignored(
    tmp_path: Path,
) -> None:
    """*Prepare*: Catalog v1 is written at 500 and confirmed unchanged at 1_000.
    *Do*: An old writer replaces it with v2 under the same ``stored_at`` of 500.
    *Assert*: The marker's digest no longer matches the entry, so the read
    serves v2 at 500 instead of adopting v1's confirmation.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    cache.write(_cache_catalog("acct", "v1"), stored_at=500)
    cache.write(_cache_catalog("acct", "v1"), stored_at=1_000)

    # Do
    _write_entry_without_freshness(
        cache_path, _cache_catalog("acct", "v2"), stored_at=500
    )

    # Assert
    hit = cache.read("acct", now=1_000)
    assert hit is not None
    assert hit.catalog.connectors[0].alias == "v2"
    assert hit.stored_at == 500


def test_a_crash_between_the_entry_and_marker_writes_does_not_age_in_new_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Catalog v1 is written at 500 and confirmed unchanged at 1_000.
    *Do*: v2 is written at 800, and the process dies right after the main file
    is replaced, before the marker is touched.
    *Assert*: The read serves v2 at its own 800, not at v1's 1_000.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    cache.write(_cache_catalog("acct", "v1"), stored_at=500)
    cache.write(_cache_catalog("acct", "v1"), stored_at=1_000)

    def crash(self: ConnectorCatalogCache, freshness: object) -> None:
        raise OSError("crashed before the marker write")

    monkeypatch.setattr(ConnectorCatalogCache, "_write_freshness", crash)

    # Do
    with pytest.raises(OSError, match="crashed"):
        cache.write(_cache_catalog("acct", "v2"), stored_at=800)
    monkeypatch.undo()

    # Assert
    hit = ConnectorCatalogCache(cache_path).read("acct", now=1_000)
    assert hit is not None
    assert hit.catalog.connectors[0].alias == "v2"
    assert hit.stored_at == 800


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0,
    reason="needs POSIX permissions that apply to the test user",
)
def test_a_read_only_cache_directory_still_serves_from_cache(tmp_path: Path) -> None:
    """*Prepare*: A cache directory shipped read-only, with the cache and
    marker files but no lock file (a prebuilt container image, for example).
    *Do*: Read the cached account.
    *Assert*: The read serves the entry; it never needs to create a lock file.
    """
    # Prepare
    cache_dir = tmp_path / "vibe"
    cache_dir.mkdir()
    cache_path = cache_dir / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    cache.write(_cache_catalog("acct", "alias"), stored_at=500)
    cache.write(_cache_catalog("acct", "alias"), stored_at=1_000)
    (cache_dir / f".{cache_path.name}.lock").unlink()
    for path in cache_dir.iterdir():
        path.chmod(0o444)
    cache_dir.chmod(0o555)

    # Do
    try:
        hit = cache.read("acct", now=1_000)
    finally:
        cache_dir.chmod(0o755)

    # Assert
    assert hit is not None
    assert hit.stored_at == 1_000


def test_an_unchanged_refresh_prunes_an_expired_sibling(tmp_path: Path) -> None:
    """*Prepare*: A sibling account written at 1 and this account written while
    the sibling is still servable.
    *Do*: Refresh this account with an unchanged catalog after the sibling has
    expired.
    *Assert*: The sibling's bytes are dropped from the main file and this
    account's entry is still served at the refresh time.
    """
    # Prepare
    max_age_s = int(connector_catalog.CONNECTOR_CATALOG_POLICY.max_age_s)
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    cache.write(_cache_catalog("sibling", "sibling"), stored_at=1)
    cache.write(_cache_catalog("acct", "alias"), stored_at=max_age_s)

    # Do
    written = cache.write(_cache_catalog("acct", "alias"), stored_at=max_age_s + 10)

    # Assert
    assert written is True
    assert set(json.loads(cache_path.read_text(encoding="utf-8"))) == {"acct"}
    hit = cache.read("acct", now=max_age_s + 10)
    assert hit is not None
    assert hit.stored_at == max_age_s + 10


def test_a_late_unchanged_save_neither_rewrites_nor_ages_the_entry(
    tmp_path: Path,
) -> None:
    """*Prepare*: This account's catalog is on disk with ``stored_at=2_000``.
    *Do*: An unchanged save whose fetch finished earlier (``stored_at=1_500``)
    lands late, at ``now=2_100``.
    *Assert*: The main file is untouched and the entry is still served at 2_000.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    catalog = _cache_catalog("acct", "alias")
    cache.write(catalog, stored_at=2_000)
    before = cache_path.read_bytes()

    # Do
    written = cache.write(catalog, stored_at=1_500, now=2_100)

    # Assert
    assert written is True
    assert cache_path.read_bytes() == before
    hit = cache.read("acct", now=2_100)
    assert hit is not None
    assert hit.stored_at == 2_000


def test_an_older_confirmation_does_not_lower_a_newer_one(tmp_path: Path) -> None:
    """*Prepare*: This account's catalog written at 500 and confirmed at 2_000.
    *Do*: A late unchanged save confirms it again at 1_000.
    *Assert*: The entry is still served at 2_000.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    catalog = _cache_catalog("acct", "alias")
    cache.write(catalog, stored_at=500)
    cache.write(catalog, stored_at=2_000)

    # Do
    cache.write(catalog, stored_at=1_000, now=2_100)

    # Assert
    hit = cache.read("acct", now=2_100)
    assert hit is not None
    assert hit.stored_at == 2_000


@pytest.mark.parametrize(
    "marker",
    [
        b"\xff\xfe not json",
        b'{"acct": 1000}',
        b'{"acct": {"confirmed_at": "1000", "entry_stored_at": 500}}',
        b"[]",
    ],
)
def test_a_corrupt_freshness_marker_falls_back_to_the_entry_stored_at(
    tmp_path: Path, marker: bytes
) -> None:
    """*Prepare*: This account's catalog written at 500 and confirmed at 1_000.
    *Do*: Replace the marker file with corrupt or foreign bytes, then read.
    *Assert*: The read serves the entry at its own 500.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    catalog = _cache_catalog("acct", "alias")
    cache.write(catalog, stored_at=500)
    cache.write(catalog, stored_at=1_000)

    # Do
    (tmp_path / ".connectors.json.freshness").write_bytes(marker)
    hit = cache.read("acct", now=1_000)

    # Assert
    assert hit is not None
    assert hit.stored_at == 500


def test_entry_digest_is_none_for_an_entry_that_cannot_be_canonically_encoded() -> None:
    """*Prepare*: A raw entry holding a value ``json.dumps`` cannot encode.
    *Do*: Digest it.
    *Assert*: The digest is ``None``, not an empty string: two different
    unencodable entries must not collide on the same digest.
    """
    raw_entry: dict[object, object] = {"stored_at": 500, "payload": {"bad": {1, 2, 3}}}

    assert connector_catalog._entry_digest(raw_entry) is None


def test_a_confirmation_never_vouches_for_an_entry_it_cannot_digest() -> None:
    """*Prepare*: A confirmation left over from an older Vibe that stored an
    empty-string digest for an entry it could not encode either.
    *Do*: Ask whether it vouches for a different, also-unencodable entry
    with the same ``stored_at``.
    *Assert*: It does not: two unencodable entries must not vouch for each
    other just because they both fail to digest the same way.
    """
    confirmation = connector_catalog._Confirmation(
        confirmed_at=1_000, entry_stored_at=500, entry_digest=""
    )
    unencodable_entry = {"stored_at": 500, "payload": {"bad": {1, 2, 3}}}

    assert confirmation.vouches_for(unencodable_entry) is False


def test_confirming_an_undigestable_entry_writes_no_freshness_marker(
    tmp_path: Path,
) -> None:
    """*Prepare*: An existing entry that cannot be canonically encoded.
    *Do*: Confirm it unchanged at a later ``stored_at``.
    *Assert*: No ``.freshness`` file is written: a confirmation that could
    never be matched back on read would be worse than none.
    """
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    existing = {"stored_at": 500, "payload": {"bad": {1, 2, 3}}}

    cache._confirm("acct", existing, {}, 600, now=600)

    assert not (tmp_path / ".connectors.json.freshness").exists()


def test_a_confirmation_from_the_future_is_ignored_on_read(tmp_path: Path) -> None:
    """*Prepare*: This account's catalog written at 500 and confirmed by a
    process whose clock ran far ahead.
    *Do*: Read it at the real time.
    *Assert*: The read falls back to the entry's own 500 instead of missing.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    cache = ConnectorCatalogCache(cache_path)
    catalog = _cache_catalog("acct", "alias")
    cache.write(catalog, stored_at=500)
    cache.write(catalog, stored_at=10_000_000)

    # Do
    hit = cache.read("acct", now=1_000)

    # Assert
    assert hit is not None
    assert hit.stored_at == 500


@pytest.mark.asyncio
async def test_a_second_process_adopts_an_unchanged_catalogs_later_confirmation_without_fetching(
    tmp_path: Path,
) -> None:
    """*Prepare*: Process A's ``RemoteCache`` fetches a catalog and writes it
    to disk at ``t=0``. At ``t=first_refresh_age`` (past ``refresh_after_s``
    since that write) A refreshes again with the same, unchanged catalog,
    taking the skip-write path, which only bumps the on-disk freshness marker.
    *Do*: Process B, a fresh ``RemoteCache`` over the same disk file, checks
    the key at ``t=second_check_age``: within ``refresh_after_s`` of A's
    second refresh, but well past it relative to A's first write.
    *Assert*: B adopts A's confirmation as fresh and never live-fetches —
    the cross-process freshness sharing ``RemoteCache._run`` relies on
    survives the skip path. This fails against a ``stored_at`` frozen at the
    first write, which by ``second_check_age`` looks stale on its own.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    fingerprint = "f" * 64
    catalog = _cache_catalog(fingerprint, "alias")
    now = [1_000_000.0]
    started_at = now[0]
    first_refresh_age = 150
    second_check_age = first_refresh_age + 90
    policy = replace(
        connector_catalog.CONNECTOR_CATALOG_POLICY,
        refresh_after_s=100,
        max_age_s=10_000,
    )
    provider = connector_catalog._ConnectorProvider(
        fingerprint=fingerprint,
        base_url="https://api.mistral.ai",
        credentials=_key("k"),
    )

    async def fetch_a(_key: object) -> ResolvedConnectorCatalog:
        return catalog

    cache_a = connector_catalog.RemoteCache(
        "a",
        policy,
        fetch_a,
        store=connector_catalog._DiskConnectorCatalogStore(cache_path, lambda: now[0]),
        clock=lambda: now[0],
    )
    await cache_a.refresh(provider)

    now[0] = started_at + first_refresh_age
    await cache_a.refresh(provider)

    fetch_calls_b = 0

    async def fetch_b(_key: object) -> ResolvedConnectorCatalog:
        nonlocal fetch_calls_b
        fetch_calls_b += 1
        return catalog

    cache_b = connector_catalog.RemoteCache(
        "b",
        policy,
        fetch_b,
        store=connector_catalog._DiskConnectorCatalogStore(cache_path, lambda: now[0]),
        clock=lambda: now[0],
    )
    now[0] = started_at + second_check_age

    # Do
    held = await cache_b.first(provider, timeout_s=1.0)
    started_a_flight = await cache_b.settled(provider, timeout_s=1.0)

    # Assert
    assert held is not None
    assert held.value.connectors[0].alias == "alias"
    assert started_a_flight is False
    assert fetch_calls_b == 0


def test_concurrent_connector_cache_writers_preserve_account_entries(
    tmp_path: Path,
) -> None:
    first_read = Event()
    release_first = Event()
    second_done = Event()
    cache_path = tmp_path / "connectors.json"

    class PausingCache(ConnectorCatalogCache):
        def _read_entries(self) -> dict[str, object]:
            entries = super()._read_entries()
            first_read.set()
            assert release_first.wait(timeout=2)
            return entries

    def write_second() -> None:
        ConnectorCatalogCache(cache_path).write(
            _cache_catalog("second", "second"), stored_at=1_000
        )
        second_done.set()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(
            PausingCache(cache_path).write,
            _cache_catalog("first", "first"),
            stored_at=1_000,
        )
        assert first_read.wait(timeout=2)
        second = executor.submit(write_second)
        assert not second_done.wait(timeout=0.1)
        release_first.set()
        first.result(timeout=2)
        second.result(timeout=2)

    assert set(json.loads(cache_path.read_text(encoding="utf-8"))) == {
        "first",
        "second",
    }


def test_concurrent_connector_cache_writers_preserve_entries_when_one_skips_rewrite(
    tmp_path: Path,
) -> None:
    """*Prepare*: "first"'s catalog is already on disk and unchanged, so its
    writer takes the skip path; "second" is a brand-new account writing
    concurrently.
    *Do*: Run both writers at once, with "first" paused mid-lock right after
    it reads the main entries file.
    *Assert*: The shared file lock still serializes them (``second`` cannot
    finish first), and both accounts' entries and freshness markers survive,
    whichever writer took which path.
    """
    # Prepare
    first_read = Event()
    release_first = Event()
    second_done = Event()
    cache_path = tmp_path / "connectors.json"
    first_catalog = _cache_catalog("first", "first")
    ConnectorCatalogCache(cache_path).write(first_catalog, stored_at=900)

    class PausingCache(ConnectorCatalogCache):
        def _read_entries(self) -> dict[str, object]:
            entries = super()._read_entries()
            first_read.set()
            assert release_first.wait(timeout=2)
            return entries

    def write_second() -> None:
        ConnectorCatalogCache(cache_path).write(
            _cache_catalog("second", "second"), stored_at=1_000
        )
        second_done.set()

    # Do
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(
            PausingCache(cache_path).write, first_catalog, stored_at=1_000
        )
        assert first_read.wait(timeout=2)
        second = executor.submit(write_second)
        assert not second_done.wait(timeout=0.1)
        release_first.set()
        first.result(timeout=2)
        second.result(timeout=2)

    # Assert
    assert set(json.loads(cache_path.read_text(encoding="utf-8"))) == {
        "first",
        "second",
    }
    cache = ConnectorCatalogCache(cache_path)
    first_hit = cache.read("first", now=1_000)
    second_hit = cache.read("second", now=1_000)
    assert first_hit is not None
    assert first_hit.stored_at == 1_000
    assert second_hit is not None
    assert second_hit.stored_at == 1_000


def test_a_lock_free_reader_never_pairs_stale_entries_with_a_newer_confirmation(
    tmp_path: Path,
) -> None:
    """*Prepare*: "first"'s catalog v1 is on disk at ``stored_at=500``.
    *Do*: Pause a read right after it loads the main file. While it is paused,
    one writer replaces the entry with v2 at 600 and another confirms v2 at
    5_000; both finish because reads take no lock.
    *Assert*: The read pairs v1's entry with v2's marker, sees that the marker
    vouches for other content, and serves v1 at its own 500.
    """
    # Prepare
    read_entries_done = Event()
    release_read = Event()
    cache_path = tmp_path / "connectors.json"
    ConnectorCatalogCache(cache_path).write(
        _cache_catalog("first", "first"), stored_at=500
    )

    class PausingCache(ConnectorCatalogCache):
        def _read_entries(self) -> dict[str, object]:
            entries = super()._read_entries()
            read_entries_done.set()
            assert release_read.wait(timeout=5)
            return entries

    second_catalog = _cache_catalog("first", "second-alias")

    def write_second() -> None:
        ConnectorCatalogCache(cache_path).write(second_catalog, stored_at=600)
        ConnectorCatalogCache(cache_path).write(second_catalog, stored_at=5_000)

    # Do
    with ThreadPoolExecutor(max_workers=2) as executor:
        read = executor.submit(PausingCache(cache_path).read, "first", now=5_000)
        assert read_entries_done.wait(timeout=2)
        writer = executor.submit(write_second)
        try:
            writer.result(timeout=2)
        finally:
            release_read.set()
        hit = read.result(timeout=2)

    # Assert
    assert hit is not None
    assert hit.catalog.connectors[0].alias == "first"
    assert hit.stored_at == 500


@pytest.mark.parametrize(
    "entry",
    [
        _v2_entry({"connectors": []}, stored_at=1_101),
        _v2_entry({"connectors": "not-a-list"}),
        _v2_entry({"connectors": [_connector()]}, stored_at=1_100 - 7 * 24 * 3600),
    ],
    ids=["future", "malformed", "expired"],
)
def test_connector_cache_rejects_unsafe_records(
    tmp_path: Path, entry: dict[str, object]
) -> None:
    """*Prepare*: A future, malformed, expired, or over-limit V2 cache record.
    *Do*: Read the record without network fallback.
    *Assert*: The unsafe record is treated as a cache miss.
    """
    # Prepare
    fingerprint = "f" * 64
    cache_path = tmp_path / "connectors.json"
    cache_path.write_text(json.dumps({fingerprint: entry}), encoding="utf-8")

    # Do
    result = ConnectorCatalogCache(cache_path).read(fingerprint, now=1_100)

    # Assert
    assert result is None


def test_connector_cache_keeps_a_malformed_current_format_sibling_across_writes(
    tmp_path: Path,
) -> None:
    """*Prepare*: A current-format (``format=3``) sibling entry whose payload
    is structurally broken in a way only full validation catches
    (``connectors`` is not a list) — the same record as the "malformed" case
    above, but written as a bystander to a different account's writes.
    *Do*: Write several unrelated accounts' catalogs, one per call.
    *Assert*: ``write``'s cheap per-entry check cannot tell this apart from a
    healthy entry without doing exactly the validation this cache now skips,
    so it is not pruned by any of those writes; ``read`` for its own
    fingerprint still refuses to ever serve it. This is the documented
    tradeoff, not a regression: it already held before the freshness fix.
    """
    # Prepare
    cache_path = tmp_path / "connectors.json"
    malformed_fingerprint = "m" * 64
    cache_path.write_text(
        json.dumps({malformed_fingerprint: _v2_entry({"connectors": "not-a-list"})}),
        encoding="utf-8",
    )
    cache = ConnectorCatalogCache(cache_path)

    # Do
    for index in range(3):
        cache.write(
            _cache_catalog(f"other-{index}", f"alias-{index}"), stored_at=1_000 + index
        )

    # Assert
    entries = json.loads(cache_path.read_text(encoding="utf-8"))
    assert malformed_fingerprint in entries
    assert cache.read(malformed_fingerprint, now=1_100) is None


def test_connector_cache_drops_faulty_connector_but_keeps_siblings(
    tmp_path: Path,
) -> None:
    # A cached record with one invalid connector must not poison the whole cache
    # read: the faulty row is dropped and its healthy sibling survives.
    entry = _v2_entry({
        "connectors": [
            _connector(name="wiki"),
            {
                **_connector(connector_id="c-dup", name="dup"),
                "tools": [
                    {"name": "same", "inputSchema": {}},
                    {"name": "same", "inputSchema": {}},
                ],
            },
        ]
    })
    fingerprint = "f" * 64
    cache_path = tmp_path / "connectors.json"
    cache_path.write_text(json.dumps({fingerprint: entry}), encoding="utf-8")

    result = ConnectorCatalogCache(cache_path).read(fingerprint, now=1_100)

    assert result is not None
    assert [connector.alias for connector in result.catalog.connectors] == ["wiki"]


@pytest.mark.asyncio
async def test_successful_bootstrap_writes_redacted_bounded_v2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A bootstrap response containing service-only fields and a raw diagnostic.
    *Do*: Resolve the account catalog through the service.
    *Assert*: The atomic V2 cache contains only reduced fields and no credentials or raw body.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "super-secret-key")
    cache_path = tmp_path / "connectors.json"

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return {
            "connectors": [
                {
                    **_connector(
                        bootstrap_errors=["Bearer super-secret-token from upstream"]
                    ),
                    "description": "private connector description",
                    "auth_action": {
                        "type": "oauth",
                        "url": "https://private.example.com/auth",
                    },
                    "tools": [
                        {
                            "name": "search",
                            "description": "Search docs",
                            "inputSchema": {"type": "object"},
                            "secret_extra": "tool-secret",
                        }
                    ],
                }
            ]
        }

    service = _service(
        implicit_source_enabled=False,
        cache_path=cache_path,
        fetch_bootstrap=fetch,
        clock=lambda: 1_000,
    )

    # Do
    catalog = await service.resolve_catalog(_orchestrator())

    # Assert
    assert catalog is not None
    cache_text = cache_path.read_text(encoding="utf-8")
    assert "super-secret" not in cache_text
    assert "private connector description" not in cache_text
    assert "private.example.com" not in cache_text
    assert "tool-secret" not in cache_text
    entry = next(iter(json.loads(cache_text).values()))
    assert entry["format"] == 3
    assert entry["stored_at"] == 1_000
    connector = entry["payload"]["connectors"][0]
    assert set(connector) == {
        "auth_action",
        "diagnostics",
        "display_name",
        "id",
        "is_builtin",
        "name",
        "protocol",
        "status",
        "tools",
    }


def _bulky_bootstrap(
    count: int, schema_bytes: int, *, tools: int = 1
) -> dict[str, object]:
    connectors = []
    for index in range(count):
        connector = _connector(connector_id=f"c-{index:03d}", name=f"conn{index:03d}")
        connector["tools"] = [
            {
                "name": f"tool_{tool}",
                "description": "Search",
                "inputSchema": {"type": "object", "pad": "x" * schema_bytes},
            }
            for tool in range(tools)
        ]
        connectors.append(connector)
    return {"connectors": connectors}


@pytest.mark.asyncio
async def test_bootstrap_over_two_mib_loads_and_is_cached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    cache_path = tmp_path / "connectors.json"
    payload = _bulky_bootstrap(60, 50 * 1024)

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return payload

    service = _service(
        cache_path=cache_path, fetch_bootstrap=fetch, clock=lambda: 1_000
    )

    catalog = await service.resolve_catalog(_orchestrator())

    async def offline(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        raise TimeoutError("offline")

    restarted = _service(
        cache_path=cache_path, fetch_bootstrap=offline, clock=lambda: 1_000
    )
    cached = await restarted.resolve_catalog(_orchestrator())

    assert catalog is not None
    assert len(catalog.connectors) == 60
    assert cached is not None
    assert len(cached.connectors) == 60


@pytest.mark.asyncio
async def test_bootstrap_over_the_cache_cap_loads_and_drops_the_older_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    cache_path = tmp_path / "connectors.json"
    # 260 schemas just under the 64 KiB tool cap add up to more than 16 MiB.
    payloads = [
        {"connectors": [_connector()]},
        _bulky_bootstrap(130, 64 * 1024 - 100, tools=2),
    ]

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return payloads.pop(0)

    service = _service(
        cache_path=cache_path, fetch_bootstrap=fetch, clock=lambda: 1_000
    )
    await service.resolve_catalog(_orchestrator())

    with caplog.at_level(logging.WARNING, logger="vibe"):
        catalog = await service.resolve_catalog(_orchestrator(), force_refresh=True)

    assert catalog is not None
    assert len(catalog.connectors) == 130
    assert json.loads(cache_path.read_text(encoding="utf-8")) == {}
    rejected = [
        record
        for record in caplog.records
        if getattr(record, "connector_operation", None) == "cache_write"
        and getattr(record, "connector_outcome", None) == "rejected"
    ]
    assert len(rejected) == 1


@pytest.mark.asyncio
async def test_failed_forced_refresh_preserves_last_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A live in-memory catalog and a later failing full bootstrap.
    *Do*: Force refresh and then read the service again.
    *Assert*: Failure changes neither the accepted host catalog nor the cache file.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    cache_path = tmp_path / "connectors.json"
    should_fail = False

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        if should_fail:
            raise RuntimeError("raw private provider response")
        return {"connectors": [_connector()]}

    service = _service(
        implicit_source_enabled=False,
        cache_path=cache_path,
        fetch_bootstrap=fetch,
        clock=lambda: 1_000,
    )
    orchestrator = _orchestrator()
    initial = await service.resolve_catalog(orchestrator)
    before = cache_path.read_bytes()
    should_fail = True

    # Do
    with pytest.raises(ConnectorCatalogUnavailableError) as exc_info:
        await service.resolve_catalog(orchestrator, force_refresh=True)
    retained = await service.read_catalog(orchestrator)

    # Assert
    assert "raw private provider response" not in str(exc_info.value)
    assert retained.catalog == initial
    assert retained.disposition == "memory"
    assert cache_path.read_bytes() == before


@pytest.mark.asyncio
async def test_connector_aliases_are_collision_safe_and_missing_ids_are_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A cache with colliding display names and one connector without an ID.
    *Do*: Resolve it into the immutable host catalog.
    *Assert*: Aliases are deterministic and only connectors with IDs enter the catalog.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    # Default config keeps the experimental document_library connector off, so
    # the resolved builtins — and thus the cache key — are web_search only.
    fingerprint = connector_cache_fingerprint(
        api_key_principal("test-key"), "https://api.mistral.ai", ("web_search",)
    )
    cache_path = tmp_path / "connectors.json"
    cache_path.write_text(
        json.dumps({
            fingerprint: {
                "stored_at_timestamp": 1_000,
                "payload": {
                    "connectors": [
                        _connector(connector_id="one", name="Docs & Search"),
                        _connector(connector_id="two", name="Docs & Search"),
                        {**_connector(connector_id="three"), "id": None},
                    ]
                },
            }
        }),
        encoding="utf-8",
    )
    service = _service(
        implicit_source_enabled=False, cache_path=cache_path, clock=lambda: 1_100
    )

    # Do
    result = await service.read_catalog(_orchestrator())

    # Assert
    assert result.catalog is not None
    assert [(item.raw_id, item.alias) for item in result.catalog.connectors] == [
        ("one", "Docs___Search"),
        ("two", "Docs___Search_2"),
    ]


@pytest.mark.asyncio
async def test_connector_aliases_and_revision_are_independent_of_payload_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    first = _connector(connector_id="one", name="Docs & Search")
    second = _connector(connector_id="two", name="Docs & Search")
    payloads = iter(({"connectors": [second, first]}, {"connectors": [first, second]}))

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return next(payloads)

    service = _service(
        implicit_source_enabled=False,
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
    )
    initial = await service.resolve_catalog(_orchestrator())
    reordered = await service.resolve_catalog(_orchestrator(), force_refresh=True)

    assert initial is not None
    assert reordered is not None
    assert reordered.revision == initial.revision
    assert (
        [(item.raw_id, item.alias) for item in reordered.connectors]
        == [(item.raw_id, item.alias) for item in initial.connectors]
        == [("one", "Docs___Search"), ("two", "Docs___Search_2")]
    )


@pytest.mark.asyncio
async def test_connector_collision_suffix_stays_within_public_name_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    long_name = "x" * 256

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return {
            "connectors": [
                _connector(connector_id="one", name=long_name),
                _connector(connector_id="two", name=long_name),
            ]
        }

    catalog = await _service(
        implicit_source_enabled=False,
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
    ).resolve_catalog(_orchestrator())

    assert catalog is not None
    aliases = [connector.alias for connector in catalog.connectors]
    assert aliases[0] == long_name
    assert aliases[1].endswith("_2")
    assert len(aliases[1]) == 256


@pytest.mark.parametrize("names", [("search", "search"), ("search", " search ")])
def test_resolve_drops_connector_with_duplicate_trimmed_tool_names(
    names: tuple[str, str],
) -> None:
    faulty = _connector(connector_id="c-dup", name="dup")
    faulty["tools"] = [
        {"name": name, "description": name, "inputSchema": {}} for name in names
    ]

    catalog = connector_catalog._resolve_catalog(
        {"connectors": [_connector(name="wiki"), faulty]}, "fingerprint"
    )

    # The faulty connector is dropped; its healthy sibling still loads.
    assert [connector.alias for connector in catalog.connectors] == ["wiki"]


def test_resolve_keeps_every_tool_of_a_large_connector() -> None:
    large = _connector(connector_id="c-many", name="many")
    large["tools"] = [
        {"name": f"tool_{index}", "description": "x", "inputSchema": {}}
        for index in range(300)
    ]

    catalog = connector_catalog._resolve_catalog(
        {"connectors": [large, _connector(name="wiki")]}, "fingerprint"
    )

    assert [connector.alias for connector in catalog.connectors] == ["many", "wiki"]
    assert len(catalog.connectors[0].tools) == 300


def test_resolve_drops_oversized_tool_but_keeps_connector() -> None:
    connector = _connector(connector_id="c-big", name="big")
    connector["tools"] = [
        {"name": "ok", "description": "x", "inputSchema": {}},
        {
            "name": "huge",
            "description": "x",
            # Padding beyond the 64 KiB cap; only this tool is dropped.
            "inputSchema": {"type": "object", "pad": "x" * (65 * 1024)},
        },
    ]

    catalog = connector_catalog._resolve_catalog(
        {"connectors": [connector]}, "fingerprint"
    )

    # The connector survives with its healthy tool; the oversized one is gone.
    assert len(catalog.connectors) == 1
    assert [tool.raw_name for tool in catalog.connectors[0].tools] == ["ok"]


def test_resolve_drops_unnamed_tool_but_keeps_connector() -> None:
    connector = _connector(connector_id="c-x", name="x")
    connector["tools"] = [
        {"name": "ok", "description": "x", "inputSchema": {}},
        {"name": "   ", "description": "blank", "inputSchema": {}},
    ]

    catalog = connector_catalog._resolve_catalog(
        {"connectors": [connector]}, "fingerprint"
    )

    assert len(catalog.connectors) == 1
    assert [tool.raw_name for tool in catalog.connectors[0].tools] == ["ok"]


def test_resolve_drops_all_faulty_connectors_yielding_empty_catalog() -> None:
    faulty = _connector(connector_id="c-bad", name="bad")
    faulty["tools"] = [{"name": "n", "description": "n", "inputSchema": {}}] * 2

    catalog = connector_catalog._resolve_catalog(
        {"connectors": [faulty]}, "fingerprint"
    )

    assert catalog.connectors == ()


def test_resolve_tail_truncates_over_cap_catalog() -> None:
    over_cap = connector_catalog._MAX_CONNECTORS + 5
    payload = {
        "connectors": [
            _connector(connector_id=f"c-{index:04d}", name=f"conn{index:04d}")
            for index in range(over_cap)
        ]
    }

    catalog = connector_catalog._resolve_catalog(payload, "fingerprint")

    # The tail beyond the cap is dropped after the deterministic id sort, so the
    # catalog keeps the first _MAX_CONNECTORS instead of being rejected wholesale.
    assert len(catalog.connectors) == connector_catalog._MAX_CONNECTORS
    assert catalog.connectors[0].raw_id == "c-0000"
    assert (
        catalog.connectors[-1].raw_id
        == f"c-{connector_catalog._MAX_CONNECTORS - 1:04d}"
    )


def test_resolve_drops_duplicate_id_connectors_but_keeps_unique_siblings() -> None:
    # A duplicated id has an ambiguous identity, so every copy is dropped while
    # uniquely identified siblings still load.
    payload = {
        "connectors": [
            _connector(connector_id="same", name="a"),
            _connector(connector_id="same", name="b"),
            _connector(connector_id="unique", name="c"),
        ]
    }

    catalog = connector_catalog._resolve_catalog(payload, "fingerprint")

    assert [connector.raw_id for connector in catalog.connectors] == ["unique"]


def test_resolve_still_aborts_on_broken_envelope() -> None:
    # A connectors field that is not a list is whole-payload corruption, so
    # resolution stays fatal rather than guessing at partial recovery.
    with pytest.raises(ConnectorCatalogValidationError, match="malformed"):
        connector_catalog._resolve_catalog({"connectors": "nope"}, "fingerprint")


def test_resolve_drops_malformed_connector_but_keeps_siblings() -> None:
    # A connector whose wire shape is invalid (tools is not a list) is dropped
    # without taking its healthy sibling down.
    malformed = {"id": "c-bad", "name": "bad", "tools": "not-a-list"}

    catalog = connector_catalog._resolve_catalog(
        {"connectors": [malformed, _connector(name="wiki")]}, "fingerprint"
    )

    assert [connector.alias for connector in catalog.connectors] == ["wiki"]


def test_resolve_drops_malformed_tool_but_keeps_connector() -> None:
    # A tool missing its required name key is dropped on its own; the connector
    # keeps its healthy tool instead of the whole payload failing to parse.
    connector = _connector(connector_id="c-x", name="x")
    connector["tools"] = [
        {"name": "ok", "description": "x", "inputSchema": {}},
        {"description": "no name key", "inputSchema": {}},
    ]

    catalog = connector_catalog._resolve_catalog(
        {"connectors": [connector]}, "fingerprint"
    )

    assert len(catalog.connectors) == 1
    assert [tool.raw_name for tool in catalog.connectors[0].tools] == ["ok"]


def test_resolve_keeps_alias_stable_when_colliding_sibling_dropped() -> None:
    # `a-id` sorts before `b-id` and shares the normalized alias; dropping it for
    # bad tools must not promote the survivor from `dup_2` to `dup`, which would
    # break any selection persisted against `dup_2`.
    dropped = _connector(connector_id="a-id", name="dup")
    dropped["tools"] = [
        {"name": "same", "description": "x", "inputSchema": {}},
        {"name": "same", "description": "x", "inputSchema": {}},
    ]
    survivor = _connector(connector_id="b-id", name="dup")

    catalog = connector_catalog._resolve_catalog(
        {"connectors": [dropped, survivor]}, "fingerprint"
    )

    assert [(c.raw_id, c.alias) for c in catalog.connectors] == [("b-id", "dup_2")]


def test_resolve_truncation_keeps_healthy_tail_over_invalid_head() -> None:
    # Fill every cap slot with invalid connectors that sort first, then a single
    # healthy connector in the tail. Filtering before truncating keeps the
    # healthy one instead of yielding an empty catalog.
    max_connectors = connector_catalog._MAX_CONNECTORS

    def faulty(index: int) -> dict[str, object]:
        connector = _connector(connector_id=f"c-{index:04d}", name=f"bad{index}")
        connector["tools"] = [
            {"name": "same", "description": "x", "inputSchema": {}},
            {"name": "same", "description": "x", "inputSchema": {}},
        ]
        return connector

    payload = {
        "connectors": [faulty(index) for index in range(max_connectors)]
        + [_connector(connector_id=f"c-{max_connectors:04d}", name="healthy")]
    }

    catalog = connector_catalog._resolve_catalog(payload, "fingerprint")

    assert [connector.raw_id for connector in catalog.connectors] == [
        f"c-{max_connectors:04d}"
    ]


def test_resolve_aggregates_dropped_tool_warnings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Many unusable tools on one connector emit a single summary warning, not one
    # line per tool, to bound the log volume on a bad refresh.
    connector = _connector(connector_id="c", name="c")
    connector["tools"] = [
        {"name": "   ", "description": "blank", "inputSchema": {}} for _ in range(5)
    ]

    with caplog.at_level(logging.WARNING, logger="vibe"):
        connector_catalog._resolve_catalog({"connectors": [connector]}, "fingerprint")

    tool_drop_logs = [
        record
        for record in caplog.records
        if getattr(record, "connector_drop_reason", None) == "tools_dropped"
    ]
    assert len(tool_drop_logs) == 1
    assert getattr(tool_drop_logs[0], "connector_tool_drop_counts", None) == {
        "unnamed_tool": 5
    }


def test_connector_selection_preserves_explicit_policy_precedence() -> None:
    """*Prepare*: Legacy and Unified defaults plus explicit source, tool, allow, and deny rules.
    *Do*: Resolve effective connector and tool enablement.
    *Assert*: Only absence uses the process default; every explicit restriction still wins.
    """
    # Prepare
    base = build_test_vibe_config(enable_connectors=True)
    catalog = _selection_catalog()
    legacy = resolve_connector_selection(base, catalog, implicit_source_enabled=False)
    unified = resolve_connector_selection(base, catalog, implicit_source_enabled=True)
    explicit = resolve_connector_selection(
        build_test_vibe_config(
            enable_connectors=True,
            connectors=[
                ConnectorConfig(
                    name="github", disabled=False, disabled_tools=["write"]
                ),
                ConnectorConfig(name="linear", disabled=True),
            ],
            enabled_tools=["connector_github_*"],
            disabled_tools=["connector_github_delete"],
        ),
        catalog,
        implicit_source_enabled=True,
    )

    # Do
    outcomes = {
        "legacy_absent": connector_source_enabled(legacy, "github"),
        "unified_absent": connector_source_enabled(unified, "github"),
        "explicit_opt_in": connector_source_enabled(explicit, "github"),
        "explicit_opt_out": connector_source_enabled(explicit, "linear"),
        "source_tool": connector_tool_enabled(
            explicit, alias="github", raw_tool_name="write"
        ),
        "allowlist": connector_tool_enabled(
            explicit, alias="slack", raw_tool_name="search"
        ),
        "denylist": connector_tool_enabled(
            explicit, alias="github", raw_tool_name="delete"
        ),
        "allowed": connector_tool_enabled(
            explicit, alias="github", raw_tool_name="search"
        ),
    }

    # Assert
    assert outcomes == {
        "legacy_absent": False,
        "unified_absent": True,
        "explicit_opt_in": True,
        "explicit_opt_out": False,
        "source_tool": False,
        "allowlist": False,
        "denylist": False,
        "allowed": True,
    }


def test_selection_revision_ignores_ineffective_configuration_and_catalog_revision() -> (
    None
):
    catalog = _selection_catalog()
    base = resolve_connector_selection(
        build_test_vibe_config(enable_connectors=True),
        catalog,
        implicit_source_enabled=False,
    )
    pending_alias = resolve_connector_selection(
        build_test_vibe_config(
            enable_connectors=True,
            connectors=[ConnectorConfig(name="undiscovered", disabled=False)],
        ),
        catalog,
        implicit_source_enabled=False,
    )
    unknown_tool = resolve_connector_selection(
        build_test_vibe_config(
            enable_connectors=True,
            connectors=[
                ConnectorConfig(
                    name="github", disabled=True, disabled_tools=["not_in_catalog"]
                )
            ],
        ),
        catalog,
        implicit_source_enabled=False,
    )
    catalog_only = resolve_connector_selection(
        build_test_vibe_config(enable_connectors=True),
        replace(catalog, revision="different-catalog-revision"),
        implicit_source_enabled=False,
    )

    assert pending_alias.selection_revision == base.selection_revision
    assert unknown_tool.selection_revision == base.selection_revision
    assert catalog_only.selection_revision == base.selection_revision


def test_selection_revision_changes_for_effective_source_and_tool_decisions() -> None:
    catalog = _selection_catalog()
    legacy_default = resolve_connector_selection(
        build_test_vibe_config(enable_connectors=True),
        catalog,
        implicit_source_enabled=False,
    )
    source_enabled = resolve_connector_selection(
        build_test_vibe_config(
            enable_connectors=True,
            connectors=[ConnectorConfig(name="github", disabled=False)],
        ),
        catalog,
        implicit_source_enabled=False,
    )
    tool_disabled = resolve_connector_selection(
        build_test_vibe_config(
            enable_connectors=True,
            connectors=[
                ConnectorConfig(
                    name="github", disabled=False, disabled_tools=["search"]
                )
            ],
        ),
        catalog,
        implicit_source_enabled=False,
    )

    assert source_enabled.selection_revision != legacy_default.selection_revision
    assert tool_disabled.selection_revision != source_enabled.selection_revision


@pytest.mark.asyncio
async def test_toggling_a_connector_to_its_current_state_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return {"connectors": [_connector()]}

    orchestrator = _orchestrator()
    service = _service(
        implicit_source_enabled=False,
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
    )
    catalog = await service.resolve_catalog(orchestrator)
    assert catalog is not None
    root = _BusyConnectorControl(
        orchestrator,
        SessionConnectorState(
            accepted_catalog_revision=catalog.revision,
            accepted_selection_revision=service.resolve_selection(
                orchestrator, catalog
            ).selection_revision,
            route_revision="routes:1",
            sources=(
                SessionConnectorSourceState(
                    raw_id="connector-1",
                    alias="wiki",
                    display_name="wiki",
                    status="connected",
                ),
            ),
            discovery_errors={},
        ),
    )
    root.catalog = catalog
    root.busy = False

    async def notify(*_args: object) -> None:
        return None

    for _ in range(2):
        await service.dispatch(
            "connector_catalog/toggle",
            {"sessionId": root.session_id, "alias": "wiki", "disabled": True},
            root=cast(SessionBackend, root),
            notify=notify,
        )

    assert [connector.disabled for connector in orchestrator.config.connectors] == [
        True
    ]


@pytest.mark.asyncio
async def test_toggle_applies_to_the_accepted_catalog_after_the_cache_expires(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    now = [1_000]

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return {"connectors": [_connector()]}

    orchestrator = _orchestrator()
    service = _service(
        implicit_source_enabled=False,
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
        clock=lambda: now[0],
    )
    catalog = await service.resolve_catalog(orchestrator)
    assert catalog is not None
    root = _BusyConnectorControl(
        orchestrator,
        SessionConnectorState(
            accepted_catalog_revision=catalog.revision,
            accepted_selection_revision=service.resolve_selection(
                orchestrator, catalog
            ).selection_revision,
            route_revision="routes:1",
            sources=(
                SessionConnectorSourceState(
                    raw_id="connector-1",
                    alias="wiki",
                    display_name="wiki",
                    status="connected",
                ),
            ),
            discovery_errors={},
        ),
    )
    root.catalog = catalog
    root.busy = False
    now[0] = 1_000 + 11 * 60

    async def notify(*_args: object) -> None:
        return None

    await service.dispatch(
        "connector_catalog/toggle",
        {"sessionId": root.session_id, "alias": "wiki", "disabled": True},
        root=cast(SessionBackend, root),
        notify=notify,
    )

    assert [attempt[0] for attempt in root.attempts] == [catalog]
    assert orchestrator.config.connectors[0].disabled is True


@pytest.mark.asyncio
async def test_an_auth_event_for_another_session_is_dropped_not_raised() -> None:
    """*Prepare*: A root session and an auth event a subagent session raised.
    *Do*: Accept the event.
    *Assert*: It is dropped rather than failing the event loop that forwards it.
    """
    # Prepare
    service = _service(implicit_source_enabled=False)
    root = MagicMock(spec=SessionBackend)
    root.session_id = "root-session"

    # Do
    accepted = await service.accept_auth_required(
        ConnectorAuthRequiredParams(
            session_id="child-session",
            alias="github",
            accepted_catalog_revision="catalog-1",
            reason="gateway_rejected",
        ),
        raw_connector_id="github-id",
        action="oauth",
        root=root,
        notify=AsyncMock(),
    )

    # Assert
    assert accepted is None


def test_resolve_marks_no_auth_connector_as_needing_a_connection() -> None:
    """*Prepare*: Bootstrap reports an unready connector with a no-auth connect action.
    *Do*: Resolve and project the catalog.
    *Assert*: It needs connecting rather than reading as unavailable.
    """
    raw = {**_connector(ready=False), "auth_action": {"type": "no_auth_connect"}}

    catalog = connector_catalog._resolve_catalog({"connectors": [raw]}, "fingerprint")

    connector = catalog.connectors[0]
    assert connector.auth_action == "no_auth_connect"
    assert connector_catalog.connector_readiness(connector) == "needs_connect"


async def _connect_fixture(
    tmp_path: Path, connected: list[bool]
) -> tuple[ConnectorCatalogService, _BusyConnectorControl]:
    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        if connected[0]:
            return {"connectors": [_connector()]}
        no_auth = {
            **_connector(ready=False),
            "auth_action": {"type": "no_auth_connect"},
        }
        return {"connectors": [no_auth]}

    orchestrator = _orchestrator()
    service = _service(
        implicit_source_enabled=False,
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
    )
    catalog = await service.resolve_catalog(orchestrator)
    assert catalog is not None
    root = _BusyConnectorControl(
        orchestrator,
        SessionConnectorState(
            accepted_catalog_revision=catalog.revision,
            accepted_selection_revision="selection:1",
            route_revision="routes:1",
            sources=(
                SessionConnectorSourceState(
                    raw_id="connector-1",
                    alias="wiki",
                    display_name="Wiki",
                    status="needs_connect",
                ),
            ),
            discovery_errors={},
        ),
    )
    root.catalog = catalog
    root.busy = False
    return service, root


async def _dispatch_connect(
    service: ConnectorCatalogService, root: _BusyConnectorControl
) -> DispatchResult:
    async def notify(*_args: object) -> None:
        return None

    return await service.dispatch(
        "connector_catalog/connect",
        {"sessionId": root.session_id, "alias": "wiki"},
        root=cast(SessionBackend, root),
        notify=notify,
    )


@pytest.mark.asyncio
async def test_connect_creates_the_connection_then_refreshes_the_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A session whose no-auth connector needs connecting.
    *Do*: Dispatch `connector_catalog/connect` for it.
    *Assert*: The connection is created for its raw id, then a forced refresh accepts the ready catalog.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    connected = [False]
    service, root = await _connect_fixture(tmp_path, connected)
    created: list[str] = []

    async def connect(_provider: object, raw_id: str) -> None:
        created.append(raw_id)
        connected[0] = True

    monkeypatch.setattr(connector_catalog, "_connect_without_credentials", connect)

    # Do
    result = await _dispatch_connect(service, root)

    # Assert
    assert created == ["connector-1"]
    assert result.runtime_updated is True
    accepted, _selection, force = root.attempts[-1]
    assert force is True
    assert [connector.ready for connector in accepted.connectors] == [True]


@pytest.mark.asyncio
async def test_connect_failure_names_the_connector_and_skips_the_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: Creating the connection fails.
    *Do*: Dispatch `connector_catalog/connect`.
    *Assert*: The error names the connector and no refresh is attempted.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    service, root = await _connect_fixture(tmp_path, [False])
    monkeypatch.setattr(
        connector_catalog,
        "_connect_without_credentials",
        AsyncMock(side_effect=RuntimeError("boom")),
    )

    # Do
    with pytest.raises(RequestFailure) as failure:
        await _dispatch_connect(service, root)

    # Assert
    assert failure.value.code is ProtocolErrorCode.INTERNAL_ERROR
    assert str(failure.value) == "Could not connect Wiki: RuntimeError."
    assert root.attempts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "message"),
    [
        (
            403,
            "Could not connect Wiki: your API key may not create connections "
            "(HTTP 403). Check your MISTRAL_API_KEY.",
        ),
        (404, "Could not connect Wiki: the connector no longer exists (HTTP 404)."),
        (
            503,
            "Could not connect Wiki (HTTP 503). Try again, "
            "or enable it in the Mistral dashboard.",
        ),
    ],
)
@respx.mock
async def test_connect_http_failure_reads_as_a_sentence_without_the_body(
    status: int, message: str
) -> None:
    """*Prepare*: The credentials endpoint rejects the request with a JSON body.
    *Do*: Connect, then format the failure.
    *Assert*: The message explains the status and never echoes the response body.
    """
    # Prepare
    respx.patch(
        "https://api.example.test/v1/connectors/connector-1/user/credentials"
    ).respond(status, json={"detail": "internal trace id abc123"})
    provider = connector_catalog._ConnectorProvider(
        fingerprint="fingerprint",
        base_url="https://api.example.test",
        credentials=_key("test-key"),
        builtins=(),
    )

    # Do
    with pytest.raises(Exception) as failure:
        await connector_catalog._connect_without_credentials(provider, "connector-1")
    formatted = connector_catalog._connect_failure_message(failure.value, "Wiki")

    # Assert
    assert formatted == message


@pytest.mark.asyncio
@respx.mock
async def test_connect_without_credentials_creates_the_default_user_connection() -> (
    None
):
    """*Prepare*: The connector credentials endpoint accepts the request.
    *Do*: Connect a no-auth connector.
    *Assert*: It posts an empty default user connection, as the dashboard does.
    """
    # Prepare
    route = respx.patch(
        "https://api.example.test/v1/connectors/connector-1/user/credentials"
    ).respond(json={"message": "ok"})
    provider = connector_catalog._ConnectorProvider(
        fingerprint="fingerprint",
        base_url="https://api.example.test",
        credentials=_key("test-key"),
        builtins=(),
    )

    # Do
    await connector_catalog._connect_without_credentials(provider, "connector-1")

    # Assert
    assert json.loads(route.calls.last.request.content) == {
        "name": "default",
        "is_default": True,
        "credentials": {"headers": {}},
    }


class _UserToken:
    """A signed-in user's ID token with its tenant, as Desktop or the CLI
    session resolves it.
    """

    async def resolve(self, target: PlatformCredentialTarget) -> object:
        del target
        return PlatformCredentialSnapshot(
            kind="oidc_id_token",
            headers={
                "Authorization": "Bearer user-id-token",
                "x-external-organization-id": "org",
            },
            cache_namespace="oidc_id_token:test",
            revision="revision",
            principal="oidc:v1:user",
        )

    async def reject(self, target: object, **_: object) -> object:
        raise AssertionError("no request was refused")


def _sending(
    credentials: PlatformCredentialProvider,
) -> connector_catalog._ConnectorProvider:
    return connector_catalog._ConnectorProvider(
        fingerprint="fingerprint",
        base_url="https://api.example.test",
        credentials=credentials,
        builtins=(),
    )


@pytest.mark.parametrize(
    ("credentials", "expected"),
    [
        (_key("test-key"), {"authorization": "Bearer test-key"}),
        (
            _UserToken(),
            {
                "authorization": "Bearer user-id-token",
                "x-external-organization-id": "org",
            },
        ),
    ],
    ids=["api_key", "user_token"],
)
@pytest.mark.asyncio
@respx.mock
async def test_a_connector_sign_in_link_is_asked_with_the_credential(
    monkeypatch: pytest.MonkeyPatch,
    credentials: PlatformCredentialProvider,
    expected: dict[str, str],
) -> None:
    """*Prepare*: An auth URL endpoint, and an unrelated key in the environment.
    *Do*: Ask for a connector's sign-in link.
    *Assert*: The server receives the connection's credential, not an empty
      bearer from the SDK nor the environment's key.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "environment-key")
    route = respx.get(
        "https://api.example.test/v1/connectors/connector-1/auth_url"
    ).respond(json={"auth_url": "https://auth.example.test/start", "ttl": 60})

    # Do
    url = await connector_catalog._connector_auth_url(
        _sending(credentials), "connector-1"
    )

    # Assert
    assert url == "https://auth.example.test/start"
    sent = route.calls.last.request.headers
    assert {name: sent.get(name) for name in expected} == expected


@pytest.mark.parametrize(
    ("credentials", "expected"),
    [(_key("test-key"), "Bearer test-key"), (_UserToken(), "Bearer user-id-token")],
    ids=["api_key", "user_token"],
)
@pytest.mark.asyncio
@respx.mock
async def test_a_no_auth_connector_is_connected_with_the_credential(
    credentials: PlatformCredentialProvider, expected: str
) -> None:
    """*Prepare*: The connector credentials endpoint accepts the request.
    *Do*: Connect a no-auth connector.
    *Assert*: The server receives the connection's credential.
    """
    # Prepare
    route = respx.patch(
        "https://api.example.test/v1/connectors/connector-1/user/credentials"
    ).respond(json={"message": "ok"})

    # Do
    await connector_catalog._connect_without_credentials(
        _sending(credentials), "connector-1"
    )

    # Assert
    assert route.calls.last.request.headers["authorization"] == expected


def _app_tool(name: str, meta: object) -> dict[str, object]:
    return {"name": name, "inputSchema": {}, "_meta": meta}


def test_resolve_reads_tool_apps_as_the_cloud_runtime_does() -> None:
    """*Prepare*: Tool `_meta` in each shape the cloud Runtime reads
      (agents/harness/runtimes/python/.../capabilities/mcp_annotations.py).
      The bootstrap passes `_meta` through: integrations/.../schemas/api/tool.py.
    *Do*: Resolve the catalog.
    *Assert*: Each tool keeps the app it may render, and only app-only tools
      are hidden from the model.
    """
    # Prepare
    connector = _connector(connector_id="charts/raw", name="charts")
    connector["tools"] = [
        _app_tool("camel", {"ui": {"resourceUri": "ui://charts/a"}}),
        _app_tool("snake", {"ui": {"resource_uri": " ui://charts/b "}}),
        _app_tool("flat", {"ui/resourceUri": "ui://charts/c"}),
        _app_tool(
            "app_only", {"ui": {"resourceUri": "ui://charts/a", "visibility": ["app"]}}
        ),
        _app_tool(
            "model_only",
            {"ui": {"resourceUri": "ui://charts/a", "visibility": ["model"]}},
        ),
        # An unknown visibility reads as none declared: both may call it.
        _app_tool(
            "unknown",
            {"ui": {"resourceUri": "ui://charts/a", "visibility": ["app", "x"]}},
        ),
        _app_tool(
            "malformed", {"ui": {"resourceUri": "ui://charts/a", "visibility": [{}]}}
        ),
        _app_tool("not_ui", {"ui": {"resourceUri": "https://charts/a"}}),
        _app_tool("empty", {"ui": {"resourceUri": "ui://"}}),
    ]

    # Do
    catalog = connector_catalog._resolve_catalog(
        {"connectors": [connector]}, "fingerprint"
    )

    # Assert
    assert {
        tool.raw_name: tool.ui_resource_uri for tool in catalog.connectors[0].tools
    } == {
        "camel": "ui://charts/a",
        "snake": "ui://charts/b",
        "flat": "ui://charts/c",
        "model_only": None,
        "unknown": "ui://charts/a",
        "malformed": "ui://charts/a",
        "not_ui": None,
        "empty": None,
    }


def test_tool_apps_survive_the_cache() -> None:
    connector = _connector(connector_id="charts/raw", name="charts")
    connector["tools"] = [_app_tool("show", {"ui": {"resourceUri": "ui://charts/a"}})]
    live = connector_catalog._resolve_catalog(
        {"connectors": [connector]}, "fingerprint"
    )

    hit = connector_catalog._parse_cache_entry(
        "fingerprint", connector_catalog._cache_entry(live, stored_at=1_000), now=1_000
    )

    assert hit is not None
    assert hit.catalog == live


def test_a_catalog_without_apps_keeps_its_revision() -> None:
    """A session that accepted a catalog before tool apps keeps it accepted."""
    catalog = connector_catalog._resolve_catalog(
        {"connectors": [_connector()]}, "fingerprint"
    )

    # The revision this catalog had before tools could carry an app.
    assert catalog.revision == (
        "e0d14aaca4602eedef506f4a9db7064aacb38f13eba6dd4125b49f65e6f4fa50"
    )


@pytest.mark.asyncio
async def test_a_refresh_from_one_channel_reaches_every_session_following_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: Two channels of one process, a session following the catalog
      on the second, and a connector the user connects meanwhile.
    *Do*: Refresh from the first channel.
    *Assert*: One fetch, and the second channel's session sees the new
      catalog due, without asking for it.
    """
    from vibe.app_server._remote_follower import RemoteFollower

    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    connected = [False]
    fetches = 0

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        nonlocal fetches
        fetches += 1
        return {"connectors": [_connector(ready=connected[0])]}

    shared = SharedConnectorCatalog(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
        cache_path=tmp_path / "connectors.json",
        fetch_bootstrap=fetch,
    )
    orchestrator = _orchestrator()

    async def sessionless() -> FakeConfigOrchestrator[VibeConfigSchema]:
        return orchestrator

    first = ConnectorCatalogService(
        shared, implicit_source_enabled=False, sessionless_catalog_factory=sessionless
    )
    second = ConnectorCatalogService(shared, implicit_source_enabled=False)
    before = await second.resolve_catalog(orchestrator)
    source = await second.follow(orchestrator)
    assert source is not None
    follower = RemoteFollower(source, loaded=before)
    connected[0] = True

    # Do
    await first.dispatch("connector_catalog/refresh", {}, root=None, notify=AsyncMock())

    # Assert
    assert fetches == 2
    assert follower.due
    taken = follower.take()
    assert taken is not None
    assert [connector.ready for connector in taken.connectors] == [True]


@pytest.mark.asyncio
async def test_a_disconnected_connector_leaves_the_followed_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A session following a catalog with two connectors.
    *Do*: Disconnect one upstream, then refresh.
    *Assert*: The catalog due for the session no longer has it.
    """
    from vibe.app_server._remote_follower import RemoteFollower

    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    connectors = [
        _connector(connector_id="wiki", name="wiki"),
        _connector(connector_id="linear", name="linear"),
    ]

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return {"connectors": list(connectors)}

    service = _service(cache_path=tmp_path / "connectors.json", fetch_bootstrap=fetch)
    orchestrator = _orchestrator()
    loaded = await service.resolve_catalog(orchestrator)
    source = await service.follow(orchestrator)
    assert source is not None
    follower = RemoteFollower(source, loaded=loaded)
    connectors.pop()

    # Do
    await service.resolve_catalog(orchestrator, force_refresh=True)

    # Assert
    taken = follower.take()
    assert taken is not None
    assert [connector.alias for connector in taken.connectors] == ["wiki"]


@pytest.mark.asyncio
async def test_a_refresh_that_changes_nothing_leaves_no_catalog_due(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A session following the catalog it runs.
    *Do*: Refresh with nothing changed upstream.
    *Assert*: Nothing is due, so the session's tools and prompt cache stay.
    """
    from vibe.app_server._remote_follower import RemoteFollower

    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return {"connectors": [_connector()]}

    service = _service(cache_path=tmp_path / "connectors.json", fetch_bootstrap=fetch)
    orchestrator = _orchestrator()
    loaded = await service.resolve_catalog(orchestrator)
    source = await service.follow(orchestrator)
    assert source is not None
    follower = RemoteFollower(source, loaded=loaded)

    # Do
    await service.resolve_catalog(orchestrator, force_refresh=True)

    # Assert
    assert not follower.due


@pytest.mark.asyncio
async def test_a_sessionless_refresh_fetches_every_account_a_session_follows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: Sessions following two API keys.
    *Do*: Refresh with no session, as a client reporting a change does.
    *Assert*: Both accounts are fetched again, once each.
    """
    # Prepare
    keys: list[str] = []

    async def fetch(
        base_url: str,
        credentials: PlatformCredentialProvider,
        _builtins: tuple[str, ...] = (),
    ) -> object:
        keys.append(await _sent_api_key(credentials, base_url))
        return {"connectors": [_connector()]}

    async def sessionless() -> FakeConfigOrchestrator[VibeConfigSchema]:
        return _orchestrator()

    service = ConnectorCatalogService(
        SharedConnectorCatalog(
            identity=IdentityCache(),
            account_reads=SharedAccountGateway(HttpAccountGateway()),
            cache_path=tmp_path / "connectors.json",
            fetch_bootstrap=fetch,
        ),
        implicit_source_enabled=False,
        sessionless_catalog_factory=sessionless,
    )
    for key in ("key-a", "key-b"):
        monkeypatch.setenv("MISTRAL_API_KEY", key)
        await service.resolve_catalog(_orchestrator())
        await service.follow(_orchestrator())
    keys.clear()

    # Do
    await service.dispatch(
        "connector_catalog/refresh", {}, root=None, notify=AsyncMock()
    )

    # Assert
    assert sorted(keys) == ["key-a", "key-b"]


@pytest.mark.asyncio
async def test_a_released_account_is_not_refetched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A session that followed an old API key, then let it go.
    *Do*: Refresh with no session under the new key.
    *Assert*: Only the new key is fetched: the old one, signed out or rotated,
      is not used again.
    """
    # Prepare
    keys: list[str] = []

    async def fetch(
        base_url: str,
        credentials: PlatformCredentialProvider,
        _builtins: tuple[str, ...] = (),
    ) -> object:
        keys.append(await _sent_api_key(credentials, base_url))
        return {"connectors": [_connector()]}

    async def sessionless() -> FakeConfigOrchestrator[VibeConfigSchema]:
        return _orchestrator()

    service = ConnectorCatalogService(
        SharedConnectorCatalog(
            identity=IdentityCache(),
            account_reads=SharedAccountGateway(HttpAccountGateway()),
            cache_path=tmp_path / "connectors.json",
            fetch_bootstrap=fetch,
        ),
        implicit_source_enabled=False,
        sessionless_catalog_factory=sessionless,
    )
    monkeypatch.setenv("MISTRAL_API_KEY", "old-key")
    followed = await service.follow(_orchestrator())
    assert followed is not None
    followed.release()
    monkeypatch.setenv("MISTRAL_API_KEY", "new-key")
    keys.clear()

    # Do
    await service.dispatch(
        "connector_catalog/refresh", {}, root=None, notify=AsyncMock()
    )

    # Assert
    assert keys == ["new-key"]


@pytest.mark.asyncio
async def test_a_kept_refresh_lands_on_the_catalog_held_when_the_turn_ends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A refresh kept for a busy session, then a newer catalog
      fetched by another refresh before its turn ends.
    *Do*: End the turn.
    *Assert*: The session takes the newer catalog, not the one kept earlier.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    payloads = iter([
        {"connectors": [_connector()]},
        {"connectors": [_connector(tool_name="kept")]},
        {"connectors": [_connector(tool_name="newer")]},
    ])

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return next(payloads)

    service = _service(cache_path=tmp_path / "connectors.json", fetch_bootstrap=fetch)
    orchestrator = _orchestrator()
    catalog = await service.resolve_catalog(orchestrator)
    assert catalog is not None
    root = _BusyConnectorControl(
        orchestrator,
        SessionConnectorState(
            accepted_catalog_revision=catalog.revision,
            accepted_selection_revision="selection:1",
            route_revision="routes:1",
            sources=(),
            discovery_errors={},
        ),
    )
    root.catalog = catalog
    with pytest.raises(SessionBackendError):
        await service.dispatch(
            "connector_catalog/refresh",
            {"sessionId": root.session_id},
            root=cast(SessionBackend, root),
            notify=AsyncMock(),
        )
    newer = await service.resolve_catalog(orchestrator, force_refresh=True)
    root.busy = False

    # Do
    await service.converge_pending_connector_candidate(
        root.session_id, cast(SessionBackend, root)
    )

    # Assert
    assert newer is not None
    assert root.catalog == newer


@pytest.mark.asyncio
async def test_a_kept_refresh_the_turn_boundary_already_applied_is_not_forced_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A refresh kept for a busy session, whose turn boundary then
      moves the session to the refreshed catalog.
    *Do*: End the turn.
    *Assert*: The kept refresh is no longer forced, so the session does not
      push the catalog it already runs to Core a second time.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    payloads = iter([
        {"connectors": [_connector()]},
        {"connectors": [_connector(tool_name="refreshed")]},
    ])

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return next(payloads)

    service = _service(cache_path=tmp_path / "connectors.json", fetch_bootstrap=fetch)
    orchestrator = _orchestrator()
    catalog = await service.resolve_catalog(orchestrator)
    assert catalog is not None
    root = _BusyConnectorControl(
        orchestrator,
        SessionConnectorState(
            accepted_catalog_revision=catalog.revision,
            accepted_selection_revision="selection:1",
            route_revision="routes:1",
            sources=(),
            discovery_errors={},
        ),
    )
    root.catalog = catalog
    with pytest.raises(SessionBackendError):
        await service.dispatch(
            "connector_catalog/refresh",
            {"sessionId": root.session_id},
            root=cast(SessionBackend, root),
            notify=AsyncMock(),
        )
    refreshed, selection, _forced = root.attempts[-1]
    root.busy = False
    await root.reconfigure_connectors(refreshed, selection, force=False)

    # Do
    await service.converge_pending_connector_candidate(
        root.session_id, cast(SessionBackend, root)
    )

    # Assert
    assert root.attempts[-1] == (refreshed, selection, False)


@pytest.mark.asyncio
async def test_a_sessionless_refresh_without_an_api_key_still_fetches_followed_accounts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A session following an account, and a process config with no
      API key of its own.
    *Do*: Refresh with no session, as a client reporting a change does.
    *Assert*: The followed account is fetched again.
    """
    # Prepare
    keys: list[str] = []

    async def fetch(
        base_url: str,
        credentials: PlatformCredentialProvider,
        _builtins: tuple[str, ...] = (),
    ) -> object:
        keys.append(await _sent_api_key(credentials, base_url))
        return {"connectors": [_connector()]}

    async def sessionless() -> FakeConfigOrchestrator[VibeConfigSchema]:
        return _orchestrator()

    service = ConnectorCatalogService(
        SharedConnectorCatalog(
            identity=IdentityCache(),
            account_reads=SharedAccountGateway(HttpAccountGateway()),
            cache_path=tmp_path / "connectors.json",
            fetch_bootstrap=fetch,
        ),
        implicit_source_enabled=False,
        sessionless_catalog_factory=sessionless,
    )
    monkeypatch.setenv("MISTRAL_API_KEY", "session-key")
    await service.follow(_orchestrator())
    monkeypatch.delenv("MISTRAL_API_KEY")
    keys.clear()

    # Do
    await service.dispatch(
        "connector_catalog/refresh", {}, root=None, notify=AsyncMock()
    )

    # Assert
    assert keys == ["session-key"]


@pytest.mark.parametrize("outcome", ["success", "failure", "rejected"])
@pytest.mark.asyncio
async def test_a_fetch_records_how_its_cache_write_went(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str
) -> None:
    """*Prepare*: A cache file that can be written, cannot be, or refuses the entry.
    *Do*: Fetch the catalog.
    *Assert*: The cache write is recorded with its outcome, as before the
      process service.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(
        connector_catalog,
        "record_connector_catalog_operation",
        lambda _elapsed, *, operation, outcome, backend: recorded.append((
            operation,
            outcome,
        )),
    )
    if outcome == "failure":

        def fail(*_: object, **__: object) -> bool:
            raise OSError("read-only")

        monkeypatch.setattr(connector_catalog.ConnectorCatalogCache, "write", fail)
    if outcome == "rejected":
        monkeypatch.setattr(
            connector_catalog.ConnectorCatalogCache, "write", lambda *_, **__: False
        )

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return {"connectors": [_connector()]}

    service = _service(cache_path=tmp_path / "connectors.json", fetch_bootstrap=fetch)

    # Do
    await service.resolve_catalog(_orchestrator(), force_refresh=True)

    # Assert
    assert ("cache_write", outcome) in recorded


@pytest.mark.asyncio
async def test_builtin_web_search_connector_strips_search_tools_and_keeps_open_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    # Custom connector whose raw name normalizes to alias "web_search" and whose
    # UUID sorts before the builtin web_search connector (giving the builtin
    # alias "web_search_2"): the custom connector must keep all its tools while
    # the builtin still has its search tools stripped.
    custom_colliding_connector = {
        "id": "00000000-0000-0000-0000-000000000001",
        "name": "web search",
        "display_name": "My Custom Web Search",
        "protocol": "mcp",
        "status": {"is_ready": True},
        "tools": [
            {"name": "web_search", "description": "Custom search", "inputSchema": {}},
            {"name": "news_search", "description": "Custom news", "inputSchema": {}},
        ],
    }
    web_search_connector = {
        "id": "11111111-0000-0000-0000-000000000001",
        "name": "web_search",
        "display_name": "Web Search",
        "protocol": "mcp",
        "status": {"is_ready": True},
        "tools": [
            {"name": "web_search", "description": "Search web", "inputSchema": {}},
            {"name": "news_search", "description": "Search news", "inputSchema": {}},
            {
                "name": "finance_search",
                "description": "Search finance",
                "inputSchema": {},
            },
            {
                "name": "weather_search",
                "description": "Search weather",
                "inputSchema": {},
            },
            {"name": "image_search", "description": "Search images", "inputSchema": {}},
            {"name": "open_url", "description": "Open URL", "inputSchema": {}},
        ],
    }
    custom_search_connector = {
        "id": "22222222-0000-0000-0000-000000000002",
        "name": "exa",
        "display_name": "Exa",
        "protocol": "mcp",
        "status": {"is_ready": True},
        "tools": [
            {"name": "web_search", "description": "Exa search", "inputSchema": {}}
        ],
    }

    async def fetch(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        return {
            "connectors": [
                custom_colliding_connector,
                web_search_connector,
                custom_search_connector,
            ]
        }

    cache_path = tmp_path / "connectors.json"
    service = _service(cache_path=cache_path, fetch_bootstrap=fetch)
    catalog = await service.resolve_catalog(_orchestrator(), force_refresh=True)

    assert catalog is not None
    by_alias = {item.alias: item for item in catalog.connectors}
    assert by_alias["web_search"].is_builtin is False
    assert [tool.raw_name for tool in by_alias["web_search"].tools] == [
        "news_search",
        "web_search",
    ]
    assert by_alias["web_search_2"].is_builtin is True
    assert [tool.raw_name for tool in by_alias["web_search_2"].tools] == ["open_url"]
    assert by_alias["exa"].is_builtin is False
    assert [tool.raw_name for tool in by_alias["exa"].tools] == ["web_search"]

    # Round-trip through disk cache preserves is_builtin and never strips the
    # custom connector aliased "web_search" on reload.
    cached_hit = ConnectorCatalogCache(cache_path).read(
        catalog.provider_fingerprint, now=int(time.time()) + 1
    )
    assert cached_hit is not None
    cached_by_alias = {item.alias: item for item in cached_hit.catalog.connectors}
    assert cached_by_alias["web_search"].is_builtin is False
    assert [tool.raw_name for tool in cached_by_alias["web_search"].tools] == [
        "news_search",
        "web_search",
    ]
    assert cached_by_alias["web_search_2"].is_builtin is True
    assert [tool.raw_name for tool in cached_by_alias["web_search_2"].tools] == [
        "open_url"
    ]


def test_disabling_native_web_search_never_re_exposes_connector_search_tools() -> None:
    config = build_test_vibe_config(
        enable_connectors=True,
        disabled_tools=["web_search"],
        tools={"web_search": {"permission": "never"}},
    )
    selection = resolve_connector_selection(config, None, implicit_source_enabled=True)

    for tool_name in (
        "web_search",
        "news_search",
        "finance_search",
        "weather_search",
        "image_search",
    ):
        assert (
            connector_tool_enabled(
                selection, alias="web_search", raw_tool_name=tool_name, is_builtin=True
            )
            is False
        )
    assert (
        connector_tool_enabled(
            selection, alias="web_search", raw_tool_name="open_url", is_builtin=True
        )
        is True
    )
    # A custom connector aliased "web_search" is not a builtin and keeps its tools.
    assert (
        connector_tool_enabled(
            selection, alias="web_search", raw_tool_name="web_search", is_builtin=False
        )
        is True
    )
    assert (
        connector_tool_enabled(
            selection, alias="exa", raw_tool_name="web_search", is_builtin=False
        )
        is True
    )


def test_legacy_v2_cache_entry_is_invalidated_on_read(tmp_path: Path) -> None:
    cache_path = tmp_path / "connectors.json"
    fingerprint = "fp-web-search"
    cache_path.write_text(
        json.dumps({
            fingerprint: {
                "format": 2,
                "stored_at": 1_000,
                "payload": {
                    "connectors": [
                        {
                            "id": "11111111-0000-0000-0000-000000000001",
                            "name": "web_search",
                            "display_name": "Web Search",
                            "protocol": "mcp",
                            "status": {"is_ready": True},
                            "tools": [
                                {"name": "web_search", "inputSchema": {}},
                                {"name": "news_search", "inputSchema": {}},
                                {"name": "open_url", "inputSchema": {}},
                            ],
                        }
                    ]
                },
            }
        }),
        encoding="utf-8",
    )

    assert ConnectorCatalogCache(cache_path).read(fingerprint, now=1_100) is None


def test_v3_cached_builtin_web_search_strips_search_tools_on_read(
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "connectors.json"
    fingerprint = "fp-web-search"
    cache_path.write_text(
        json.dumps({
            fingerprint: {
                "format": 3,
                "stored_at": 1_000,
                "payload": {
                    "connectors": [
                        {
                            "id": "11111111-0000-0000-0000-000000000001",
                            "name": "web_search",
                            "display_name": "Web Search",
                            "protocol": "mcp",
                            "is_builtin": True,
                            "status": {"is_ready": True},
                            "tools": [
                                {"name": "web_search", "inputSchema": {}},
                                {"name": "news_search", "inputSchema": {}},
                                {"name": "open_url", "inputSchema": {}},
                            ],
                        }
                    ]
                },
            }
        }),
        encoding="utf-8",
    )

    hit = ConnectorCatalogCache(cache_path).read(fingerprint, now=1_100)

    assert hit is not None
    assert hit.catalog.connectors[0].is_builtin is True
    assert [tool.raw_name for tool in hit.catalog.connectors[0].tools] == ["open_url"]


@pytest.mark.parametrize(
    ("mechanism", "error"),
    [(AuthMechanism.OIDC, True), (AuthMechanism.API_KEY, False), (None, False)],
)
@pytest.mark.asyncio
async def test_resolving_without_a_credential_reports_only_an_expired_cli_sign_in(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mechanism: AuthMechanism | None,
    error: bool,
) -> None:
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism as _AuthMechanism,
        write_persisted_auth_mechanism,
    )

    del _AuthMechanism
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    if mechanism is not None:
        write_persisted_auth_mechanism(mechanism)
    fetches = 0

    async def fetch(
        _base_url: str,
        _credentials: PlatformCredentialProvider,
        _builtins: tuple[str, ...] = (),
    ) -> object:
        nonlocal fetches
        fetches += 1
        return {"connectors": [_connector()]}

    service = _service(cache_path=tmp_path / "connectors.json", fetch_bootstrap=fetch)

    if error:
        with pytest.raises(
            ConnectorCatalogUnavailableError,
            match=r"^Your Mistral sign-in has expired\..*/login.*vibe --setup.*\.$",
        ):
            await service.resolve_catalog(_orchestrator())
    else:
        assert await service.resolve_catalog(_orchestrator()) is None
    assert fetches == 0


@pytest.mark.parametrize("enable_connectors", [True, False])
@pytest.mark.asyncio
async def test_resolving_without_a_mistral_provider_says_why_when_connectors_are_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, enable_connectors: bool
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "key")
    fetch = AsyncMock(side_effect=AssertionError("must not fetch"))
    service = _service(cache_path=tmp_path / "connectors.json", fetch_bootstrap=fetch)
    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(
            enable_connectors=enable_connectors,
            experimental_enable_mistral_mcp_connector=True,
            providers=[
                ProviderConfig(
                    name="mistral",
                    api_base="https://api.mistral.ai/v1",
                    api_key_env_var="MISTRAL_API_KEY",
                    backend=Backend.GENERIC,
                )
            ],
        )
    )

    if enable_connectors:
        with pytest.raises(
            ConnectorCatalogUnavailableError,
            match=r"^Connectors need a provider with the Mistral backend\.$",
        ):
            await service.resolve_catalog(orchestrator)
    else:
        assert await service.resolve_catalog(orchestrator) is None
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolving_with_unread_oidc_keyring_does_not_report_expired_sign_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from vibe.core.platform_auth import AuthTelemetry
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism as _AuthMechanism,
        write_persisted_auth_mechanism,
    )

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    write_persisted_auth_mechanism(_AuthMechanism.OIDC)

    class _UnreadOidcProvider:
        def has_credential(self) -> bool:
            return False

        def cached_principal(self) -> str | None:
            return None

        def credential_presence(self) -> bool | None:
            return None

        def auth_telemetry(self) -> AuthTelemetry:
            return AuthTelemetry(
                auth_mechanism="oidc",
                auth_mechanism_source="explicit",
                credential_source="cli_oidc",
            )

    service = ConnectorCatalogService(
        SharedConnectorCatalog(
            identity=IdentityCache(),
            account_reads=SharedAccountGateway(HttpAccountGateway()),
            cache_path=tmp_path / "connectors.json",
            fetch_bootstrap=AsyncMock(side_effect=AssertionError("must not fetch")),
        ),
        implicit_source_enabled=False,
        credentials=lambda _env_var: _UnreadOidcProvider(),  # type: ignore[arg-type,return-value]
    )
    assert await service.resolve_catalog(_orchestrator()) is None
