from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pydantic import SecretStr
import pytest
import respx

from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._session_backend_port import (
    SessionBackendError,
    SessionBackendResult,
)
from vibe.app_server._setup_oidc import OidcSelectTenantResponse, SetupOidcHandler
from vibe.app_server._turn_start_gate import TurnStartGate
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.models import AccountPlanKind
from vibe.app_server.protocol import (
    ClientInfo,
    ConfigMutationResponse,
    ConfigReloadParams,
    ProtocolErrorCode,
    RuntimeSnapshot,
)
from vibe.app_server.server import AppServer
from vibe.setup.auth._oidc_client import OidcClient
from vibe.setup.auth._oidc_config import OidcConfig
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcTenant as StoredOidcTenant,
    OidcTokens,
    oidc_session_generation,
)
from vibe.setup.auth._oidc_service import OidcService
from vibe.setup.auth._oidc_tenant import (
    OidcTenant,
    OidcTenantResolver,
    list_oidc_tenants,
    tenant_principal,
)
from vibe.setup.auth.whoami import WhoAmIResult, load_cached_whoami, store_cached_whoami

AUDIENCE = "https://api.mistral.ai"
ISSUER = "https://issuer.example"
CLIENT_ID = "vibe-cli"


class _MemoryOidcStore(OidcCredentialStore):
    def __init__(self, tokens: OidcTokens | None = None) -> None:
        self.tokens = tokens

    def _load(self) -> OidcTokens | None:
        return self.tokens

    def _reload(self) -> OidcTokens | None:
        return self.tokens

    def _save(self, tokens: OidcTokens) -> None:
        self.tokens = tokens

    def _clear(
        self,
        *,
        leftovers: bool = True,
        keep_sealed: bool = False,
        keep_keyring: bool = False,
        keep_overflow: bool = False,
        keep_file_primary: bool = False,
    ) -> None:
        del leftovers, keep_sealed, keep_keyring, keep_overflow, keep_file_primary
        self.tokens = None

    def peek_cached(self) -> OidcTokens | None:
        return self.tokens


def _make_tokens(*, org_id: str = "org-1", ws_id: str = "ws-1") -> OidcTokens:
    now = time.time()
    return OidcTokens(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        audience=AUDIENCE,
        subject="user-1",
        access_token=SecretStr("access-token"),
        refresh_token=SecretStr("refresh-token"),
        id_token=SecretStr("id-token"),
        expires_at=now + 3600,
        id_token_expires_at=now + 3600,
        tenant=StoredOidcTenant(
            selection="", organization_id=org_id, workspace_id=ws_id
        ),
        session_id="oidc-session-1",
    )


def _make_server(
    store: _MemoryOidcStore,
    *,
    root: object | None = None,
    invalidated: list[str | None] | None = None,
) -> AppServer:
    server = AppServer.__new__(AppServer)
    server._client_info = ClientInfo(name="vibe-rs", version="1.0.0", entrypoint="cli")
    server._environment = None
    server._credential_selection = None
    server._oidc_tenants = OidcTenantResolver()
    server._pre_clear_oidc_tenants = []
    server._config_changes = None
    server._invalidate_account = invalidated.append if invalidated is not None else None
    server._refresh_open_experiments = None
    server._open_sessions = None
    server._root = root  # type: ignore[assignment]

    config = OidcConfig.from_env(require_flag=False)
    service = OidcService(OidcClient(config), store, require_flag=False)
    service.on_credentials_changed = server._on_cli_oidc_credentials_changed
    handler = SetupOidcHandler(
        on_credentials_changed=server._on_cli_oidc_credentials_changed
    )
    handler._service = service
    server._setup_oidc = handler
    return server


@pytest.mark.asyncio
async def test_list_oidc_tenants_joins_org_and_workspace_names():
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{AUDIENCE}/v1/users/me/organizations").respond(
            json={"organizations": [{"id": "org-1", "name": "Acme Corp"}]}
        )
        mock.get(f"{AUDIENCE}/v1/users/me/workspaces").respond(
            json={
                "workspaces": [
                    {"id": "ws-1", "name": "Production", "organization_id": "org-1"},
                    {"id": "ws-2", "name": "Sandbox", "organization_id": "org-unknown"},
                ]
            }
        )
        tenants = await list_oidc_tenants(AUDIENCE, "id-token")

    assert [
        (t.organization_id, t.organization_name, t.workspace_id, t.workspace_name)
        for t in tenants
    ] == [
        ("org-1", "Acme Corp", "ws-1", "Production"),
        ("org-unknown", "org-unknown", "ws-2", "Sandbox"),
    ]


@pytest.mark.asyncio
async def test_setup_oidc_list_tenants_rpc_contract(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org-2")
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)

    store = _MemoryOidcStore(_make_tokens(org_id="org-1", ws_id="ws-1"))
    server = _make_server(store)

    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{AUDIENCE}/v1/users/me/organizations").respond(
            json={
                "organizations": [
                    {"id": "org-1", "name": "Acme"},
                    {"id": "org-2", "name": "Beta"},
                ]
            }
        )
        mock.get(f"{AUDIENCE}/v1/users/me/workspaces").respond(
            json={
                "workspaces": [
                    {"id": "ws-1", "name": "Dev", "organization_id": "org-1"},
                    {"id": "ws-2", "name": "Prod", "organization_id": "org-2"},
                ]
            }
        )
        response = await server._dispatch_setup_oidc("setup/oidc-list-tenants", {})

    assert response.model_dump() == {
        "tenants": [
            {
                "organizationId": "org-1",
                "organizationName": "Acme",
                "workspaceId": "ws-1",
                "workspaceName": "Dev",
            },
            {
                "organizationId": "org-2",
                "organizationName": "Beta",
                "workspaceId": "ws-2",
                "workspaceName": "Prod",
            },
        ],
        "current": {"organizationId": "org-1", "workspaceId": "ws-1"},
        "envOverride": {"organizationId": "org-2"},
    }


@pytest.mark.asyncio
async def test_setup_oidc_select_tenant_in_session_persists_invalidates_reloads_and_re_evaluates(
    monkeypatch,
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)

    tokens = _make_tokens(org_id="org-1", ws_id="ws-1")
    store = _MemoryOidcStore(tokens)

    old_principal = tenant_principal(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        audience=AUDIENCE,
        subject="user-1",
        tenant=OidcTenant("org-1", "ws-1"),
    )
    store_cached_whoami(
        old_principal,
        WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL"),
    )
    assert load_cached_whoami(old_principal) is not None

    invalidated: list[str | None] = []
    call_order: list[str] = []
    runtime = RuntimeSnapshot.model_construct()

    class _FakeRoot:
        @contextlib.asynccontextmanager
        async def tenant_switch_reservation(
            self, session_id: str
        ) -> AsyncIterator[None]:
            call_order.append(f"reserve-enter:{session_id}")
            try:
                yield
            finally:
                call_order.append(f"reserve-exit:{session_id}")

        def refresh_experiments_for_auth_change(self) -> None:
            call_order.append("experiments")

        async def reload_config(
            self, params: ConfigReloadParams
        ) -> SessionBackendResult[ConfigMutationResponse]:
            call_order.append(f"reload:{params.session_id}")
            return SessionBackendResult(
                response=ConfigMutationResponse.model_construct(runtime=runtime)
            )

    server = _make_server(store, root=_FakeRoot(), invalidated=invalidated)
    gen_before = oidc_session_generation()

    dispatched = await server._dispatch_request(
        "setup/oidc-select-tenant",
        {"organizationId": "org-2", "workspaceId": "ws-2", "sessionId": "sess-123"},
    )
    response = dispatched.response

    assert dispatched.runtime_updated is True
    assert isinstance(response, OidcSelectTenantResponse)
    assert response.organization_id == "org-2"
    assert response.workspace_id == "ws-2"
    assert response.runtime is runtime
    assert store.tokens is not None
    assert store.tokens.tenant == StoredOidcTenant(
        selection="", organization_id="org-2", workspace_id="ws-2"
    )
    assert oidc_session_generation() > gen_before
    assert old_principal in invalidated
    assert load_cached_whoami(old_principal) is None
    assert call_order[0] == "reserve-enter:sess-123"
    assert "reload:sess-123" in call_order
    assert "experiments" in call_order
    assert call_order[-1] == "reserve-exit:sess-123"
    assert call_order.index("reload:sess-123") < call_order.index(
        "reserve-exit:sess-123"
    )


@pytest.mark.asyncio
async def test_setup_oidc_select_tenant_rejects_mid_turn_without_persisting(
    monkeypatch,
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", AUDIENCE)

    store = _MemoryOidcStore(_make_tokens(org_id="org-1", ws_id="ws-1"))
    reload_mock = AsyncMock()

    class _BusyRoot:
        @contextlib.asynccontextmanager
        async def tenant_switch_reservation(
            self, session_id: str
        ) -> AsyncIterator[None]:
            del session_id
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT, "A turn is already running: turn-1"
            )
            yield  # pragma: no cover

        def refresh_experiments_for_auth_change(self) -> None:
            pytest.fail("experiments should not refresh when busy")

        reload_config = reload_mock

    server = _make_server(store, root=_BusyRoot())
    gen_before = oidc_session_generation()

    with pytest.raises(SessionBackendError, match="A turn is already running"):
        await server._dispatch_setup_oidc(
            "setup/oidc-select-tenant",
            {"organizationId": "org-2", "workspaceId": "ws-2", "sessionId": "sess-123"},
        )

    assert store.tokens is not None
    assert store.tokens.tenant == StoredOidcTenant(
        selection="", organization_id="org-1", workspace_id="ws-1"
    )
    assert oidc_session_generation() == gen_before
    reload_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "previous_tenant",
    [
        StoredOidcTenant(selection="", organization_id="org-1", workspace_id="ws-1"),
        None,
    ],
)
async def test_setup_oidc_select_tenant_rolls_back_persisted_tenant_on_reload_failure(
    monkeypatch, previous_tenant: StoredOidcTenant | None
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)

    tokens = _make_tokens(org_id="org-1", ws_id="ws-1").model_copy(
        update={"tenant": previous_tenant}
    )
    store = _MemoryOidcStore(tokens)
    invalidated: list[str | None] = []
    refresh_calls: list[str] = []
    failed_principal = tenant_principal(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        audience=AUDIENCE,
        subject="user-1",
        tenant=OidcTenant("org-2", "ws-2"),
    )
    store_cached_whoami(
        failed_principal, WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="PRO")
    )
    assert load_cached_whoami(failed_principal) is not None
    gen_before = oidc_session_generation()
    gen_after_persist: int | None = None
    reload_tenants: list[StoredOidcTenant | None] = []

    class _FailingReloadRoot:
        @contextlib.asynccontextmanager
        async def tenant_switch_reservation(
            self, session_id: str
        ) -> AsyncIterator[None]:
            del session_id
            yield

        def refresh_experiments_for_auth_change(self) -> None:
            refresh_calls.append("refreshed")

        async def reload_config(
            self, params: ConfigReloadParams
        ) -> SessionBackendResult[ConfigMutationResponse]:
            nonlocal gen_after_persist
            del params
            assert store.tokens is not None
            reload_tenants.append(store.tokens.tenant)
            if len(reload_tenants) == 1:
                gen_after_persist = oidc_session_generation()
                raise SessionBackendError(
                    ProtocolErrorCode.INTERNAL_ERROR, "bad config"
                )
            return SessionBackendResult(
                response=ConfigMutationResponse.model_construct(
                    runtime=RuntimeSnapshot.model_construct()
                )
            )

    server = _make_server(store, root=_FailingReloadRoot(), invalidated=invalidated)

    with pytest.raises(SessionBackendError, match="bad config"):
        await server._dispatch_setup_oidc(
            "setup/oidc-select-tenant",
            {"organizationId": "org-2", "workspaceId": "ws-2", "sessionId": "sess-123"},
        )

    assert store.tokens is not None
    assert store.tokens.tenant == previous_tenant
    assert reload_tenants == [
        StoredOidcTenant(selection="", organization_id="org-2", workspace_id="ws-2"),
        previous_tenant,
    ]
    assert failed_principal in invalidated
    assert load_cached_whoami(failed_principal) is None
    assert gen_after_persist is not None
    assert oidc_session_generation() > gen_after_persist > gen_before
    assert len(refresh_calls) >= 2


@pytest.mark.asyncio
async def test_setup_oidc_select_tenant_rollback_does_not_overwrite_newer_cross_process_tenant(
    monkeypatch,
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)

    store = _MemoryOidcStore(_make_tokens(org_id="org-1", ws_id="ws-1"))
    newer_tenant = StoredOidcTenant(
        selection="", organization_id="org-3", workspace_id="ws-3"
    )
    reload_calls = 0

    class _CrossProcessRaceRoot:
        @contextlib.asynccontextmanager
        async def tenant_switch_reservation(
            self, session_id: str
        ) -> AsyncIterator[None]:
            del session_id
            yield

        def refresh_experiments_for_auth_change(self) -> None:
            pass

        async def reload_config(
            self, params: ConfigReloadParams
        ) -> SessionBackendResult[ConfigMutationResponse]:
            nonlocal reload_calls
            del params
            reload_calls += 1
            # Another process writes org-3/ws-3 without bumping local generation.
            assert store.tokens is not None
            store.tokens = store.tokens.model_copy(update={"tenant": newer_tenant})
            raise SessionBackendError(ProtocolErrorCode.INTERNAL_ERROR, "bad config")

    server = _make_server(store, root=_CrossProcessRaceRoot())

    with pytest.raises(SessionBackendError, match="bad config"):
        await server._dispatch_setup_oidc(
            "setup/oidc-select-tenant",
            {"organizationId": "org-2", "workspaceId": "ws-2", "sessionId": "sess-123"},
        )

    assert store.tokens is not None
    assert store.tokens.tenant == newer_tenant
    assert reload_calls == 1


@pytest.mark.asyncio
async def test_setup_oidc_select_tenant_cancellation_during_reload_rolls_back_and_reloads(
    monkeypatch,
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)

    prior_tenant = StoredOidcTenant(
        selection="", organization_id="org-1", workspace_id="ws-1"
    )
    store = _MemoryOidcStore(_make_tokens(org_id="org-1", ws_id="ws-1"))
    reload_entered = asyncio.Event()
    reload_tenants: list[StoredOidcTenant | None] = []

    class _CancellableReloadRoot:
        @contextlib.asynccontextmanager
        async def tenant_switch_reservation(
            self, session_id: str
        ) -> AsyncIterator[None]:
            del session_id
            yield

        def refresh_experiments_for_auth_change(self) -> None:
            pass

        async def reload_config(
            self, params: ConfigReloadParams
        ) -> SessionBackendResult[ConfigMutationResponse]:
            del params
            assert store.tokens is not None
            reload_tenants.append(store.tokens.tenant)
            if len(reload_tenants) == 1:
                reload_entered.set()
                await asyncio.Future()
            return SessionBackendResult(
                response=ConfigMutationResponse.model_construct(
                    runtime=RuntimeSnapshot.model_construct()
                )
            )

    server = _make_server(store, root=_CancellableReloadRoot())
    task = asyncio.create_task(
        server._dispatch_setup_oidc(
            "setup/oidc-select-tenant",
            {"organizationId": "org-2", "workspaceId": "ws-2", "sessionId": "sess-123"},
        )
    )
    await asyncio.wait_for(reload_entered.wait(), timeout=5)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert store.tokens is not None
    assert store.tokens.tenant == prior_tenant
    assert reload_tenants == [
        StoredOidcTenant(selection="", organization_id="org-2", workspace_id="ws-2"),
        prior_tenant,
    ]


@pytest.mark.asyncio
async def test_setup_oidc_select_tenant_rolls_back_on_post_persist_dispatch_error(
    monkeypatch,
):
    from vibe.setup.auth import whoami as whoami_mod

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)

    prior_tenant = StoredOidcTenant(
        selection="", organization_id="org-1", workspace_id="ws-1"
    )
    store = _MemoryOidcStore(_make_tokens(org_id="org-1", ws_id="ws-1"))
    reload_mock = AsyncMock()
    clear_calls = 0

    def _flaky_clear_cached_whoami(principal: str) -> None:
        nonlocal clear_calls
        del principal
        clear_calls += 1
        if clear_calls == 1:
            raise OSError("disk busy")

    monkeypatch.setattr(whoami_mod, "clear_cached_whoami", _flaky_clear_cached_whoami)

    class _Root:
        @contextlib.asynccontextmanager
        async def tenant_switch_reservation(
            self, session_id: str
        ) -> AsyncIterator[None]:
            del session_id
            yield

        def refresh_experiments_for_auth_change(self) -> None:
            pass

        reload_config = reload_mock

    server = _make_server(store, root=_Root())

    with pytest.raises(RequestFailure):
        await server._dispatch_setup_oidc(
            "setup/oidc-select-tenant",
            {"organizationId": "org-2", "workspaceId": "ws-2", "sessionId": "sess-123"},
        )

    assert store.tokens is not None
    assert store.tokens.tenant == prior_tenant
    reload_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_unified_adapter_tenant_switch_reservation_holds_turn_starts():
    gate = TurnStartGate()
    events: list[str] = []
    entered = asyncio.Event()
    release = asyncio.Event()

    fake_adapter = SimpleNamespace(
        _turn_starts=gate,
        _require_session=lambda session_id: events.append(f"session:{session_id}"),
        _require_idle=lambda: events.append("idle"),
    )

    async def hold_switch() -> None:
        async with UnifiedHarnessBackendAdapter.tenant_switch_reservation(
            fake_adapter,  # type: ignore[arg-type]
            "sess-1",
        ):
            entered.set()
            await release.wait()
            events.append("switch-done")

    async def start_turn() -> None:
        await entered.wait()
        async with gate.admit():
            events.append("turn-admitted")

    t1 = asyncio.create_task(hold_switch())
    t2 = asyncio.create_task(start_turn())
    await entered.wait()
    await asyncio.sleep(0)
    assert "turn-admitted" not in events
    release.set()
    await asyncio.gather(t1, t2)
    assert events.index("switch-done") < events.index("turn-admitted")


@pytest.mark.asyncio
async def test_setup_oidc_select_tenant_rejects_session_id_without_attached_session(
    monkeypatch,
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", AUDIENCE)

    store = _MemoryOidcStore(_make_tokens(org_id="org-1", ws_id="ws-1"))
    server = _make_server(store, root=None)

    with pytest.raises(RequestFailure) as exc_info:
        await server._dispatch_setup_oidc(
            "setup/oidc-select-tenant",
            {"organizationId": "org-2", "workspaceId": "ws-2", "sessionId": "sess-123"},
        )

    assert exc_info.value.code == ProtocolErrorCode.CONFLICT
    assert store.tokens is not None
    assert store.tokens.tenant == StoredOidcTenant(
        selection="", organization_id="org-1", workspace_id="ws-1"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "match"),
    [
        (
            {
                "organizationId": "org-2",
                "workspaceId": "ws-2",
                "attemptId": "att-1",
                "sessionId": "sess-123",
            },
            "attemptId and sessionId cannot both be set",
        ),
        (
            {"organizationId": "", "workspaceId": "", "sessionId": "sess-123"},
            "organizationId and workspaceId are required",
        ),
        (
            {"organizationId": "", "workspaceId": "ws-2", "sessionId": "sess-123"},
            "both be set or both empty",
        ),
    ],
)
async def test_setup_oidc_select_tenant_rejects_invalid_session_params(
    monkeypatch, params: dict[str, str], match: str
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", AUDIENCE)

    store = _MemoryOidcStore(_make_tokens(org_id="org-1", ws_id="ws-1"))
    server = _make_server(store, root=None)

    with pytest.raises(RequestFailure, match=match):
        await server._dispatch_setup_oidc("setup/oidc-select-tenant", params)

    assert store.tokens is not None
    assert store.tokens.tenant == StoredOidcTenant(
        selection="", organization_id="org-1", workspace_id="ws-1"
    )


@pytest.mark.asyncio
async def test_unified_adapter_tenant_switch_reservation_rechecks_idle_after_acquiring_hold():
    gate = TurnStartGate()
    idle_calls = 0
    entered = False

    def _require_idle() -> None:
        nonlocal idle_calls
        idle_calls += 1
        if idle_calls == 2:
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT, "A turn is already running: turn-race"
            )

    fake_adapter = SimpleNamespace(
        _turn_starts=gate,
        _require_session=lambda _session_id: None,
        _require_idle=_require_idle,
    )

    with pytest.raises(SessionBackendError, match="A turn is already running"):
        async with UnifiedHarnessBackendAdapter.tenant_switch_reservation(
            fake_adapter,  # type: ignore[arg-type]
            "sess-1",
        ):
            entered = True

    assert idle_calls == 2
    assert entered is False
    # Hold must have been released on error so subsequent turns can admit.
    async with gate.admit():
        pass


@pytest.mark.asyncio
async def test_setup_oidc_select_tenant_in_session_rejects_when_oidc_flag_disabled(
    monkeypatch,
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)

    store = _MemoryOidcStore(_make_tokens(org_id="org-1", ws_id="ws-1"))
    server = _make_server(store, root=SimpleNamespace())

    with pytest.raises(RequestFailure, match="CLI OIDC authentication is disabled"):
        await server._dispatch_setup_oidc(
            "setup/oidc-select-tenant",
            {"organizationId": "org-2", "workspaceId": "ws-2", "sessionId": "sess-123"},
        )

    assert store.tokens is not None
    assert store.tokens.tenant == StoredOidcTenant(
        selection="", organization_id="org-1", workspace_id="ws-1"
    )


@pytest.mark.asyncio
async def test_setup_oidc_select_tenant_in_session_rejects_env_override(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org-1")
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)

    store = _MemoryOidcStore(_make_tokens(org_id="org-1", ws_id="ws-1"))
    server = _make_server(store, root=SimpleNamespace())

    with pytest.raises(RequestFailure) as exc_info:
        await server._dispatch_setup_oidc(
            "setup/oidc-select-tenant",
            {"organizationId": "org-2", "workspaceId": "ws-2", "sessionId": "sess-123"},
        )

    assert exc_info.value.code == ProtocolErrorCode.CONFLICT
    assert "VIBE_CLI_OIDC_ORGANIZATION_ID" in str(exc_info.value)
    assert store.tokens is not None
    assert store.tokens.tenant == StoredOidcTenant(
        selection="", organization_id="org-1", workspace_id="ws-1"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_mode", ["eval_none", "eval_error", "empty_features", "no_eval"]
)
async def test_tenant_switch_clears_old_org_attributes_when_growthbook_fails_or_empty(
    failure_mode: str, tmp_path, config_dir, monkeypatch, process_services
):
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from tests.app_server.test_unified_harness_experiments import (
        _behavior,
        _build_switchable_adapter,
        _enable_experiments,
        _launch_context,
        _make_credential_snapshot,
        _RecordingSession,
        _SwitchableCredentialProvider,
        _wait_for_refresh,
        behavior_eval_response,
    )
    from vibe.core.experiments.client import RemoteEvalClient
    from vibe.core.experiments.models import EvalResponse, ExperimentAttributes
    from vibe.core.identity import IdentityResult

    _enable_experiments(config_dir)
    org1_principal = "oidc:v1:user-1:org-1:ws-1"
    org2_principal = "oidc:v1:user-1:org-2:ws-2"
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="user_token",
            token="oidc-tok-1",
            principal=org1_principal,
            revision="rev-1",
        )
    )
    identities = {
        org1_principal: IdentityResult(id="user-1", organization=None, workspace=None),
        org2_principal: IdentityResult(id="user-1", organization=None, workspace=None),
    }
    whoamis = {
        org1_principal: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="PRO",
            organization_id="org-1",
            workspace_id="ws-1",
            customer_id="cust-1",
            organization_kind="C",
        ),
        org2_principal: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="PRO",
            organization_id="org-2",
            workspace_id="ws-2",
            customer_id="cust-2",
            organization_kind="C",
        ),
    }

    class _SwitchEvalClient(RemoteEvalClient):
        async def evaluate(
            self, attributes: ExperimentAttributes
        ) -> EvalResponse | None:
            if attributes.organizationId == "org-1":
                return behavior_eval_response("Org 1 variant.")
            if failure_mode == "eval_none":
                return None
            if failure_mode == "eval_error":
                raise RuntimeError("GrowthBook unavailable")
            return EvalResponse(features={})

        async def aclose(self) -> None:
            pass

    session = _RecordingSession()
    adapter, _unused_client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=lambda _attrs: EvalResponse(features={}),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    monkeypatch.setattr(
        process_services.experiments,
        "_client_factory",
        lambda _url: _SwitchEvalClient(),
    )

    try:
        await adapter.initialize_experiments(_launch_context())
        initial_attrs = adapter._context.experiment_manager.attributes()
        assert initial_attrs is not None
        assert initial_attrs.organizationId == "org-1"
        assert initial_attrs.workspaceId == "ws-1"
        assert _behavior(adapter) == "Org 1 variant."

        creds.snapshot = _make_credential_snapshot(
            kind="user_token",
            token="oidc-tok-2",
            principal=org2_principal,
            revision="rev-2",
        )
        if failure_mode == "no_eval":
            monkeypatch.setattr(
                adapter._context.config_orchestrator.config.experiments, "enable", False
            )

        adapter.refresh_experiments_for_auth_change()
        await _wait_for_refresh(adapter)

        attrs = adapter._context.experiment_manager.attributes()
        assert attrs is not None
        assert attrs.organizationId != "org-1"
        assert attrs.workspaceId != "ws-1"
        assert attrs.organizationId in {None, "org-2"}
        assert attrs.workspaceId in {None, "ws-2"}
        if failure_mode == "empty_features":
            assert attrs.organizationId == "org-2"
            assert attrs.workspaceId == "ws-2"
        assert _behavior(adapter) != "Org 1 variant."
    finally:
        await adapter.shutdown()


@pytest.mark.asyncio
async def test_tenant_switch_during_inflight_startup_eval_preserves_ready_telemetry_and_refreshes_new_org(
    tmp_path, config_dir, monkeypatch, process_services
):
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from tests.app_server.test_unified_harness_experiments import (
        _behavior,
        _build_switchable_adapter,
        _enable_experiments,
        _launch_context,
        _make_credential_snapshot,
        _RecordingSession,
        _SwitchableCredentialProvider,
        _wait_for_refresh,
        behavior_eval_response,
    )
    from vibe.core.experiments.client import RemoteEvalClient
    from vibe.core.experiments.models import EvalResponse, ExperimentAttributes
    from vibe.core.experiments.wait import experiments_fetch
    from vibe.core.identity import IdentityResult

    _enable_experiments(config_dir)
    org1_principal = "oidc:v1:user-1:org-1:ws-1"
    org2_principal = "oidc:v1:user-1:org-2:ws-2"
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="user_token",
            token="oidc-tok-1",
            principal=org1_principal,
            revision="rev-1",
        )
    )
    identities = {
        org1_principal: IdentityResult(id="user-1", organization=None, workspace=None),
        org2_principal: IdentityResult(id="user-1", organization=None, workspace=None),
    }
    whoamis = {
        org1_principal: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="PRO",
            organization_id="org-1",
            workspace_id="ws-1",
            customer_id="cust-1",
            organization_kind="C",
        ),
        org2_principal: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="PRO",
            organization_id="org-2",
            workspace_id="ws-2",
            customer_id="cust-2",
            organization_kind="C",
        ),
    }

    org1_started = asyncio.Event()
    release_org1 = asyncio.Event()

    class _GatedTenantEvalClient(RemoteEvalClient):
        async def evaluate(
            self, attributes: ExperimentAttributes
        ) -> EvalResponse | None:
            if attributes.organizationId == "org-1":
                org1_started.set()
                await release_org1.wait()
                return behavior_eval_response("Stale Org 1 variant.")
            return behavior_eval_response("Org 2 variant.")

        async def aclose(self) -> None:
            pass

    session = _RecordingSession()
    adapter, _unused_client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=lambda _attrs: EvalResponse(features={}),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    monkeypatch.setattr(
        process_services.experiments,
        "_client_factory",
        lambda _url: _GatedTenantEvalClient(),
    )

    lifecycle_events: list[str] = []

    async def startup_run() -> None:
        await adapter.initialize_experiments(_launch_context())
        lifecycle_events.extend(["new_session", "vibe.ready"])

    fetch = experiments_fetch(startup_run(), holds_start=True)
    adapter._experiments = fetch
    adapter._context.experiments_init_gate.track(fetch.task)

    try:
        await asyncio.wait_for(org1_started.wait(), timeout=5)

        # User runs /org while initial startup eval is still in flight.
        creds.snapshot = _make_credential_snapshot(
            kind="user_token",
            token="oidc-tok-2",
            principal=org2_principal,
            revision="rev-2",
        )
        adapter.refresh_experiments_for_auth_change()

        # Startup fetch must NOT be cancelled: after() must still run so
        # new_session/vibe.ready telemetry and ready state complete cleanly.
        assert not fetch.task.cancelled()

        release_org1.set()
        await asyncio.wait_for(fetch.wait(), timeout=5)
        assert not fetch.task.cancelled()
        assert lifecycle_events == ["new_session", "vibe.ready"]
        assert adapter._context.experiment_manager.principal() != org1_principal
        assert _behavior(adapter) != "Stale Org 1 variant."

        await _wait_for_refresh(adapter)
        assert adapter._context.experiment_manager.principal() == org2_principal
        refreshed = adapter._context.experiment_manager.attributes()
        assert refreshed is not None
        assert refreshed.organizationId == "org-2"
        assert refreshed.workspaceId == "ws-2"
        assert _behavior(adapter) == "Org 2 variant."
    finally:
        await adapter.shutdown()
