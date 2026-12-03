from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any

import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.process_services import (
    FakeModelCatalogServer,
    FakeOrgConfigServer,
    fake_process_services,
    runnable_catalog,
)
from vibe.app_server import connector_catalog
from vibe.app_server._cached_layers import apply_cached_layers
from vibe.app_server._experiments_service import ExperimentsKey, ExperimentsService
from vibe.app_server._model_catalog_service import ModelCatalogKey
from vibe.app_server._org_config_service import OrgConfigKey
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_config_cache import SessionConfigKey
from vibe.app_server.connector_catalog import SharedConnectorCatalog
from vibe.app_server.models import AccountPlanKind
from vibe.core.config import build_default_orchestrator
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.experiments.cache import store_cached_eval_response
from vibe.core.experiments.client import RemoteEvalClient
from vibe.core.experiments.models import EvalResponse, ExperimentAttributes
from vibe.core.identity import IdentityResult
from vibe.core.identity_cache import IdentityCache
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider
from vibe.core.platform_auth._api_key import api_key_principal
from vibe.core.skills.registry._service import CatalogItem
from vibe.core.telemetry.types import LaunchContext
from vibe.setup.auth.whoami import (
    HttpAccountGateway,
    SharedAccountGateway,
    WhoAmIResult,
)


class _FakeEvalClient(RemoteEvalClient):
    def __init__(self, response: EvalResponse) -> None:
        super().__init__(url="https://growthbook.test/api/eval/key")
        self._response = response
        self.calls = 0
        self.release: asyncio.Event | None = None

    async def evaluate(self, attributes: ExperimentAttributes) -> EvalResponse | None:
        self.calls += 1
        if self.release is not None:
            await self.release.wait()
        return self._response


class _FakeAccountGateway:
    def __init__(self, answers: dict[str, WhoAmIResult | None]) -> None:
        self._answers = answers
        self.calls: list[str | None] = []
        self.release: asyncio.Event | None = None

    async def read(
        self, *, base_url: str, credentials: Any, timeout: float | None = None
    ) -> WhoAmIResult:
        from vibe.core.platform_auth import (
            PlatformCredentialSnapshot,
            PlatformCredentialTarget,
        )

        del timeout
        snapshot = await credentials.resolve(PlatformCredentialTarget(base_url))
        principal = (
            snapshot.principal
            if isinstance(snapshot, PlatformCredentialSnapshot)
            else None
        )
        self.calls.append(principal)
        if self.release is not None:
            await self.release.wait()
        answer = self._answers.get(principal or "")
        if answer is None:
            from vibe.setup.auth.whoami import AccountGatewayUnavailable

            raise AccountGatewayUnavailable("unavailable")
        return answer


def _launch() -> LaunchContext:
    return LaunchContext(
        agent_entrypoint="cli",
        agent_version="0",
        client_name="vibe-desktop",
        client_version="0",
    )


@pytest.mark.asyncio
async def test_invalidate_account_purges_all_caches_for_target_principal_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("account-a-key")
    cred_b = ApiKeyPlatformCredentialProvider.from_api_key("account-b-key")
    principal_a = api_key_principal("account-a-key")
    principal_b = api_key_principal("account-b-key")
    factory_a = lambda _env: cred_a
    factory_b = lambda _env: cred_b

    org_server = FakeOrgConfigServer(answers=['theme = "nord"\n'])
    catalog_server = FakeModelCatalogServer(answers=[runnable_catalog("m1")])
    eval_response = EvalResponse.model_validate({
        "features": {"vibe_cli_smart_approve": {"defaultValue": True}}
    })
    eval_client = _FakeEvalClient(eval_response)

    whoami_a = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="FREE",
        can_access_private_resources=False,
    )
    whoami_b = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="PRO",
        can_access_private_resources=True,
    )
    account_gw = _FakeAccountGateway({principal_a: whoami_a, principal_b: whoami_b})
    identity_calls: list[str | None] = []

    async def fake_fetch_identity(
        *, base_url: str, credentials: Any, **_: Any
    ) -> IdentityResult:
        from vibe.core.platform_auth import (
            PlatformCredentialSnapshot,
            PlatformCredentialTarget,
        )

        snapshot = await credentials.resolve(PlatformCredentialTarget(base_url))
        principal = (
            snapshot.principal
            if isinstance(snapshot, PlatformCredentialSnapshot)
            else None
        )
        identity_calls.append(principal)
        return IdentityResult(id=f"user-{principal}", organization=None, workspace=None)

    monkeypatch.setattr("vibe.core.identity_cache.fetch_identity", fake_fetch_identity)

    skill_calls: list[str | None] = []

    async def fake_list_skills(endpoint: Any) -> list[CatalogItem]:
        from vibe.core.platform_auth import (
            PlatformCredentialSnapshot,
            PlatformCredentialTarget,
        )

        snapshot = await endpoint.credentials.resolve(
            PlatformCredentialTarget(endpoint.api_base)
        )
        principal = (
            snapshot.principal
            if isinstance(snapshot, PlatformCredentialSnapshot)
            else None
        )
        skill_calls.append(principal)
        return [
            CatalogItem(
                name=f"skill-{principal}",
                skill_id=f"id-{principal}",
                description="d",
                latest_version=1,
                sharing_scope="workspace",
            )
        ]

    monkeypatch.setattr(
        "vibe.core.skills.registry._service._list_endpoint_catalog", fake_list_skills
    )

    connector_fetches: list[str | None] = []

    async def fake_bootstrap(_base: str, creds: Any, _builtins: Any) -> dict[str, Any]:
        connector_fetches.append(creds.cached_principal())
        return {"connectors": []}

    account_reads = SharedAccountGateway(account_gw)
    identity = IdentityCache()
    services = fake_process_services(
        org_server=org_server,
        model_catalog_server=catalog_server,
        connector_catalog=SharedConnectorCatalog(
            fetch_bootstrap=fake_bootstrap,
            identity=identity,
            account_reads=account_reads,
        ),
        experiments=ExperimentsService(
            client_factory=lambda _url: eval_client,
            identity=identity,
            account_reads=account_reads,
        ),
    )
    # Replace account_reads so it matches our fake gateway.
    object.__setattr__(services, "account_reads", account_reads)

    try:
        config = build_test_vibe_config(
            enable_telemetry=True, enable_model_catalog=True, enable_connectors=True
        )
        org_a = OrgConfigKey(principal_a, "https://vibe.test", cred_a)
        org_b = OrgConfigKey(principal_b, "https://vibe.test", cred_b)
        cat_a = ModelCatalogKey(principal_a, "https://api.mistral.ai/v1", cred_a)
        cat_b = ModelCatalogKey(principal_b, "https://api.mistral.ai/v1", cred_b)
        exp_a = await ExperimentsKey.of(config, _launch(), credentials=factory_a)
        exp_b = await ExperimentsKey.of(config, _launch(), credentials=factory_b)
        assert exp_a is not None and exp_b is not None
        conn_a = connector_catalog._resolve_provider(config, factory_a)
        conn_b = connector_catalog._resolve_provider(config, factory_b)
        assert conn_a is not None and conn_b is not None

        # Populate all 8 caches for both Account A and Account B.
        await services.org_config.ensure(org_a)
        await services.org_config.ensure(org_b)
        await services.model_catalog.ensure(cat_a)
        await services.model_catalog.ensure(cat_b)
        await services.experiments.evaluate(exp_a)
        await services.experiments.evaluate(exp_b)
        await services.connector_catalog.first(conn_a)
        await services.connector_catalog.first(conn_b)
        await services.account_reads.read(
            base_url="https://console.mistral.ai", credentials=cred_a
        )
        await services.account_reads.read(
            base_url="https://console.mistral.ai", credentials=cred_b
        )
        await services.identity.resolve(
            base_url="https://api.mistral.ai/v1", credentials=cred_a
        )
        await services.identity.resolve(
            base_url="https://api.mistral.ai/v1", credentials=cred_b
        )
        await services.skill_catalog.list(config, credentials=factory_a)
        await services.skill_catalog.list(config, credentials=factory_b)

        files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
        key_a = SessionConfigKey.of(
            tmp_path, {}, org_config=False, harness_files=files, credentials=factory_a
        )
        key_b = SessionConfigKey.of(
            tmp_path, {}, org_config=False, harness_files=files, credentials=factory_b
        )

        async def build_plain(credentials: Any) -> Any:
            from vibe.app_server._org_config_service import OrgConfigService
            from vibe.app_server._session_config_cache import BuiltSessionConfig

            orch = await build_default_orchestrator(harness_files=files)
            return BuiltSessionConfig(
                orch,
                orch.config,
                OrgConfigService.key_for_config(orch.config, credentials),
                None,
                None,
            )

        await services.session_configs.get(
            key_a, files, None, lambda: build_plain(factory_a), factory_a
        )
        await services.session_configs.get(
            key_b, files, None, lambda: build_plain(factory_b), factory_b
        )

        # Invalidate ONLY Account A.
        services.invalidate_account(principal_a)

        assert services.org_config._cache.cached(org_a) is None
        assert services.org_config._cache.cached(org_b) is not None
        assert services.model_catalog._cache.cached(cat_a) is None
        assert services.model_catalog._cache.cached(cat_b) is not None
        assert services.experiments._cache.cached(exp_a) is None
        assert services.experiments._cache.cached(exp_b) is not None
        assert services.connector_catalog.cached(conn_a) is None
        assert services.connector_catalog.cached(conn_b) is not None

        # Account B hits in-memory caches for account_reads, identity, skill_catalog, session_configs.
        prev_account_calls = len(account_gw.calls)
        prev_identity_calls = len(identity_calls)
        prev_skill_calls = len(skill_calls)

        await services.account_reads.read(
            base_url="https://console.mistral.ai", credentials=cred_b
        )
        await services.identity.resolve(
            base_url="https://api.mistral.ai/v1", credentials=cred_b
        )
        await services.skill_catalog.list(config, credentials=factory_b)
        assert len(account_gw.calls) == prev_account_calls
        assert len(identity_calls) == prev_identity_calls
        assert len(skill_calls) == prev_skill_calls

        # Account A misses in-memory caches and re-fetches.
        await services.account_reads.read(
            base_url="https://console.mistral.ai", credentials=cred_a
        )
        await services.identity.resolve(
            base_url="https://api.mistral.ai/v1", credentials=cred_a
        )
        await services.skill_catalog.list(config, credentials=factory_a)
        assert len(account_gw.calls) == prev_account_calls + 1
        assert len(identity_calls) == prev_identity_calls + 1
        assert len(skill_calls) == prev_skill_calls + 1

        # SessionConfigCache evicted A, kept B.
        rebuilds = 0

        async def counted_build(credentials: Any) -> Any:
            nonlocal rebuilds
            rebuilds += 1
            return await build_plain(credentials)

        await services.session_configs.get(
            key_b, files, None, lambda: counted_build(factory_b), factory_b
        )
        assert rebuilds == 0
        await services.session_configs.get(
            key_a, files, None, lambda: counted_build(factory_a), factory_a
        )
        assert rebuilds == 1
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_invalidate_account_drops_in_flight_remote_refresh() -> None:
    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("account-a-key")
    principal_a = api_key_principal("account-a-key")
    org_server = FakeOrgConfigServer(answers=['theme = "nord"\n'])
    org_server.release = asyncio.Event()
    services = fake_process_services(org_server=org_server)
    try:
        org_a = OrgConfigKey(principal_a, "https://vibe.test", cred_a)
        task = asyncio.create_task(services.org_config.ensure(org_a))
        for _ in range(100):
            if org_server.fetches > 0:
                break
            await asyncio.sleep(0.01)
        assert org_server.fetches == 1
        services.invalidate_account(principal_a)
        org_server.release.set()
        await task

        assert services.org_config._cache.cached(org_a) is None
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_no_module_level_whoami_cache_leaks_across_process_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not hasattr(connector_catalog, "_WHOAMI_CACHE")
    assert not hasattr(connector_catalog, "_WHOAMI_FAILED_AT")

    cred = ApiKeyPlatformCredentialProvider.from_api_key("isolated-key")
    principal = api_key_principal("isolated-key")
    config = build_test_vibe_config(enable_connectors=True)
    factory = lambda _env: cred

    failing_gw = _FakeAccountGateway({})
    succeeding_gw = _FakeAccountGateway({
        principal: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="FREE",
            can_access_private_resources=False,
        )
    })
    reads_a = SharedAccountGateway(failing_gw)
    reads_b = SharedAccountGateway(succeeding_gw)

    assert (
        await connector_catalog._private_connectors_hidden(
            config, account_reads=reads_a, credentials=factory
        )
        is False
    )
    # Failing in ProcessServices A must NOT put ProcessServices B on cooldown.
    assert (
        await connector_catalog._private_connectors_hidden(
            config, account_reads=reads_b, credentials=factory
        )
        is True
    )
    assert len(failing_gw.calls) == 1
    assert len(succeeding_gw.calls) == 1


@pytest.mark.asyncio
async def test_cached_experiment_variants_avoid_repeated_disk_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "exp-disk-key")
    config = build_test_vibe_config(enable_telemetry=True)
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_smart_approve": {"defaultValue": True}}
    })
    store_cached_eval_response(config, response)

    from vibe.app_server import _experiments_service as exp_svc_mod

    disk_reads = 0
    original_load = exp_svc_mod.load_all_cached_eval_records

    def counted_load() -> Any:
        nonlocal disk_reads
        disk_reads += 1
        return original_load()

    monkeypatch.setattr(exp_svc_mod, "load_all_cached_eval_records", counted_load)

    files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    for _ in range(5):
        orch = await build_default_orchestrator(
            {"enable_telemetry": True}, harness_files=files
        )
        await apply_cached_layers(
            orch, None, model_catalog=None, experiments=process_services.experiments
        )
        assert orch.config.smart_approve_available is True

    assert disk_reads == 1

    # Updating the file on disk invalidates the cached signature and reloads.
    updated = EvalResponse.model_validate({
        "features": {"vibe_cli_smart_approve": {"defaultValue": False}}
    })
    store_cached_eval_response(config, updated)
    orch = await build_default_orchestrator(
        {"enable_telemetry": True}, harness_files=files
    )
    await apply_cached_layers(
        orch, None, model_catalog=None, experiments=process_services.experiments
    )
    assert orch.config.smart_approve_available is False
    assert disk_reads == 2


@pytest.mark.asyncio
async def test_experiments_service_reuses_injected_identity_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "identity-reuse-key")
    identity_calls = 0

    async def fake_fetch_identity(
        *, base_url: str, credentials: Any, **_: Any
    ) -> IdentityResult:
        nonlocal identity_calls
        del base_url, credentials
        identity_calls += 1
        return IdentityResult(id="user-shared", organization=None, workspace=None)

    monkeypatch.setattr("vibe.core.identity_cache.fetch_identity", fake_fetch_identity)

    identity = IdentityCache()
    account_gw = _FakeAccountGateway({})
    account_reads = SharedAccountGateway(account_gw)
    eval_client = _FakeEvalClient(EvalResponse())
    service = ExperimentsService(
        client_factory=lambda _url: eval_client,
        identity=identity,
        account_reads=account_reads,
    )
    try:
        config = build_test_vibe_config(enable_telemetry=True)
        # Pre-warm ProcessServices.identity directly.
        cred = ApiKeyPlatformCredentialProvider.from_api_key("identity-reuse-key")
        factory = lambda _env: cred
        await identity.resolve(
            base_url=config.get_mistral_provider().api_base,  # type: ignore[union-attr]
            credentials=cred,
        )
        assert identity_calls == 1

        key = await ExperimentsKey.of(config, _launch(), credentials=factory)
        assert key is not None
        held = await service.evaluate(key)
        assert held.attributes is not None
        assert held.attributes.userId == "user-shared"
        # Reused the injected IdentityCache instead of constructing a fresh one.
        assert identity_calls == 1
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_invalidate_account_accepts_account_key_when_principal_is_none() -> None:
    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("acct-key-a")
    cred_b = ApiKeyPlatformCredentialProvider.from_api_key("acct-key-b")
    principal_a = api_key_principal("acct-key-a")
    principal_b = api_key_principal("acct-key-b")
    org_server = FakeOrgConfigServer(answers=['theme = "nord"\n'])
    services = fake_process_services(org_server=org_server)
    try:
        org_a = OrgConfigKey(principal_a, "https://vibe.test", cred_a)
        org_b = OrgConfigKey(principal_b, "https://vibe.test", cred_b)
        await services.org_config.ensure(org_a)
        await services.org_config.ensure(org_b)

        services.invalidate_account(None, account=org_a)

        assert services.org_config._cache.cached(org_a) is None
        assert services.org_config._cache.cached(org_b) is not None
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_platform_credentials_invalidated_purges_account_caches() -> None:
    from vibe.app_server._connection_protocol import (
        ClientCapabilities,
        ClientInfo,
        PlatformCredentialsCapability,
    )
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server.client import AppServerClient
    from vibe.app_server.transport import memory_transport_pair

    org_server = FakeOrgConfigServer(answers=['theme = "nord"\n'])
    services = fake_process_services(org_server=org_server)
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=services),
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    try:
        await client.initialize(
            ClientInfo(name="vibe-desktop", version="1.0.0", entrypoint="desktop"),
            ClientCapabilities(
                platform_credentials=PlatformCredentialsCapability(
                    version=1, kind="oidc_id_token"
                )
            ),
        )
        await client.notify("initialized")

        principal_a = api_key_principal("key-a")
        principal_b = api_key_principal("key-b")
        cred_a = ApiKeyPlatformCredentialProvider.from_api_key("key-a")
        cred_b = ApiKeyPlatformCredentialProvider.from_api_key("key-b")
        org_a = OrgConfigKey(principal_a, "https://vibe.test", cred_a)
        org_b = OrgConfigKey(principal_b, "https://vibe.test", cred_b)
        await services.org_config.ensure(org_a)
        await services.org_config.ensure(org_b)
        assert services.org_config._cache.cached(org_a) is not None
        assert services.org_config._cache.cached(org_b) is not None

        assert harness._server._platform_credentials is not None
        harness._server._platform_credentials._principal = principal_a

        await client.notify("platformCredentials/invalidated", {"reason": "logout"})
        for _ in range(50):
            if services.org_config._cache.cached(org_a) is None:
                break
            await asyncio.sleep(0.01)

        assert services.org_config._cache.cached(org_a) is None
        assert services.org_config._cache.cached(org_b) is not None
    finally:
        await client.close()
        await services.close()


@pytest.mark.asyncio
async def test_setup_oidc_clear_purges_account_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._connection_protocol import ClientInfo
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server.client import AppServerClient
    from vibe.app_server.transport import memory_transport_pair

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    org_server = FakeOrgConfigServer(answers=['theme = "nord"\n'])
    services = fake_process_services(org_server=org_server)
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=services),
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    try:
        await client.initialize(
            ClientInfo(name="vibe-cli", version="1.0.0", entrypoint="cli")
        )
        await client.notify("initialized")

        principal_a = api_key_principal("cli-key-a")
        principal_b = api_key_principal("other-key-b")
        cred_a = ApiKeyPlatformCredentialProvider.from_api_key("cli-key-a")
        cred_b = ApiKeyPlatformCredentialProvider.from_api_key("other-key-b")
        org_a = OrgConfigKey(principal_a, "https://vibe.test", cred_a)
        org_b = OrgConfigKey(principal_b, "https://vibe.test", cred_b)
        await services.org_config.ensure(org_a)
        await services.org_config.ensure(org_b)
        assert services.org_config._cache.cached(org_a) is not None
        assert services.org_config._cache.cached(org_b) is not None

        monkeypatch.setattr(
            harness._server,
            "_cli_oidc_principals_for_invalidation",
            lambda: {principal_a},
        )

        class _FakeOidcService:
            def __init__(self) -> None:
                self.on_credentials_changed: Any = None

            async def clear(self) -> None:
                if self.on_credentials_changed is not None:
                    self.on_credentials_changed()

            async def cancel(self) -> None:
                return None

        fake_service = _FakeOidcService()
        fake_service.on_credentials_changed = (
            harness._server._on_cli_oidc_credentials_changed
        )
        harness._server._setup_oidc._service = fake_service  # type: ignore[assignment]

        await client.request("setup/oidc-clear", {})

        assert services.org_config._cache.cached(org_a) is None
        assert services.org_config._cache.cached(org_b) is not None
    finally:
        await client.close()
        await services.close()


@pytest.mark.asyncio
async def test_setup_oidc_clear_with_unknown_principal_does_not_wipe_other_accounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._connection_protocol import ClientInfo
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server.client import AppServerClient
    from vibe.app_server.transport import memory_transport_pair

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    org_server = FakeOrgConfigServer(answers=['theme = "nord"\n'])
    services = fake_process_services(org_server=org_server)
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=services),
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    try:
        await client.initialize(
            ClientInfo(name="vibe-cli", version="1.0.0", entrypoint="cli")
        )
        await client.notify("initialized")

        principal_b = api_key_principal("other-key-b")
        cred_b = ApiKeyPlatformCredentialProvider.from_api_key("other-key-b")
        org_b = OrgConfigKey(principal_b, "https://vibe.test", cred_b)
        await services.org_config.ensure(org_b)
        assert services.org_config._cache.cached(org_b) is not None

        monkeypatch.setattr(
            harness._server, "_cli_oidc_principals_for_invalidation", set
        )

        class _FakeOidcService:
            def __init__(self) -> None:
                self.on_credentials_changed: Any = None

            async def clear(self) -> None:
                return None

            async def cancel(self) -> None:
                return None

        harness._server._setup_oidc._service = _FakeOidcService()  # type: ignore[assignment]

        await client.request("setup/oidc-clear", {})

        assert services.org_config._cache.cached(org_b) is not None
    finally:
        await client.close()
        await services.close()


@pytest.mark.asyncio
async def test_evicted_experiment_eval_not_resurrected_by_other_account_disk_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("exp-acct-a")
    cred_b = ApiKeyPlatformCredentialProvider.from_api_key("exp-acct-b")
    factory_a = lambda _env: cred_a
    factory_b = lambda _env: cred_b
    principal_a = api_key_principal("exp-acct-a")

    config = build_test_vibe_config(enable_telemetry=True)
    resp_a = EvalResponse.model_validate({
        "features": {"vibe_cli_smart_approve": {"defaultValue": True}}
    })
    resp_b = EvalResponse.model_validate({
        "features": {"vibe_cli_smart_approve": {"defaultValue": False}}
    })
    store_cached_eval_response(config, resp_a, credentials=factory_a)

    service = ExperimentsService(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
    )
    try:
        assert service.cached_eval_response(config, factory_a) == resp_a
        service.invalidate_principal(principal_a)
        assert service.cached_eval_response(config, factory_a) is None

        # Account B writes to the shared disk file, changing its file signature.
        store_cached_eval_response(config, resp_b, credentials=factory_b)
        assert service.cached_eval_response(config, factory_b) == resp_b
        # Account A's old disk record must NOT be resurrected.
        assert service.cached_eval_response(config, factory_a) is None

        # Full invalidation (None) must also not immediately resurrect old disk records.
        service.invalidate_principal(None)
        assert service.cached_eval_response(config, factory_b) is None
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_shared_account_gateway_resolve_cached_respects_ttl_and_per_key_concurrency() -> (
    None
):
    from vibe.setup.auth.whoami import _WHOAMI_CACHE_TTL_SECONDS

    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("ttl-key-a")
    cred_b = ApiKeyPlatformCredentialProvider.from_api_key("ttl-key-b")
    principal_a = api_key_principal("ttl-key-a")

    block_a = asyncio.Event()
    entered_a = asyncio.Event()
    now = [10_000.0]
    plan_a = ["FREE"]

    class _ConcurrentGateway:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def read(
            self, *, base_url: str, credentials: Any, timeout: float | None = None
        ) -> WhoAmIResult:
            from vibe.core.platform_auth import (
                PlatformCredentialSnapshot,
                PlatformCredentialTarget,
            )

            del timeout
            snap = await credentials.resolve(PlatformCredentialTarget(base_url))
            assert isinstance(snap, PlatformCredentialSnapshot)
            principal = snap.principal or ""
            self.calls.append(principal)
            if principal == principal_a and not block_a.is_set():
                entered_a.set()
                await block_a.wait()
            return WhoAmIResult(
                plan_type=AccountPlanKind.API,
                plan_name=plan_a[0] if principal == principal_a else "PRO",
                can_access_private_resources=True,
            )

    gw = _ConcurrentGateway()
    reads = SharedAccountGateway(gw, clock=lambda: now[0])

    # Account A blocks on network; Account B must NOT be serialized behind A.
    task_a = asyncio.create_task(
        reads.resolve_cached(base_url="https://console.mistral.ai", credentials=cred_a)
    )
    await entered_a.wait()
    res_b = await asyncio.wait_for(
        reads.resolve_cached(base_url="https://console.mistral.ai", credentials=cred_b),
        timeout=1.0,
    )
    assert res_b is not None and res_b.plan_name == "PRO"

    block_a.set()
    res_a = await task_a
    assert res_a is not None and res_a.plan_name == "FREE"

    # After TTL expires (and disk cache cleared/stale), upgraded plan is picked up.
    from vibe.setup.auth.whoami import clear_cached_whoami

    clear_cached_whoami(principal_a)
    plan_a[0] = "PRO"
    now[0] += _WHOAMI_CACHE_TTL_SECONDS + 1
    refreshed_a = await reads.resolve_cached(
        base_url="https://console.mistral.ai", credentials=cred_a
    )
    assert refreshed_a is not None and refreshed_a.plan_name == "PRO"


@pytest.mark.asyncio
async def test_remote_cache_close_cancels_invalidated_in_flight_task() -> None:
    from vibe.core.utils.remote_cache import RefreshPolicy, RemoteCache

    cancelled = asyncio.Event()
    entered = asyncio.Event()

    async def slow_fetch(_key: str) -> str:
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "never"

    class _NullStore:
        def load(self, _key: str) -> None:
            return None

        def save(self, _key: str, _entry: Any) -> None:
            pass

    cache = RemoteCache(
        "test",
        RefreshPolicy(
            refresh_after_s=60,
            max_age_s=600,
            retry_after_s=10,
            max_retry_after_s=60,
            fetch_timeout_s=30,
        ),
        slow_fetch,
        store=_NullStore(),  # type: ignore[arg-type]
    )
    cache.check("acct-a")
    await entered.wait()
    cache.invalidate(lambda k: k == "acct-a")
    await cache.close()

    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_shared_account_gateway_invalidate_ignores_pre_invalidation_disk_whoami() -> (
    None
):
    from vibe.setup.auth.whoami import store_cached_whoami

    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("disk-whoami-key-a")
    principal_a = api_key_principal("disk-whoami-key-a")
    stale = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="FREE",
        can_access_private_resources=False,
    )
    fresh = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="PRO",
        can_access_private_resources=True,
    )
    store_cached_whoami(principal_a, stale)

    gw = _FakeAccountGateway({principal_a: fresh})
    reads = SharedAccountGateway(gw)

    before = await reads.resolve_cached(
        base_url="https://console.mistral.ai", credentials=cred_a
    )
    assert before == stale
    assert gw.calls == []

    reads.invalidate_principal(principal_a)
    after = await reads.resolve_cached(
        base_url="https://console.mistral.ai", credentials=cred_a
    )
    assert after == fresh
    assert gw.calls == [principal_a]


@pytest.mark.asyncio
async def test_cli_oidc_account_switch_invalidates_prior_principal_after_store_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import SecretStr

    from vibe.app_server._connection_protocol import ClientInfo
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server.client import AppServerClient
    from vibe.app_server.transport import memory_transport_pair
    from vibe.core.platform_auth import PlatformCredentialTarget
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_credentials import (
        OidcTenant as StoredOidcTenant,
        OidcTokens,
        bump_oidc_slot_generation,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenant, tenant_principal

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    tokens_a = OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="vibe-cli",
        audience="https://api.mistral.ai",
        subject="sub-a",
        access_token=SecretStr("access-a"),
        id_token=SecretStr("id-a"),
        refresh_token=SecretStr("refresh-a"),
        expires_at=time.time() + 3600,
        session_id="sess-a",
        tenant=StoredOidcTenant(
            selection="", organization_id="org-a", workspace_id="ws-a"
        ),
    )
    tokens_b = OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="vibe-cli",
        audience="https://api.mistral.ai",
        subject="sub-b",
        access_token=SecretStr("access-b"),
        id_token=SecretStr("id-b"),
        refresh_token=SecretStr("refresh-b"),
        expires_at=time.time() + 3600,
        session_id="sess-b",
        tenant=None,
    )
    stored: list[OidcTokens | None] = [tokens_a]

    from vibe.setup.auth import _cli_oidc_platform_credentials as cli_oidc_mod

    monkeypatch.setattr(cli_oidc_mod, "_stored_tokens", lambda: stored[0])
    monkeypatch.setattr(
        cli_oidc_mod,
        "_fresh_id_token",
        lambda: stored[0].id_token.get_secret_value() if stored[0] else "",
    )

    principal_a = tenant_principal(
        issuer=tokens_a.issuer,
        client_id=tokens_a.client_id,
        audience=tokens_a.audience,
        subject="sub-a",
        tenant=OidcTenant(organization_id="org-a", workspace_id="ws-a"),
    )
    principal_other = api_key_principal("unrelated-account")

    org_server = FakeOrgConfigServer(answers=['theme = "nord"\n'])
    services = fake_process_services(org_server=org_server)
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=services),
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    try:
        await client.initialize(
            ClientInfo(name="vibe-cli", version="1.0.0", entrypoint="cli")
        )
        await client.notify("initialized")

        provider = harness._server.platform_credentials("MISTRAL_API_KEY")
        snap = await provider.resolve(
            PlatformCredentialTarget(base_url="https://api.mistral.ai")
        )
        assert getattr(snap, "principal", None) == principal_a

        from tests.stubs.fake_platform_credentials import FakePlatformCredentials

        org_a = OrgConfigKey(
            principal_a,
            "https://vibe.test",
            FakePlatformCredentials(principal=principal_a),
        )
        org_other = OrgConfigKey(
            principal_other,
            "https://vibe.test",
            ApiKeyPlatformCredentialProvider.from_api_key("unrelated-account"),
        )
        await services.org_config.ensure(org_a)
        await services.org_config.ensure(org_other)
        assert services.org_config._cache.cached(org_a) is not None
        assert services.org_config._cache.cached(org_other) is not None

        # Simulate OidcService.store.save(tokens_b) overwriting tokens (tenant=None)
        # and bumping session generation BEFORE _notify_credentials_changed().
        stored[0] = tokens_b
        bump_oidc_slot_generation()
        harness._server._on_cli_oidc_credentials_changed()

        assert services.org_config._cache.cached(org_a) is None
        assert services.org_config._cache.cached(org_other) is not None
    finally:
        await client.close()
        await services.close()


@pytest.mark.asyncio
async def test_setup_oidc_clear_on_api_key_bound_cli_connection_invalidates_stored_oidc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import SecretStr

    from vibe.app_server._connection_protocol import ClientInfo
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server.client import AppServerClient
    from vibe.app_server.transport import memory_transport_pair
    from vibe.setup.auth._oidc_credentials import (
        OidcTenant as StoredOidcTenant,
        OidcTokens,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenant, tenant_principal

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "api-key-mode-key")

    tokens_a = OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="vibe-cli",
        audience="https://api.mistral.ai",
        subject="sub-cleared",
        access_token=SecretStr("access-a"),
        id_token=SecretStr("id-a"),
        refresh_token=SecretStr("refresh-a"),
        expires_at=time.time() + 3600,
        session_id="sess-a",
        tenant=StoredOidcTenant(
            selection="", organization_id="org-cleared", workspace_id="ws-cleared"
        ),
    )
    stored: list[OidcTokens | None] = [tokens_a]

    from vibe.setup.auth import _cli_oidc_platform_credentials as cli_oidc_mod

    monkeypatch.setattr(cli_oidc_mod, "_stored_tokens", lambda: stored[0])

    principal_a = tenant_principal(
        issuer=tokens_a.issuer,
        client_id=tokens_a.client_id,
        audience=tokens_a.audience,
        subject="sub-cleared",
        tenant=OidcTenant(organization_id="org-cleared", workspace_id="ws-cleared"),
    )
    principal_other = api_key_principal("other-user")

    org_server = FakeOrgConfigServer(answers=['theme = "nord"\n'])
    services = fake_process_services(org_server=org_server)
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=services),
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    try:
        await client.initialize(
            ClientInfo(name="vibe-cli", version="1.0.0", entrypoint="cli")
        )
        await client.notify("initialized")
        assert harness._server._credential_selection is not None
        assert not harness._server._credential_selection.uses_cli_oidc()

        from tests.stubs.fake_platform_credentials import FakePlatformCredentials

        org_a = OrgConfigKey(
            principal_a,
            "https://vibe.test",
            FakePlatformCredentials(principal=principal_a),
        )
        org_other = OrgConfigKey(
            principal_other,
            "https://vibe.test",
            ApiKeyPlatformCredentialProvider.from_api_key("other-user"),
        )
        await services.org_config.ensure(org_a)
        await services.org_config.ensure(org_other)
        assert services.org_config._cache.cached(org_a) is not None
        assert services.org_config._cache.cached(org_other) is not None

        class _FakeOidcService:
            def __init__(self) -> None:
                self.on_credentials_changed: Any = None

            async def clear(self) -> None:
                stored[0] = None
                if self.on_credentials_changed is not None:
                    self.on_credentials_changed()

            async def cancel(self) -> None:
                return None

        fake_service = _FakeOidcService()
        fake_service.on_credentials_changed = (
            harness._server._on_cli_oidc_credentials_changed
        )
        harness._server._setup_oidc._service = fake_service  # type: ignore[assignment]

        await client.request("setup/oidc-clear", {})

        assert services.org_config._cache.cached(org_a) is None
        assert services.org_config._cache.cached(org_other) is not None
    finally:
        await client.close()
        await services.close()


@pytest.mark.asyncio
async def test_oidc_service_account_switch_captures_replaced_principal_before_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import SecretStr

    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import (
        OidcTenant as StoredOidcTenant,
        OidcTokens,
    )
    from vibe.setup.auth._oidc_service import OidcClient, OidcService
    from vibe.setup.auth._oidc_tenant import (
        OidcTenant,
        OidcTenantResolver,
        tenant_principal,
    )

    tokens_a = OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="vibe-cli",
        audience="https://api.mistral.ai",
        subject="sub-prev",
        access_token=SecretStr("access-a"),
        id_token=SecretStr("id-a"),
        refresh_token=SecretStr("refresh-a"),
        expires_at=time.time() + 3600,
        session_id="sess-a",
        tenant=StoredOidcTenant(
            selection="", organization_id="org-prev", workspace_id="ws-prev"
        ),
    )
    expected = tenant_principal(
        issuer=tokens_a.issuer,
        client_id=tokens_a.client_id,
        audience=tokens_a.audience,
        subject="sub-prev",
        tenant=OidcTenant(organization_id="org-prev", workspace_id="ws-prev"),
    )

    class _FakeStore:
        def __init__(self) -> None:
            self.tokens: OidcTokens | None = tokens_a

        async def load(self) -> OidcTokens | None:
            return self.tokens

    config = OidcConfig.from_env(require_flag=False)
    service = OidcService(
        OidcClient(config),
        _FakeStore(),  # type: ignore[arg-type]
        require_flag=False,
    )
    tenants = OidcTenantResolver()
    seen: list[set[str]] = []
    service.on_credentials_changed = lambda: seen.append(
        service.replaced_principals(tenants)
    )

    previous = await service._load_stored_for_invalidation()
    service._notify_replaced_credentials((previous,) if previous is not None else ())

    assert seen == [{expected}]
    assert service.replaced_principals(tenants) == set()


@pytest.mark.asyncio
async def test_shared_account_gateway_invalidation_across_post_read_principal_await_skips_disk_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.setup.auth import whoami as whoami_mod

    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("race-whoami-key-a")
    principal_a = api_key_principal("race-whoami-key-a")
    stale = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="STALE",
        can_access_private_resources=False,
    )
    gw = _FakeAccountGateway({principal_a: stale})
    reads = SharedAccountGateway(gw)

    real_cp = whoami_mod.credential_principal
    calls = 0

    async def racing_credential_principal(
        credentials: Any, base_url: str
    ) -> str | None:
        nonlocal calls
        calls += 1
        result = await real_cp(credentials, base_url)
        if calls == 2:
            # Invalidation lands while awaiting the second credential_principal check
            # right before store_cached_whoami.
            reads.invalidate_principal(principal_a)
        return result

    monkeypatch.setattr(whoami_mod, "credential_principal", racing_credential_principal)

    out = await reads.resolve_cached(
        base_url="https://console.mistral.ai", credentials=cred_a
    )
    assert out is None
    assert whoami_mod.load_cached_whoami_record(principal_a) is None


@pytest.mark.asyncio
async def test_shared_account_gateway_same_second_relogin_keeps_fresh_disk_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.core.utils import keyed_json_cache
    from vibe.setup.auth.whoami import store_cached_whoami

    wall = [10_000.2]
    monkeypatch.setattr(keyed_json_cache.time, "time", lambda: wall[0])

    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("same-sec-whoami-a")
    principal_a = api_key_principal("same-sec-whoami-a")
    stale = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="STALE",
        can_access_private_resources=False,
    )
    fresh = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="FRESH",
        can_access_private_resources=True,
    )
    store_cached_whoami(principal_a, stale)

    gw = _FakeAccountGateway({principal_a: fresh})
    reads = SharedAccountGateway(gw, wall_clock=lambda: wall[0])
    reads.invalidate_principal(principal_a)

    # Same integer second: user signs back in and fetches fresh whoami.
    wall[0] = 10_000.5
    got = await reads.resolve_cached(
        base_url="https://console.mistral.ai", credentials=cred_a
    )
    assert got == fresh
    assert gw.calls == [principal_a]

    # Evict in-RAM cache and re-read in the same integer second: must reuse fresh disk entry.
    reads._whoami_reads.invalidate(lambda _: True)
    wall[0] = 10_000.7
    reloaded = await reads.resolve_cached(
        base_url="https://console.mistral.ai", credentials=cred_a
    )
    assert reloaded == fresh
    assert gw.calls == [principal_a]


@pytest.mark.asyncio
async def test_shared_account_gateway_disk_hydration_preserves_remaining_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.core.utils import keyed_json_cache
    from vibe.setup.auth.whoami import _WHOAMI_CACHE_TTL_SECONDS, store_cached_whoami

    mono = [1_000.0]
    wall = [50_000.0]
    monkeypatch.setattr(keyed_json_cache.time, "time", lambda: wall[0])

    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("ttl-whoami-a")
    principal_a = api_key_principal("ttl-whoami-a")
    aged = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="AGED",
        can_access_private_resources=False,
    )
    refreshed = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="REFRESHED",
        can_access_private_resources=True,
    )
    # Stored with only 60 seconds left before TTL expiry.
    store_cached_whoami(principal_a, aged)
    wall[0] += _WHOAMI_CACHE_TTL_SECONDS - 60

    gw = _FakeAccountGateway({principal_a: refreshed})
    reads = SharedAccountGateway(gw, clock=lambda: mono[0], wall_clock=lambda: wall[0])

    first = await reads.resolve_cached(
        base_url="https://console.mistral.ai", credentials=cred_a
    )
    assert first == aged
    assert gw.calls == []

    # Advance 120s (> remaining 60s, << 6h full TTL): must expire and re-fetch.
    mono[0] += 120.0
    wall[0] += 120.0
    second = await reads.resolve_cached(
        base_url="https://console.mistral.ai", credentials=cred_a
    )
    assert second == refreshed
    assert gw.calls == [principal_a]


@pytest.mark.asyncio
async def test_experiments_service_same_second_relogin_clears_eviction_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._experiments_service import ExperimentsKey
    from vibe.core.telemetry.types import LaunchContext
    from vibe.core.utils import keyed_json_cache

    wall = [20_000.2]
    monkeypatch.setattr(keyed_json_cache.time, "time", lambda: wall[0])

    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("exp-same-sec-a")
    factory_a = lambda _env: cred_a
    principal_a = api_key_principal("exp-same-sec-a")
    config = build_test_vibe_config(enable_telemetry=True)
    resp_stale = EvalResponse.model_validate({
        "features": {"vibe_cli_smart_approve": {"defaultValue": False}}
    })
    resp_fresh = EvalResponse.model_validate({
        "features": {"vibe_cli_smart_approve": {"defaultValue": True}}
    })
    store_cached_eval_response(config, resp_stale, credentials=factory_a)

    service = ExperimentsService(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
        clock=lambda: wall[0],
    )
    try:
        assert service.cached_eval_response(config, factory_a) == resp_stale
        service.invalidate_principal(principal_a)
        assert service.cached_eval_response(config, factory_a) is None

        # Same integer second: user signs back in, fresh eval runs and saves to disk.
        from vibe.app_server import _experiments_service as exp_mod
        from vibe.core.experiments.models import ExperimentAttributes
        from vibe.core.telemetry.types import ExperimentSurface

        async def fake_initialize_experiments(**kwargs: Any) -> tuple[None, None]:
            manager = kwargs["manager"]
            manager._response = resp_fresh
            manager._attributes = ExperimentAttributes(
                userId="u-same-sec",
                entrypoint="cli",
                harness=ExperimentSurface.UNIFIED,
                agent_version="1.0.0",
                client_name="vibe-cli",
                client_version="1.0.0",
                os="darwin",
            )
            store_cached_eval_response(config, resp_fresh, credentials=factory_a)
            return None, None

        monkeypatch.setattr(
            exp_mod, "initialize_experiments", fake_initialize_experiments
        )
        wall[0] = 20_000.6
        exp_key = await ExperimentsKey.of(
            config,
            launch_context=LaunchContext(
                agent_entrypoint="cli",
                agent_version="1.0.0",
                client_name="vibe-cli",
                client_version="1.0.0",
            ),
            experiment_system_prompt_id=None,
            credentials=factory_a,
        )
        assert exp_key is not None
        await service.evaluate(exp_key)
        # Drop in-RAM HeldEval so cached_eval_response must fall back to disk in same second.
        service._cache._states.clear()
        assert service.cached_eval_response(config, factory_a) == resp_fresh
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_shared_account_gateway_principal_switch_mid_fetch_never_caches_mismatched_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.setup.auth import whoami as whoami_mod

    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("switch-mid-a")
    principal_a = api_key_principal("switch-mid-a")
    principal_b = api_key_principal("switch-mid-b")
    wrong_account_result = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="ACCOUNT_B_PLAN",
        can_access_private_resources=True,
    )
    gw = _FakeAccountGateway({principal_a: wrong_account_result})
    reads = SharedAccountGateway(gw)

    real_cp = whoami_mod.credential_principal
    calls = 0

    async def switching_cp(credentials: Any, base_url: str) -> str | None:
        nonlocal calls
        calls += 1
        if calls == 2:
            return principal_b
        return await real_cp(credentials, base_url)

    monkeypatch.setattr(whoami_mod, "credential_principal", switching_cp)

    first = await reads.resolve_cached(
        base_url="https://console.mistral.ai", credentials=cred_a, retry_after_s=60.0
    )
    assert first is None
    assert len(reads._whoami_reads) == 0
    assert reads._whoami_failed_at == {}
    assert whoami_mod.load_cached_whoami_record(principal_a) is None


@pytest.mark.asyncio
async def test_experiments_service_invalidate_rejects_pre_invalidation_held_eval_on_disk() -> (
    None
):
    from vibe.app_server._experiments_service import DiskHeldEvalStore, HeldEval
    from vibe.core.utils.remote_cache import Cached

    wall = [30_000.5]
    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("held-disk-evict-a")
    factory_a = lambda _env: cred_a
    principal_a = api_key_principal("held-disk-evict-a")
    config = build_test_vibe_config(enable_telemetry=True)
    resp_old = EvalResponse.model_validate({
        "features": {"vibe_cli_smart_approve": {"defaultValue": True}}
    })
    exp_key = await ExperimentsKey.of(
        config,
        launch_context=LaunchContext(
            agent_entrypoint="cli",
            agent_version="1.0.0",
            client_name="vibe-cli",
            client_version="1.0.0",
        ),
        experiment_system_prompt_id=None,
        credentials=factory_a,
    )
    assert exp_key is not None
    store = DiskHeldEvalStore()
    store.save(exp_key, Cached(HeldEval(resp_old, None, None), stored_at=30_000.0))

    service = ExperimentsService(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
        store=store,
        clock=lambda: wall[0],
    )
    try:
        service.invalidate_principal(principal_a)
        assert await service.load(exp_key) is None
        assert service.cached_eval_response(config, factory_a) is None
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_experiments_service_refreshing_one_key_does_not_resurrect_sibling_key_or_eval_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._experiments_service import DiskHeldEvalStore, HeldEval
    from vibe.core.experiments.cache import store_cached_eval_response
    from vibe.core.experiments.models import EvalResponse, ExperimentAttributes
    from vibe.core.utils import keyed_json_cache
    from vibe.core.utils.remote_cache import Cached

    base_t = float(int(time.time()))
    wall = [base_t]
    monkeypatch.setattr(keyed_json_cache.time, "time", lambda: wall[0])
    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("multi-key-evict-a")
    factory_a = lambda _env: cred_a
    principal_a = api_key_principal("multi-key-evict-a")
    config = build_test_vibe_config(enable_telemetry=True)
    resp_old = EvalResponse.model_validate({
        "features": {"vibe_cli_smart_approve": {"defaultValue": True}}
    })
    resp_new = EvalResponse.model_validate({
        "features": {"vibe_cli_smart_approve": {"defaultValue": False}}
    })
    key_a = await ExperimentsKey.of(
        config,
        launch_context=LaunchContext(
            agent_entrypoint="cli",
            agent_version="1.0.0",
            client_name="client-a",
            client_version="1.0.0",
        ),
        experiment_system_prompt_id=None,
        credentials=factory_a,
    )
    key_b = await ExperimentsKey.of(
        config,
        launch_context=LaunchContext(
            agent_entrypoint="cli",
            agent_version="1.0.0",
            client_name="client-b",
            client_version="1.0.0",
        ),
        experiment_system_prompt_id=None,
        credentials=factory_a,
    )
    assert key_a is not None and key_b is not None

    store = DiskHeldEvalStore()
    store.save(key_a, Cached(HeldEval(resp_old, None, None), stored_at=base_t))
    store.save(key_b, Cached(HeldEval(resp_old, None, None), stored_at=base_t))
    store_cached_eval_response(config, resp_old, credentials=factory_a)

    service = ExperimentsService(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
        store=store,
        clock=lambda: wall[0],
    )
    try:
        service.invalidate_principal(principal_a)

        # Another process writes a fresh held eval for key_a only (cold load path).
        wall[0] = base_t + 5.0
        store.save(
            key_a, Cached(HeldEval(resp_new, None, None), stored_at=base_t + 5.0)
        )
        assert await service.load(key_a) is not None
        # key_b's pre-invalidation entry must still be rejected.
        assert await service.load(key_b) is None
        # EXPERIMENT_EVAL_CACHE_FILE was not rewritten, so evicting key_a from memory must not
        # resurrect the stale pre-invalidation EXPERIMENT_EVAL_CACHE_FILE entry.
        service._cache._states.clear()
        assert service.cached_eval_response(config, factory_a) is None

        # Same-tick fresh network fetch of key_a (stored_at == cutoff) must clear EXPERIMENT_EVAL_CACHE_FILE
        # cutoff and allow key_a, while still keeping key_b's stale held entry rejected.
        from vibe.app_server import _experiments_service as exp_mod
        from vibe.core.telemetry.types import ExperimentSurface

        async def fake_initialize_experiments(**kwargs: Any) -> tuple[None, None]:
            manager = kwargs["manager"]
            manager._response = resp_new
            manager._attributes = ExperimentAttributes(
                userId="u-same-tick",
                entrypoint="cli",
                harness=ExperimentSurface.UNIFIED,
                agent_version="1.0.0",
                client_name="client-a",
                client_version="1.0.0",
                os="darwin",
            )
            store_cached_eval_response(config, resp_new, credentials=factory_a)
            return None, None

        monkeypatch.setattr(
            exp_mod, "initialize_experiments", fake_initialize_experiments
        )
        wall[0] = base_t + 10.0
        service.invalidate_principal(principal_a)
        store.save(key_b, Cached(HeldEval(resp_old, None, None), stored_at=wall[0]))
        fetched = await service.evaluate(key_a)
        assert fetched.response == resp_new
        assert await service.load(key_b) is None
        service._cache._states.clear()
        assert service.cached_eval_response(config, factory_a) == resp_new
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_setup_oidc_clear_invalidates_principal_whose_tenant_lives_only_in_oidc_tenants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import SecretStr

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")

    from vibe.app_server._connection_protocol import ClientInfo
    from vibe.app_server._setup_oidc import SetupOidcHandler
    from vibe.app_server.server import AppServer
    from vibe.setup.auth._cli_oidc_platform_credentials import _user
    from vibe.setup.auth._oidc_credentials import OidcTokens
    from vibe.setup.auth._oidc_service import OidcClient, OidcConfig, OidcService
    from vibe.setup.auth._oidc_tenant import (
        OidcTenant,
        OidcTenantResolver,
        TenantSelection,
        tenant_principal,
    )

    tokens = OidcTokens(
        access_token=SecretStr("at-tenant-cache-only"),
        id_token=SecretStr("id-tenant-cache-only"),
        refresh_token=None,
        expires_at=9_999_999_999,
        issuer="https://auth.mistral.ai",
        client_id="vibe-cli",
        audience="https://api.mistral.ai",
        subject="sub-tenant-cache-only",
        tenant=None,
    )
    tenant = OidcTenant(organization_id="org-mem", workspace_id="ws-mem")
    expected = tenant_principal(
        issuer=tokens.issuer,
        client_id=tokens.client_id,
        audience=tokens.audience,
        subject=tokens.subject,
        tenant=tenant,
    )

    tenants = OidcTenantResolver()
    tenants._cache[(tokens.audience, _user(tokens), TenantSelection.from_env())] = (
        tenant
    )

    class _FakeStore:
        async def take_all(self) -> list[OidcTokens]:
            return [tokens]

    invalidated: list[str | None] = []
    server = AppServer.__new__(AppServer)
    server._client_info = ClientInfo(
        name="le-chat-desktop", version="1.0.0", entrypoint="desktop"
    )
    server._credential_selection = None
    server._oidc_tenants = tenants
    server._pre_clear_oidc_tenants = []
    server._invalidate_account = lambda p: invalidated.append(p)

    config = OidcConfig.from_env(require_flag=False)
    service = OidcService(
        OidcClient(config),
        _FakeStore(),  # type: ignore[arg-type]
        require_flag=False,
    )
    service.on_credentials_changed = server._on_cli_oidc_credentials_changed
    coordinator = SetupOidcHandler(
        on_credentials_changed=server._on_cli_oidc_credentials_changed
    )
    coordinator._service = service
    server._setup_oidc = coordinator

    await server._dispatch_setup_oidc("setup/oidc-clear", {})
    assert expected in invalidated


@pytest.mark.asyncio
async def test_cli_oidc_account_switch_invalidates_both_replaced_and_new_principals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import SecretStr

    from vibe.app_server._credential_selection import (
        AuthMechanism,
        ConnectionCredentialSelection,
    )
    from vibe.app_server._setup_oidc import SetupOidcHandler
    from vibe.app_server.protocol import ClientInfo
    from vibe.app_server.server import AppServer
    from vibe.setup.auth import _cli_oidc_platform_credentials as cli_oidc_mod
    from vibe.setup.auth._oidc_credentials import (
        OidcTenant as StoredOidcTenant,
        OidcTokens,
    )
    from vibe.setup.auth._oidc_service import OidcClient, OidcConfig, OidcService
    from vibe.setup.auth._oidc_tenant import (
        OidcTenant,
        OidcTenantResolver,
        tenant_principal,
    )

    tokens_a = OidcTokens(
        access_token=SecretStr("at-a"),
        id_token=SecretStr("id-a"),
        refresh_token=SecretStr("rt-a"),
        expires_at=9_999_999_999,
        issuer="https://auth.mistral.ai",
        client_id="vibe-cli",
        audience="https://api.mistral.ai",
        subject="sub-switch-a",
        tenant=StoredOidcTenant(
            selection="", organization_id="org-a", workspace_id="ws-a"
        ),
    )
    tokens_b = OidcTokens(
        access_token=SecretStr("at-b"),
        id_token=SecretStr("id-b"),
        refresh_token=SecretStr("rt-b"),
        expires_at=9_999_999_999,
        issuer="https://auth.mistral.ai",
        client_id="vibe-cli",
        audience="https://api.mistral.ai",
        subject="sub-switch-b",
        tenant=StoredOidcTenant(
            selection="", organization_id="org-b", workspace_id="ws-b"
        ),
    )
    principal_a = tenant_principal(
        issuer=tokens_a.issuer,
        client_id=tokens_a.client_id,
        audience=tokens_a.audience,
        subject=tokens_a.subject,
        tenant=OidcTenant(organization_id="org-a", workspace_id="ws-a"),
    )
    principal_b = tenant_principal(
        issuer=tokens_b.issuer,
        client_id=tokens_b.client_id,
        audience=tokens_b.audience,
        subject=tokens_b.subject,
        tenant=OidcTenant(organization_id="org-b", workspace_id="ws-b"),
    )

    stored_box: list[OidcTokens | None] = [tokens_a]

    class _FakeCliStore:
        def load_sync(self) -> OidcTokens | None:
            return stored_box[0]

        def load_sync_with_generation(self) -> tuple[OidcTokens | None, int]:
            return stored_box[0], 0

        async def load(self) -> OidcTokens | None:
            return stored_box[0]

        async def save(self, tokens: OidcTokens, **kwargs: Any) -> None:
            del kwargs
            stored_box[0] = tokens

    monkeypatch.setattr(cli_oidc_mod, "_stored_tokens", lambda: stored_box[0])
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_service.require_oidc_enabled", lambda: None
    )

    async def noop_persist() -> None:
        return None

    monkeypatch.setattr(
        "vibe.setup.auth._oidc_service._persist_oidc_mechanism_on_complete",
        noop_persist,
    )

    tenants = OidcTenantResolver()
    selection = ConnectionCredentialSelection(
        client=ClientInfo(name="vibe-cli", version="1.0.0", entrypoint="cli"),
        connection=None,
        tenants=tenants,
        cli_mechanism=AuthMechanism.OIDC,
    )
    provider = selection("MISTRAL_API_KEY")
    assert isinstance(provider, cli_oidc_mod.CliOidcPlatformCredentialProvider)
    assert provider.cached_principal() == principal_a

    invalidated: list[str | None] = []
    server = AppServer.__new__(AppServer)
    server._client_info = ClientInfo(name="vibe-cli", version="1.0.0", entrypoint="cli")
    server._credential_selection = selection
    server._oidc_tenants = tenants
    server._pre_clear_oidc_tenants = []
    server._invalidate_account = lambda p: invalidated.append(p)

    config = OidcConfig.from_env(require_flag=False)
    service = OidcService(
        OidcClient(config),
        _FakeCliStore(),  # type: ignore[arg-type]
        require_flag=False,
    )
    service.on_credentials_changed = server._on_cli_oidc_credentials_changed
    coordinator = SetupOidcHandler(
        on_credentials_changed=server._on_cli_oidc_credentials_changed
    )
    coordinator._service = service
    server._setup_oidc = coordinator

    await service._save_and_notify_credentials(tokens_b)
    assert principal_a in invalidated
    assert principal_b in invalidated


@pytest.mark.asyncio
async def test_setup_oidc_clear_snapshot_does_not_leak_across_overlapping_rpc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import SecretStr

    from vibe.app_server._connection_protocol import ClientInfo
    from vibe.app_server._setup_oidc import SetupOidcHandler
    from vibe.app_server.server import AppServer
    from vibe.setup.auth._cli_oidc_platform_credentials import _user
    from vibe.setup.auth._oidc_credentials import OidcTokens
    from vibe.setup.auth._oidc_service import OidcClient, OidcConfig, OidcService
    from vibe.setup.auth._oidc_tenant import (
        OidcTenant,
        OidcTenantResolver,
        TenantSelection,
    )

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")

    tokens = OidcTokens(
        access_token=SecretStr("at-overlap"),
        id_token=SecretStr("id-overlap"),
        refresh_token=None,
        expires_at=9_999_999_999,
        issuer="https://auth.mistral.ai",
        client_id="vibe-cli",
        audience="https://other-audience.mistral.ai",
        subject="sub-overlap",
        tenant=None,
    )
    tenant = OidcTenant(organization_id="org-overlap", workspace_id="ws-overlap")
    tenants = OidcTenantResolver()
    tenants._cache[(tokens.audience, _user(tokens), TenantSelection.from_env())] = (
        tenant
    )

    clear_entered = asyncio.Event()
    release_clear = asyncio.Event()
    release_probe = asyncio.Event()

    class _FakeStore:
        async def take_all(self) -> list[OidcTokens]:
            clear_entered.set()
            await release_clear.wait()
            return [tokens]

    invalidated: list[str | None] = []
    server = AppServer.__new__(AppServer)
    server._client_info = ClientInfo(
        name="le-chat-desktop", version="1.0.0", entrypoint="desktop"
    )
    server._credential_selection = None
    server._oidc_tenants = tenants
    server._pre_clear_oidc_tenants = []
    server._invalidate_account = lambda p: invalidated.append(p)

    config = OidcConfig.from_env(require_flag=False)
    service = OidcService(
        OidcClient(config),
        _FakeStore(),  # type: ignore[arg-type]
        require_flag=False,
    )

    async def slow_cancel(attempt_id: str | None = None) -> None:
        if attempt_id is not None:
            await release_probe.wait()

    monkeypatch.setattr(service, "cancel", slow_cancel)
    service.on_credentials_changed = server._on_cli_oidc_credentials_changed
    coordinator = SetupOidcHandler(
        on_credentials_changed=server._on_cli_oidc_credentials_changed
    )
    coordinator._service = service
    server._setup_oidc = coordinator

    clear_task = asyncio.create_task(
        server._dispatch_setup_oidc("setup/oidc-clear", {})
    )
    await clear_entered.wait()
    probe_task = asyncio.create_task(
        server._dispatch_setup_oidc("setup/oidc-cancel", {"attemptId": "other"})
    )
    await asyncio.sleep(0)
    release_clear.set()
    await clear_task
    release_probe.set()
    await probe_task

    assert server._pre_clear_oidc_tenants == []
    assert len(invalidated) == 1


@pytest.mark.asyncio
async def test_experiments_service_mid_fetch_account_switch_does_not_lift_eviction_cutoffs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server import _experiments_service as exp_mod
    from vibe.app_server._experiments_service import (
        DiskHeldEvalStore,
        ExperimentsEvalFailedError,
        HeldEval,
    )
    from vibe.core.experiments.cache import store_cached_eval_response
    from vibe.core.experiments.models import EvalResponse, ExperimentAttributes
    from vibe.core.telemetry.types import ExperimentSurface
    from vibe.core.utils import keyed_json_cache
    from vibe.core.utils.remote_cache import Cached

    base_t = float(int(time.time()))
    wall = [base_t]
    monkeypatch.setattr(keyed_json_cache.time, "time", lambda: wall[0])

    monkeypatch.setenv("MISTRAL_API_KEY", "mid-switch-a")
    principal_a = api_key_principal("mid-switch-a")
    config = build_test_vibe_config(enable_telemetry=True)
    resp_old = EvalResponse.model_validate({
        "features": {"vibe_cli_smart_approve": {"defaultValue": True}}
    })
    exp_key = await ExperimentsKey.of(
        config,
        launch_context=LaunchContext(
            agent_entrypoint="cli",
            agent_version="1.0.0",
            client_name="vibe-cli",
            client_version="1.0.0",
        ),
        experiment_system_prompt_id=None,
    )
    assert exp_key is not None

    store = DiskHeldEvalStore()
    store.save(exp_key, Cached(HeldEval(resp_old, None, None), stored_at=base_t))
    store_cached_eval_response(config, resp_old)

    is_current = [True]
    monkeypatch.setattr(
        exp_mod, "credential_cache_key_is_current", lambda *_args: is_current[0]
    )

    async def switching_initialize_experiments(**kwargs: Any) -> tuple[None, None]:
        manager = kwargs["manager"]
        # Account switches mid-fetch without invalidate_principal being called again.
        is_current[0] = False
        manager._response = resp_old
        manager._attributes = ExperimentAttributes(
            userId="u-mid-switch",
            entrypoint="cli",
            harness=ExperimentSurface.UNIFIED,
            agent_version="1.0.0",
            client_name="vibe-cli",
            client_version="1.0.0",
            os="darwin",
        )
        return None, None

    monkeypatch.setattr(
        exp_mod, "initialize_experiments", switching_initialize_experiments
    )

    service = ExperimentsService(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
        store=store,
        clock=lambda: wall[0],
    )
    try:
        service.invalidate_principal(principal_a)
        with pytest.raises(ExperimentsEvalFailedError):
            await service.evaluate(exp_key)
        # Switch back to A: pre-invalidation disk entries must remain rejected!
        is_current[0] = True
        assert await service.load(exp_key) is None
        assert service.cached_eval_response(config) is None
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_remote_cache_invalidation_during_disk_save_does_not_rehydrate_stale_entry() -> (
    None
):
    import threading

    from vibe.core.utils.remote_cache import Cached, RefreshPolicy, RemoteCache

    now = [1_000.0]
    save_entered = threading.Event()
    release_save = threading.Event()
    disk: dict[str, Cached[str]] = {}
    calls = 0

    class _BlockingStore:
        def load(self, key: str) -> Cached[str] | None:
            return disk.get(key)

        def save(self, key: str, entry: Cached[str]) -> None:
            if not save_entered.is_set():
                save_entered.set()
                release_save.wait(timeout=5.0)
            disk[key] = entry

    async def fetch(key: str) -> str:
        nonlocal calls
        del key
        calls += 1
        return f"val-{calls}"

    cache = RemoteCache(
        "test",
        RefreshPolicy(
            refresh_after_s=60.0,
            max_age_s=600.0,
            retry_after_s=10.0,
            max_retry_after_s=60.0,
            fetch_timeout_s=5.0,
        ),
        fetch,
        store=_BlockingStore(),
        clock=lambda: now[0],
    )
    try:
        first_task = asyncio.create_task(cache.first("acct-a", timeout_s=5.0))
        while not save_entered.is_set():
            await asyncio.sleep(0.01)
        cache.invalidate(lambda k: k == "acct-a")
        release_save.set()
        await first_task

        # Even though the racing save completed on disk, load() must not re-hydrate it.
        assert await cache.load("acct-a") is None

        # A post-invalidation refresh at the same clock tick adopts cleanly.
        refreshed = await cache.refresh("acct-a")
        assert refreshed.value == "val-2"
        assert (await cache.load("acct-a")) == refreshed
    finally:
        release_save.set()
        await cache.close()


@pytest.mark.asyncio
async def test_shared_account_gateway_invalidation_during_credential_scope_does_not_refill_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.setup.auth import whoami as whoami_mod

    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("scope-race-a")
    principal_a = api_key_principal("scope-race-a")
    stale_result = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="STALE_PLAN",
        can_access_private_resources=False,
    )
    fresh_result = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="FRESH_PLAN",
        can_access_private_resources=True,
    )
    answers = [stale_result, fresh_result]

    class _SeqGateway:
        async def read(
            self, *, base_url: str, credentials: Any, timeout: float | None = None
        ) -> WhoAmIResult:
            del base_url, credentials, timeout
            return answers.pop(0)

    reads = SharedAccountGateway(_SeqGateway())  # type: ignore[arg-type]
    real_scope = whoami_mod.credential_scope
    scope_entered = asyncio.Event()
    release_scope = asyncio.Event()
    first_scope = True

    async def blocking_scope(credentials: Any, base_url: str) -> Any:
        nonlocal first_scope
        scope = await real_scope(credentials, base_url)
        if first_scope:
            first_scope = False
            scope_entered.set()
            await release_scope.wait()
        return scope

    monkeypatch.setattr(whoami_mod, "credential_scope", blocking_scope)

    read_task = asyncio.create_task(
        reads.read(base_url="https://console.mistral.ai", credentials=cred_a)
    )
    await scope_entered.wait()
    reads.invalidate_principal(principal_a)
    release_scope.set()
    await read_task

    assert len(reads._reads) == 0
    resolved = await reads.resolve_cached(
        base_url="https://console.mistral.ai", credentials=cred_a
    )
    assert resolved == fresh_result


@pytest.mark.asyncio
async def test_identity_cache_invalidation_during_credential_scope_does_not_stick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.core import identity_cache as identity_cache_mod
    from vibe.core.identity import IdentityResult

    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("id-scope-race-a")
    principal_a = api_key_principal("id-scope-race-a")
    stale_id = IdentityResult(id="user-stale")
    fresh_id = IdentityResult(id="user-fresh")
    answers = [stale_id, fresh_id]

    async def fake_fetch_identity(**kwargs: Any) -> IdentityResult | None:
        del kwargs
        return answers.pop(0)

    real_scope = identity_cache_mod.credential_scope
    scope_entered = asyncio.Event()
    release_scope = asyncio.Event()
    first_scope = True

    async def blocking_scope(credentials: Any, base_url: str) -> Any:
        nonlocal first_scope
        scope = await real_scope(credentials, base_url)
        if first_scope:
            first_scope = False
            scope_entered.set()
            await release_scope.wait()
        return scope

    monkeypatch.setattr(identity_cache_mod, "fetch_identity", fake_fetch_identity)
    monkeypatch.setattr(identity_cache_mod, "credential_scope", blocking_scope)

    cache = IdentityCache()
    task = asyncio.create_task(
        cache.resolve(base_url="https://api.mistral.ai/v1", credentials=cred_a)
    )
    await scope_entered.wait()
    cache.invalidate_principal(principal_a)
    release_scope.set()
    await task

    assert len(cache._identities) == 0
    resolved = await cache.resolve(
        base_url="https://api.mistral.ai/v1", credentials=cred_a
    )
    assert resolved == fresh_id


@pytest.mark.asyncio
async def test_shared_skill_catalog_invalidation_during_credential_scope_does_not_stick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.core.skills.registry import _service as skill_service_mod
    from vibe.core.skills.registry._service import CatalogItem, SharedSkillCatalog

    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("skill-scope-race-a")
    factory_a = lambda _env: cred_a
    principal_a = api_key_principal("skill-scope-race-a")
    config = build_test_vibe_config()
    stale_items = [
        CatalogItem(
            name="stale-skill",
            skill_id="s-stale",
            description="stale",
            latest_version=1,
            sharing_scope="org",
        )
    ]
    fresh_items = [
        CatalogItem(
            name="fresh-skill",
            skill_id="s-fresh",
            description="fresh",
            latest_version=2,
            sharing_scope="org",
        )
    ]
    answers = [stale_items, fresh_items]

    async def fake_list_endpoint_catalog(_endpoint: Any) -> list[CatalogItem]:
        return answers.pop(0)

    real_scope = skill_service_mod.credential_scope
    scope_entered = asyncio.Event()
    release_scope = asyncio.Event()
    first_scope = True

    async def blocking_scope(credentials: Any, base_url: str) -> Any:
        nonlocal first_scope
        scope = await real_scope(credentials, base_url)
        if first_scope:
            first_scope = False
            scope_entered.set()
            await release_scope.wait()
        return scope

    monkeypatch.setattr(
        skill_service_mod, "_list_endpoint_catalog", fake_list_endpoint_catalog
    )
    monkeypatch.setattr(skill_service_mod, "credential_scope", blocking_scope)

    catalog = SharedSkillCatalog()
    task = asyncio.create_task(catalog.list(config, credentials=factory_a))
    await scope_entered.wait()
    catalog.invalidate_principal(principal_a)
    release_scope.set()
    await task

    assert len(catalog._listings) == 0
    resolved = await catalog.list(config, credentials=factory_a)
    assert resolved == fresh_items


@pytest.mark.asyncio
async def test_invalidate_account_purges_mcp_authentication_for_target_principal_only() -> (
    None
):
    from vibe.core.config import MCPHttp

    services = fake_process_services()
    principal_a = api_key_principal("mcp-auth-a")
    principal_b = api_key_principal("mcp-auth-b")
    server = MCPHttp(name="srv", transport="http", url="https://mcp.example.test")
    try:
        await services.mcp_authentication.bind_catalog(
            [server], principal_scope=principal_a
        )
        await services.mcp_authentication.bind_catalog(
            [server], principal_scope=principal_b
        )
        assert principal_a in services.mcp_authentication._config_catalogs
        assert principal_b in services.mcp_authentication._config_catalogs

        services.invalidate_account(principal_a)
        assert principal_a not in services.mcp_authentication._config_catalogs
        assert principal_b in services.mcp_authentication._config_catalogs

        services.invalidate_account(None)
        assert principal_b not in services.mcp_authentication._config_catalogs
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_in_flight_experiments_eval_invalidated_before_completion_does_not_persist_to_eval_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._experiments_service import ExperimentsEvalFailedError
    from vibe.core.experiments.cache import load_cached_eval_response
    from vibe.core.experiments.models import EvalResponse
    from vibe.core.identity import IdentityResult
    from vibe.core.utils import keyed_json_cache

    wall = [50_000.0]
    monkeypatch.setattr(keyed_json_cache.time, "time", lambda: wall[0])

    cred_a = ApiKeyPlatformCredentialProvider.from_api_key("inflight-eval-inv-a")
    factory_a = lambda _env: cred_a
    principal_a = api_key_principal("inflight-eval-inv-a")
    config = build_test_vibe_config(enable_telemetry=True)
    resp = EvalResponse.model_validate({
        "features": {"vibe_cli_smart_approve": {"defaultValue": True}}
    })
    exp_key = await ExperimentsKey.of(
        config,
        launch_context=LaunchContext(
            agent_entrypoint="cli",
            agent_version="1.0.0",
            client_name="vibe-cli",
            client_version="1.0.0",
        ),
        experiment_system_prompt_id=None,
        credentials=factory_a,
    )
    assert exp_key is not None

    eval_entered = asyncio.Event()
    release_eval = asyncio.Event()

    class _BlockingEvalClient:
        async def evaluate(self, attributes: Any) -> EvalResponse:
            del attributes
            eval_entered.set()
            await release_eval.wait()
            return resp

        async def aclose(self) -> None:
            return None

    class _FakeIdentity(IdentityCache):
        async def resolve(self, **kwargs: Any) -> IdentityResult | None:
            del kwargs
            return IdentityResult(id="user-inflight")

    service = ExperimentsService(
        identity=_FakeIdentity(),
        account_reads=SharedAccountGateway(
            _FakeAccountGateway({
                principal_a: WhoAmIResult(
                    plan_type=AccountPlanKind.API,
                    plan_name="PRO",
                    can_access_private_resources=True,
                )
            })
        ),
        client_factory=lambda _url: _BlockingEvalClient(),  # type: ignore[arg-type,return-value]
        clock=lambda: wall[0],
    )
    try:
        task = asyncio.create_task(service.evaluate(exp_key))
        await eval_entered.wait()
        # Sign out while eval is in flight, then clock advances 2 s before eval finishes.
        service.invalidate_principal(principal_a)
        wall[0] += 2.0
        release_eval.set()

        with pytest.raises(ExperimentsEvalFailedError):
            await task

        assert load_cached_eval_response(config, factory_a) is None
        assert service.cached_eval_response(config, factory_a) is None
        assert await service.load(exp_key) is None
    finally:
        release_eval.set()
        await service.close()


@pytest.mark.asyncio
async def test_platform_credentials_invalidated_on_idle_sibling_channel_purges_account_only() -> (
    None
):
    from vibe.app_server._connection_protocol import (
        ClientAccount,
        ClientCapabilities,
        ClientInfo,
        InitializeParams,
        PlatformCredentialsCapability,
    )
    from vibe.app_server._platform_credentials import (
        ConnectionPlatformCredentialProvider,
    )
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server.client import AppServerClient
    from vibe.app_server.transport import memory_transport_pair

    org_server = FakeOrgConfigServer(
        answers=['theme = "nord"\n', 'theme = "dracula"\n']
    )
    services = fake_process_services(org_server=org_server)

    async def make_desktop_channel(
        account: ClientAccount,
    ) -> tuple[AppServerClient, Any]:
        c_tx, s_tx = memory_transport_pair()
        harness = await create_harness_server(
            s_tx, transport_kind="in_process", process=HarnessProcess(services=services)
        )
        client = AppServerClient(c_tx, run_peer=harness.serve)
        await client.request(
            "initialize",
            InitializeParams(
                client_info=ClientInfo(
                    name="le-chat-desktop", version="1.0.0", entrypoint="desktop"
                ),
                capabilities=ClientCapabilities(
                    platform_credentials=PlatformCredentialsCapability(
                        version=1, kind="oidc_id_token"
                    )
                ),
                account=account,
            ),
        )
        await client.notify("initialized")
        return client, harness

    acct_a = ClientAccount(organization_id="org-a", workspace_id="ws-a", user_id="u-a")
    acct_b = ClientAccount(organization_id="org-b", workspace_id="ws-b", user_id="u-b")
    c_a1, h_a1 = await make_desktop_channel(acct_a)
    c_a2, h_a2 = await make_desktop_channel(acct_a)
    c_b, h_b = await make_desktop_channel(acct_b)
    try:
        principal_a = api_key_principal("desktop-acct-a")
        principal_b = api_key_principal("desktop-acct-b")
        assert isinstance(
            h_a1._server._platform_credentials, ConnectionPlatformCredentialProvider
        )
        assert isinstance(
            h_a2._server._platform_credentials, ConnectionPlatformCredentialProvider
        )
        assert isinstance(
            h_b._server._platform_credentials, ConnectionPlatformCredentialProvider
        )
        # Only ch_a1 and ch_b resolved credentials; ch_a2 stayed idle (cached_principal is None).
        h_a1._server._platform_credentials._principal = principal_a
        h_b._server._platform_credentials._principal = principal_b
        assert h_a2._server._platform_credentials.cached_principal() is None

        cred_a = ApiKeyPlatformCredentialProvider.from_api_key("desktop-acct-a")
        cred_b = ApiKeyPlatformCredentialProvider.from_api_key("desktop-acct-b")
        org_a = OrgConfigKey(principal_a, "https://vibe.test", cred_a)
        org_b = OrgConfigKey(principal_b, "https://vibe.test", cred_b)
        await services.org_config.ensure(org_a)
        await services.org_config.ensure(org_b)
        assert services.org_config._cache.cached(org_a) is not None
        assert services.org_config._cache.cached(org_b) is not None

        # Logout notification lands on idle channel ch_a2.
        await c_a2.notify("platformCredentials/invalidated", {"reason": "logout"})
        await asyncio.sleep(0.05)

        assert services.org_config._cache.cached(org_a) is None
        assert services.org_config._cache.cached(org_b) is not None
    finally:
        await c_a1.close()
        await c_a2.close()
        await c_b.close()
        await services.close()
