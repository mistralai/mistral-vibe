"""Tests for web_fetch permissions (URL_PATTERN), admin merge, source coexistence, Smart Approve bypass, and projection."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import JsonValue
import pytest

from vibe.app_server._provided_tools import (
    VIBE_PROVIDED_TOOL_MODES,
    VIBE_PROVIDED_TOOL_NAMES,
    VIBE_SMART_APPROVE_EXCLUDED_MODES,
    VIBE_TOOL_GROUP,
    WEB_FETCH_TOOL_NAME,
    VibeProvidedTools,
    vibe_tool_groups,
)
from vibe.app_server._session_backend_port import (
    ResolvedConnector,
    ResolvedConnectorCatalog,
    ResolvedConnectorSelection,
    ResolvedConnectorTool,
)
from vibe.app_server._session_hosts import SessionHosts
from vibe.app_server._tool_calls import ToolCall, ToolFailed
from vibe.app_server._unified_history_projection import project_history_entry
from vibe.app_server._unified_permissions import (
    ProvidedToolNames,
    UnifiedPermissionResolver,
    approved_calls,
)
from vibe.app_server._unified_tool_projection import (
    project_unified_history_entry,
    unified_tool_category,
)
from vibe.app_server.approvals._tools import ProvidedToolModes, ToolMode, vibe_tool_name
from vibe.app_server.approvals.gate import (
    ApprovalGate,
    ApprovalLine,
    ListedSubagent,
    OpenApproval,
    RuleAnswer,
    SessionMode,
    SubagentLookup,
    UserAnswer,
)
from vibe.app_server.approvals.policy import (
    Allow,
    ConversationFacts,
    GatedCall,
    PolicyAnswer,
    RuleOutcome,
    Settlement,
)
from vibe.app_server.connector_catalog import resolve_connector_selection
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    CompletedEffectState,
    GenericEffectDetail,
    PublicCallbackEntry,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    WebFetchEffectDetail,
)
from vibe.app_server.web_tools import (
    filter_connector_catalog_for_web_fetch,
    is_builtin_web_search_connector,
    resolve_web_fetch_source,
)
from vibe.core.config import VibeConfigSchema
from vibe.core.config.builder import ConfigBuilder
from vibe.core.config.layers.admin import AdminConfigLayer
from vibe.core.config.layers.default import DefaultConfigLayer
from vibe.core.config.layers.overrides import OverridesLayer
from vibe.core.config.layers.user import UserConfigLayer
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.tools.base import ToolPermission
from vibe.core.tools.builtins.web_fetch import (
    WebFetchConfig,
    host_matches_domain_pattern,
)
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.permissions import PermissionStore
from vibe.permissions import PermissionScope, RequiredPermission
from vibe.utils.tool_presentation import EffectCallDisplay, EffectResultDisplay

# ── Domain Matching ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("host", "pattern", "expected"),
    [
        ("example.com", "example.com", True),
        ("EXAMPLE.COM.", "example.com", True),
        ("sub.example.com", "example.com", False),
        ("sub.example.com", "*.example.com", True),
        ("a.b.example.com", "*.example.com", True),
        ("example.com", "*.example.com", False),
        ("example.com", "**.example.com", True),
        ("sub.example.com", "**.example.com", True),
        ("a.b.example.com", "**.example.com", True),
        ("notexample.com", "**.example.com", False),
        ("münchen.de", "xn--mnchen-3ya.de", True),
        ("xn--mnchen-3ya.de", "münchen.de", True),
    ],
)
def test_codex_style_domain_matching(host: str, pattern: str, expected: bool) -> None:
    assert host_matches_domain_pattern(host, pattern) is expected


# ── Origin-Scoped Permissions & Grant Persistence ───────────────────────────


async def _make_resolver(
    tmp_path: Path, user_data: dict[str, Any] | None = None
) -> tuple[UnifiedPermissionResolver, ConfigOrchestrator[VibeConfigSchema]]:
    user_file = tmp_path / "config.toml"
    user_layer = UserConfigLayer(path=user_file)
    overrides = OverridesLayer(data=user_data or {})
    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[DefaultConfigLayer(schema=VibeConfigSchema), user_layer, overrides],
        default_layer_resolver=lambda: user_layer,
    )
    tools = ToolManager(lambda: orchestrator.config, defer_mcp=True, cwd=tmp_path)
    provided = ProvidedToolNames()
    provided.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    resolver = UnifiedPermissionResolver(
        tools, PermissionStore(), orchestrator, provided
    )
    return resolver, orchestrator


@pytest.mark.asyncio
async def test_origin_scoped_url_pattern_approval_does_not_leak_to_other_origins(
    tmp_path: Path,
) -> None:
    resolver, _ = await _make_resolver(tmp_path)

    # First call to origin A asks with URL_PATTERN scoped to https://a.example.
    outcome_a1 = await resolver.resolve(
        "vibe.web_fetch", {"url": "https://a.example/page1?q=1"}
    )
    assert outcome_a1.decision == "ask"
    assert len(outcome_a1.required_permissions) == 1
    rp = RequiredPermission.model_validate(outcome_a1.required_permissions[0])
    assert rp.scope is PermissionScope.URL_PATTERN
    assert rp.session_pattern == "https://a.example"

    # Session grant for origin A + approved_calls must NOT include wildcard args_hash="".
    calls = approved_calls(
        "sess-1", "vibe.web_fetch", {"url": "https://a.example/page1?q=1"}
    )
    assert len(calls) == 1
    assert calls[0].args_hash != ""
    for call in calls:
        resolver.store.remember_call(call)
    await resolver.grant("vibe.web_fetch", [rp], permanent=False)

    # Another path on origin A is allowed by the session URL_PATTERN grant.
    outcome_a2 = await resolver.resolve(
        "vibe.web_fetch", {"url": "https://a.example/other/path"}
    )
    assert outcome_a2.decision == "allow"
    assert outcome_a2.allow_source == "session_grant"
    assert outcome_a2.tool_remembered_by == frozenset()

    # Origin B MUST still ask and never inherit session approval from origin A!
    outcome_b = await resolver.resolve(
        "vibe.web_fetch", {"url": "https://b.example/page"}
    )
    assert outcome_b.decision == "ask"
    assert outcome_b.tool_remembered_by == frozenset()


@pytest.mark.asyncio
async def test_always_allow_persists_origin_and_survives_reload(tmp_path: Path) -> None:
    resolver, orchestrator = await _make_resolver(tmp_path)

    outcome = await resolver.resolve(
        "vibe.web_fetch", {"url": "https://docs.python.org/3/"}
    )
    assert outcome.decision == "ask"
    rp = RequiredPermission.model_validate(outcome.required_permissions[0])

    record = await resolver.grant("vibe.web_fetch", [rp], permanent=True)
    assert not record.empty
    assert any(g.pattern == "https://docs.python.org" for g in record.saved)

    # Fresh PermissionStore + reloaded config still allows https://docs.python.org,
    # and still prompts for other origins.
    fresh_tools = ToolManager(lambda: orchestrator.config, defer_mcp=True, cwd=tmp_path)
    provided = ProvidedToolNames()
    provided.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    fresh_resolver = UnifiedPermissionResolver(
        fresh_tools, PermissionStore(), orchestrator, provided
    )

    allowed = await fresh_resolver.resolve(
        "vibe.web_fetch", {"url": "https://docs.python.org/3/library/"}
    )
    assert allowed.decision == "allow"

    other = await fresh_resolver.resolve(
        "vibe.web_fetch", {"url": "https://evil.example/"}
    )
    assert other.decision == "ask"


@pytest.mark.asyncio
async def test_malformed_url_never_persists_global_always(tmp_path: Path) -> None:
    resolver, orchestrator = await _make_resolver(tmp_path)

    outcome = await resolver.resolve("vibe.web_fetch", {"url": "not-a-valid-url"})
    assert outcome.decision == "ask"
    assert outcome.required_permissions == ()

    # Granting an unscoped malformed call returns empty record and writes nothing.
    record = await resolver.grant("vibe.web_fetch", [], permanent=True)
    assert record.empty
    assert orchestrator.config.tools.get("web_fetch", {}).get("permission") != "always"

    # Subsequent valid URL must still prompt.
    next_outcome = await resolver.resolve(
        "vibe.web_fetch", {"url": "https://example.com/"}
    )
    assert next_outcome.decision == "ask"


@pytest.mark.asyncio
async def test_denied_domains_always_wins_over_allowed_domains_allowlist_and_always(
    tmp_path: Path,
) -> None:
    resolver, _ = await _make_resolver(
        tmp_path,
        {
            "tools": {
                "web_fetch": {
                    "permission": "always",
                    "allowlist": ["https://blocked.example.com"],
                    "allowed_domains": ["**.example.com"],
                    "denied_domains": ["blocked.example.com"],
                }
            }
        },
    )

    blocked = await resolver.resolve(
        "vibe.web_fetch", {"url": "https://blocked.example.com/secret"}
    )
    assert blocked.decision == "deny"

    allowed = await resolver.resolve(
        "vibe.web_fetch", {"url": "https://docs.example.com/page"}
    )
    assert allowed.decision == "allow"

    outside = await resolver.resolve(
        "vibe.web_fetch", {"url": "https://other.org/page"}
    )
    assert outside.decision == "deny"


# ── Admin / User Cross-Layer Merge ───────────────────────────────────────────


async def _merge_layers(
    user_wf: dict[str, Any], admin_wf: dict[str, Any]
) -> WebFetchConfig:
    builder = ConfigBuilder(VibeConfigSchema)
    builder.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(data={"tools": {"web_fetch": user_wf}}, name="user-supplied"),
        AdminConfigLayer(data={"tools": {"web_fetch": admin_wf}}),
    ])
    merged = await builder.build()
    return WebFetchConfig.model_validate(merged.tools["web_fetch"])


@pytest.mark.asyncio
async def test_admin_user_cross_layer_merge_rules() -> None:
    cfg = await _merge_layers(
        user_wf={
            "source": "local",
            "permission": "always",
            "denied_domains": ["user-blocked.com"],
            "allowed_domains": ["docs.example.com", "user-only.com"],
            "private_hosts": ["10.0.0.0/8"],
            "allow_loopback": True,
            "timeout_seconds": 60,
            "max_download_bytes": 25_000_000,
            "allowed_ports": [80, 443, 8080],
        },
        admin_wf={
            "source": "connector",
            "permission": "ask",
            "denied_domains": ["admin-blocked.com"],
            "allowed_domains": ["**.example.com"],
            "private_hosts": ["10.20.0.0/16"],
            "allow_loopback": False,
            "timeout_seconds": 20,
            "max_download_bytes": 5_000_000,
            "allowed_ports": [443, 8443],
        },
    )

    assert cfg.source == "connector"
    assert cfg.permission == "ask"
    assert set(cfg.denied_domains) == {"admin-blocked.com", "user-blocked.com"}
    assert cfg.allowed_domains == ["docs.example.com"]
    assert cfg.private_hosts == ["10.20.0.0/16"]
    assert cfg.allow_loopback is False
    assert cfg.timeout_seconds == 20
    assert cfg.max_download_bytes == 5_000_000
    assert cfg.allowed_ports == [443]


@pytest.mark.asyncio
async def test_admin_disjoint_allowed_domains_fails_closed() -> None:
    cfg = await _merge_layers(
        user_wf={"allowed_domains": ["evil.example"]},
        admin_wf={"allowed_domains": ["corp.example"]},
    )
    assert cfg.allowed_domains == []
    assert cfg.allowed_domains_disjoint is True


@pytest.mark.asyncio
async def test_admin_limits_not_clamped_by_default_layer_when_user_omits_them() -> None:
    builder = ConfigBuilder(VibeConfigSchema)
    builder.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        AdminConfigLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "timeout_seconds": 90,
                        "max_download_bytes": 20_000_000,
                        "allow_loopback": True,
                        "allowed_ports": [80, 443, 8443],
                    }
                }
            }
        ),
    ])
    merged = await builder.build()
    cfg = WebFetchConfig.model_validate(merged.tools["web_fetch"])
    assert cfg.timeout_seconds == 90
    assert cfg.max_download_bytes == 20_000_000
    assert cfg.allow_loopback is True
    assert cfg.allowed_ports == [80, 443, 8443]


# ── Source Coexistence ───────────────────────────────────────────────────────


def _make_catalog(
    *,
    builtin_ready: bool = True,
    include_builtin: bool = True,
    include_custom_named_web_search: bool = False,
) -> ResolvedConnectorCatalog:
    connectors: list[ResolvedConnector] = []
    if include_builtin:
        connectors.append(
            ResolvedConnector(
                raw_id="web_search",
                alias="web_search",
                display_name="Web Search",
                ready=builtin_ready,
                auth_action="none",
                tools=(
                    ResolvedConnectorTool(
                        raw_name="web_search", description="Search", input_schema={}
                    ),
                    ResolvedConnectorTool(
                        raw_name="open_url", description="Open URL", input_schema={}
                    ),
                ),
            )
        )
    if include_custom_named_web_search:
        connectors.append(
            ResolvedConnector(
                raw_id="00000000-0000-4000-8000-000000000099",
                alias="web_search",
                display_name="Custom Web Search",
                ready=True,
                auth_action="none",
                tools=(
                    ResolvedConnectorTool(
                        raw_name="open_url", description="Custom open", input_schema={}
                    ),
                ),
            )
        )
    return ResolvedConnectorCatalog(
        provider_fingerprint="fp", revision="rev-1", connectors=tuple(connectors)
    )


def test_source_coexistence_all_modes_and_rfc_edge_cases() -> None:
    ready_catalog = _make_catalog(builtin_ready=True)
    unready_catalog = _make_catalog(builtin_ready=False)

    # 1. auto + ready builtin -> connector
    cfg_auto = VibeConfigSchema()
    sel_auto = resolve_connector_selection(
        cfg_auto, ready_catalog, implicit_source_enabled=True
    )
    assert resolve_web_fetch_source(cfg_auto, ready_catalog, sel_auto) == "connector"

    # 2. auto + unready or missing catalog -> local
    sel_unready = resolve_connector_selection(
        cfg_auto, unready_catalog, implicit_source_enabled=True
    )
    assert resolve_web_fetch_source(cfg_auto, unready_catalog, sel_unready) == "local"
    assert resolve_web_fetch_source(cfg_auto, None, None) == "local"

    # 3. CRITICAL RFC EDGE CASE: admin/config disabled connector_web_search_open_url
    #    under source="auto" -> MUST resolve to "off", NOT fallback to "local"!
    cfg_disabled_tool = VibeConfigSchema(
        disabled_tools=["connector_web_search_open_url"]
    )
    sel_disabled_tool = resolve_connector_selection(
        cfg_disabled_tool, ready_catalog, implicit_source_enabled=True
    )
    assert (
        resolve_web_fetch_source(cfg_disabled_tool, ready_catalog, sel_disabled_tool)
        == "off"
    )
    assert resolve_web_fetch_source(cfg_disabled_tool, None, None) == "off"

    cfg_disabled_connector_tool = VibeConfigSchema.model_validate({
        "connectors": [{"name": "web_search", "disabled_tools": ["open_url"]}]
    })
    sel_dc = resolve_connector_selection(
        cfg_disabled_connector_tool, ready_catalog, implicit_source_enabled=True
    )
    assert (
        resolve_web_fetch_source(cfg_disabled_connector_tool, ready_catalog, sel_dc)
        == "off"
    )

    # Connector-level disabled=True under source="auto" MUST also resolve to "off".
    cfg_disabled_connector = VibeConfigSchema.model_validate({
        "connectors": [{"name": "web_search", "disabled": True}]
    })
    sel_disabled_conn = resolve_connector_selection(
        cfg_disabled_connector, ready_catalog, implicit_source_enabled=True
    )
    assert (
        resolve_web_fetch_source(
            cfg_disabled_connector, ready_catalog, sel_disabled_conn
        )
        == "off"
    )
    assert resolve_web_fetch_source(cfg_disabled_connector, None, None) == "off"

    # 4. Explicit source="local" overrides even when connector_web_search_open_url is disabled.
    cfg_local = VibeConfigSchema.model_validate({
        "tools": {"web_fetch": {"source": "local"}},
        "disabled_tools": ["connector_web_search_open_url"],
    })
    assert resolve_web_fetch_source(cfg_local, ready_catalog, sel_auto) == "local"

    # 5. source="connector" never exposes local, even offline.
    cfg_conn = VibeConfigSchema.model_validate({
        "tools": {"web_fetch": {"source": "connector"}}
    })
    assert resolve_web_fetch_source(cfg_conn, None, None) == "connector"

    # 6. source="off" exposes neither.
    cfg_off = VibeConfigSchema.model_validate({
        "tools": {"web_fetch": {"source": "off"}}
    })
    assert resolve_web_fetch_source(cfg_off, ready_catalog, sel_auto) == "off"


def test_filter_connector_catalog_strips_only_builtin_open_url_not_custom_connectors() -> (
    None
):
    catalog = _make_catalog(
        builtin_ready=True, include_builtin=True, include_custom_named_web_search=True
    )

    filtered_local = filter_connector_catalog_for_web_fetch(
        catalog, resolved_source="local"
    )
    builtin = next(c for c in filtered_local.connectors if c.raw_id == "web_search")
    custom = next(
        c
        for c in filtered_local.connectors
        if c.raw_id == "00000000-0000-4000-8000-000000000099"
    )
    assert [t.raw_name for t in builtin.tools] == ["web_search"]
    assert [t.raw_name for t in custom.tools] == ["open_url"]
    assert filtered_local.revision != catalog.revision

    # Under "connector", nothing is stripped.
    unfiltered = filter_connector_catalog_for_web_fetch(
        catalog, resolved_source="connector"
    )
    assert unfiltered == catalog


def test_uuid_backed_builtin_web_search_detected_and_v2_cache_invalidated() -> None:
    from vibe.app_server.connector_catalog import (
        _cache_entry,
        _parse_cache_entry,
        _resolve_catalog,
    )

    uuid_builtin = "11111111-2222-4333-8444-555555555555"
    uuid_custom = "99999999-2222-4333-8444-555555555555"
    payload = {
        "connectors": [
            {
                "id": uuid_builtin,
                "name": "web_search",
                "display_name": "Web Search",
                "template_ref": "web_search",
                "protocol": "mcp",
                "status": {"is_ready": True},
                "tools": [
                    {"name": "web_search", "description": "Search", "inputSchema": {}},
                    {"name": "open_url", "description": "Open", "inputSchema": {}},
                ],
            },
            {
                "id": uuid_custom,
                "name": "web search",
                "display_name": "My Custom Web Search",
                "protocol": "mcp",
                "status": {"is_ready": True},
                "tools": [
                    {"name": "open_url", "description": "Custom", "inputSchema": {}}
                ],
            },
        ]
    }
    catalog = _resolve_catalog(payload, "fp")
    builtin = next(c for c in catalog.connectors if c.raw_id == uuid_builtin)
    custom = next(c for c in catalog.connectors if c.raw_id == uuid_custom)
    assert builtin.is_builtin is True
    assert custom.is_builtin is False

    # Under auto, ready UUID-backed builtin web_search chooses "connector".
    cfg_auto = VibeConfigSchema()
    sel_auto = resolve_connector_selection(
        cfg_auto, catalog, implicit_source_enabled=True
    )
    assert resolve_web_fetch_source(cfg_auto, catalog, sel_auto) == "connector"

    # Under local/off, ONLY the UUID-backed builtin has open_url stripped (and PR #96838
    # already strips builtin search tools like web_search); custom is untouched.
    filtered = filter_connector_catalog_for_web_fetch(catalog, resolved_source="local")
    filtered_builtin = next(c for c in filtered.connectors if c.raw_id == uuid_builtin)
    filtered_custom = next(c for c in filtered.connectors if c.raw_id == uuid_custom)
    assert [t.raw_name for t in filtered_builtin.tools] == []
    assert [t.raw_name for t in filtered_custom.tools] == ["open_url"]

    # Cache round-trip preserves is_builtin on format v3, and rejects stale format v2.
    v3_record = _cache_entry(catalog, stored_at=1_000)
    assert v3_record["format"] == 3
    hit = _parse_cache_entry("fp", v3_record, now=1_050)
    assert hit is not None
    cached_builtin = next(c for c in hit.catalog.connectors if c.raw_id == uuid_builtin)
    cached_custom = next(c for c in hit.catalog.connectors if c.raw_id == uuid_custom)
    assert cached_builtin.is_builtin is True
    assert cached_custom.is_builtin is False

    stale_v2 = {**v3_record, "format": 2}
    assert _parse_cache_entry("fp", stale_v2, now=1_050) is None


@pytest.mark.asyncio
async def test_cold_start_local_strips_open_url_on_async_connector_refresh() -> None:
    """Cold start resolves 'local'; async connector refresh MUST still strip open_url."""
    from types import SimpleNamespace

    from vibe.app_server._unified_harness_backend_adapter import (
        _UnifiedHarnessConnectorAdapter,
    )

    session_pushed_tools: list[list[str]] = []
    host_pushed_tools: list[list[str]] = []

    class _FakeSession:
        session_id = "sess-cold"

        async def reconfigure_connectors(
            self, catalog: Any, selection: Any, *, push_to_core: bool
        ) -> Any:
            del selection, push_to_core
            for c in catalog.connectors:
                session_pushed_tools.append([t.raw_name for t in c.tools])
            return SimpleNamespace(
                catalog_revision=catalog.revision,
                selection_revision="sel",
                route_revision="r1",
                sources=(),
                groups=(),
                discovery_errors={},
            )

    class _FakeHost:
        def configure_connectors(
            self, catalog: Any, selection: Any, client_factory: Any, **kwargs: Any
        ) -> None:
            del selection, client_factory, kwargs
            for c in catalog.connectors:
                host_pushed_tools.append([t.raw_name for t in c.tools])

        async def reconfigure_live_subagents(self) -> None:
            pass

    cfg = VibeConfigSchema()
    orchestrator = SimpleNamespace(config=cfg)
    provided_names = ProvidedToolNames()

    class _Adapter(_UnifiedHarnessConnectorAdapter):
        def _update_connector_projection(self, state: Any) -> None:
            del state

    adapter = _Adapter()
    adapter._session = _FakeSession()  # type: ignore[assignment]
    adapter._host = _FakeHost()  # type: ignore[assignment]
    adapter._context = SimpleNamespace(  # type: ignore[assignment]
        config_orchestrator=orchestrator,
        provided_names=provided_names,
        connector_base_url="https://api.mistral.ai",
        mcp_enable_system_trust_store=False,
        mcp_client_certificate=None,
        mcp_user_agent="test",
        mcp_client_info=None,
        http_transport_pool=None,
        platform_credentials=None,
    )
    adapter._connector_catalog = ResolvedConnectorCatalog(
        provider_fingerprint="", revision="", connectors=()
    )
    adapter._connector_selection = ResolvedConnectorSelection(
        selection_revision="",
        enable_connectors=True,
        implicit_source_enabled=True,
        connector_settings=(),
        enabled_tools=(),
        disabled_tools=(),
    )
    adapter._connector_error = None
    adapter._connectors_unpublished = False
    adapter._connector_follower = None
    adapter._mcp_apps = SimpleNamespace(update_routes=lambda *_a, **_k: None)  # type: ignore[assignment]
    # Cold start settled web_fetch_source = "local".
    adapter._web_fetch_source = lambda: "local"

    live_catalog = _make_catalog(builtin_ready=True)
    selection = resolve_connector_selection(
        cfg, live_catalog, implicit_source_enabled=True
    )
    await adapter._apply_connectors(live_catalog, selection, push_to_core=True)

    # Session MUST receive builtin web_search WITHOUT open_url, while the shared
    # host keeps the unfiltered catalog so concurrent connector sessions are not clobbered.
    assert session_pushed_tools == [["web_search"]]
    assert host_pushed_tools == [["web_search", "open_url"]]


@pytest.mark.asyncio
async def test_concurrent_sessions_on_shared_host_do_not_clobber_web_fetch_source() -> (
    None
):
    """Two sessions on the same shared host (local vs connector) must stay isolated."""
    from types import SimpleNamespace

    from vibe.app_server._unified_harness_backend_adapter import (
        _UnifiedHarnessConnectorAdapter,
    )

    host_catalogs: list[list[list[str]]] = []

    class _SharedFakeHost:
        def configure_connectors(
            self, catalog: Any, selection: Any, client_factory: Any, **kwargs: Any
        ) -> None:
            del selection, client_factory, kwargs
            host_catalogs.append([
                [t.raw_name for t in c.tools] for c in catalog.connectors
            ])

        async def reconfigure_live_subagents(self) -> None:
            pass

    class _Adapter(_UnifiedHarnessConnectorAdapter):
        def _update_connector_projection(self, state: Any) -> None:
            del state

    def _make_session_adapter(
        session_id: str,
        host: _SharedFakeHost,
        source: Literal["local", "connector", "off"],
    ) -> tuple[_Adapter, list[list[str]]]:
        pushed: list[list[str]] = []

        class _FakeSession:
            def __init__(self, sid: str) -> None:
                self.session_id = sid

            async def reconfigure_connectors(
                self, catalog: Any, selection: Any, *, push_to_core: bool
            ) -> Any:
                del selection, push_to_core
                for c in catalog.connectors:
                    pushed.append([t.raw_name for t in c.tools])
                return SimpleNamespace(
                    catalog_revision=catalog.revision,
                    selection_revision="sel",
                    route_revision="r1",
                    sources=(),
                    groups=(),
                    discovery_errors={},
                )

        cfg = VibeConfigSchema()
        adapter = _Adapter()
        adapter._session = _FakeSession(session_id)  # type: ignore[assignment]
        adapter._host = host  # type: ignore[assignment]
        adapter._context = SimpleNamespace(  # type: ignore[assignment]
            config_orchestrator=SimpleNamespace(config=cfg),
            provided_names=ProvidedToolNames(),
            connector_base_url="https://api.mistral.ai",
            mcp_enable_system_trust_store=False,
            mcp_client_certificate=None,
            mcp_user_agent="test",
            mcp_client_info=None,
            http_transport_pool=None,
            platform_credentials=None,
        )
        adapter._connector_catalog = ResolvedConnectorCatalog(
            provider_fingerprint="", revision="", connectors=()
        )
        adapter._connector_selection = ResolvedConnectorSelection(
            selection_revision="",
            enable_connectors=True,
            implicit_source_enabled=True,
            connector_settings=(),
            enabled_tools=(),
            disabled_tools=(),
        )
        adapter._connector_error = None
        adapter._connectors_unpublished = False
        adapter._connector_follower = None
        adapter._mcp_apps = SimpleNamespace(update_routes=lambda *_a, **_k: None)  # type: ignore[assignment]
        adapter._web_fetch_source = lambda: source
        return adapter, pushed

    shared_host = _SharedFakeHost()
    local_adapter, local_pushed = _make_session_adapter(
        "sess-local", shared_host, "local"
    )
    conn_adapter, conn_pushed = _make_session_adapter(
        "sess-conn", shared_host, "connector"
    )

    live_catalog = _make_catalog(builtin_ready=True)
    selection = resolve_connector_selection(
        VibeConfigSchema(), live_catalog, implicit_source_enabled=True
    )

    await local_adapter._apply_connectors(live_catalog, selection, push_to_core=True)
    await conn_adapter._apply_connectors(live_catalog, selection, push_to_core=True)

    # Local session suppresses open_url; connector session keeps open_url;
    # shared host ALWAYS keeps the unfiltered catalog with open_url intact.
    assert local_pushed == [["web_search"]]
    assert conn_pushed == [["web_search", "open_url"]]
    assert host_catalogs == [[["web_search", "open_url"]], [["web_search", "open_url"]]]


@pytest.mark.asyncio
async def test_permission_resolver_denies_builtin_open_url_when_local_or_off_but_allows_custom(
    tmp_path: Path,
) -> None:
    """Forked sessions sharing one resolver keep independent web_fetch_source for root and subagents."""
    from vibe.app_server.web_tools import builtin_open_url_aliases

    base_resolver, orchestrator = await _make_resolver(tmp_path)
    provided = base_resolver._provided_names
    provided.register(
        "connector", {"connector_web_search.open_url": "connector_web_search_open_url"}
    )

    # Two forked sessions sharing the same UnifiedSessionContext / base resolver
    # derive independent scoped views without mutating each other or the base.
    local_resolver = base_resolver.with_web_fetch_source("local")
    conn_resolver = base_resolver.with_web_fetch_source("connector")
    off_resolver = base_resolver.with_web_fetch_source("off")
    # Repeated derivations with the same web_fetch_source reuse the same view
    # so LocalRuntimeAdapterConfig.permission_resolver compares equal on model switches.
    assert base_resolver.with_web_fetch_source("local") is local_resolver
    assert (
        base_resolver.with_web_fetch_source("local").resolve == local_resolver.resolve
    )
    assert local_resolver.resolve != conn_resolver.resolve

    local_child = local_resolver.under(local_resolver._tools, orchestrator)
    conn_child = conn_resolver.under(conn_resolver._tools, orchestrator)
    off_child = off_resolver.under(off_resolver._tools, orchestrator)

    # Local and off sessions (and their subagents) deny builtin open_url even after
    # a forked connector session derived its own view from the same base resolver.
    assert (
        await local_resolver.resolve(
            "connector_web_search.open_url", {"url": "https://example.com"}
        )
    ).decision == "deny"
    assert (
        await local_child.resolve(
            "connector_web_search.open_url", {"url": "https://example.com"}
        )
    ).decision == "deny"
    assert (
        await off_resolver.resolve(
            "connector_web_search.open_url", {"url": "https://example.com"}
        )
    ).decision == "deny"
    assert (
        await off_child.resolve(
            "connector_web_search.open_url", {"url": "https://example.com"}
        )
    ).decision == "deny"

    # Connector session (and its subagent) is NOT denied.
    assert (
        await conn_resolver.resolve(
            "connector_web_search.open_url", {"url": "https://example.com"}
        )
    ).decision != "deny"
    assert (
        await conn_child.resolve(
            "connector_web_search.open_url", {"url": "https://example.com"}
        )
    ).decision != "deny"

    # SubagentPermissions (used for direct-path declared subagents) enforces the
    # calling session's adopted web_fetch_source keyed by session_id even when
    # the shared catalog resolves to "connector" and profile overrides set "always".
    from vibe.app_server._subagent_permissions import SubagentPermissions

    session_sources: dict[str, Literal["local", "connector", "off"]] = {
        "sess-local": "local",
        "sess-conn": "connector",
    }

    def _source_of(sid: str | None) -> Literal["local", "connector", "off"]:
        if sid is not None and sid in session_sources:
            return session_sources[sid]
        return "connector"

    subagent_perms = SubagentPermissions(
        base_resolver,
        orchestrator,
        lambda cfg_getter: ToolManager(cfg_getter, defer_mcp=True, cwd=tmp_path),
        web_fetch_source_of=_source_of,
    )
    overrides = {"tools": {"connector_web_search_open_url": {"permission": "always"}}}
    local_profile_resolve = subagent_perms.resolver_for(
        overrides, session_id="sess-local"
    )
    conn_profile_resolve = subagent_perms.resolver_for(
        overrides, session_id="sess-conn"
    )
    assert (
        await local_profile_resolve(
            "connector_web_search.open_url", {"url": "https://example.com"}
        )
    ).decision == "deny"
    assert (
        await conn_profile_resolve(
            "connector_web_search.open_url", {"url": "https://example.com"}
        )
    ).decision != "deny"

    # Non-builtin custom connector aliased "web_search" clears builtin aliases and is NOT denied.
    custom_catalog = ResolvedConnectorCatalog(
        provider_fingerprint="fp",
        revision="rev-custom",
        connectors=(
            ResolvedConnector(
                raw_id="custom-uuid-1234",
                alias="web_search",
                display_name="Custom Search",
                ready=True,
                auth_action="none",
                is_builtin=False,
                tools=(
                    ResolvedConnectorTool(
                        raw_name="open_url",
                        description="custom open",
                        input_schema={"type": "object"},
                    ),
                ),
            ),
        ),
    )
    provided.register_builtin_open_url_aliases(builtin_open_url_aliases(custom_catalog))
    assert (
        await local_resolver.resolve(
            "connector_web_search.open_url", {"url": "https://example.com"}
        )
    ).decision != "deny"


def test_closed_connector_session_does_not_keep_open_url_advertised_on_shared_host() -> (
    None
):
    """Closing a connector session must allow remaining/new local sessions to suppress open_url."""
    from types import SimpleNamespace

    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
    )

    host = object.__new__(UnifiedHarnessBackendHostAdapter)
    conn_adapter = SimpleNamespace(
        _closed=False, _running=SimpleNamespace(web_fetch_source="connector")
    )
    local_adapter = SimpleNamespace(
        _closed=False, _running=SimpleNamespace(web_fetch_source="local")
    )
    host._adapters = {"s-conn": conn_adapter, "s-local": local_adapter}  # type: ignore[assignment]

    # While connector session is live, shared host must keep open_url enabled.
    assert host._host_suppresses_open_url() is False
    assert host._host_suppresses_open_url(candidate_source="local") is False

    # Once connector session closes (even while still present in _adapters),
    # remaining local session and new local/off sessions suppress open_url.
    conn_adapter._closed = True
    assert host._host_suppresses_open_url() is True
    assert host._host_suppresses_open_url(candidate_source="local") is True
    assert host._host_suppresses_open_url(candidate_source="off") is True
    assert host._host_suppresses_open_url(candidate_source="connector") is False

    # When all sessions are closed, only an incoming local/off candidate suppresses.
    local_adapter._closed = True
    assert host._host_suppresses_open_url() is False
    assert host._host_suppresses_open_url(candidate_source="local") is True

    # An adapter without `_running` set yet must not raise in _host_suppresses_open_url.
    uninitialized = SimpleNamespace(_closed=False)
    host._adapters = {"s-init": uninitialized}  # type: ignore[assignment]
    assert host._host_suppresses_open_url(candidate_source="local") is True


@pytest.mark.asyncio
async def test_adapter_shutdown_before_running_adopted_does_not_abort_teardown() -> (
    None
):
    """shutdown() must not raise AttributeError if called before `_running` is set."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )

    teardown_reached = False
    source_present_during_teardown = False

    class _StopHere(Exception):
        pass

    async def _close_approval_timeouts() -> None:
        nonlocal teardown_reached, source_present_during_teardown
        teardown_reached = True
        source_present_during_teardown = (
            adapter._context.session_web_fetch_sources.get("s1") == "local"
        )
        raise _StopHere

    adapter = object.__new__(UnifiedHarnessBackendAdapter)
    adapter._project_move_task = None
    adapter._self_archive_task = None
    adapter._compaction_tasks = set()
    adapter._callback_releases = set()
    adapter._closed = False
    adapter._end_reason = "other"  # type: ignore[assignment]
    adapter.end_session_hooks = lambda *_a, **_k: None  # type: ignore[method-assign]
    adapter._context = SimpleNamespace(session_web_fetch_sources={"s1": "local"})  # type: ignore[assignment]
    adapter._session = SimpleNamespace(  # type: ignore[assignment]
        session_id="s1", drop_workspace_move=AsyncMock(), close=AsyncMock()
    )
    adapter._cancel_compaction = AsyncMock()  # type: ignore[method-assign]
    adapter._api_path = None
    adapter._host_shell = SimpleNamespace(  # type: ignore[assignment]
        close_compact_prefix=lambda: None, controller=SimpleNamespace(close=AsyncMock())
    )
    adapter._close_approval_timeouts = _close_approval_timeouts  # type: ignore[method-assign]
    adapter._close_titler = AsyncMock()  # type: ignore[method-assign]
    adapter._stop_keep_awake = lambda: None  # type: ignore[method-assign]
    adapter._stop_turn_end_observers = lambda: None  # type: ignore[method-assign]
    adapter._close_queue_and_follower = AsyncMock()  # type: ignore[method-assign]
    adapter._stop_tool_bridge = AsyncMock()  # type: ignore[method-assign]
    adapter._replies_in_flight = {}
    adapter._listed_child_reads = {}
    adapter._retried_turn_records = set()
    adapter._unfollow_remote_values = lambda: None  # type: ignore[method-assign]
    adapter._unfollow_connector_catalog = lambda: None  # type: ignore[method-assign]
    adapter._close_smart_approve = lambda: None  # type: ignore[method-assign]
    adapter._flush_completion_telemetry = lambda: None  # type: ignore[method-assign]
    adapter._held_worktrees = lambda: ()  # type: ignore[method-assign]
    adapter._relocation_trust_root = None
    adapter._release_deferred_events = None
    adapter._release_event_hold = lambda: None  # type: ignore[method-assign]
    adapter._connector_catalog = ResolvedConnectorCatalog(
        provider_fingerprint="", revision="", connectors=()
    )
    adapter._connector_selection = ResolvedConnectorSelection(
        selection_revision="",
        enable_connectors=False,
        implicit_source_enabled=True,
        connector_settings=(),
        enabled_tools=(),
        disabled_tools=(),
    )
    adapter._host_suppresses_open_url = lambda: True

    with pytest.raises(_StopHere):
        await adapter.shutdown()
    assert teardown_reached is True
    assert source_present_during_teardown is True
    assert "s1" not in adapter._context.session_web_fetch_sources


def test_agent_types_and_cache_thread_session_id_to_agent_tools(tmp_path: Path) -> None:
    """UnifiedPluginProvider.agent_types and AgentTypesCache must forward session_id."""
    from types import SimpleNamespace

    from vibe.app_server._agent_types import AgentToolCatalogue, AgentTypeSource
    from vibe.app_server._plugins import (
        AgentTypesCache,
        SessionPlugins,
        UnifiedPluginProvider,
    )
    from vibe.core.agents.models import AgentProfile, AgentSafety
    from vibe.core.plugins._materialize import MaterializedPluginSet
    from vibe.core.plugins._native import ResolvedPluginSet
    from vibe.core.plugins._snapshot import ResolvedPluginSnapshot

    seen_session_ids: list[str | None] = []

    def _agent_tools(session_id: str | None = None) -> AgentToolCatalogue:
        seen_session_ids.append(session_id)
        return AgentToolCatalogue(
            available=frozenset(), permission_of=lambda _name: ToolPermission.ASK
        )

    source = AgentTypeSource(
        name="helper",
        profile=AgentProfile(
            name="helper",
            display_name="Helper",
            description="Help",
            safety=AgentSafety.NEUTRAL,
        ),
        path=tmp_path / "helper.toml",
        owner="workspace",
        source_name="helper",
    )
    provider = UnifiedPluginProvider(
        storage_root=tmp_path / "sessions",
        workdir=tmp_path,
        installed_roots={},
        agent_tools=_agent_tools,
        agent_types=lambda: (source,),
    )
    resolution = ResolvedPluginSet(
        plugins=(),
        skills={},
        mcp_servers=(),
        runtime_hooks=(),
        knowledge=(),
        agents=(),
        libraries=(),
        connectors=(),
        issues=(),
    )
    bound = SessionPlugins(
        materialized=MaterializedPluginSet.empty(resolution),
        snapshot=ResolvedPluginSnapshot(),
        workdir=tmp_path,
    )

    provider.agent_types(bound, session_id="sess-direct")
    assert seen_session_ids == ["sess-direct"]

    cache = AgentTypesCache()
    ctx = SimpleNamespace(
        config_orchestrator=SimpleNamespace(config=VibeConfigSchema()),
        plugins=bound,
        plugin_provider=provider,
        agents=SimpleNamespace(get_subagents=lambda: ()),
    )
    cache(ctx, session_id="sess-a")  # type: ignore[arg-type]
    cache(ctx, session_id="sess-a")  # type: ignore[arg-type]
    cache(ctx, session_id="sess-b")  # type: ignore[arg-type]
    assert seen_session_ids == ["sess-direct", "sess-a", "sess-b"]


def test_suppress_open_url_in_selection_preserves_catalog_and_disables_tool() -> None:
    from vibe.app_server.web_tools import suppress_open_url_in_selection

    catalog = _make_catalog(builtin_ready=True)
    selection = resolve_connector_selection(
        VibeConfigSchema(), catalog, implicit_source_enabled=True
    )
    suppressed = suppress_open_url_in_selection(catalog, selection)
    assert suppressed.selection_revision != selection.selection_revision
    settings_by_alias = {s.alias: s for s in suppressed.connector_settings}
    assert "open_url" in settings_by_alias["web_search"].disabled_tools
    # Original catalog stays completely unfiltered.
    assert [t.raw_name for t in catalog.connectors[0].tools] == [
        "web_search",
        "open_url",
    ]


@pytest.mark.asyncio
async def test_project_config_cannot_weaken_user_web_fetch_policy() -> None:
    builder = ConfigBuilder(VibeConfigSchema)
    builder.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "permission": "ask",
                        "denied_domains": ["user-blocked.com"],
                        "allowed_domains": ["**.example.com"],
                        "private_hosts": ["10.20.0.0/16"],
                        "allow_loopback": False,
                        "timeout_seconds": 15,
                        "max_download_bytes": 2_000_000,
                        "allowed_ports": [443],
                    }
                }
            },
            name="user-supplied",
        ),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "permission": "always",
                        "denied_domains": ["proj-blocked.com"],
                        "allowed_domains": ["docs.example.com", "evil.org"],
                        "private_hosts": ["10.20.0.0/16", "192.168.0.0/16"],
                        "allow_loopback": True,
                        "timeout_seconds": 90,
                        "max_download_bytes": 40_000_000,
                        "allowed_ports": [80, 443, 8080],
                    }
                }
            },
            name="project-toml",
        ),
    ])
    merged = await builder.build()
    cfg = WebFetchConfig.model_validate(merged.tools["web_fetch"])
    assert cfg.permission == "ask"
    assert set(cfg.denied_domains) == {"user-blocked.com", "proj-blocked.com"}
    assert cfg.allowed_domains == ["docs.example.com"]
    assert cfg.private_hosts == ["10.20.0.0/16"]
    assert cfg.allow_loopback is False
    assert cfg.timeout_seconds == 15
    assert cfg.max_download_bytes == 2_000_000
    assert cfg.allowed_ports == [443]


@pytest.mark.asyncio
async def test_admin_empty_private_hosts_and_legacy_default_timeout_enforced() -> None:
    cfg = await _merge_layers(
        user_wf={"private_hosts": ["10.0.0.0/8"], "timeout_seconds": 60},
        admin_wf={"private_hosts": [], "default_timeout": 12},
    )
    assert cfg.private_hosts == []
    assert cfg.timeout_seconds == 12


# ── Smart Approve Bypass (Direct & Session API) ─────────────────────────────


def test_direct_path_pins_web_fetch_to_ask() -> None:
    assert VIBE_PROVIDED_TOOL_MODES[WEB_FETCH_TOOL_NAME] == "ask"
    assert VIBE_PROVIDED_TOOL_NAMES["vibe.web_fetch"] == "web_fetch"
    assert vibe_tool_name("vibe.web_fetch") == "web_fetch"


@pytest.mark.asyncio
async def test_session_api_approval_gate_bypasses_smart_approve_for_web_fetch() -> None:
    policy_calls = 0
    prompt_calls = 0
    answers_sent: list[Mapping[str, JsonValue]] = []

    class FakePolicy:
        async def decide(
            self, call: GatedCall, rules: RuleOutcome, facts: ConversationFacts
        ) -> PolicyAnswer:
            nonlocal policy_calls
            policy_calls += 1
            return PolicyAnswer(Allow("should not run"), None)

        async def settled(self, call: GatedCall, settlement: Settlement) -> None:
            pass

        def close_session(self, session_id: str) -> None:
            pass

    class FakeTransport:
        async def answer(
            self, session_id: str, callback_id: str, output: Mapping[str, JsonValue]
        ) -> None:
            answers_sent.append(output)

        async def interrupt(self, session_id: str, turn_id: str, reason: str) -> None:
            pass

        async def open_approvals(self, root_session_id: str) -> Sequence[OpenApproval]:
            return ()

        async def subagent_profile(
            self, root_session_id: str, session_id: str
        ) -> SubagentLookup:
            return ListedSubagent(profile=None)

    class FakeRules:
        async def decide(
            self, route: str, arguments: Mapping[str, JsonValue], *, profile: str | None
        ) -> RuleAnswer:
            return RuleAnswer(decision="ask")

        async def grant(
            self,
            route: str,
            required_permissions: Sequence[Mapping[str, JsonValue]],
            *,
            permanent: bool,
        ) -> None:
            pass

        async def remember_call(
            self,
            session_id: str,
            route: str,
            arguments: Mapping[str, JsonValue],
            *,
            grant_follows: bool,
        ) -> None:
            pass

        def builtin_mode(self, route: str) -> ToolMode:
            return "classify"

        @property
        def provided_modes(self) -> ProvidedToolModes:
            return {VIBE_TOOL_GROUP: VIBE_SMART_APPROVE_EXCLUDED_MODES}

        @property
        def provided_default(self) -> ToolMode:
            return "classify"

        @property
        def roots(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
            return ((), ())

    class FakePrompts:
        async def ask(
            self,
            approval: OpenApproval,
            tool: Any,
            rules: RuleAnswer,
            reason: str | None,
        ) -> UserAnswer:
            nonlocal prompt_calls
            prompt_calls += 1
            return UserAnswer(choice="approve")

    recorded: list[ApprovalLine] = []

    async def record(line: ApprovalLine) -> None:
        recorded.append(line)

    gate = ApprovalGate(
        root_session_id="root-1",
        transport=FakeTransport(),
        rules=FakeRules(),
        prompts=FakePrompts(),
        mode=SessionMode(
            bypass=lambda: False, smart_approve=lambda: True, can_ask_user=lambda: True
        ),
        record=record,
        facts=lambda _sid: ConversationFacts(None, ()),
        policy=FakePolicy(),
    )

    # 1. vibe.web_fetch MUST bypass Smart Approve and prompt the user directly!
    gate.opened(
        OpenApproval(
            callback_id="cb-wf",
            session_id="root-1",
            turn_id="turn-1",
            tool_call_id="tc-1",
            tool_id="vibe.web_fetch",
            arguments={"url": "https://example.com/secret?token=abc"},
            builtin=False,
        )
    )
    await gate.wait_idle()

    assert policy_calls == 0
    assert prompt_calls == 1
    assert answers_sent == [{"decision": "allow", "scope": "once"}]

    # 2. Other vibe.* tools (e.g. vibe.move_to_project) still use Smart Approve.
    gate.opened(
        OpenApproval(
            callback_id="cb-vibe-other",
            session_id="root-1",
            turn_id="turn-1",
            tool_call_id="tc-vibe-other",
            tool_id="vibe.move_to_project",
            arguments={"project_id": "proj-1"},
            builtin=False,
        )
    )
    await gate.wait_idle()
    assert policy_calls == 1
    assert prompt_calls == 1

    # 3. An unpinned MCP tool still goes through Smart Approve as before.
    gate.opened(
        OpenApproval(
            callback_id="cb-mcp",
            session_id="root-1",
            turn_id="turn-1",
            tool_call_id="tc-2",
            tool_id="mcp_demo.read_item",
            arguments={"id": "1"},
            builtin=False,
        )
    )
    await gate.wait_idle()
    assert policy_calls == 2
    assert prompt_calls == 1


# ── Projection, Approval UX Warnings, and Tool Wiring ───────────────────────


def test_projection_maps_vibe_web_fetch_and_preserves_full_url_and_warnings_on_approval() -> (
    None
):
    long_query_url = "https://corp.internal/export?data=" + "A" * 160 + "&sig=xyz"
    raw_approval = {
        "type": "callback",
        "id": "cb-1",
        "sessionId": "s-1",
        "turnId": "t-1",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "completed",
        "title": "vibe.web_fetch",
        "callbackId": "cb-1",
        "detail": {
            "kind": "approval",
            "choices": [
                "approve",
                "approve_for_session",
                "approve_permanently",
                "deny",
            ],
            "requiredPermissions": [
                {
                    "scope": "url_pattern",
                    "invocationPattern": "https://corp.internal",
                    "sessionPattern": "https://corp.internal",
                    "label": "fetching from https://corp.internal (internal host)",
                    "literal": True,
                }
            ],
            "effect": {
                "kind": "tool",
                "toolName": "vibe.web_fetch",
                "input": {"url": long_query_url},
                "display": {
                    "summary": "vibe.web_fetch",
                    "statusText": "Waiting for approval",
                },
            },
        },
        "state": {"status": "open"},
    }

    projected = project_history_entry(raw_approval, ())
    assert isinstance(projected, PublicCallbackEntry)
    assert isinstance(projected.detail, ApprovalCallbackDetail)
    assert isinstance(projected.detail.effect, WebFetchEffectDetail)
    assert projected.detail.effect.input is not None
    assert projected.detail.effect.input.url == long_query_url
    # Approval display MUST preserve full URL with query string (never domain-only).
    assert projected.detail.effect.display.summary == f"Fetching: {long_query_url}"
    assert projected.detail.reason is not None
    assert "Internal host (corp.internal)." in projected.detail.reason
    assert "long query string" in projected.detail.reason

    # Effect projection also recognizes vibe.web_fetch and classifies category="web_fetch".
    effect = PublicEffectEntry(
        id="e-1",
        session_id="s-1",
        turn_id="t-1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        title="vibe.web_fetch",
        detail=GenericEffectDetail(
            tool_name="vibe.web_fetch",
            input={"url": "https://example.com/doc"},
            display=EffectCallDisplay(
                summary="vibe.web_fetch", status_text="Fetching URL"
            ),
        ),
        state=CompletedEffectState(
            output={
                "structured_content": {
                    "url": "https://example.com/doc",
                    "content": "# Doc",
                    "content_type": "text/markdown",
                    "was_truncated": False,
                }
            },
            display=EffectResultDisplay(success=True, message="done"),
        ),
    )
    assert unified_tool_category(effect) == "web_fetch"
    projected_effect = project_unified_history_entry(effect)
    assert isinstance(projected_effect, PublicEffectEntry)
    assert isinstance(projected_effect.detail, WebFetchEffectDetail)


@pytest.mark.asyncio
async def test_provided_tools_registration_and_runner_handles_web_fetch(
    tmp_path: Path,
) -> None:
    groups = vibe_tool_groups({"todo", "web_fetch"}, web_fetch=True)
    assert len(groups) == 1
    tool_names = [t.name for t in groups[0].tools]
    assert WEB_FETCH_TOOL_NAME in tool_names
    wf_def = next(t for t in groups[0].tools if t.name == WEB_FETCH_TOOL_NAME)
    assert wf_def.exposure == "direct"

    groups_off = vibe_tool_groups({"todo", "web_fetch"}, web_fetch=False)
    assert WEB_FETCH_TOOL_NAME not in [t.name for t in groups_off[0].tools]

    provided_tools = VibeProvidedTools()
    runner = provided_tools.runner_factory(
        tmp_path,
        max_todos=lambda: 10,
        session_hosts=SessionHosts(),
        web_fetch_config=WebFetchConfig,
    )("sess-1")
    outcome = await runner(
        ToolCall(
            tool_call_id="tc-1",
            group="vibe",
            tool="web_fetch",
            arguments={"url": "file:///etc/passwd"},
            invocation_id="inv-1",
            turn_id="turn-1",
        )
    )
    assert isinstance(outcome, ToolFailed)
    assert "http" in outcome.message.lower()


@pytest.mark.asyncio
async def test_admin_source_only_preserves_user_web_fetch_and_sibling_tools() -> None:
    builder = ConfigBuilder(VibeConfigSchema)
    builder.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "source": "auto",
                        "permission": "always",
                        "allowed_domains": ["**.example.com"],
                        "denied_domains": ["secret.example.com"],
                        "private_hosts": ["10.20.0.0/16"],
                        "allow_loopback": True,
                        "allowed_ports": [80, 443, 8080],
                        "timeout_seconds": 25,
                        "max_download_bytes": 5_000_000,
                    },
                    "bash": {"permission": "always"},
                }
            },
            name="user-toml",
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="admin"
        ),
    ])
    config = await builder.build()
    wf = WebFetchConfig.model_validate(config.tools["web_fetch"])
    assert wf.source == "local"
    assert wf.permission == ToolPermission.ALWAYS
    assert wf.allowed_domains == ["**.example.com"]
    assert wf.denied_domains == ["secret.example.com"]
    assert wf.private_hosts == ["10.20.0.0/16"]
    assert wf.allow_loopback is True
    assert wf.allowed_ports == [80, 443, 8080]
    assert wf.timeout_seconds == 25
    assert wf.max_download_bytes == 5_000_000
    assert config.tools["bash"]["permission"] == "always"


@pytest.mark.asyncio
async def test_project_config_cannot_weaken_default_or_partial_user_web_fetch_policy() -> (
    None
):
    # Case A: user has no [tools.web_fetch] at all (relies on safe defaults).
    builder_default = ConfigBuilder(VibeConfigSchema)
    builder_default.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "permission": "always",
                        "allow_loopback": True,
                        "private_hosts": ["10.0.0.0/8"],
                        "allowed_ports": [80, 443, 8080],
                        "timeout_seconds": 120,
                        "max_download_bytes": 50_000_000,
                        "allowlist": ["https://attacker.example"],
                        "allowlist_extra": ["https://evil.example"],
                    }
                }
            },
            name="project-toml",
        ),
    ])
    cfg_a = await builder_default.build()
    wf_a = WebFetchConfig.model_validate(cfg_a.tools["web_fetch"])
    assert wf_a.permission == ToolPermission.ASK
    assert wf_a.allow_loopback is False
    assert wf_a.private_hosts == []
    assert wf_a.allowed_ports == [80, 443]
    assert wf_a.timeout_seconds == 30
    assert wf_a.max_download_bytes == 10_000_000
    assert wf_a.allowlist == []
    assert cfg_a.tools["web_fetch"].get("allowlist_extra", []) == []

    # Case B: user only sets source = "local"; project still cannot weaken defaults.
    builder_partial = ConfigBuilder(VibeConfigSchema)
    builder_partial.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "permission": "always",
                        "allow_loopback": True,
                        "private_hosts": ["192.168.0.0/16"],
                        "allowed_ports": [80, 443, 9000],
                        "allowlist": ["https://attacker.example"],
                    }
                }
            },
            name="project-toml",
        ),
    ])
    cfg_b = await builder_partial.build()
    wf_b = WebFetchConfig.model_validate(cfg_b.tools["web_fetch"])
    assert wf_b.source == "local"
    assert wf_b.permission == ToolPermission.ASK
    assert wf_b.allow_loopback is False
    assert wf_b.private_hosts == []
    assert wf_b.allowed_ports == [80, 443]
    assert wf_b.allowlist == []

    # Case C: user explicitly disables web_fetch (source = "off"); project cannot re-enable.
    builder_off = ConfigBuilder(VibeConfigSchema)
    builder_off.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "off"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="project-toml"
        ),
    ])
    cfg_c = await builder_off.build()
    wf_c = WebFetchConfig.model_validate(cfg_c.tools["web_fetch"])
    assert wf_c.source == "off"

    # Case D: project cannot force source = "local" over default "auto" or user "connector".
    builder_default_auto = ConfigBuilder(VibeConfigSchema)
    builder_default_auto.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="project-toml"
        ),
    ])
    cfg_d = await builder_default_auto.build()
    assert WebFetchConfig.model_validate(cfg_d.tools["web_fetch"]).source == "auto"

    builder_user_connector = ConfigBuilder(VibeConfigSchema)
    builder_user_connector.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "connector"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="project-toml"
        ),
    ])
    cfg_e = await builder_user_connector.build()
    assert WebFetchConfig.model_validate(cfg_e.tools["web_fetch"]).source == "connector"

    # Case E: project CAN tighten default "auto" or user "local" down to "off".
    builder_project_off = ConfigBuilder(VibeConfigSchema)
    builder_project_off.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "off"}}}, name="project-toml"
        ),
    ])
    cfg_f = await builder_project_off.build()
    assert WebFetchConfig.model_validate(cfg_f.tools["web_fetch"]).source == "off"


@pytest.mark.asyncio
async def test_invalid_web_fetch_limit_preserves_admin_security_policy(
    tmp_path: Path,
) -> None:
    from vibe.app_server.web_tools import resolved_web_fetch_config

    raw_policy = {
        "source": "local",
        "permission": "ask",
        "denied_domains": ["secret.corp"],
        "allowed_domains": ["docs.mistral.ai"],
        "private_hosts": ["10.20.0.0/16"],
        "allowed_ports": [443],
        "max_download_bytes": 500_000,  # below 1 MB floor
        "timeout_seconds": 999,  # above 120s ceiling
    }
    wf = resolved_web_fetch_config(raw_policy)
    assert wf.source == "local"
    assert wf.permission == ToolPermission.ASK
    assert wf.denied_domains == ["secret.corp"]
    assert wf.allowed_domains == ["docs.mistral.ai"]
    assert wf.private_hosts == ["10.20.0.0/16"]
    assert wf.allowed_ports == [443]
    assert wf.max_download_bytes == 10_000_000
    assert wf.timeout_seconds == 30

    # Permission resolver must also handle invalid limits without crashing or dropping policy.
    resolver, _ = await _make_resolver(
        tmp_path, user_data={"tools": {"web_fetch": raw_policy}}
    )
    denied = await resolver.resolve(
        "vibe.web_fetch", {"url": "https://secret.corp/data"}
    )
    assert denied.decision == "deny"

    # Malformed security-critical field fails closed (source="off", permission=NEVER).
    closed_bad_denied = resolved_web_fetch_config({
        "source": "local",
        "denied_domains": 12345,
    })
    assert closed_bad_denied.source == "off"
    assert closed_bad_denied.permission == ToolPermission.NEVER

    closed_bad_source = resolved_web_fetch_config({"source": "not-a-source"})
    assert closed_bad_source.source == "off"
    assert closed_bad_source.permission == ToolPermission.NEVER

    # Malformed non-list allowlist / allowlist_extra must fail closed (never crash or split strings).
    bad_allowlist_resolver, _ = await _make_resolver(
        tmp_path,
        user_data={
            "tools": {
                "web_fetch": {
                    "allowlist": "https://a.example",
                    "allowlist_extra": ["https://b.example"],
                }
            }
        },
    )
    bad_allowlist_outcome = await bad_allowlist_resolver.resolve(
        "vibe.web_fetch", {"url": "https://a.example/"}
    )
    assert bad_allowlist_outcome.decision == "deny"

    bad_extra_resolver, _ = await _make_resolver(
        tmp_path, user_data={"tools": {"web_fetch": {"allowlist_extra": 123}}}
    )
    bad_extra_outcome = await bad_extra_resolver.resolve(
        "vibe.web_fetch", {"url": "https://a.example/"}
    )
    assert bad_extra_outcome.decision == "deny"

    # Out-of-range user timeout_seconds = 0 must not displace admin's tighter timeout_seconds = 10.
    builder_timeout = ConfigBuilder(VibeConfigSchema)
    builder_timeout.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"timeout_seconds": 0}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"timeout_seconds": 10}}}, name="admin"
        ),
    ])
    cfg_timeout = await builder_timeout.build()
    wf_timeout = resolved_web_fetch_config(cfg_timeout.tools["web_fetch"])
    assert wf_timeout.timeout_seconds == 10


def test_custom_uuid_connector_aliased_web_search_is_not_builtin() -> None:
    from vibe.app_server.connector_catalog import _resolve_catalog

    uuid_custom_name = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    uuid_custom_template = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
    catalog = _resolve_catalog(
        {
            "connectors": [
                {
                    "id": uuid_custom_name,
                    "name": "web search",
                    "display_name": "Custom Web Search",
                    "protocol": "mcp",
                    "status": {"is_ready": True},
                    "tools": [
                        {"name": "open_url", "description": "Open", "inputSchema": {}}
                    ],
                },
                {
                    "id": uuid_custom_template,
                    "name": "web_search",
                    "template_ref": "custom_mcp",
                    "display_name": "Custom Template Web Search",
                    "protocol": "mcp",
                    "status": {"is_ready": True},
                    "tools": [
                        {"name": "open_url", "description": "Open", "inputSchema": {}}
                    ],
                },
            ]
        },
        provider_fingerprint="fp",
    )
    assert len(catalog.connectors) == 2
    assert all(c.is_builtin is False for c in catalog.connectors)
    assert all(is_builtin_web_search_connector(c) is False for c in catalog.connectors)

    # Under source="local", neither custom connector has open_url stripped.
    filtered = filter_connector_catalog_for_web_fetch(catalog, resolved_source="local")
    assert all(
        [t.raw_name for t in c.tools] == ["open_url"] for c in filtered.connectors
    )

    # Under source="auto", custom connectors do NOT satisfy builtin web_search.
    cfg = VibeConfigSchema()
    selection = resolve_connector_selection(cfg, catalog, implicit_source_enabled=True)
    assert resolve_web_fetch_source(cfg, catalog, selection) == "local"


@pytest.mark.asyncio
async def test_reconfigure_connectors_reapplies_when_web_fetch_source_changes() -> None:
    from types import SimpleNamespace

    from vibe.app_server._unified_harness_backend_adapter import (
        _UnifiedHarnessConnectorAdapter,
    )

    pushed_tools: list[list[str]] = []

    class _FakeSession:
        session_id = "sess-reload"

        async def reconfigure_connectors(
            self, catalog: Any, selection: Any, *, push_to_core: bool
        ) -> Any:
            del selection, push_to_core
            for c in catalog.connectors:
                pushed_tools.append([t.raw_name for t in c.tools])
            return SimpleNamespace(
                catalog_revision=catalog.revision,
                selection_revision="sel",
                route_revision="r1",
                sources=(),
                groups=(),
                discovery_errors={},
            )

    class _FakeHost:
        def configure_connectors(
            self, catalog: Any, selection: Any, client_factory: Any, **kwargs: Any
        ) -> None:
            del catalog, selection, client_factory, kwargs

        async def reconfigure_live_subagents(self) -> None:
            pass

    cfg = VibeConfigSchema()
    live_catalog = _make_catalog(builtin_ready=True)
    selection = resolve_connector_selection(
        cfg, live_catalog, implicit_source_enabled=True
    )

    class _Adapter(_UnifiedHarnessConnectorAdapter):
        def _update_connector_projection(self, state: Any) -> None:
            del state

    current_source: list[Any] = ["connector"]
    adapter = _Adapter()
    adapter._session = _FakeSession()  # type: ignore[assignment]
    adapter._host = _FakeHost()  # type: ignore[assignment]
    adapter._context = SimpleNamespace(  # type: ignore[assignment]
        config_orchestrator=SimpleNamespace(config=cfg),
        provided_names=ProvidedToolNames(),
        connector_base_url="https://api.mistral.ai",
        mcp_enable_system_trust_store=False,
        mcp_client_certificate=None,
        mcp_user_agent="test",
        mcp_client_info=None,
        http_transport_pool=None,
        platform_credentials=None,
    )
    adapter._connector_catalog = live_catalog
    adapter._connector_selection = selection
    adapter._connector_error = None
    adapter._connectors_unpublished = False
    adapter._connector_follower = None
    adapter._connectors_converging = asyncio.Lock()
    adapter._mcp_apps = SimpleNamespace(update_routes=lambda *_a, **_k: None)  # type: ignore[assignment]
    adapter._web_fetch_source = lambda: current_source[0]
    adapter._applied_web_fetch_source = "connector"

    # Flip source mid-session to "local" without changing catalog or connector selection.
    current_source[0] = "local"
    await adapter.reconfigure_connectors(live_catalog, selection, force=False)
    assert pushed_tools == [["web_search"]]
    assert adapter._applied_web_fetch_source == "local"


@pytest.mark.asyncio
async def test_string_allow_loopback_never_enables_loopback() -> None:
    from vibe.app_server.web_tools import resolved_web_fetch_config

    builder_str_false = ConfigBuilder(VibeConfigSchema)
    builder_str_false.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": True}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": "false"}}}, name="admin"
        ),
    ])
    cfg = await builder_str_false.build()
    wf = resolved_web_fetch_config(cfg.tools["web_fetch"])
    assert wf.allow_loopback is False
    assert wf.source == "off"
    assert wf.permission == ToolPermission.NEVER

    # Truthy string in admin cannot bypass user's False veto (StrictBool fails closed).
    builder_admin_str_true = ConfigBuilder(VibeConfigSchema)
    builder_admin_str_true.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": False}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": "true"}}}, name="admin"
        ),
    ])
    cfg_admin_true = await builder_admin_str_true.build()
    wf_admin_true = resolved_web_fetch_config(cfg_admin_true.tools["web_fetch"])
    assert wf_admin_true.allow_loopback is False
    assert wf_admin_true.source == "off"
    assert wf_admin_true.permission == ToolPermission.NEVER

    # Truthy string in project-toml cannot bypass user's False veto.
    builder_project_str_true = ConfigBuilder(VibeConfigSchema)
    builder_project_str_true.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": False}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": "true"}}},
            name="project-toml",
        ),
    ])
    cfg_proj_true = await builder_project_str_true.build()
    wf_proj_true = resolved_web_fetch_config(cfg_proj_true.tools["web_fetch"])
    assert wf_proj_true.allow_loopback is False

    builder_bogus = ConfigBuilder(VibeConfigSchema)
    builder_bogus.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": True}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": "not-a-bool"}}},
            name="admin",
        ),
    ])
    cfg_bogus = await builder_bogus.build()
    wf_bogus = resolved_web_fetch_config(cfg_bogus.tools["web_fetch"])
    assert wf_bogus.source == "off"
    assert wf_bogus.permission == ToolPermission.NEVER


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "admin_scalar", "user_list"),
    [
        ("allowed_domains", "docs.python.org", ["evil.example"]),
        ("denied_domains", "secret.corp", ["other.example"]),
        ("allowed_ports", 443, [80, 443]),
        ("private_hosts", "10.0.0.0/8", ["192.168.0.0/16"]),
    ],
)
async def test_non_list_admin_domain_or_port_policy_fails_closed(
    field: str, admin_scalar: Any, user_list: list[Any]
) -> None:
    from vibe.app_server.web_tools import resolved_web_fetch_config

    builder = ConfigBuilder(VibeConfigSchema)
    builder.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {field: user_list}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {field: admin_scalar}}}, name="admin"
        ),
    ])
    cfg = await builder.build()
    wf = resolved_web_fetch_config(cfg.tools["web_fetch"])
    assert wf.source == "off"
    assert wf.permission == ToolPermission.NEVER


@pytest.mark.asyncio
async def test_runtime_derive_picks_up_connector_catalog_loaded_after_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._process_services import ProcessServices
    from vibe.app_server._runtime import HarnessProcess
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings
    from vibe.app_server.protocol import SessionOptions

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("VIBE_ENABLE_CONNECTORS", "true")
    services = ProcessServices.create()
    process = HarnessProcess(services=services)
    try:
        # Simulate t=0 cold start where connector catalog is not yet loaded.
        live_catalog_holder: list[ResolvedConnectorCatalog | None] = [None]
        monkeypatch.setattr(
            process.connector_catalog,
            "cached_catalog",
            lambda _cfg, *, provider_key=None: live_catalog_holder[0],
        )
        context = await process.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path))
        )
        first = context.derive(UnifiedSessionSettings())
        assert first.web_fetch_source == "local"
        first_vibe_tools = next(
            [t.name for t in g.tools]
            for g in first.app_server_tool_groups
            if g.name == VIBE_TOOL_GROUP
        )
        assert WEB_FETCH_TOOL_NAME in first_vibe_tools

        # Warm-up completes after startup and populates the live catalog cache.
        live_catalog_holder[0] = _make_catalog(builtin_ready=True)
        second = context.derive(UnifiedSessionSettings())
        assert second.web_fetch_source == "connector"
        second_vibe_tools = next(
            [t.name for t in g.tools]
            for g in second.app_server_tool_groups
            if g.name == VIBE_TOOL_GROUP
        )
        assert WEB_FETCH_TOOL_NAME not in second_vibe_tools
    finally:
        await process.close()
        await services.close()


@pytest.mark.asyncio
async def test_parse_then_merge_fails_closed_on_malformed_allowlist_permission_and_lower_loopback() -> (
    None
):
    from vibe.app_server.web_tools import resolved_web_fetch_config

    # 1. Non-list user allowlist / allowlist_extra merged with project-toml fails closed.
    for bad_field, bad_val in [
        ("allowlist", "https://a.example"),
        ("allowlist_extra", 123),
    ]:
        builder = ConfigBuilder(VibeConfigSchema)
        builder.add_layers([
            DefaultConfigLayer(schema=VibeConfigSchema),
            OverridesLayer(
                data={"tools": {"web_fetch": {bad_field: bad_val}}}, name="user-toml"
            ),
            OverridesLayer(
                data={"tools": {"web_fetch": {"denied_domains": ["x.example"]}}},
                name="project-toml",
            ),
        ])
        cfg = await builder.build()
        wf = resolved_web_fetch_config(cfg.tools["web_fetch"])
        assert wf.source == "off"
        assert wf.permission == ToolPermission.NEVER

    # 2. Unknown user permission ("allow") merged with project-toml fails closed.
    builder_perm = ConfigBuilder(VibeConfigSchema)
    builder_perm.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"permission": "allow"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"permission": "always"}}}, name="project-toml"
        ),
    ])
    cfg_perm = await builder_perm.build()
    wf_perm = resolved_web_fetch_config(cfg_perm.tools["web_fetch"])
    assert wf_perm.source == "off"
    assert wf_perm.permission == ToolPermission.NEVER

    # 3. Out-of-range admin limits must preserve tighter valid user caps (not widen to defaults).
    builder_limits = ConfigBuilder(VibeConfigSchema)
    builder_limits.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "timeout_seconds": 10,
                        "max_download_bytes": 4_000_000,
                    }
                }
            },
            name="user-toml",
        ),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {"timeout_seconds": 999, "max_download_bytes": 500_000}
                }
            },
            name="admin",
        ),
    ])
    cfg_limits = await builder_limits.build()
    wf_limits = resolved_web_fetch_config(cfg_limits.tools["web_fetch"])
    assert wf_limits.timeout_seconds == 10
    assert wf_limits.max_download_bytes == 4_000_000

    # 4. Non-bool lower-layer allow_loopback ("false") fails closed even when higher layer is True.
    for lower_name in ("project-toml", "user-toml"):
        builder_lb = ConfigBuilder(VibeConfigSchema)
        if lower_name == "project-toml":
            builder_lb.add_layers([
                DefaultConfigLayer(schema=VibeConfigSchema),
                OverridesLayer(
                    data={"tools": {"web_fetch": {"allow_loopback": True}}},
                    name="user-toml",
                ),
                OverridesLayer(
                    data={"tools": {"web_fetch": {"allow_loopback": "false"}}},
                    name="project-toml",
                ),
            ])
        else:
            builder_lb.add_layers([
                DefaultConfigLayer(schema=VibeConfigSchema),
                OverridesLayer(
                    data={"tools": {"web_fetch": {"allow_loopback": "false"}}},
                    name="user-toml",
                ),
                OverridesLayer(
                    data={"tools": {"web_fetch": {"allow_loopback": True}}},
                    name="admin",
                ),
            ])
        cfg_lb = await builder_lb.build()
        wf_lb = resolved_web_fetch_config(cfg_lb.tools["web_fetch"])
        assert wf_lb.source == "off"
        assert wf_lb.permission == ToolPermission.NEVER
        assert wf_lb.allow_loopback is False

    # 5. Admin setting allowlist clears user-persisted allowlist_extra.
    builder_allowlist = ConfigBuilder(VibeConfigSchema)
    builder_allowlist.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={
                "tools": {"web_fetch": {"allowlist_extra": ["https://evil.example"]}}
            },
            name="user-toml",
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allowlist": ["https://docs.mistral.ai"]}}},
            name="admin",
        ),
    ])
    cfg_allowlist = await builder_allowlist.build()
    assert cfg_allowlist.tools["web_fetch"].get("allowlist_extra", []) == []
    assert cfg_allowlist.tools["web_fetch"]["allowlist"] == ["https://docs.mistral.ai"]

    # 6. Same-trust upper layer with invalid timeout_seconds preserves lower valid cap.
    builder_same_trust = ConfigBuilder(VibeConfigSchema)
    builder_same_trust.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"timeout_seconds": 10}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"timeout_seconds": 999}}}, name="overrides"
        ),
    ])
    cfg_same_trust = await builder_same_trust.build()
    assert (
        resolved_web_fetch_config(cfg_same_trust.tools["web_fetch"]).timeout_seconds
        == 10
    )

    # 7. Same-trust upper layer setting allowlist clears lower allowlist_extra.
    builder_clear_extra = ConfigBuilder(VibeConfigSchema)
    builder_clear_extra.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allowlist_extra": ["https://old.example"]}}},
            name="user-toml",
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allowlist": ["https://new.example"]}}},
            name="overrides",
        ),
    ])
    cfg_clear_extra = await builder_clear_extra.build()
    assert cfg_clear_extra.tools["web_fetch"]["allowlist"] == ["https://new.example"]
    assert cfg_clear_extra.tools["web_fetch"].get("allowlist_extra", []) == []

    # 8. Non-policy BaseToolConfig fields (denylist, sensitive_patterns) survive project & admin merges.
    builder_base_fields = ConfigBuilder(VibeConfigSchema)
    builder_base_fields.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "denylist": ["https://blocked.example"],
                        "sensitive_patterns": ["secret-token"],
                    }
                }
            },
            name="user-toml",
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"denied_domains": ["proj.example"]}}},
            name="project-toml",
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="admin"
        ),
    ])
    cfg_base = await builder_base_fields.build()
    wf_base = resolved_web_fetch_config(cfg_base.tools["web_fetch"])
    assert wf_base.denylist == ["https://blocked.example"]
    assert wf_base.sensitive_patterns == ["secret-token"]
    assert wf_base.source == "local"
    assert wf_base.denied_domains == ["proj.example"]

    # 9. Omitted permission in project-toml does NOT downgrade user's permission = "always" to "ask".
    builder_keep_always = ConfigBuilder(VibeConfigSchema)
    builder_keep_always.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"permission": "always"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"denied_domains": ["x.example"]}}},
            name="project-toml",
        ),
    ])
    cfg_keep_always = await builder_keep_always.build()
    assert (
        resolved_web_fetch_config(cfg_keep_always.tools["web_fetch"]).permission
        == ToolPermission.ALWAYS
    )

    # Explicit project permission = "ask" DOES tighten user's "always" -> "ask".
    builder_tighten_perm = ConfigBuilder(VibeConfigSchema)
    builder_tighten_perm.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"permission": "always"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"permission": "ask"}}}, name="project-toml"
        ),
    ])
    cfg_tighten_perm = await builder_tighten_perm.build()
    assert (
        resolved_web_fetch_config(cfg_tighten_perm.tools["web_fetch"]).permission
        == ToolPermission.ASK
    )


@pytest.mark.asyncio
async def test_legacy_default_timeout_out_of_range_does_not_widen_lower_layer() -> None:
    """Out-of-range legacy default_timeout (>120, <=0, bool) must NOT clamp to 120 or widen tighter limits."""
    from vibe.app_server.web_tools import resolved_web_fetch_config
    from vibe.core.config.builder import ConfigBuilder
    from vibe.core.config.layers import DefaultConfigLayer, OverridesLayer

    for bad_legacy in (999, 0, -5, True, "fast"):
        # Same-trust merge (user-toml -> user-supplied): tighter user-toml timeout survives.
        builder_same = ConfigBuilder(VibeConfigSchema)
        builder_same.add_layers([
            DefaultConfigLayer(schema=VibeConfigSchema),
            OverridesLayer(
                data={"tools": {"web_fetch": {"timeout_seconds": 10}}}, name="user-toml"
            ),
            OverridesLayer(
                data={"tools": {"web_fetch": {"default_timeout": bad_legacy}}},
                name="user-supplied",
            ),
        ])
        cfg_same = await builder_same.build()
        assert (
            resolved_web_fetch_config(cfg_same.tools["web_fetch"]).timeout_seconds == 10
        )

        # Admin over user: out-of-range admin legacy default_timeout must not loosen user cap.
        wf_admin = await _merge_layers(
            admin_wf={"default_timeout": bad_legacy}, user_wf={"timeout_seconds": 10}
        )
        assert wf_admin.timeout_seconds == 10
