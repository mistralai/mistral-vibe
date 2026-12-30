from __future__ import annotations

import asyncio
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from pydantic import SecretStr
import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.app_server import connector_catalog
from vibe.app_server._model_catalog_service import (
    DiskModelCatalogStore,
    ModelCatalogKey,
    ModelCatalogService,
)
from vibe.app_server._org_config_service import DiskOrgConfigStore, OrgConfigKey
from vibe.core.config import managed_config_cache
from vibe.core.experiments import cache as eval_cache, session as experiment_session
from vibe.core.experiments.active import ExperimentSurface
from vibe.core.experiments.manager import hash_api_key
from vibe.core.experiments.models import EvalResponse
from vibe.core.identity_cache import IdentityCache
from vibe.core.model_catalog import cache as model_cache
from vibe.core.model_catalog.models import ModelCatalogResponse
from vibe.core.platform_auth import PlatformCredentialSnapshot, PlatformCredentialTarget
from vibe.core.platform_auth._mistral import default_platform_credentials
from vibe.core.telemetry.send import mistral_credential_cache_key
from vibe.core.utils.remote_cache import Cached
from vibe.setup.auth import _oidc_runtime, _oidc_tenant
from vibe.setup.auth._cli_oidc_platform_credentials import (
    CliOidcPlatformCredentialProvider,
    clear_default_cli_tenant_resolver,
)
from vibe.setup.auth._oidc_config import OidcConfig, OidcError
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcTenant as StoredOidcTenant,
    OidcTokens,
)
from vibe.setup.auth._oidc_tenant import OidcTenant, OidcTenantResolver


def _cached_key() -> str | None:
    return mistral_credential_cache_key(build_test_vibe_config())


@pytest.fixture
def credentials(monkeypatch, tmp_path):
    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin

    for name in list(os.environ):
        if name.startswith("VIBE_CLI_OIDC_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "organization-a")
    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "workspace-a")
    monkeypatch.setenv("MISTRAL_API_KEY", "ignored-api-key")
    record_env_value_origin(
        "MISTRAL_API_KEY", "ignored-api-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
    )
    config = OidcConfig.from_env()
    tokens = OidcTokens(
        issuer=config.issuer,
        client_id=config.client_id,
        audience=config.audience,
        subject="subject-a",
        access_token=SecretStr("access-secret"),
        refresh_token=SecretStr("refresh-secret"),
        id_token=SecretStr("id-secret"),
        expires_at=time.time() + 3600,
        id_token_expires_at=time.time() + 3600,
    )
    current = [tokens]
    monkeypatch.setattr(OidcCredentialStore, "_load", lambda self: current[0])
    monkeypatch.setattr(
        OidcCredentialStore, "_save", lambda self, value: current.__setitem__(0, value)
    )
    monkeypatch.setattr(
        _oidc_tenant,
        "discover_tenant",
        AsyncMock(side_effect=AssertionError("cache lookup must not discover tenant")),
    )
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: pytest.fail("cache lookup must not refresh credentials"),
    )
    for module, name in (
        (managed_config_cache, "MANAGED_CONFIG_CACHE_FILE"),
        (model_cache, "MODEL_CATALOG_CACHE_FILE"),
        (eval_cache, "EXPERIMENT_EVAL_CACHE_FILE"),
    ):
        monkeypatch.setattr(module, name, SimpleNamespace(path=tmp_path / name))
    try:
        yield current
    finally:
        forget_env_value_origin("MISTRAL_API_KEY")


def _switch(credentials, monkeypatch, field):
    tokens = credentials[0]
    assert tokens is not None
    if field == "issuer":
        monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://auth.acme.example")
        monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "acme-cli")
        monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.acme.example")
        config = OidcConfig.from_env()
        credentials[0] = tokens.model_copy(
            update={
                "issuer": config.issuer,
                "client_id": config.client_id,
                "audience": config.audience,
            }
        )
    elif field in {"organization", "workspace"}:
        monkeypatch.setenv(f"VIBE_CLI_OIDC_{field.upper()}_ID", f"{field}-b")
    else:
        # The audience must stay a valid HTTPS origin to pass configuration.
        value = "https://audience-b.example" if field == "audience" else f"{field}-b"
        credentials[0] = tokens.model_copy(update={field: value})
        if field in {"client_id", "audience"}:
            monkeypatch.setenv(f"VIBE_CLI_OIDC_{field.upper()}", value)


@pytest.mark.parametrize(
    "field", ["subject", "issuer", "client_id", "audience", "organization", "workspace"]
)
def test_oidc_cache_identity_is_scoped_and_anonymous(credentials, monkeypatch, field):
    first = _cached_key()
    assert first is not None
    assert first.startswith("oidc:v1:")
    for private in ("subject-a", "organization-a", "workspace-a", "id-secret"):
        assert private not in first
    _switch(credentials, monkeypatch, field)
    assert _cached_key() not in {None, first}


def test_token_rotation_preserves_identity_for_explicit_tenant(credentials):
    first = _cached_key()
    credentials[0] = credentials[0].model_copy(
        update={
            "id_token": SecretStr("rotated-id-secret"),
            "access_token": SecretStr("rotated-access-secret"),
        }
    )
    assert _cached_key() == first


@pytest.mark.parametrize("field", ["subject", "issuer", "organization", "workspace"])
def test_shared_disk_caches_never_load_another_oidc_identity(
    credentials, monkeypatch, field
):
    config = build_test_vibe_config(enable_telemetry=True)
    first_key = mistral_credential_cache_key(config)
    catalog = ModelCatalogResponse.model_validate({
        "models": [{"id": "model-a", "label": "Model A"}]
    })
    evaluation = EvalResponse.model_validate({
        "features": {"feature-a": {"defaultValue": "a"}}
    })
    catalog_config = build_test_vibe_config(enable_model_catalog=True)
    first_catalog_key = ModelCatalogKey.current(catalog_config, None)
    assert first_catalog_key is not None
    managed_config_cache.store_cached_managed_config(first_key, 'theme = "nord"')
    DiskModelCatalogStore().save(
        first_catalog_key, Cached(catalog, stored_at=time.time())
    )
    eval_cache.store_cached_eval_response(config, evaluation, fetched_for=first_key)
    assert (
        managed_config_cache.load_cached_managed_config(first_key) == 'theme = "nord"'
    )
    assert DiskModelCatalogStore().load(first_catalog_key) is not None
    assert eval_cache.load_cached_eval_response(config) == evaluation

    _switch(credentials, monkeypatch, field)
    second_key = mistral_credential_cache_key(config)
    assert second_key not in {None, first_key}
    assert managed_config_cache.load_cached_managed_config(second_key) is None
    second_catalog_key = ModelCatalogKey.current(catalog_config, None)
    assert second_catalog_key is not None
    assert DiskModelCatalogStore().load(second_catalog_key) is None
    assert eval_cache.load_cached_eval_response(config) is None


@pytest.mark.parametrize("field", ["subject", "organization", "workspace"])
def test_managed_policy_write_skips_replaced_session_identity(
    credentials, monkeypatch, field
):
    config = build_test_vibe_config()
    old_key = mistral_credential_cache_key(config)
    assert old_key is not None
    _switch(credentials, monkeypatch, field)
    DiskOrgConfigStore().save(
        OrgConfigKey(
            old_key,
            base_url=config.vibe_base_url,
            credentials=default_platform_credentials("MISTRAL_API_KEY"),
        ),
        Cached('theme = "nord"', stored_at=time.time()),
    )
    assert managed_config_cache.load_cached_managed_config(old_key) is None
    assert (
        managed_config_cache.load_cached_managed_config(
            mistral_credential_cache_key(config)
        )
        is None
    )


@pytest.mark.parametrize("missing", ["tokens", "tenant", "configuration", "subject"])
def test_unsafe_identity_bypasses_shared_caches_without_api_key_fallback(
    credentials, monkeypatch, tmp_path, missing
):
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    if missing == "tokens":
        credentials[0] = None
    elif missing == "tenant":
        monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    elif missing == "configuration":
        monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "different-client")
    else:
        credentials[0] = credentials[0].model_copy(update={"subject": ""})
    config = build_test_vibe_config(enable_telemetry=True)
    assert _cached_key() is None
    assert mistral_credential_cache_key(config) is None
    assert (
        ModelCatalogKey.current(build_test_vibe_config(enable_model_catalog=True), None)
        is None
    )
    managed_config_cache.store_cached_managed_config(None, 'theme = "nord"')
    eval_cache.store_cached_eval_response(config, EvalResponse())
    assert eval_cache.load_cached_eval_response(config) is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_discovered_tenant_is_stored_and_env_override_does_not_overwrite(
    credentials, monkeypatch
):
    explicit = _cached_key()
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID")
    assert _cached_key() is None
    discover = AsyncMock(
        return_value=OidcTenant(
            organization_id="organization-a", workspace_id="workspace-a"
        )
    )
    monkeypatch.setattr(_oidc_tenant, "discover_tenant", discover)
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: credentials[0].id_token.get_secret_value(),
    )
    resolved = await default_platform_credentials("MISTRAL_API_KEY").resolve(
        PlatformCredentialTarget("https://api.mistral.ai")
    )
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert credentials[0].tenant == StoredOidcTenant(
        selection="", organization_id="organization-a", workspace_id="workspace-a"
    )
    # Survives clearing the in-memory resolver (simulating restart).
    clear_default_cli_tenant_resolver()
    assert _cached_key() == explicit
    discover.assert_awaited_once()
    # An env workspace override resolves without overwriting persisted tenant.
    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "workspace-b")
    assert _cached_key() is None
    discover.return_value = OidcTenant(
        organization_id="organization-b", workspace_id="workspace-b"
    )
    override_resolved = await default_platform_credentials("MISTRAL_API_KEY").resolve(
        PlatformCredentialTarget("https://api.mistral.ai")
    )
    assert isinstance(override_resolved, PlatformCredentialSnapshot)
    assert override_resolved.headers["x-external-organization-id"] == "organization-b"
    assert override_resolved.headers["x-external-workspace-id"] == "workspace-b"
    assert credentials[0].tenant == StoredOidcTenant(
        selection="", organization_id="organization-a", workspace_id="workspace-a"
    )
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID")
    assert _cached_key() == explicit


@pytest.mark.asyncio
async def test_stored_tenant_survives_id_token_refresh(credentials, monkeypatch):
    """Fengyu's review: the key must not vanish when the ID token rotates, or a
    /reload right after a refresh drops the org config.
    """
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID")
    discover = AsyncMock(
        return_value=OidcTenant(
            organization_id="organization-a", workspace_id="workspace-a"
        )
    )
    monkeypatch.setattr(_oidc_tenant, "discover_tenant", discover)
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: credentials[0].id_token.get_secret_value(),
    )
    first = await default_platform_credentials("MISTRAL_API_KEY").resolve(
        PlatformCredentialTarget("https://api.mistral.ai")
    )
    assert isinstance(first, PlatformCredentialSnapshot)
    before = _cached_key()
    assert before is not None
    previous = credentials[0]
    rotated = previous.model_copy(
        update={"id_token": SecretStr("rotated-id"), "tenant": None}
    )
    # What a refresh saves: new token material, the tenant carried over.
    assert OidcCredentialStore()._save_if_current(rotated, expected=previous)
    assert credentials[0].id_token.get_secret_value() == "rotated-id"
    clear_default_cli_tenant_resolver()
    assert _cached_key() == before
    second = await CliOidcPlatformCredentialProvider(OidcTenantResolver()).resolve(
        PlatformCredentialTarget("https://api.mistral.ai")
    )
    assert isinstance(second, PlatformCredentialSnapshot)
    assert second.principal == before
    discover.assert_awaited_once()


@pytest.mark.asyncio
async def test_tenant_is_not_saved_over_another_signed_in_identity(
    credentials, monkeypatch
):
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    signed_in = credentials[0]

    async def discover(audience, token, selection):
        del audience, token, selection
        # Another account signs in while discovery runs.
        credentials[0] = signed_in.model_copy(
            update={"subject": "subject-b", "id_token": SecretStr("id-b")}
        )
        return OidcTenant(organization_id="organization-a", workspace_id="workspace-a")

    monkeypatch.setattr(_oidc_tenant, "discover_tenant", discover)
    monkeypatch.setattr(_oidc_runtime, "_resolve_id_token", lambda: "id-secret")
    resolved = await default_platform_credentials("MISTRAL_API_KEY").resolve(
        PlatformCredentialTarget("https://api.mistral.ai")
    )
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["x-external-organization-id"] == "organization-a"
    assert credentials[0].subject == "subject-b"
    assert credentials[0].tenant is None
    assert _cached_key() is None


def _connector_service(path, fetch):
    """A channel's catalog service over a fresh process's catalog."""
    from vibe.setup.auth.whoami import HttpAccountGateway, SharedAccountGateway

    return connector_catalog.ConnectorCatalogService(
        connector_catalog.SharedConnectorCatalog(
            identity=IdentityCache(),
            account_reads=SharedAccountGateway(HttpAccountGateway()),
            cache_path=path,
            fetch_bootstrap=fetch,
        ),
        implicit_source_enabled=True,
    )


@pytest.mark.parametrize("field", ["subject", "issuer", "organization", "workspace"])
@pytest.mark.asyncio
async def test_connector_cache_isolates_oidc_identity_in_memory_and_new_service(
    credentials, monkeypatch, tmp_path, field
):
    config = build_test_vibe_config(enable_connectors=True)
    orchestrator = FakeConfigOrchestrator(config)
    path = tmp_path / "connectors.json"
    first_identity = _cached_key()
    private_a = {
        "connectors": [
            {
                "id": "connector-a",
                "name": "Private A",
                "protocol": "mcp",
                "status": {"is_ready": True},
                "tools": [],
            }
        ]
    }
    new_identity_answers = asyncio.Event()

    async def answer_for_signed_in_identity(*_):
        # Answers for the identity signed in, as the service does. Fetches for
        # the new identity wait until the reads below have found nothing cached.
        if _cached_key() == first_identity:
            return private_a
        await new_identity_answers.wait()
        return {"connectors": []}

    fetch = AsyncMock(side_effect=answer_for_signed_in_identity)
    service = _connector_service(path, fetch)
    first = await service.resolve_catalog(orchestrator)
    assert first is not None
    same_identity = _connector_service(path, fetch)
    assert await same_identity.read_cached_catalog(orchestrator) == first
    _switch(credentials, monkeypatch, field)
    assert (await service.read_catalog(orchestrator)).catalog is None
    assert await service.read_cached_catalog(orchestrator) is None
    new_service = _connector_service(path, fetch)
    assert (await new_service.read_catalog(orchestrator)).catalog is None
    assert await new_service.read_cached_catalog(orchestrator) is None
    new_identity_answers.set()
    second = await new_service.resolve_catalog(orchestrator)
    assert second is not None and second.connectors == ()
    assert second.provider_fingerprint != first.provider_fingerprint
    # Reading the new identity's empty cache starts its own background fetch.
    assert fetch.await_count >= 2


@pytest.mark.asyncio
async def test_unresolved_connector_tenant_fetches_without_cache_access(
    credentials, monkeypatch, tmp_path
):
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: credentials[0].id_token.get_secret_value(),
    )
    monkeypatch.setattr(
        _oidc_tenant,
        "discover_tenant",
        AsyncMock(side_effect=OidcError("OIDC workspace discovery failed")),
    )
    config = build_test_vibe_config(enable_connectors=True)
    orchestrator = FakeConfigOrchestrator(config)
    path = tmp_path / "connectors.json"
    fetch = AsyncMock(return_value={"connectors": []})
    service = _connector_service(path, fetch)
    monkeypatch.setattr(
        connector_catalog.ConnectorCatalogCache,
        "read",
        lambda *a, **k: pytest.fail("cache read"),
    )
    monkeypatch.setattr(
        connector_catalog.ConnectorCatalogCache,
        "write",
        lambda *a, **k: pytest.fail("cache write"),
    )
    assert await service.resolve_catalog(orchestrator) is not None
    assert await service.resolve_catalog(orchestrator) is not None
    assert fetch.await_count == 2
    assert (await service.read_catalog(orchestrator)).catalog is None
    assert await service.read_cached_catalog(orchestrator) is None
    assert service._shared._cache._states == {}
    assert not path.exists()


@pytest.mark.asyncio
async def test_first_bootstrap_discovery_publishes_resolved_cache_identity(
    credentials, monkeypatch, tmp_path
):
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(enable_connectors=True)
    )
    discover = AsyncMock(
        return_value=OidcTenant(
            organization_id="organization-a", workspace_id="workspace-a"
        )
    )
    monkeypatch.setattr(_oidc_tenant, "discover_tenant", discover)
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: credentials[0].id_token.get_secret_value(),
    )
    fetch = AsyncMock(return_value={"connectors": []})
    path = tmp_path / "connectors.json"
    service = _connector_service(path, fetch)
    pending = connector_catalog._resolve_provider(orchestrator.config)
    assert pending is not None and pending.fingerprint is None
    catalog = await service.resolve_catalog(orchestrator)
    resolved = connector_catalog._resolve_provider(orchestrator.config)
    assert resolved is not None and resolved.fingerprint is not None
    assert catalog is not None
    assert catalog.provider_fingerprint == resolved.fingerprint
    assert (await service.read_catalog(orchestrator)).catalog == catalog
    new_service = _connector_service(path, fetch)
    assert await new_service.read_cached_catalog(orchestrator) == catalog


@pytest.mark.asyncio
async def test_no_oidc_tokens_never_reads_connector_cache_or_uses_api_key(
    credentials, tmp_path
):
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    credentials[0] = None
    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(enable_connectors=True)
    )
    fetch = AsyncMock(side_effect=AssertionError("must not fetch"))
    service = _connector_service(tmp_path / "connectors.json", fetch)
    with pytest.raises(
        connector_catalog.ConnectorCatalogUnavailableError, match="sign-in has expired"
    ):
        await service.resolve_catalog(orchestrator)
    assert await service.read_cached_catalog(orchestrator) is None
    assert (await service.read_catalog(orchestrator)).catalog is None
    fetch.assert_not_awaited()


@pytest.mark.parametrize("field", ["subject", "organization", "workspace"])
def test_disk_store_requires_the_fetching_oidc_identity(
    credentials, monkeypatch, field
):
    config = build_test_vibe_config(enable_telemetry=True)
    first_key = mistral_credential_cache_key(config)
    catalog_key = ModelCatalogKey.current(
        build_test_vibe_config(enable_model_catalog=True), None
    )
    assert catalog_key is not None
    # Without the key a fetch started under, an OIDC store cannot tell whose it is.
    eval_cache.store_cached_eval_response(config, EvalResponse())
    assert eval_cache.load_cached_eval_response(config) is None
    _switch(credentials, monkeypatch, field)
    DiskModelCatalogStore().save(
        catalog_key, Cached(ModelCatalogResponse(models=[]), stored_at=time.time())
    )
    eval_cache.store_cached_eval_response(config, EvalResponse(), fetched_for=first_key)
    assert DiskModelCatalogStore().load(catalog_key) is None
    assert eval_cache.load_cached_eval_response(config) is None


@pytest.mark.parametrize("field", ["subject", "organization", "workspace"])
@pytest.mark.asyncio
async def test_session_model_fetch_skips_cache_after_oidc_switch(
    credentials, monkeypatch, field
):
    config = build_test_vibe_config(enable_model_catalog=True)
    key = await ModelCatalogKey.of(config, None)
    assert key is not None

    async def fetch(_api_base, _credentials):
        _switch(credentials, monkeypatch, field)
        return ModelCatalogResponse(models=[])

    service = ModelCatalogService(fetch=fetch)
    try:
        # Neither held for the account it started under, nor written to disk.
        assert await service.ensure(key) is None
        assert await service.load(key) is None
    finally:
        await service.close()
    assert DiskModelCatalogStore().load(key) is None


@pytest.mark.parametrize("field", ["subject", "organization", "workspace"])
@pytest.mark.parametrize("entrypoint", ["initialize", "fetch"])
@pytest.mark.asyncio
async def test_session_experiment_fetch_skips_cache_after_oidc_switch(
    credentials, monkeypatch, field, entrypoint
):
    from vibe.core.telemetry.types import LaunchContext

    config = build_test_vibe_config(enable_telemetry=True)
    state = EvalResponse.model_validate({
        "features": {"feature-a": {"defaultValue": "a"}}
    })
    manager = MagicMock()
    manager.export_state.return_value = state
    manager.aclose = AsyncMock()

    async def initialize(attributes):
        _switch(credentials, monkeypatch, field)

    manager.initialize = AsyncMock(side_effect=initialize)
    attributes = MagicMock(userId="user-a")
    monkeypatch.setattr(
        experiment_session,
        "_fetch_plan_attributes",
        AsyncMock(return_value=(attributes, "PRO")),
    )
    launch = LaunchContext(
        agent_entrypoint="cli",
        agent_version="test",
        client_name="vibe",
        client_version="test",
    )
    if entrypoint == "initialize":
        await experiment_session.initialize_experiments(
            config=config,
            manager=manager,
            launch_context=launch,
            harness=ExperimentSurface.UNIFIED,
        )
    else:
        from vibe.app_server import _experiments_service
        from vibe.app_server._experiments_service import (
            ExperimentsEvalFailedError,
            ExperimentsKey,
            ExperimentsService,
        )

        monkeypatch.setattr(
            _experiments_service, "ExperimentManager", lambda **kwargs: manager
        )
        key = await ExperimentsKey.of(config, launch)
        assert key is not None
        from vibe.setup.auth.whoami import HttpAccountGateway, SharedAccountGateway

        service = ExperimentsService(
            identity=IdentityCache(),
            account_reads=SharedAccountGateway(HttpAccountGateway()),
            client_factory=lambda _url: MagicMock(),
        )
        try:
            # Nor is it held for the sessions of the account it started under.
            with pytest.raises(ExperimentsEvalFailedError):
                await service.evaluate(key)
        finally:
            await service.close()
    assert eval_cache.load_cached_eval_response(config) is None


@pytest.mark.asyncio
async def test_disabled_remote_features_do_not_discover_oidc_tenant(
    credentials, monkeypatch
):
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    discover = AsyncMock(
        side_effect=AssertionError("disabled feature must not discover")
    )
    monkeypatch.setattr(_oidc_tenant, "discover_tenant", discover)
    assert (
        await ModelCatalogKey.of(
            build_test_vibe_config(enable_model_catalog=False), None
        )
        is None
    )
    config = build_test_vibe_config(enable_telemetry=True)
    config.experiments.enable = False
    monkeypatch.setattr(
        experiment_session,
        "_fetch_plan_attributes",
        AsyncMock(return_value=(MagicMock(), "PRO")),
    )
    await experiment_session.initialize_experiments(
        config=config,
        manager=MagicMock(),
        launch_context=None,
        harness=ExperimentSurface.UNIFIED,
    )
    discover.assert_not_awaited()


def test_api_key_mode_preserves_api_key_cache_keys(credentials, monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "api-key")
    monkeypatch.setattr(
        OidcCredentialStore, "_load", lambda self: pytest.fail("OIDC read")
    )
    assert mistral_credential_cache_key(build_test_vibe_config()) == hash_api_key(
        "api-key"
    )
    first = connector_catalog.connector_cache_fingerprint(
        "api-key", "https://api.mistral.ai"
    )
    assert first == connector_catalog.connector_cache_fingerprint(
        "api-key", "https://api.mistral.ai/"
    )


@pytest.mark.asyncio
async def test_a_warm_up_discovers_the_tenant_and_caches_under_it(
    credentials, monkeypatch, tmp_path
):
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(enable_connectors=True)
    )
    discover = AsyncMock(
        return_value=OidcTenant(
            organization_id="organization-a", workspace_id="workspace-a"
        )
    )
    monkeypatch.setattr(_oidc_tenant, "discover_tenant", discover)
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: credentials[0].id_token.get_secret_value(),
    )
    fetch = AsyncMock(return_value={"connectors": []})
    path = tmp_path / "connectors.json"
    service = _connector_service(path, fetch)

    await service.warm_up(orchestrator)

    assert path.exists()
    assert (
        await _connector_service(path, fetch).read_cached_catalog(orchestrator)
        is not None
    )


@pytest.mark.asyncio
async def test_a_turn_boundary_follow_never_discovers_the_tenant(
    credentials, monkeypatch, tmp_path
):
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID")
    monkeypatch.setattr(
        _oidc_tenant,
        "discover_tenant",
        AsyncMock(side_effect=AssertionError("a follow must not discover")),
    )
    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(enable_connectors=True)
    )
    service = _connector_service(tmp_path / "connectors.json", AsyncMock())

    followed = await service.follow(orchestrator)

    assert followed is None
