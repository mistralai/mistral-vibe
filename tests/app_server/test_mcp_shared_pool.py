"""End-to-end tests for process-shared MCPStdioPool and MCPAuthenticationService."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import textwrap

import pytest

from tests.stubs.process_services import fake_process_services
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess
from vibe.app_server._session_backend_port import (
    MCPAuthorizationRequired,
    MCPAuthorizationSnapshot,
)
from vibe.app_server.protocol import SessionOptions
from vibe.core.config import MCPHttp, MCPStaticAuth


def _write_pid_mcp_server(path: Path) -> Path:
    path.write_text(
        textwrap.dedent("""\
            import os
            from mcp.server.mcpserver import MCPServer

            server = MCPServer("pid-server")

            @server.tool()
            def get_pid() -> str:
                return f"{os.getpid()}:{os.environ.get('MCP_TAG', '')}:{os.getcwd()}"

            if __name__ == "__main__":
                server.run("stdio")
        """),
        encoding="utf-8",
    )
    return path


def _open_fd_count() -> int:
    for fd_dir in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(fd_dir):
            return len(os.listdir(fd_dir))
    return 0


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.mark.asyncio
async def test_process_services_shares_mcp_pool_and_authentication_across_channels() -> (
    None
):
    services = fake_process_services()
    try:
        proc_a = HarnessProcess(services=services)
        proc_b = HarnessProcess(services=services)

        assert proc_a.mcp_authentication is services.mcp_authentication
        assert proc_b.mcp_authentication is services.mcp_authentication
        assert (
            proc_a.services.mcp_stdio_pool.pool()
            is proc_b.services.mcp_stdio_pool.pool()
        )
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_shared_stdio_pool_reuses_real_subprocesses_and_cleans_up_fds(
    tmp_path: Path,
) -> None:
    from mistralai_vibe_local_harness.vibe._mcp_models import (
        MCPAuthorizationRef,
        ResolvedMCPServerConfig,
    )

    script = _write_pid_mcp_server(tmp_path / "pid_mcp.py")
    cwd_a = tmp_path / "cwd_a"
    cwd_b = tmp_path / "cwd_b"
    cwd_a.mkdir()
    cwd_b.mkdir()

    def make_server(name: str, *, cwd: Path, tag: str) -> ResolvedMCPServerConfig:
        return ResolvedMCPServerConfig(
            name=name,
            transport="stdio",
            command=sys.executable,
            args=(str(script),),
            cwd=cwd,
            env={"MCP_TAG": tag},
            authorization=MCPAuthorizationRef(
                server_name=name,
                server_fingerprint=f"fp:{name}",
                kind="none",
                descriptor_revision=f"rev:{name}",
            ),
        )

    services: ProcessServices = fake_process_services()
    baseline_fds = _open_fd_count()
    spawned_pids: set[int] = set()
    try:
        pool = services.mcp_stdio_pool.pool()
        # 2 channels (leases) on the same principal x 3 identical stdio MCP servers -> 3 subprocesses total.
        servers_3 = [make_server(f"srv-{i}", cwd=cwd_a, tag="v1") for i in range(3)]
        lease_1 = pool.lease(principal_scope="account-a")
        lease_2 = pool.lease(principal_scope="account-a")

        pids_ch1: list[int] = []
        pids_ch2: list[int] = []
        for srv in servers_3:
            r1 = await lease_1.call_tool(srv, name="get_pid", arguments={})
            r2 = await lease_2.call_tool(srv, name="get_pid", arguments={})
            text1 = str(r1.content[0]["text"])
            text2 = str(r2.content[0]["text"])
            pid1 = int(text1.split(":")[0])
            pid2 = int(text2.split(":")[0])
            pids_ch1.append(pid1)
            pids_ch2.append(pid2)
            spawned_pids.update((pid1, pid2))

        assert pids_ch1 == pids_ch2
        assert len(set(pids_ch1)) == 3

        # Different principal_scope -> distinct subprocess for identical server config.
        lease_other_principal = pool.lease(principal_scope="account-b")
        r_principal = await lease_other_principal.call_tool(
            make_server("srv-0", cwd=cwd_a, tag="v1"), name="get_pid", arguments={}
        )
        pid_principal = int(str(r_principal.content[0]["text"]).split(":")[0])
        spawned_pids.add(pid_principal)
        assert pid_principal not in set(pids_ch1)

        # Different cwd -> distinct subprocess.
        lease_cwd = pool.lease(principal_scope="account-a")
        r_cwd = await lease_cwd.call_tool(
            make_server("srv-0", cwd=cwd_b, tag="v1"), name="get_pid", arguments={}
        )
        pid_cwd = int(str(r_cwd.content[0]["text"]).split(":")[0])
        spawned_pids.add(pid_cwd)
        assert pid_cwd not in set(pids_ch1)

        # Different env -> distinct subprocess.
        lease_env = pool.lease(principal_scope="account-a")
        r_env = await lease_env.call_tool(
            make_server("srv-0", cwd=cwd_a, tag="v2"), name="get_pid", arguments={}
        )
        pid_env = int(str(r_env.content[0]["text"]).split(":")[0])
        spawned_pids.add(pid_env)
        assert pid_env not in set(pids_ch1)
        assert pid_env != pid_cwd

        await lease_1.aclose()
        await lease_2.aclose()
        await lease_other_principal.aclose()
        await lease_cwd.aclose()
        await lease_env.aclose()
    finally:
        await services.close()

    # All spawned MCP subprocesses must be gone, with no leaked FDs.
    for pid in spawned_pids:
        assert not _pid_alive(pid), f"Orphan MCP subprocess survived close: {pid}"
    post_close_fds = _open_fd_count()
    assert post_close_fds <= baseline_fds + 2


@pytest.mark.asyncio
async def test_two_channels_share_stdio_pool_and_isolate_mcp_auth_by_principal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("TEST_MCP_TOKEN", "secret-token")

    proc_a = HarnessProcess(services=process_services)
    proc_b = HarnessProcess(services=process_services)
    proc_a.bind_principal_scope(lambda: "account:org-a:ws-a:user-a")
    proc_b.bind_principal_scope(lambda: "account:org-b:ws-b:user-b")

    options = SessionOptions(cwd=str(tmp_path), trust_workspace=True)
    ctx_a = await proc_a.build_unified_session_context(options)
    ctx_b = await proc_b.build_unified_session_context(options)

    assert callable(ctx_a.mcp_stdio_pool)
    assert callable(ctx_b.mcp_stdio_pool)
    assert ctx_a.mcp_stdio_pool() is ctx_b.mcp_stdio_pool()
    assert ctx_a.mcp_stdio_pool() is process_services.mcp_stdio_pool.pool()
    assert ctx_a.mcp_authentication is process_services.mcp_authentication
    assert ctx_b.mcp_authentication is process_services.mcp_authentication
    assert ctx_a.mcp_principal_scope == "account:org-a:ws-a:user-a"
    assert ctx_b.mcp_principal_scope == "account:org-b:ws-b:user-b"

    # Verify _publish_mcp_catalog forwards principal_scope and shared stdio_pool to Host.
    from dataclasses import replace
    from typing import cast
    from unittest.mock import MagicMock

    from vibe.app_server._session_backend_services import SessionBackendServices
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
        _HarnessMCPAuthorizationProviderAdapter,
    )
    from vibe.app_server.mcp_catalog import ResolvedMCPCatalog

    empty_catalog = ResolvedMCPCatalog(revision="r0", servers=())
    adapter_a = proc_a.create_session_backend_host(
        cast(SessionBackendServices, MagicMock())
    )
    adapter_b = proc_b.create_session_backend_host(
        cast(SessionBackendServices, MagicMock())
    )
    assert isinstance(adapter_a, UnifiedHarnessBackendHostAdapter)
    assert isinstance(adapter_b, UnifiedHarnessBackendHostAdapter)
    spy_a = MagicMock(wraps=adapter_a._host.configure_mcp)
    spy_b = MagicMock(wraps=adapter_b._host.configure_mcp)
    monkeypatch.setattr(adapter_a._host, "configure_mcp", spy_a)
    monkeypatch.setattr(adapter_b._host, "configure_mcp", spy_b)
    ctx_a_wired = replace(
        ctx_a,
        mcp_authorization_adapter=_HarnessMCPAuthorizationProviderAdapter(
            ctx_a.mcp_authorization_provider, principal_scope=ctx_a.mcp_principal_scope
        ),
    )
    ctx_b_wired = replace(
        ctx_b,
        mcp_authorization_adapter=_HarnessMCPAuthorizationProviderAdapter(
            ctx_b.mcp_authorization_provider, principal_scope=ctx_b.mcp_principal_scope
        ),
    )
    adapter_a._publish_mcp_catalog(ctx_a_wired, empty_catalog)
    adapter_b._publish_mcp_catalog(ctx_b_wired, empty_catalog)
    assert spy_a.call_args.kwargs["principal_scope"] == "account:org-a:ws-a:user-a"
    assert spy_b.call_args.kwargs["principal_scope"] == "account:org-b:ws-b:user-b"
    assert (
        spy_a.call_args.kwargs["stdio_pool"]
        is spy_b.call_args.kwargs["stdio_pool"]
        is process_services.mcp_stdio_pool.pool()
    )
    await adapter_a.shutdown()
    await adapter_b.shutdown()

    server = MCPHttp(
        name="shared-name",
        transport="http",
        url="https://mcp.example.test",
        auth=MCPStaticAuth(api_key_env="TEST_MCP_TOKEN"),
    )
    await proc_a.mcp_authentication.bind_catalog(
        [server], owner=proc_a, principal_scope=ctx_a.mcp_principal_scope
    )
    await proc_b.mcp_authentication.bind_catalog(
        [server], owner=proc_b, principal_scope=ctx_b.mcp_principal_scope
    )
    ref_a = proc_a.mcp_authentication.reference_for(
        server, principal_scope=ctx_a.mcp_principal_scope
    )
    ref_b = proc_b.mcp_authentication.reference_for(
        server, principal_scope=ctx_b.mcp_principal_scope
    )

    snap_a = await proc_a.mcp_authentication.resolve(ref_a)
    snap_b = await proc_b.mcp_authentication.resolve(ref_b)
    assert isinstance(snap_a, MCPAuthorizationSnapshot)
    assert isinstance(snap_b, MCPAuthorizationSnapshot)

    rejected = await proc_a.mcp_authentication.reject(
        ref_a,
        observed_connection_revision=snap_a.connection_revision,
        reason="http_unauthorized",
    )
    assert isinstance(rejected, MCPAuthorizationRequired)
    assert isinstance(
        await proc_b.mcp_authentication.resolve(ref_b), MCPAuthorizationSnapshot
    )


@pytest.mark.asyncio
async def test_mcp_stdio_pool_service_after_close_never_spawns_new_pool() -> None:
    from mistralai_vibe_local_harness.vibe._mcp_models import (
        MCPAuthorizationRef,
        MCPTransportDisconnected,
        ResolvedMCPServerConfig,
    )
    from vibe.app_server._mcp_stdio_pool_service import MCPStdioPoolService

    service = MCPStdioPoolService()
    first_pool = service.pool()
    await service.close()

    # Calling pool() after close must not allocate a fresh live pool.
    after_close = service.pool()
    assert after_close is first_pool
    lease = after_close.lease()
    server = ResolvedMCPServerConfig(
        name="srv",
        transport="stdio",
        command="fake",
        authorization=MCPAuthorizationRef("srv", "fp", "none", "rev"),
    )
    with pytest.raises(MCPTransportDisconnected):
        await lease.call_tool(server, name="ping", arguments={})


@pytest.mark.asyncio
async def test_plugin_login_uses_logged_in_fingerprint_revision_across_workspaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from vibe.app_server import _mcp_auth
    from vibe.app_server._mcp_auth import MCPAuthenticationService
    from vibe.app_server.mcp_catalog import MCPCatalogService, _CatalogContext
    from vibe.app_server.protocol import MCPLoginParams

    service = MCPAuthenticationService()
    scope = "account:org-a:ws-a:user-a"
    ws1_plugin = MCPHttp(
        name="figma",
        transport="http",
        url="https://ws1-figma.example.test",
        auth=MCPStaticAuth(headers={"X-WS": "1"}),
    )
    ws2_plugin = MCPHttp(
        name="figma",
        transport="http",
        url="https://ws2-figma.example.test",
        auth=MCPStaticAuth(headers={"X-WS": "2"}),
    )

    class _FakePluginCatalog:
        def __init__(self, server: MCPHttp) -> None:
            self._server = server

        def entry(self, name: str) -> object | None:
            return object() if name == self._server.name else None

        async def refresh(self, _name: str) -> None:
            return None

        def sources(self) -> tuple[object, ...]:
            return ()

    ws1_catalog = _FakePluginCatalog(ws1_plugin)
    ws2_catalog = _FakePluginCatalog(ws2_plugin)
    await service.bind_plugin_catalog(
        [ws1_plugin], owner=ws1_catalog, principal_scope=scope
    )
    await service.bind_plugin_catalog(
        [ws2_plugin], owner=ws2_catalog, principal_scope=scope
    )

    monkeypatch.setattr(_mcp_auth, "perform_oauth_login", AsyncMock())
    seen_revisions: list[str] = []

    class _FakeControl:
        async def authorization_changed(
            self, *, name: str, descriptor_revision: str
        ) -> None:
            del name
            seen_revisions.append(descriptor_revision)
            return None

        async def read_mcp(self) -> object:
            return object()

    catalog_service = MCPCatalogService(service, principal_scope=scope)

    class _FakeOrchestrator:
        class config:
            enable_mcp = True
            mcp_servers: tuple[object, ...] = ()

    context = _CatalogContext(
        orchestrator=_FakeOrchestrator(),  # type: ignore[arg-type]
        control=_FakeControl(),  # type: ignore[arg-type]
        root=None,
        plugin_mcp=ws1_catalog,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        catalog_service, "_mutation_target", AsyncMock(return_value=context)
    )
    monkeypatch.setattr(catalog_service, "_project", lambda _ctx, _st: _st)
    monkeypatch.setattr(catalog_service, "_runtime", lambda _ctx, _st: None)

    await catalog_service._login(
        MCPLoginParams(session_id="s1", name="figma"),
        None,
        AsyncMock(),
        client_info=None,
    )

    fp1 = _mcp_auth._server_fingerprint(ws1_plugin)
    assert seen_revisions == [
        service.descriptor_revision(
            "figma", principal_scope=scope, server_fingerprint=fp1
        )
    ]


@pytest.mark.asyncio
async def test_sessionless_catalog_binds_are_isolated_per_channel() -> None:
    """Two channels sharing MCPAuthenticationService under the same principal_scope
    must not clobber each other's sessionless catalog slot or evict auth state.
    """
    import asyncio
    import gc

    from tests.conftest import build_test_vibe_config
    from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
    from vibe.app_server import _mcp_auth
    from vibe.app_server._mcp_auth import MCPAuthenticationService
    from vibe.app_server.mcp_catalog import MCPCatalogService

    auth = MCPAuthenticationService()
    scope = "account-shared"

    server_a = MCPHttp(
        name="shared_api",
        transport="http",
        url="https://mcp-a.example.com",
        auth=MCPStaticAuth(headers={"Authorization": "Bearer token-a"}),
    )
    server_b = MCPHttp(
        name="shared_api",
        transport="http",
        url="https://mcp-b.example.com",
        auth=MCPStaticAuth(headers={"Authorization": "Bearer token-b"}),
    )

    orch_a = FakeConfigOrchestrator(
        build_test_vibe_config(enable_mcp=True, mcp_servers=[server_a])
    )
    orch_b = FakeConfigOrchestrator(
        build_test_vibe_config(enable_mcp=True, mcp_servers=[server_b])
    )

    async def factory_a() -> FakeConfigOrchestrator:
        return orch_a

    async def factory_b() -> FakeConfigOrchestrator:
        return orch_b

    holder_a = [
        MCPCatalogService(
            auth, sessionless_catalog_factory=factory_a, principal_scope=scope
        )
    ]
    catalog_b = MCPCatalogService(
        auth, sessionless_catalog_factory=factory_b, principal_scope=scope
    )

    resolved_a = await holder_a[0].resolve_catalog(orch_a, owner=None)
    fp_a = _mcp_auth._server_fingerprint(server_a)
    state_key_a = (scope, "shared_api", fp_a)
    assert resolved_a.servers[0].name == "shared_api"
    auth_a = await auth.resolve(resolved_a.servers[0].authorization)
    assert isinstance(auth_a, MCPAuthorizationSnapshot)
    assert auth_a.headers == {"Authorization": "Bearer token-a"}
    assert state_key_a in auth._authorization_material

    resolved_b = await catalog_b.resolve_catalog(orch_b, owner=None)
    fp_b = _mcp_auth._server_fingerprint(server_b)
    state_key_b = (scope, "shared_api", fp_b)
    assert fp_a != fp_b
    assert resolved_b.servers[0].name == "shared_api"
    auth_b = await auth.resolve(resolved_b.servers[0].authorization)
    assert isinstance(auth_b, MCPAuthorizationSnapshot)
    assert auth_b.headers == {"Authorization": "Bearer token-b"}
    assert state_key_b in auth._authorization_material
    # Channel B's sessionless bind (even under the same server name) must NOT
    # evict or clobber Channel A's bound server or auth state.
    assert state_key_a in auth._authorization_material
    assert await auth.resolve(resolved_a.servers[0].authorization) == auth_a

    # Sessionless mutation targets must also stay isolated per channel, and
    # sessionless logout on Channel B (same server name, OAuth) must not touch
    # Channel A's server or auth state.
    owner_a_id = id((await holder_a[0]._mutation_target(None, None)).catalog_owner)
    owner_b_id = id((await catalog_b._mutation_target(None, None)).catalog_owner)
    assert owner_a_id != id(None)
    assert owner_b_id != id(None)
    assert owner_a_id != owner_b_id

    from vibe.app_server.protocol import MCPLogoutParams
    from vibe.core.config import MCPOAuth

    oauth_b = MCPHttp(
        name="shared_api",
        transport="http",
        url="https://mcp-b-oauth.example.com",
        auth=MCPOAuth(type="oauth", scopes=[]),
    )
    orch_b_oauth = FakeConfigOrchestrator(
        build_test_vibe_config(enable_mcp=True, mcp_servers=[oauth_b])
    )

    async def factory_b_oauth() -> FakeConfigOrchestrator:
        return orch_b_oauth

    catalog_b_oauth = MCPCatalogService(
        auth, sessionless_catalog_factory=factory_b_oauth, principal_scope=scope
    )
    await catalog_b_oauth._logout(MCPLogoutParams(name="shared_api"), None)
    assert state_key_a in auth._authorization_material
    assert await auth.resolve(resolved_a.servers[0].authorization) == auth_a

    # Dropping Channel A's catalog service must eventually GC-evict its unreferenced state.
    holder_a.clear()
    gc.collect()
    await asyncio.sleep(0)
    assert state_key_a not in auth._authorization_material
    assert state_key_b in auth._authorization_material
