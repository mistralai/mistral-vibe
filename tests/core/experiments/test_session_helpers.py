from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from vibe.app_server.models import AccountPlanKind
from vibe.core.experiments.active import ExperimentSurface
from vibe.core.experiments.client import RemoteEvalClient
from vibe.core.experiments.manager import ExperimentManager
from vibe.core.experiments.models import EvalResponse, ExperimentAttributes
from vibe.core.experiments.session import (
    initialize_experiments,
    resolve_plan_attributes,
)
from vibe.core.identity import IdentityResult
from vibe.core.paths import EXPERIMENT_EVAL_CACHE_FILE
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
)
from vibe.core.platform_auth._mistral import MistralCredentials
from vibe.core.telemetry.types import LaunchContext, TerminalEmulator
from vibe.setup.auth.whoami import NO_PLAN_DATA, WhoAmIResult


def _mistral(provider: Any) -> MistralCredentials:
    return MistralCredentials(
        provider, ApiKeyPlatformCredentialProvider.from_api_key("fake-key")
    )


@pytest.fixture(autouse=True)
def _stub_fetch_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_identity", AsyncMock(return_value=None)
    )


@pytest.fixture(autouse=True)
def _stub_fetch_whoami(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_whoami", AsyncMock(return_value=None)
    )


class _StubClient(RemoteEvalClient):
    def __init__(self, response: EvalResponse | None) -> None:
        self._response = response
        self.attributes: ExperimentAttributes | None = None

    async def evaluate(self, attributes: ExperimentAttributes) -> EvalResponse | None:
        self.attributes = attributes
        return self._response

    async def aclose(self) -> None:
        pass


def _make_config(
    *, enable_telemetry: bool = True, enable_experiments: bool = True
) -> Any:
    config = MagicMock()
    config.enable_telemetry = enable_telemetry
    config.experiments.enable = enable_experiments
    config.get_mistral_provider.return_value = MagicMock(
        api_base="https://api.mistral.ai/v1", browser_auth_allow_origin_rewrite=False
    )
    return config


@pytest.mark.asyncio
async def test_initialize_returns_false_when_telemetry_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ExperimentManager(client=_StubClient(None))

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(enable_telemetry=False),
        manager=manager,
        launch_context=None,
    )

    assert result[0] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enable_telemetry", "enable_experiments"), [(False, True), (True, False)]
)
async def test_initialize_clears_eval_cache_when_opted_out(
    monkeypatch: pytest.MonkeyPatch, enable_telemetry: bool, enable_experiments: bool
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    cache_path = EXPERIMENT_EVAL_CACHE_FILE.path
    cache_path.write_text('{"key": {"stored_at_timestamp": 1, "payload": {}}}')

    await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(
            enable_telemetry=enable_telemetry, enable_experiments=enable_experiments
        ),
        manager=ExperimentManager(client=_StubClient(None)),
        launch_context=None,
    )

    assert not cache_path.exists()


@pytest.mark.asyncio
async def test_initialize_fetches_telemetry_but_skips_growthbook_when_experiments_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `experiments.enable=False` is the A/B opt-out, NOT a telemetry opt-out.
    # With telemetry on we still fetch /whoami + identity and populate the
    # attribute snapshot + user_plan for segmentation — we only avoid the
    # GrowthBook eval (no bucketing, no eval cache, no prompt refresh, no
    # cached eval state).
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_whoami",
        AsyncMock(
            return_value=WhoAmIResult(
                plan_type=AccountPlanKind.CHAT,
                plan_name="INDIVIDUAL",
                customer_id="cust-1",
                prompt_switching_to_pro_plan=False,
            )
        ),
    )
    client = _StubClient(None)
    manager = ExperimentManager(client=client)

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(enable_experiments=False),
        manager=manager,
        launch_context=None,
    )

    # Not "updated" (no eval), but user_plan is populated for telemetry.
    assert result[0] is False
    assert result[1] == "Pro"
    # Attributes were captured for telemetry segmentation ...
    attrs = manager.attributes()
    assert attrs is not None
    assert attrs.planName == "INDIVIDUAL"
    assert attrs.customerId == "cust-1"
    # ... but the GrowthBook eval was NOT called.
    assert client.attributes is None
    assert manager.export_state() is None


@pytest.mark.asyncio
async def test_initialize_returns_no_plan_data_when_no_mistral_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No Mistral provider configured at all — not our user. Expected absence,
    # so the NO_PLAN_DATA sentinel is returned (distinct from null). The active
    # backend is irrelevant to this: the gate is credential presence.
    config = _make_config()
    config.get_mistral_provider = lambda: None
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: None,
    )
    manager = ExperimentManager(client=_StubClient(None))

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=config,
        manager=manager,
        launch_context=None,
    )

    assert result[0] is False
    assert result[1] == "NO_PLAN_DATA"
    # The sentinel must also land on the attribute snapshot so telemetry's
    # experiment_attributes carries planType/planName, not null.
    attrs = manager.attributes()
    assert attrs is not None
    assert attrs.planType == "NO_PLAN_DATA"
    assert attrs.planName == "NO_PLAN_DATA"


@pytest.mark.asyncio
async def test_initialize_returns_none_when_mistral_provider_but_no_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A Mistral provider is configured but no API key resolvable — "tried but
    # failed", not "not our user", so user_plan is None (not the sentinel) and
    # no attribute snapshot is stamped.
    config = _make_config()
    config.get_mistral_provider = lambda: MagicMock(
        api_base="https://api.mistral.ai/v1"
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: None,
    )
    manager = ExperimentManager(client=_StubClient(None))

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=config,
        manager=manager,
        launch_context=None,
    )

    assert result[0] is False
    assert result[1] is None
    assert manager.attributes() is None


@pytest.mark.asyncio
async def test_initialize_fetches_plan_when_mistral_key_but_non_mistral_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The whole point of the change: a third-party active model that still has
    # a Mistral provider/key must report its REAL plan for telemetry, not the
    # NO_PLAN_DATA sentinel. The active backend gates only the UI, never the
    # fetch — so `is_active_model_mistral` is not even consulted here.
    config = _make_config()
    config.is_active_model_mistral = lambda: False
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_whoami",
        AsyncMock(
            return_value=WhoAmIResult(
                plan_type=AccountPlanKind.CHAT,
                plan_name="INDIVIDUAL",
                organization_kind="S",
                customer_id="cust-1",
                prompt_switching_to_pro_plan=False,
            )
        ),
    )
    manager = ExperimentManager(client=_StubClient(None))

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=config,
        manager=manager,
        launch_context=None,
    )

    assert result[1] == "Pro"
    attrs = manager.attributes()
    assert attrs is not None
    assert attrs.planName == "INDIVIDUAL"
    assert attrs.planType == "chat"
    assert attrs.customerId == "cust-1"


@pytest.mark.asyncio
async def test_initialize_returns_false_when_remote_eval_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Regression: even if telemetry is enabled and a Mistral key is set,
    # a failed remote eval (returns None) leaves manager state empty —
    # the helper must NOT report success, so the caller skips the
    # unnecessary system prompt refresh.
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session._build_attributes",
        lambda *_args, **_kwargs: ExperimentAttributes(
            userId="x",
            entrypoint="cli",
            harness=ExperimentSurface.LEGACY,
            agent_version="0",
            os="darwin",
        ),
    )
    manager = ExperimentManager(client=_StubClient(None))

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert result[0] is False
    # whoami stub returns None (autouse fixture), so user_plan is None —
    # this is the "tried but failed" case, distinct from "NO_PLAN_DATA".
    assert result[1] is None


@pytest.mark.asyncio
async def test_initialize_returns_true_when_remote_eval_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session._build_attributes",
        lambda *_args, **_kwargs: ExperimentAttributes(
            userId="x",
            entrypoint="cli",
            harness=ExperimentSurface.LEGACY,
            agent_version="0",
            os="darwin",
        ),
    )
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    manager = ExperimentManager(client=_StubClient(response))

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert result[0] is True


@pytest.mark.asyncio
async def test_an_eval_without_a_user_id_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No hash attribute: the response assigns nothing, so caching it would
    # overwrite a good entry.
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })

    result = await initialize_experiments(
        harness=ExperimentSurface.UNIFIED,
        config=_make_config(),
        manager=ExperimentManager(client=_StubClient(response)),
        launch_context=None,
    )

    assert result[0] is True
    assert not EXPERIMENT_EVAL_CACHE_FILE.path.exists()


@pytest.mark.asyncio
async def test_initialize_uses_provided_terminal_emulator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    client = _StubClient(response)
    manager = ExperimentManager(client=client)

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=LaunchContext(
            agent_entrypoint="cli",
            agent_version="1.0.0",
            client_name="vibe_cli",
            client_version="1.0.0",
            terminal_emulator=TerminalEmulator.VSCODE,
        ),
    )

    assert result[0] is True
    assert client.attributes is not None
    assert client.attributes.terminal_emulator is TerminalEmulator.VSCODE


@pytest.mark.asyncio
async def test_initialize_includes_organization_id_from_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = MagicMock(
        api_base="https://api.mistral.ai/v1", api_key_env_var="MISTRAL_API_KEY"
    )
    monkeypatch.setenv("MISTRAL_API_KEY", "fake-key")
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: MistralCredentials(
            provider, ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY")
        ),
    )
    resolve_identity = AsyncMock(
        return_value=IdentityResult.model_validate({
            "id": "user-1",
            "organization": {"id": "org-123", "name": "Acme"},
        })
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_identity", resolve_identity
    )
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    client = _StubClient(response)
    manager = ExperimentManager(client=client)

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert result[0] is True
    assert client.attributes is not None
    assert client.attributes.organizationId == "org-123"
    assert client.attributes.userId == "user-1"
    resolve_identity.assert_awaited_once()
    identity_call = resolve_identity.await_args
    assert identity_call is not None
    credentials = identity_call.kwargs["credentials"]
    snapshot = await credentials.resolve(
        PlatformCredentialTarget(base_url=provider.api_base)
    )
    assert isinstance(snapshot, PlatformCredentialSnapshot)
    assert snapshot.cache_namespace == "api_key:MISTRAL_API_KEY"


@pytest.mark.asyncio
async def test_initialize_omits_organization_id_when_identity_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fail-open: identity fetch returns None (stubbed by the autouse fixture),
    # so experiment init still succeeds with organization_id absent.
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    client = _StubClient(response)
    manager = ExperimentManager(client=client)

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert result[0] is True
    assert client.attributes is not None
    assert client.attributes.organizationId is None
    assert client.attributes.userId is None


@pytest.mark.asyncio
async def test_initialize_includes_organization_kind_from_whoami(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_whoami",
        AsyncMock(
            return_value=WhoAmIResult(
                plan_type=AccountPlanKind.MISTRAL_CODE,
                plan_name="E",
                organization_kind="S",
                prompt_switching_to_pro_plan=False,
            )
        ),
    )
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    client = _StubClient(response)
    manager = ExperimentManager(client=client)

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert result[0] is True
    assert client.attributes is not None
    assert client.attributes.organizationKind == "S"


@pytest.mark.asyncio
async def test_initialize_includes_plan_from_whoami(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_whoami",
        AsyncMock(
            return_value=WhoAmIResult(
                plan_type=AccountPlanKind.MISTRAL_CODE,
                plan_name="E",
                organization_kind="S",
                prompt_switching_to_pro_plan=False,
            )
        ),
    )
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    client = _StubClient(response)
    manager = ExperimentManager(client=client)

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert result[0] is True
    assert client.attributes is not None
    assert client.attributes.planType == "mistral_code"
    assert client.attributes.planName == "E"
    assert result[1] == "Code Enterprise"


@pytest.mark.asyncio
async def test_initialize_omits_plan_when_whoami_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    # _stub_fetch_whoami autouse fixture already returns None — no override needed.
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    client = _StubClient(response)
    manager = ExperimentManager(client=client)

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert result[0] is True
    assert client.attributes is not None
    assert client.attributes.planType is None
    assert client.attributes.planName is None


@pytest.mark.asyncio
async def test_initialize_omits_organization_kind_when_whoami_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    # _stub_fetch_whoami autouse fixture already returns None — no override needed.
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    client = _StubClient(response)
    manager = ExperimentManager(client=client)

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert result[0] is True
    assert client.attributes is not None
    assert client.attributes.organizationKind is None


@pytest.mark.asyncio
async def test_initialize_includes_workspace_id_from_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_identity",
        AsyncMock(
            return_value=IdentityResult.model_validate({
                "id": "user-1",
                "workspace": {"id": "ws-456", "name": "My Workspace"},
            })
        ),
    )
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    client = _StubClient(response)
    manager = ExperimentManager(client=client)

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert result[0] is True
    assert client.attributes is not None
    assert client.attributes.workspaceId == "ws-456"


@pytest.mark.asyncio
async def test_initialize_prefers_whoami_tenant_over_mismatched_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_identity",
        AsyncMock(
            return_value=IdentityResult.model_validate({
                "id": "user-1",
                "organization": {"id": "org-browser-session", "name": "Domain Logic"},
                "workspace": {"id": "ws-browser-session", "name": "Domain Logic WS"},
            })
        ),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_whoami",
        AsyncMock(
            return_value=WhoAmIResult(
                plan_type=AccountPlanKind.CHAT,
                plan_name="FREE",
                organization_id="org-personal",
                workspace_id="ws-personal",
                organization_kind="S",
                customer_id="cust-personal",
            )
        ),
    )
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    client = _StubClient(response)
    manager = ExperimentManager(client=client)

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert result[0] is True
    assert client.attributes is not None
    assert client.attributes.organizationId == "org-personal"
    assert client.attributes.workspaceId == "ws-personal"
    assert client.attributes.customerId == "cust-personal"
    assert client.attributes.userId == "user-1"


@pytest.mark.asyncio
async def test_initialize_falls_back_to_identity_tenant_when_whoami_omits_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_identity",
        AsyncMock(
            return_value=IdentityResult.model_validate({
                "id": "user-1",
                "organization": {"id": "org-api-key", "name": "Acme"},
                "workspace": {"id": "ws-api-key", "name": "Default"},
            })
        ),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_whoami",
        AsyncMock(
            return_value=WhoAmIResult(
                plan_type=AccountPlanKind.API,
                plan_name="PAY_AS_YOU_GO",
                organization_kind="S",
                customer_id="cust-api",
            )
        ),
    )
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    client = _StubClient(response)
    manager = ExperimentManager(client=client)

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert result[0] is True
    assert client.attributes is not None
    assert client.attributes.organizationId == "org-api-key"
    assert client.attributes.workspaceId == "ws-api-key"


@pytest.mark.asyncio
async def test_initialize_omits_identity_tenant_for_oidc_when_whoami_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    provider = MagicMock(
        api_base="https://api.mistral.ai/v1", api_key_env_var="MISTRAL_API_KEY"
    )
    oidc_credentials = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(), id_token=None, stored_tokens=lambda: None
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: MistralCredentials(
            provider, oidc_credentials
        ),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_identity",
        AsyncMock(
            return_value=IdentityResult.model_validate({
                "id": "user-1",
                "organization": {"id": "org-browser", "name": "Domain Logic"},
                "workspace": {"id": "ws-browser", "name": "Domain Logic WS"},
            })
        ),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.fetch_whoami", AsyncMock(return_value=None)
    )
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    client = _StubClient(response)
    manager = ExperimentManager(client=client)

    result = await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert result[0] is True
    assert client.attributes is not None
    assert client.attributes.userId == "user-1"
    assert client.attributes.organizationId is None
    assert client.attributes.workspaceId is None


@pytest.mark.asyncio
async def test_initialize_uses_resolve_whoami_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    whoami_result = WhoAmIResult(
        plan_type=AccountPlanKind.MISTRAL_CODE,
        plan_name="E",
        organization_kind="P",
        prompt_switching_to_pro_plan=False,
    )
    resolve_whoami = AsyncMock(return_value=whoami_result)
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    client = _StubClient(response)
    manager = ExperimentManager(client=client)

    await initialize_experiments(
        harness=ExperimentSurface.LEGACY,
        config=_make_config(),
        manager=manager,
        launch_context=None,
        resolve_whoami=resolve_whoami,
    )

    resolve_whoami.assert_awaited_once()
    assert client.attributes is not None
    assert client.attributes.organizationKind == "P"


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", list(ExperimentSurface))
async def test_initialize_reports_the_serving_backend_to_growthbook(
    monkeypatch: pytest.MonkeyPatch, harness: ExperimentSurface
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    client = _StubClient(EvalResponse.model_validate({"features": {}}))
    manager = ExperimentManager(client=client)

    await initialize_experiments(
        harness=harness, config=_make_config(), manager=manager, launch_context=None
    )

    assert client.attributes is not None
    assert client.attributes.harness is harness


@pytest.mark.asyncio
async def test_initialize_caches_the_eval_response_once_bucketing_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session._build_attributes",
        lambda *_args, **_kwargs: ExperimentAttributes(
            userId="user-1",
            entrypoint="cli",
            harness=ExperimentSurface.UNIFIED,
            agent_version="0",
            os="darwin",
        ),
    )
    stored: list[EvalResponse] = []
    monkeypatch.setattr(
        "vibe.core.experiments.session.store_cached_eval_response",
        lambda _config, response, **_: stored.append(response),
    )
    response = EvalResponse.model_validate({
        "features": {"vibe_cli_system_prompt": {"defaultValue": "cli"}}
    })
    manager = ExperimentManager(client=_StubClient(response))

    await initialize_experiments(
        harness=ExperimentSurface.UNIFIED,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert stored == [response]


@pytest.mark.asyncio
async def test_initialize_keeps_the_cache_when_bucketing_never_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Without the hash attribute the response carries no assignment, and caching
    # it would overwrite a good entry.
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session._build_attributes",
        lambda *_args, **_kwargs: ExperimentAttributes(
            userId=None,
            entrypoint="cli",
            harness=ExperimentSurface.UNIFIED,
            agent_version="0",
            os="darwin",
        ),
    )
    stored: list[EvalResponse] = []
    monkeypatch.setattr(
        "vibe.core.experiments.session.store_cached_eval_response",
        lambda _config, response, **_: stored.append(response),
    )
    manager = ExperimentManager(
        client=_StubClient(EvalResponse.model_validate({"features": {}}))
    )

    await initialize_experiments(
        harness=ExperimentSurface.UNIFIED,
        config=_make_config(),
        manager=manager,
        launch_context=None,
    )

    assert stored == []


@pytest.mark.asyncio
async def test_a_cancelled_plan_lookup_ends_after_both_of_its_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(MagicMock()),
    )
    started = asyncio.Event()
    identity_ended = False

    async def slow_to_cancel_identity(**_kwargs: Any) -> None:
        nonlocal identity_ended
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Like an HTTP connect that ends a few loop turns after the cancel.
            for _ in range(10):
                await asyncio.sleep(0)
            raise
        finally:
            identity_ended = True

    async def pending_whoami(**_kwargs: Any) -> None:
        await asyncio.Event().wait()

    lookup = asyncio.create_task(
        resolve_plan_attributes(
            config=_make_config(),
            launch_context=None,
            resolve_identity=slow_to_cancel_identity,
            resolve_whoami=pending_whoami,
            harness=ExperimentSurface.UNIFIED,
        )
    )
    await started.wait()
    lookup.cancel()

    with pytest.raises(asyncio.CancelledError):
        await lookup
    assert identity_ended


class _SignedInOnPrem:
    """A Desktop connection's credential, signed in to an on-prem server."""

    def sign_in_endpoints(self) -> Any:
        return MagicMock(api_base="https://api.mais.example/v1")

    async def resolve(self, target: PlatformCredentialTarget) -> Any:
        del target
        return PlatformCredentialSnapshot(
            kind="oidc_id_token",
            headers={"Authorization": "Bearer <SECRET>"},
            cache_namespace="desktop-oidc:test",
            revision="rev-1",
            principal="oidc:v1:user-1:personal",
        )


@pytest.mark.asyncio
async def test_a_session_signed_in_on_prem_reads_no_plan_from_the_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A session signed in to an on-prem server, whose console
    would answer with a SaaS plan.
    *Do*: Resolve the experiment attributes.
    *Assert*: The console is not read, and the attributes and plan carry no
    plan, as ``account/read`` reports.
    """
    # Prepare
    config = _make_config()
    config.console_base_url = "https://console.mistral.ai"
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: MistralCredentials(
            MagicMock(api_base="https://api.mais.example/v1"),
            cast(Any, _SignedInOnPrem()),
        ),
    )
    whoami = AsyncMock(
        return_value=WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="TEAM")
    )

    # Do
    attributes, user_plan = await resolve_plan_attributes(
        config=config,
        launch_context=None,
        resolve_identity=None,
        resolve_whoami=whoami,
        harness=ExperimentSurface.UNIFIED,
    )

    # Assert
    whoami.assert_not_awaited()
    assert attributes is not None
    assert (attributes.planType, attributes.planName) == (NO_PLAN_DATA, NO_PLAN_DATA)
    assert user_plan == NO_PLAN_DATA


@pytest.mark.asyncio
async def test_an_api_key_on_a_self_hosted_console_keeps_its_tenant_without_a_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An API key, bound to one tenant, with a self-hosted console.
    *Do*: Resolve the experiment attributes.
    *Assert*: The console is not read and no plan is reported, but the key's
    organization still comes from the server's identity read.
    """
    # Prepare
    config = _make_config()
    config.console_base_url = "https://console.mais.example"
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(
            MagicMock(api_base="https://api.mais.example/v1")
        ),
    )
    identity = AsyncMock(
        return_value=IdentityResult.model_validate({
            "id": "user-1",
            "organization": {"id": "org-123", "name": "Acme"},
        })
    )
    whoami = AsyncMock(
        return_value=WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="TEAM")
    )

    # Do
    attributes, user_plan = await resolve_plan_attributes(
        config=config,
        launch_context=None,
        resolve_identity=identity,
        resolve_whoami=whoami,
        harness=ExperimentSurface.UNIFIED,
    )

    # Assert
    whoami.assert_not_awaited()
    assert attributes is not None
    assert attributes.organizationId == "org-123"
    assert (attributes.planType, user_plan) == (NO_PLAN_DATA, NO_PLAN_DATA)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin_rewrite", [True, False])
async def test_a_split_horizon_console_keeps_its_plan_in_the_attributes(
    origin_rewrite: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A console proxied off ``mistral.ai`` (split horizon), on a
    provider that rewrites the browser sign-in origin, or not.
    *Do*: Resolve the experiment attributes.
    *Assert*: With the rewrite, the plan is read through the proxy; without
    it, the console counts as self-hosted and is not read.
    """
    # Prepare
    from tests.conftest import build_test_vibe_config
    from vibe.core.types import Backend

    base = build_test_vibe_config()
    providers = [
        provider.model_copy(
            update={"browser_auth_allow_origin_rewrite": origin_rewrite}
        )
        if provider.backend is Backend.MISTRAL
        else provider
        for provider in base.providers
    ]
    config = build_test_vibe_config(
        console_base_url="https://connector.acme.internal:443",
        providers=providers,
        enable_telemetry=True,
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.is_external_monitoring_disabled", lambda: False
    )
    monkeypatch.setattr(
        "vibe.core.experiments.session.mistral_credentials",
        lambda _config, _credentials=None: _mistral(
            MagicMock(api_base="https://api.mistral.ai/v1")
        ),
    )
    whoami = AsyncMock(
        return_value=WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="TEAM")
    )

    # Do
    _, user_plan = await resolve_plan_attributes(
        config=config,
        launch_context=None,
        resolve_identity=AsyncMock(return_value=None),
        resolve_whoami=whoami,
        harness=ExperimentSurface.UNIFIED,
    )

    # Assert
    if origin_rewrite:
        whoami.assert_awaited_once()
        assert user_plan == "Team"
    else:
        whoami.assert_not_awaited()
        assert user_plan == NO_PLAN_DATA
