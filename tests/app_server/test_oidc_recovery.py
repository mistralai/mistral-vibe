from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from pydantic import SecretStr
import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.acp.exceptions import UNAUTHENTICATED, from_public_error
from vibe.app_server._account import AccountController, AccountGatewayUnauthorized
from vibe.app_server._billing import BillingRead
from vibe.app_server._unified_harness_backend_adapter import _turn_error_retryable
from vibe.app_server.models import (
    AccountPlanKind,
    AccountStatus,
    AccountView,
    IdleSessionStatus,
    OidcRecoveryKind,
    PublicError,
    PublicSession,
    PublicSessionState,
    PublicTurn,
    PublicTurnStatus,
    TurnErrorCode,
)
from vibe.app_server.provider_auth import ProviderCredentialSourceKind
from vibe.core.config import DEFAULT_PROVIDERS, ProviderConfig
from vibe.core.config.layers.growthbook import GrowthbookLayer
from vibe.core.experiments.active import ExperimentName
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider
from vibe.core.types import Backend
from vibe.setup.auth._auth_mechanism import (
    AUTH_MECHANISM_ENV_VAR,
    clear_auth_mechanism_cache,
)
from vibe.setup.auth._cli_oidc_platform_credentials import (
    CliOidcPlatformCredentialProvider,
)
from vibe.setup.auth._oidc_credentials import OidcTokens
from vibe.setup.auth._oidc_recovery import (
    CLI_OIDC_SIGN_IN_EXPIRED_OR_REVOKED_MESSAGE,
    OIDC_RECOVERY_ENV_VAR,
)
from vibe.setup.auth._oidc_tenant import OidcTenant, OidcTenantResolver
from vibe.setup.auth.whoami import (
    NO_PLAN_DATA,
    WhoAmIResult,
    credential_principal,
    store_cached_whoami,
)
from vibe.utils.session_environment import SessionEnvironment
from vibe.utils.token_store import TokenStoreKind


def _vibe_whoami(
    *,
    plan_type: AccountPlanKind = AccountPlanKind.CHAT,
    api_key_scope: str | None = "vibe",
    organization_kind: str | None = None,
) -> WhoAmIResult:
    return WhoAmIResult(
        plan_type=plan_type,
        plan_name="INDIVIDUAL",
        api_key_scope=api_key_scope,
        organization_kind=organization_kind,
    )


class _FakeAccountHost:
    def __init__(
        self,
        config: Any,
        *,
        growthbook_variants: dict[str, object] | None = None,
        cached_whoami: dict[tuple[str, str], WhoAmIResult] | None = None,
    ) -> None:
        self._orchestrator = FakeConfigOrchestrator(config)
        if growthbook_variants is not None:
            layer = GrowthbookLayer()
            layer.set_variants(growthbook_variants)
            self._orchestrator.insert_layer(layer, 0)
        self.user_plan: str | None = None
        self._cached_whoami: dict[tuple[str, str], WhoAmIResult] = dict(
            cached_whoami or {}
        )
        self._recorded_recovery: tuple[str, OidcRecoveryKind] | None = None
        self.cleared_principals: list[str | None] = []

    @property
    def config(self) -> Any:
        return self._orchestrator.config

    @property
    def config_orchestrator(self) -> Any:
        return self._orchestrator

    def set_user_plan(self, user_plan: str | None) -> None:
        self.user_plan = user_plan

    def peek_account_whoami(
        self, *, console_base_url: str, principal: str
    ) -> WhoAmIResult | None:
        return self._cached_whoami.get((console_base_url, principal))

    def peek_oidc_recovery_eligibility(
        self, *, principal: str
    ) -> OidcRecoveryKind | None:
        if self._recorded_recovery is None:
            return None
        recorded_principal, recovery = self._recorded_recovery
        if recorded_principal != principal:
            self._recorded_recovery = None
            return None
        return recovery

    def record_oidc_recovery_eligibility(
        self, *, principal: str | None, recovery: OidcRecoveryKind | None
    ) -> None:
        if principal is not None and recovery is not None:
            self._recorded_recovery = (principal, recovery)
        else:
            self._recorded_recovery = None

    async def apply_account_whoami(
        self, *, console_base_url: str, principal: str | None, whoami: WhoAmIResult
    ) -> None:
        self._recorded_recovery = None
        if principal is not None:
            self._cached_whoami[(console_base_url, principal)] = whoami

    async def clear_account_whoami(self, *, principal: str | None) -> None:
        self.cleared_principals.append(principal)
        if principal is None or (
            self._recorded_recovery is not None
            and self._recorded_recovery[0] != principal
        ):
            self._recorded_recovery = None
        if principal is not None:
            for key in [k for k in self._cached_whoami if k[1] == principal]:
                del self._cached_whoami[key]

    async def mark_account_without_plan(self) -> None:
        self.user_plan = NO_PLAN_DATA


class _UnauthorizedGateway:
    async def read(self, **_kwargs: Any) -> WhoAmIResult:
        raise AccountGatewayUnauthorized("HTTP 401")


class _NoBilling:
    async def read(self, **_kwargs: Any) -> BillingRead:
        return BillingRead()


def _clean_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, enable_recovery: bool = True
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    if enable_recovery:
        monkeypatch.setenv(OIDC_RECOVERY_ENV_VAR, "true")
    else:
        monkeypatch.delenv(OIDC_RECOVERY_ENV_VAR, raising=False)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv(AUTH_MECHANISM_ENV_VAR, raising=False)
    monkeypatch.delenv("VIBE_CUSTOM_CONSOLE_URL", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_ISSUER", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_AUDIENCE", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.delenv("VIBE_TOKEN_STORE", raising=False)
    for ci_var in (
        "CI",
        "GITHUB_ACTIONS",
        "BUILDKITE",
        "GITLAB_CI",
        "JENKINS_URL",
        "CIRCLECI",
        "TF_BUILD",
    ):
        monkeypatch.delenv(ci_var, raising=False)
    clear_auth_mechanism_cache()


def _oidc_provider() -> CliOidcPlatformCredentialProvider:
    tokens = OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="829da7e7-628f-4795-829a-8cca609c76d4",
        audience="https://api.mistral.ai",
        subject="sub-1",
        access_token=SecretStr("access-tok-1"),
        refresh_token=SecretStr("ref-tok-1"),
        id_token=SecretStr("id-tok-1"),
        expires_at=4_000_000_000.0,
        id_token_expires_at=4_000_000_000.0,
        session_id="session-1",
    )
    return CliOidcPlatformCredentialProvider(
        OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1", "ws-1"))),
        id_token=lambda: "id-tok-1",
        refresh_id_token=lambda _rev: "id-tok-2",
        stored_tokens=lambda: tokens,
    )


def _session_state(
    *,
    session_id: str = "session-1",
    turn_id: str = "turn-1",
    status: PublicTurnStatus = PublicTurnStatus.FAILED,
    error: PublicError | None = None,
) -> PublicSessionState:
    return PublicSessionState(
        event_id=1,
        session=PublicSession(
            id=session_id, status=IdleSessionStatus(), created_at=1, updated_at=1
        ),
        history=[],
        turns=[
            PublicTurn(
                id=turn_id,
                session_id=session_id,
                status=status,
                started_at=1,
                completed_at=2 if status is not PublicTurnStatus.IN_PROGRESS else None,
                error=error,
            )
        ],
    )


def test_wire_models_omit_oidc_recovery_when_absent() -> None:
    error = PublicError(code=TurnErrorCode.INVALID_API_KEY, message="Invalid API key")
    dumped_error = error.model_dump(mode="json", by_alias=True)
    assert "oidcRecovery" not in dumped_error
    assert PublicError.model_validate(dumped_error).oidc_recovery is None

    view = AccountView(status=AccountStatus.UNAUTHORIZED)
    dumped_view = view.model_dump(mode="json", by_alias=True)
    assert "oidcRecovery" not in dumped_view
    assert AccountView.model_validate(dumped_view).oidc_recovery is None

    # Additive value serializes as camelCase.
    with_recovery = PublicError(
        code=TurnErrorCode.SIGN_IN_EXPIRED,
        message="Expired",
        oidc_recovery=OidcRecoveryKind.EXPIRED_SIGN_IN,
    )
    assert (
        with_recovery.model_dump(mode="json", by_alias=True)["oidcRecovery"]
        == "expired_sign_in"
    )
    assert _turn_error_retryable(with_recovery) is False


def test_public_error_http_status_reads_only_http_status_preserving_retryability() -> (
    None
):
    """``PublicError.http_status()`` must not read ``status_code`` / ``statusCode``
    so target-runtime 4xx backend errors keep existing retryability and telemetry.
    """
    target_err = PublicError(
        code=TurnErrorCode.BACKEND_ERROR,
        message="Unprocessable entity",
        details={"status_code": 422},
    )
    assert target_err.http_status() is None
    assert _turn_error_retryable(target_err) is True

    camel_err = PublicError(
        code=TurnErrorCode.BACKEND_ERROR,
        message="Unprocessable entity",
        details={"statusCode": 422},
    )
    assert camel_err.http_status() is None
    assert _turn_error_retryable(camel_err) is True

    http_status_err = PublicError(
        code=TurnErrorCode.BACKEND_ERROR,
        message="Unprocessable entity",
        details={"httpStatus": 422},
    )
    assert http_status_err.http_status() == 422
    assert _turn_error_retryable(http_status_err) is False


def test_acp_maps_sign_in_expired_to_unauthenticated() -> None:
    acp_error = from_public_error(
        PublicError(
            code=TurnErrorCode.SIGN_IN_EXPIRED,
            message=CLI_OIDC_SIGN_IN_EXPIRED_OR_REVOKED_MESSAGE,
            details={"provider": "mistral", "httpStatus": 401},
        )
    )
    assert acp_error.code == UNAUTHENTICATED
    assert str(acp_error) == CLI_OIDC_SIGN_IN_EXPIRED_OR_REVOKED_MESSAGE


@pytest.mark.asyncio
async def test_account_controller_reads_cached_whoami_before_clearing_on_401(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_env(monkeypatch, tmp_path, enable_recovery=False)
    (tmp_path / ".env").write_text(
        "MISTRAL_API_KEY=stored-revoked-key\n", encoding="utf-8"
    )
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    api_creds = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    principal = await credential_principal(api_creds, config.console_base_url)
    assert principal is not None

    with (
        patch(
            "vibe.setup.auth._oidc_recovery.configured_token_store",
            return_value=TokenStoreKind.KEYRING,
        ),
        patch(
            "vibe.app_server._provider_auth.probe_keyring",
            side_effect=lambda _env: __import__(
                "vibe.app_server._provider_auth", fromlist=["SourceProbe"]
            ).SourceProbe(),
        ),
    ):
        # Cached legacy Vibe key + GrowthBook flag ON -> STORED_API_KEY, and cache is still cleared.
        host_vibe = _FakeAccountHost(
            config,
            growthbook_variants={ExperimentName.OIDC_RECOVERY.value: True},
            cached_whoami={(config.console_base_url, principal): _vibe_whoami()},
        )
        controller_vibe = AccountController(
            host_vibe,
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            credentials=lambda _env: api_creds,
            client_entrypoint=lambda: "cli",
        )
        view_vibe = await controller_vibe.read()
        assert view_vibe.status is AccountStatus.UNAUTHORIZED
        assert view_vibe.oidc_recovery is OidcRecoveryKind.STORED_API_KEY
        assert (
            view_vibe.model_dump(mode="json", by_alias=True)["oidcRecovery"]
            == "stored_api_key"
        )
        assert host_vibe.cleared_principals == [principal]
        assert (
            host_vibe.peek_account_whoami(
                console_base_url=config.console_base_url, principal=principal
            )
            is None
        )

        # PAYG / workspace key in cache -> excluded (falls through to API key prompt).
        host_payg = _FakeAccountHost(
            config,
            growthbook_variants={ExperimentName.OIDC_RECOVERY.value: True},
            cached_whoami={
                (config.console_base_url, principal): _vibe_whoami(
                    plan_type=AccountPlanKind.API, api_key_scope="workspace"
                )
            },
        )
        view_payg = await AccountController(
            host_payg,
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            credentials=lambda _env: api_creds,
            client_entrypoint=lambda: "cli",
        ).read()
        assert view_payg.status is AccountStatus.UNAUTHORIZED
        assert view_payg.oidc_recovery is None

        # No cached whoami at all -> fails closed (None).
        host_uncached = _FakeAccountHost(
            config, growthbook_variants={ExperimentName.OIDC_RECOVERY.value: True}
        )
        view_uncached = await AccountController(
            host_uncached,
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            credentials=lambda _env: api_creds,
            client_entrypoint=lambda: "cli",
        ).read()
        assert view_uncached.status is AccountStatus.UNAUTHORIZED
        assert view_uncached.oidc_recovery is None

        # Flag OFF -> fails closed even for cached legacy Vibe key.
        host_flag_off = _FakeAccountHost(
            config,
            growthbook_variants={ExperimentName.OIDC_RECOVERY.value: False},
            cached_whoami={(config.console_base_url, principal): _vibe_whoami()},
        )
        view_flag_off = await AccountController(
            host_flag_off,
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            credentials=lambda _env: api_creds,
            client_entrypoint=lambda: "cli",
        ).read()
        assert view_flag_off.status is AccountStatus.UNAUTHORIZED
        assert view_flag_off.oidc_recovery is None

        # Desktop client must never receive OIDC recovery.
        host_desktop = _FakeAccountHost(
            config,
            growthbook_variants={ExperimentName.OIDC_RECOVERY.value: True},
            cached_whoami={(config.console_base_url, principal): _vibe_whoami()},
        )
        view_desktop = await AccountController(
            host_desktop,
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            credentials=lambda _env: api_creds,
            client_entrypoint=lambda: "desktop",
        ).read()
        assert view_desktop.status is AccountStatus.UNAUTHORIZED
        assert view_desktop.oidc_recovery is None
        assert "oidcRecovery" not in view_desktop.model_dump(mode="json", by_alias=True)

        # CLI OIDC session unauthorized -> EXPIRED_SIGN_IN without needing cached whoami.
        host_oidc = _FakeAccountHost(
            config, growthbook_variants={ExperimentName.OIDC_RECOVERY.value: True}
        )
        view_oidc = await AccountController(
            host_oidc,
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            credentials=lambda _env_var: _oidc_provider(),
            client_entrypoint=lambda: "cli",
        ).read()
        assert view_oidc.status is AccountStatus.UNAUTHORIZED
        assert view_oidc.oidc_recovery is OidcRecoveryKind.EXPIRED_SIGN_IN


@pytest.mark.asyncio
async def test_adapter_enriches_cli_oidc_401_even_when_recovery_flag_off(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    telemetry_events: list[dict[str, Any]],
) -> None:
    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )

    _clean_env(monkeypatch, tmp_path, enable_recovery=False)
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    adapter = _inert_adapter(
        _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
    )
    adapter._context = replace(
        adapter._context,
        config_orchestrator=FakeConfigOrchestrator(config),
        platform_credentials=lambda _env_var: _oidc_provider(),
        environment=SessionEnvironment(vars={}, cwd=tmp_path),
    )
    adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]

    previous = _session_state(
        session_id=adapter.session_id, status=PublicTurnStatus.IN_PROGRESS, error=None
    )
    failed = _session_state(
        session_id=adapter.session_id,
        status=PublicTurnStatus.FAILED,
        error=PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message="Invalid API key",
            details={"provider": "mistral", "httpStatus": 401},
        ),
    )

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        # Flag OFF: SIGN_IN_EXPIRED classification still applies, oidc_recovery stays None.
        enriched_off = await adapter._enrich_auth_turn_failure(previous, failed)
        assert enriched_off.latest_turn is not None
        assert enriched_off.latest_turn.error is not None
        assert enriched_off.latest_turn.error.code == TurnErrorCode.SIGN_IN_EXPIRED
        assert (
            enriched_off.latest_turn.error.message
            == CLI_OIDC_SIGN_IN_EXPIRED_OR_REVOKED_MESSAGE
        )
        assert enriched_off.latest_turn.error.oidc_recovery is None

        # Flag ON: oidc_recovery is attached and telemetry reports sign_in_expired.
        adapter._enriched_auth_turn_error = None
        monkeypatch.setenv(OIDC_RECOVERY_ENV_VAR, "true")
        adapter._context = replace(
            adapter._context,
            environment=SessionEnvironment(
                vars={OIDC_RECOVERY_ENV_VAR: "true"}, cwd=tmp_path
            ),
        )
        enriched = await adapter._enrich_auth_turn_failure(previous, failed)
        adapter._translate_snapshot_update(previous, enriched)

    assert enriched.latest_turn is not None
    assert enriched.latest_turn.error is not None
    assert enriched.latest_turn.error.code == TurnErrorCode.SIGN_IN_EXPIRED
    assert (
        enriched.latest_turn.error.message
        == CLI_OIDC_SIGN_IN_EXPIRED_OR_REVOKED_MESSAGE
    )
    assert enriched.latest_turn.error.oidc_recovery is OidcRecoveryKind.EXPIRED_SIGN_IN

    sent = [e for e in telemetry_events if e["event_name"] == "vibe.turn.failed"]
    assert len(sent) == 1
    assert sent[0]["properties"]["error_code"] == "sign_in_expired"
    assert sent[0]["properties"]["http_status"] == 401


@pytest.mark.asyncio
async def test_adapter_enriches_stored_api_key_401_using_cached_whoami_and_honors_error_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )

    _clean_env(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text(
        "MISTRAL_API_KEY=stored-vibe-key\n", encoding="utf-8"
    )
    openai_provider = ProviderConfig(
        name="openai",
        api_base="https://api.openai.com/v1",
        api_key_env_var="OPENAI_API_KEY",
        backend=Backend.GENERIC,
    )
    config = build_test_vibe_config(providers=[*DEFAULT_PROVIDERS, openai_provider])
    api_creds = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    principal = await credential_principal(api_creds, config.console_base_url)
    assert principal is not None

    adapter = _inert_adapter(
        _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
    )
    adapter._context = replace(
        adapter._context,
        config_orchestrator=FakeConfigOrchestrator(config),
        platform_credentials=lambda _env_var: api_creds,
        environment=SessionEnvironment(
            vars={OIDC_RECOVERY_ENV_VAR: "true"}, cwd=tmp_path
        ),
    )
    adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]

    previous = _session_state(
        session_id=adapter.session_id, status=PublicTurnStatus.IN_PROGRESS, error=None
    )
    failed = _session_state(
        session_id=adapter.session_id,
        status=PublicTurnStatus.FAILED,
        error=PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message="Invalid API key",
            details={"provider": "mistral", "httpStatus": 401},
        ),
    )

    with (
        patch(
            "vibe.setup.auth._oidc_recovery.configured_token_store",
            return_value=TokenStoreKind.KEYRING,
        ),
        patch(
            "vibe.app_server._provider_auth.active_credential_source",
            new=AsyncMock(return_value=ProviderCredentialSourceKind.OS_KEYRING),
        ),
    ):
        # Without cached whoami -> fail closed (None).
        uncached = await adapter._enrich_auth_turn_failure(previous, failed)
        assert uncached.latest_turn is not None
        assert uncached.latest_turn.error is not None
        assert uncached.latest_turn.error.oidc_recovery is None

        # Populate session whoami_cache with legacy Vibe key -> STORED_API_KEY.
        adapter._enriched_auth_turn_error = None
        adapter._context.whoami_cache.populate(
            base_url=config.console_base_url, principal=principal, result=_vibe_whoami()
        )
        enriched = await adapter._enrich_auth_turn_failure(previous, failed)
        assert enriched.latest_turn is not None
        assert enriched.latest_turn.error is not None
        assert enriched.latest_turn.error.code == TurnErrorCode.INVALID_API_KEY
        assert (
            enriched.latest_turn.error.oidc_recovery is OidcRecoveryKind.STORED_API_KEY
        )

        # Mutation gap (c): non-Mistral details["provider"] returns None even
        # when the active model is Mistral with an eligible Vibe key!
        for foreign_provider in ("openai", "unknown-third-party"):
            adapter._enriched_auth_turn_error = None
            foreign_failed = _session_state(
                session_id=adapter.session_id,
                turn_id=f"turn-{foreign_provider}",
                status=PublicTurnStatus.FAILED,
                error=PublicError(
                    code=TurnErrorCode.INVALID_API_KEY,
                    message="Invalid API key",
                    details={"provider": foreign_provider, "httpStatus": 401},
                ),
            )
            foreign_result = await adapter._enrich_auth_turn_failure(
                previous, foreign_failed
            )
            assert foreign_result.latest_turn is not None
            assert foreign_result.latest_turn.error is not None
            assert foreign_result.latest_turn.error.oidc_recovery is None

        # Disk cache fallback when in-memory cache is empty.
        adapter._enriched_auth_turn_error = None
        adapter._context.whoami_cache.evict(principal)
        store_cached_whoami(principal, _vibe_whoami())
        from_disk = await adapter._enrich_auth_turn_failure(previous, failed)
        assert from_disk.latest_turn is not None
        assert from_disk.latest_turn.error is not None
        assert (
            from_disk.latest_turn.error.oidc_recovery is OidcRecoveryKind.STORED_API_KEY
        )

        # PAYG workspace key in session cache -> excluded (None).
        adapter._enriched_auth_turn_error = None
        adapter._context.whoami_cache.populate(
            base_url=config.console_base_url,
            principal=principal,
            result=_vibe_whoami(
                plan_type=AccountPlanKind.API, api_key_scope="workspace"
            ),
        )
        payg = await adapter._enrich_auth_turn_failure(previous, failed)
        assert payg.latest_turn is not None
        assert payg.latest_turn.error is not None
        assert payg.latest_turn.error.oidc_recovery is None

    # Explicit shell MISTRAL_API_KEY in SessionEnvironment -> excluded.
    adapter._enriched_auth_turn_error = None
    adapter._context.whoami_cache.populate(
        base_url=config.console_base_url, principal=principal, result=_vibe_whoami()
    )
    adapter._context = replace(
        adapter._context,
        environment=SessionEnvironment(
            vars={OIDC_RECOVERY_ENV_VAR: "true", "MISTRAL_API_KEY": "shell-key"},
            cwd=tmp_path,
        ),
    )
    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        excluded = await adapter._enrich_auth_turn_failure(previous, failed)

    assert excluded.latest_turn is not None
    assert excluded.latest_turn.error is not None
    assert excluded.latest_turn.error.oidc_recovery is None


@pytest.mark.asyncio
async def test_setup_oidc_start_trigger_recovery_tags_onboarding_telemetry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``setup/oidc-start`` with ``trigger: "recovery"`` tags sign-in telemetry
    so ``vibe.onboarding_sign_in.done`` distinguishes recovery from ``vibe --setup``.
    """
    from typing import Literal
    from unittest.mock import MagicMock

    from vibe.app_server._connection_protocol import ClientInfo
    from vibe.app_server._setup_oidc import SetupOidcHandler
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore
    from vibe.setup.auth._oidc_service import OidcAttempt, OidcService

    _clean_env(monkeypatch, tmp_path)
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    oidc_config = OidcConfig.from_env()
    emitted: list[tuple[str, dict[str, Any]]] = []
    fake_telemetry = MagicMock()
    fake_telemetry.current_auth_telemetry.return_value = MagicMock(
        auth_mechanism="oidc"
    )
    fake_telemetry.send_telemetry_event.side_effect = lambda name, props: (
        emitted.append((name, props))
    )
    fake_telemetry.aclose = AsyncMock()

    class _FakeService(OidcService):
        def __init__(self) -> None:
            super().__init__(OidcClient(oidc_config), OidcCredentialStore())
            self._next = OidcAttempt(attempt_id="rec-tel-1", flow="browser")

        async def start(
            self,
            *,
            flow: Literal["auto", "browser", "device"] | None = None,
            delegated: bool = False,
        ) -> OidcAttempt:
            del flow, delegated
            self._attempt = self._next
            if self.on_attempt_started is not None:
                self.on_attempt_started(self._next)
            return self._next

        def finish(self) -> None:
            self._next.status = "completed"
            self._notify_attempt_done(self._next)

    service = _FakeService()
    handler = SetupOidcHandler(telemetry_factory=AsyncMock(return_value=fake_telemetry))
    handler._service = service
    cli_client = ClientInfo(name="vibe-rs", version="1.0.0", entrypoint="cli")

    await handler.dispatch(
        "setup/oidc-start", {"trigger": "recovery"}, client_info=cli_client
    )
    service.finish()

    done_events = [
        props for name, props in emitted if name == "vibe.onboarding_sign_in.done"
    ]
    assert len(done_events) == 1
    assert done_events[0]["trigger"] == "recovery"
    assert done_events[0]["status"] == "success"

    # Plain setup/oidc-start without trigger omits "trigger".
    emitted.clear()
    service._next = OidcAttempt(attempt_id="setup-tel-1", flow="browser")
    await handler.dispatch("setup/oidc-start", {}, client_info=cli_client)
    service.finish()
    setup_done = [
        props for name, props in emitted if name == "vibe.onboarding_sign_in.done"
    ]
    assert len(setup_done) == 1
    assert "trigger" not in setup_done[0]


@pytest.mark.asyncio
async def test_live_session_credential_service_rebinds_to_new_oidc_token_after_401_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """After a 401 on a stored API key (withheld in ``_rejected``), completing
    ``setup/oidc-start`` + ``setup/oidc-poll`` immediately rebinds the live
    session's ``ProviderCredentialService`` so the very next turn resolves the
    fresh OIDC token without stale-key or rejection residue.
    """
    import time
    from typing import Literal

    from vibe.app_server._connection_credentials import ConnectionCredentials
    from vibe.app_server._connection_protocol import ClientInfo
    from vibe.app_server._credential_selection import ConnectionCredentialSelection
    from vibe.app_server._provider_credentials import (
        ProviderAuthRequired,
        ProviderCredentialService,
        ProviderCredentialSnapshot,
    )
    from vibe.app_server._setup_oidc import SetupOidcHandler
    from vibe.setup.auth._auth_mechanism import AuthMechanism, AuthMechanismSource
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore
    from vibe.setup.auth._oidc_service import OidcAttempt, OidcService

    _clean_env(monkeypatch, tmp_path)
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    orchestrator = FakeConfigOrchestrator(config)
    tenants = OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1", "ws-1")))
    selection = ConnectionCredentialSelection(
        client=ClientInfo(name="vibe-rs", version="1.0.0", entrypoint="cli"),
        connection=None,
        tenants=tenants,
        cli_mechanism=AuthMechanism.API_KEY,
        cli_mechanism_source=AuthMechanismSource.EXPLICIT,
    )
    conn_creds = ConnectionCredentials()
    conn_creds.bind(selection)

    service = ProviderCredentialService(
        orchestrator,  # type: ignore[arg-type]
        platform_credentials=conn_creds,
        environment=SessionEnvironment(
            vars={"VIBE_TOKEN_STORE": "memory"}, cwd=tmp_path
        ),
    )

    # Seed a stored API key in $VIBE_HOME/.env and simulate Turn 1 hitting 401.
    (tmp_path / ".env").write_text("MISTRAL_API_KEY=revoked-key\n", encoding="utf-8")
    turn1 = await service.resolve()
    assert isinstance(turn1, ProviderCredentialSnapshot)
    assert turn1.headers.get("Authorization") == "Bearer revoked-key"

    await service.reject(observed_revision=turn1.revision, reason="http_unauthorized")
    withheld = await service.resolve()
    assert isinstance(withheld, ProviderAuthRequired)
    assert withheld.reason == "rejected"

    # Now run setup/oidc-start (trigger: recovery) + setup/oidc-poll.
    token_store = OidcCredentialStore()
    oidc_config = OidcConfig.from_env()

    class _FakeOidcService(OidcService):
        def __init__(self) -> None:
            super().__init__(OidcClient(oidc_config), token_store)
            self._attempt_obj = OidcAttempt(attempt_id="rec-1", flow="browser")

        async def start(
            self,
            *,
            flow: Literal["auto", "browser", "device"] | None = None,
            delegated: bool = False,
        ) -> OidcAttempt:
            del flow, delegated
            self._attempt = self._attempt_obj
            return self._attempt_obj

        async def complete(self, token_value: str) -> None:
            tokens = OidcTokens(
                issuer=oidc_config.issuer,
                client_id=oidc_config.client_id,
                audience=oidc_config.audience,
                subject="user-1",
                access_token=SecretStr(f"access-{token_value}"),
                id_token=SecretStr(token_value),
                refresh_token=SecretStr(f"refresh-{token_value}"),
                expires_at=time.time() + 3600,
                id_token_expires_at=time.time() + 3600,
                session_id=f"session-{token_value}",
            )
            await self._save_and_notify_credentials(tokens)
            self._attempt_obj.status = "completed"
            self._notify_attempt_done(self._attempt_obj)

    oidc_service = _FakeOidcService()
    oidc_service.on_credentials_changed = selection.invalidate_cli_oidc
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=selection.select_mechanism,
        on_credentials_changed=selection.invalidate_cli_oidc,
    )
    handler._service = oidc_service
    cli_client = ClientInfo(name="vibe-rs", version="1.0.0", entrypoint="cli")

    await handler.dispatch(
        "setup/oidc-start", {"trigger": "recovery"}, client_info=cli_client
    )
    await oidc_service.complete("fresh-oidc-token-1")
    poll = await handler.dispatch(
        "setup/oidc-poll", {"attemptId": "rec-1"}, client_info=cli_client
    )
    assert poll.model_dump(by_alias=True)["cliAuthMechanism"] == "oidc"
    # Stored key in $VIBE_HOME/.env was NOT deleted by recovery.
    assert "revoked-key" in (tmp_path / ".env").read_text(encoding="utf-8")

    # Turn 2 in the SAME live session immediately resolves the fresh OIDC token.
    turn2 = await service.resolve()
    assert isinstance(turn2, ProviderCredentialSnapshot)
    assert turn2.headers.get("Authorization") == "Bearer fresh-oidc-token-1"

    # Second 401 -> second recovery with a brand-new OIDC token -> Turn 3 succeeds too.
    await service.reject(observed_revision=turn2.revision, reason="http_unauthorized")
    oidc_service._attempt_obj = OidcAttempt(attempt_id="rec-2", flow="browser")
    await handler.dispatch(
        "setup/oidc-start", {"trigger": "recovery"}, client_info=cli_client
    )
    await oidc_service.complete("fresh-oidc-token-2")
    await handler.dispatch(
        "setup/oidc-poll", {"attemptId": "rec-2"}, client_info=cli_client
    )
    turn3 = await service.resolve()
    assert isinstance(turn3, ProviderCredentialSnapshot)
    assert turn3.headers.get("Authorization") == "Bearer fresh-oidc-token-2"


@pytest.mark.asyncio
async def test_startup_account_read_401_clears_whoami_and_preserves_turn_401_oidc_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Startup ``account/read`` 401 wipes cached whoami (memory + disk) and
    stale plan telemetry, yet a subsequent turn 401 with the same revoked
    legacy Vibe key still attaches ``oidcRecovery: "stored_api_key"``.
    """
    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )
    from vibe.app_server._unified_harness_backend_adapter import _UnifiedAccountHost
    from vibe.core.experiments.models import ExperimentAttributes, ExperimentSurface
    from vibe.setup.auth.whoami import load_cached_whoami

    _clean_env(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text(
        "MISTRAL_API_KEY=revoked-vibe-key\n", encoding="utf-8"
    )
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    api_creds = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    principal = await credential_principal(api_creds, config.console_base_url)
    assert principal is not None

    adapter = _inert_adapter(
        _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
    )
    adapter._context = replace(
        adapter._context,
        config_orchestrator=FakeConfigOrchestrator(config),
        platform_credentials=lambda _env_var: api_creds,
        environment=SessionEnvironment(
            vars={OIDC_RECOVERY_ENV_VAR: "true"}, cwd=tmp_path
        ),
    )
    adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]

    # Seed in-memory whoami, disk whoami, fallback plan, and experiment plan.
    whoami = _vibe_whoami()
    store_cached_whoami(principal, whoami)
    adapter._context.whoami_cache.populate(
        base_url=config.console_base_url, principal=principal, result=whoami
    )
    adapter._context.user_plan_fallback.value = "pro"
    adapter._context.experiment_manager.set_attributes(
        ExperimentAttributes(
            userId="user-1",
            entrypoint="cli",
            harness=ExperimentSurface.UNIFIED,
            agent_version="0.0.0",
            os="darwin",
            planType="CHAT",
            planName="INDIVIDUAL",
        )
    )

    controller = AccountController(
        _UnifiedAccountHost(adapter._context),
        _UnauthorizedGateway(),
        billing_gateway=_NoBilling(),
        credentials=lambda _env_var: api_creds,
        client_entrypoint=lambda: "cli",
    )

    previous = _session_state(
        session_id=adapter.session_id, status=PublicTurnStatus.IN_PROGRESS, error=None
    )
    failed = _session_state(
        session_id=adapter.session_id,
        status=PublicTurnStatus.FAILED,
        error=PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message="Invalid API key",
            details={"provider": "mistral", "httpStatus": 401},
        ),
    )

    with (
        patch(
            "vibe.setup.auth._oidc_recovery.configured_token_store",
            return_value=TokenStoreKind.KEYRING,
        ),
        patch(
            "vibe.app_server._provider_auth.probe_keyring",
            side_effect=lambda _env: __import__(
                "vibe.app_server._provider_auth", fromlist=["SourceProbe"]
            ).SourceProbe(),
        ),
    ):
        startup_view = await controller.read()
        assert startup_view.status is AccountStatus.UNAUTHORIZED
        assert startup_view.oidc_recovery is OidcRecoveryKind.STORED_API_KEY

        # Stale whoami & plan are cleared from memory, disk, fallback, and telemetry.
        assert (
            adapter._context.whoami_cache.peek(
                base_url=config.console_base_url, principal=principal
            )
            is None
        )
        assert load_cached_whoami(principal) is None
        assert adapter._context.user_plan_fallback.value is None
        attrs = adapter._context.experiment_manager.attributes()
        assert attrs is not None
        assert attrs.planType is None
        assert attrs.planName is None

        # User dismissed/missed the startup prompt and sent a turn -> 401 STILL offers recovery.
        enriched = await adapter._enrich_auth_turn_failure(previous, failed)
        assert enriched.latest_turn is not None
        assert enriched.latest_turn.error is not None
        assert (
            enriched.latest_turn.error.oidc_recovery is OidcRecoveryKind.STORED_API_KEY
        )
        assert (
            enriched.latest_turn.error.model_dump(mode="json", by_alias=True)[
                "oidcRecovery"
            ]
            == "stored_api_key"
        )

        # A follow-up account/read 401 for the same key also retains eligibility.
        second_view = await controller.read()
        assert second_view.status is AccountStatus.UNAUTHORIZED
        assert second_view.oidc_recovery is OidcRecoveryKind.STORED_API_KEY


@pytest.mark.asyncio
async def test_startup_account_read_401_eligibility_fails_closed_on_key_swap_and_payg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Recorded startup 401 recovery eligibility is strictly principal-scoped:
    swapping to a different key or holding a PAYG ``workspace`` key fails closed
    with ``oidcRecovery: None``.
    """
    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )
    from vibe.app_server._unified_harness_backend_adapter import _UnifiedAccountHost
    from vibe.setup.auth.whoami import load_cached_whoami

    _clean_env(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text("MISTRAL_API_KEY=revoked-vibe-a\n", encoding="utf-8")
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    api_creds = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    principal_vibe = await credential_principal(api_creds, config.console_base_url)
    assert principal_vibe is not None

    adapter = _inert_adapter(
        _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
    )
    adapter._context = replace(
        adapter._context,
        config_orchestrator=FakeConfigOrchestrator(config),
        platform_credentials=lambda _env_var: api_creds,
        environment=SessionEnvironment(
            vars={OIDC_RECOVERY_ENV_VAR: "true"}, cwd=tmp_path
        ),
    )
    adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]
    store_cached_whoami(principal_vibe, _vibe_whoami())

    controller = AccountController(
        _UnifiedAccountHost(adapter._context),
        _UnauthorizedGateway(),
        billing_gateway=_NoBilling(),
        credentials=lambda _env_var: api_creds,
        client_entrypoint=lambda: "cli",
    )

    previous = _session_state(
        session_id=adapter.session_id, status=PublicTurnStatus.IN_PROGRESS, error=None
    )
    failed = _session_state(
        session_id=adapter.session_id,
        status=PublicTurnStatus.FAILED,
        error=PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message="Invalid API key",
            details={"provider": "mistral", "httpStatus": 401},
        ),
    )

    with (
        patch(
            "vibe.setup.auth._oidc_recovery.configured_token_store",
            return_value=TokenStoreKind.KEYRING,
        ),
        patch(
            "vibe.app_server._provider_auth.probe_keyring",
            side_effect=lambda _env: __import__(
                "vibe.app_server._provider_auth", fromlist=["SourceProbe"]
            ).SourceProbe(),
        ),
    ):
        # 1. Startup 401 records eligibility for principal_vibe.
        startup_view = await controller.read()
        assert startup_view.oidc_recovery is OidcRecoveryKind.STORED_API_KEY

        # 2. Swap to a different key -> principal differs -> fails closed and clears stale record.
        (tmp_path / ".env").write_text(
            "MISTRAL_API_KEY=other-key-b\n", encoding="utf-8"
        )
        principal_other = await credential_principal(api_creds, config.console_base_url)
        assert principal_other is not None
        assert principal_other != principal_vibe

        swapped = await adapter._enrich_auth_turn_failure(previous, failed)
        assert swapped.latest_turn is not None
        assert swapped.latest_turn.error is not None
        assert swapped.latest_turn.error.oidc_recovery is None
        assert adapter._context.oidc_recovery_eligibility.get(principal_vibe) is None

        # 3. PAYG workspace key hits startup 401 -> cleared whoami and fails closed on turn 401.
        (tmp_path / ".env").write_text("MISTRAL_API_KEY=payg-key-c\n", encoding="utf-8")
        principal_payg = await credential_principal(api_creds, config.console_base_url)
        assert principal_payg is not None
        store_cached_whoami(
            principal_payg,
            _vibe_whoami(plan_type=AccountPlanKind.API, api_key_scope="workspace"),
        )
        payg_view = await controller.read()
        assert payg_view.status is AccountStatus.UNAUTHORIZED
        assert payg_view.oidc_recovery is None
        assert load_cached_whoami(principal_payg) is None

        adapter._enriched_auth_turn_error = None
        payg_turn = await adapter._enrich_auth_turn_failure(
            previous,
            _session_state(
                session_id=adapter.session_id,
                turn_id="turn-payg",
                status=PublicTurnStatus.FAILED,
                error=PublicError(
                    code=TurnErrorCode.INVALID_API_KEY,
                    message="Invalid API key",
                    details={"provider": "mistral", "httpStatus": 401},
                ),
            ),
        )
        assert payg_turn.latest_turn is not None
        assert payg_turn.latest_turn.error is not None
        assert payg_turn.latest_turn.error.oidc_recovery is None


@pytest.mark.asyncio
async def test_startup_account_read_401_waits_for_growthbook_before_evaluating_oidc_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Startup ``account/read`` 401 must await ``experiments_init_gate`` (via
    ``clear_account_whoami``) before evaluating GrowthBook's
    ``vibe_cli_oidc_recovery`` rollout flag so an in-flight experiments init
    does not race ``account/read`` and silently drop recovery for both startup
    and subsequent turn 401s.
    """
    import asyncio

    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )
    from vibe.app_server._unified_harness_backend_adapter import _UnifiedAccountHost
    from vibe.setup.auth.whoami import load_cached_whoami

    _clean_env(monkeypatch, tmp_path, enable_recovery=False)
    (tmp_path / ".env").write_text(
        "MISTRAL_API_KEY=revoked-vibe-gb-race\n", encoding="utf-8"
    )
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    orchestrator = FakeConfigOrchestrator(config)
    api_creds = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    principal = await credential_principal(api_creds, config.console_base_url)
    assert principal is not None

    adapter = _inert_adapter(
        _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
    )
    adapter._context = replace(
        adapter._context,
        config_orchestrator=orchestrator,
        platform_credentials=lambda _env_var: api_creds,
        environment=SessionEnvironment(vars={}, cwd=tmp_path),
    )
    adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]
    store_cached_whoami(principal, _vibe_whoami())

    async def delayed_growthbook_init() -> None:
        await asyncio.sleep(0)
        layer = GrowthbookLayer()
        layer.set_variants({ExperimentName.OIDC_RECOVERY.value: True})
        orchestrator.insert_layer(layer, 0)

    init_task = asyncio.create_task(delayed_growthbook_init())
    adapter._context.experiments_init_gate.track(init_task)

    controller = AccountController(
        _UnifiedAccountHost(adapter._context),
        _UnauthorizedGateway(),
        billing_gateway=_NoBilling(),
        credentials=lambda _env_var: api_creds,
        client_entrypoint=lambda: "cli",
    )

    previous = _session_state(
        session_id=adapter.session_id, status=PublicTurnStatus.IN_PROGRESS, error=None
    )
    failed = _session_state(
        session_id=adapter.session_id,
        status=PublicTurnStatus.FAILED,
        error=PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message="Invalid API key",
            details={"provider": "mistral", "httpStatus": 401},
        ),
    )

    with (
        patch(
            "vibe.setup.auth._oidc_recovery.configured_token_store",
            return_value=TokenStoreKind.KEYRING,
        ),
        patch(
            "vibe.app_server._provider_auth.probe_keyring",
            side_effect=lambda _env: __import__(
                "vibe.app_server._provider_auth", fromlist=["SourceProbe"]
            ).SourceProbe(),
        ),
    ):
        startup_view = await controller.read()
        await init_task
        assert startup_view.status is AccountStatus.UNAUTHORIZED
        assert startup_view.oidc_recovery is OidcRecoveryKind.STORED_API_KEY
        assert load_cached_whoami(principal) is None

        enriched = await adapter._enrich_auth_turn_failure(previous, failed)
        assert enriched.latest_turn is not None
        assert enriched.latest_turn.error is not None
        assert (
            enriched.latest_turn.error.oidc_recovery is OidcRecoveryKind.STORED_API_KEY
        )


@pytest.mark.asyncio
async def test_expired_whoami_ttl_still_recovers_vibe_key_and_clears_stale_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Vibe-scoped key seen >6h ago (expired ``whoami_cache.json`` TTL) still
    gets ``stored_api_key`` recovery on both startup 401 and mid-session turn
    401 while still clearing stale plan/telemetry on 401.
    """
    import json

    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )
    from vibe.app_server._unified_harness_backend_adapter import _UnifiedAccountHost
    from vibe.core.experiments.models import ExperimentAttributes, ExperimentSurface
    from vibe.core.paths import WHOAMI_CACHE_FILE
    from vibe.setup.auth.whoami import (
        _WHOAMI_CACHE_TTL_SECONDS,
        load_api_key_scope,
        load_cached_whoami,
    )

    _clean_env(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text(
        "MISTRAL_API_KEY=revoked-vibe-expired-ttl\n", encoding="utf-8"
    )
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    api_creds = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    principal = await credential_principal(api_creds, config.console_base_url)
    assert principal is not None

    # Seed whoami from >6 hours ago so whoami_cache.json TTL has expired.
    store_cached_whoami(principal, _vibe_whoami())
    entries = json.loads(WHOAMI_CACHE_FILE.path.read_text(encoding="utf-8"))
    entries[principal]["stored_at_timestamp"] -= _WHOAMI_CACHE_TTL_SECONDS + 3600
    WHOAMI_CACHE_FILE.path.write_text(json.dumps(entries), encoding="utf-8")
    assert load_cached_whoami(principal) is None
    assert load_api_key_scope(principal) is not None

    def _fresh_adapter():
        adapter = _inert_adapter(
            _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
        )
        adapter._context = replace(
            adapter._context,
            config_orchestrator=FakeConfigOrchestrator(config),
            platform_credentials=lambda _env_var: api_creds,
            environment=SessionEnvironment(
                vars={OIDC_RECOVERY_ENV_VAR: "true"}, cwd=tmp_path
            ),
        )
        adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]
        return adapter

    with (
        patch(
            "vibe.setup.auth._oidc_recovery.configured_token_store",
            return_value=TokenStoreKind.KEYRING,
        ),
        patch(
            "vibe.app_server._provider_auth.probe_keyring",
            side_effect=lambda _env: __import__(
                "vibe.app_server._provider_auth", fromlist=["SourceProbe"]
            ).SourceProbe(),
        ),
    ):
        # 1. Mid-session turn 401 on a fresh adapter with NO prior account/read.
        turn_adapter = _fresh_adapter()
        previous = _session_state(
            session_id=turn_adapter.session_id,
            status=PublicTurnStatus.IN_PROGRESS,
            error=None,
        )
        failed = _session_state(
            session_id=turn_adapter.session_id,
            status=PublicTurnStatus.FAILED,
            error=PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Invalid API key",
                details={"provider": "mistral", "httpStatus": 401},
            ),
        )
        enriched = await turn_adapter._enrich_auth_turn_failure(previous, failed)
        assert enriched.latest_turn is not None
        assert enriched.latest_turn.error is not None
        assert (
            enriched.latest_turn.error.oidc_recovery is OidcRecoveryKind.STORED_API_KEY
        )

        # 2. Startup account/read 401 still recovers AND still clears stale plan/telemetry.
        startup_adapter = _fresh_adapter()
        startup_adapter._context.user_plan_fallback.value = "Pro"
        startup_adapter._context.experiment_manager.set_attributes(
            ExperimentAttributes(
                userId="user-stale",
                entrypoint="cli",
                harness=ExperimentSurface.UNIFIED,
                agent_version="0.0.0",
                os="darwin",
                planType="CHAT",
                planName="INDIVIDUAL",
                customerId="cust-stale",
                organizationKind="B",
            )
        )
        controller = AccountController(
            _UnifiedAccountHost(startup_adapter._context),
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            credentials=lambda _env_var: api_creds,
            client_entrypoint=lambda: "cli",
        )
        startup_view = await controller.read()
        assert startup_view.status is AccountStatus.UNAUTHORIZED
        assert startup_view.plan is None
        assert startup_view.oidc_recovery is OidcRecoveryKind.STORED_API_KEY
        assert load_cached_whoami(principal) is None
        assert startup_adapter._context.user_plan_fallback.value is None
        attrs = startup_adapter._context.experiment_manager.attributes()
        assert attrs is not None
        assert attrs.planType is None
        assert attrs.planName is None
        assert attrs.customerId is None
        assert attrs.organizationKind is None


@pytest.mark.asyncio
async def test_multi_launch_401_still_recovers_after_launch_1_clears_whoami_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Across two separate launches where launch 1 hits startup 401 and clears
    ``whoami_cache.json``, launch 2 (fresh caches, no ``whoami_cache.json``)
    still gets ``stored_api_key`` recovery on both startup 401 and turn 401.
    """
    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )
    from vibe.app_server._unified_harness_backend_adapter import _UnifiedAccountHost
    from vibe.setup.auth.whoami import load_cached_whoami

    _clean_env(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text(
        "MISTRAL_API_KEY=revoked-vibe-multi-launch\n", encoding="utf-8"
    )
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    api_creds = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    principal = await credential_principal(api_creds, config.console_base_url)
    assert principal is not None
    store_cached_whoami(principal, _vibe_whoami())

    def _new_launch():
        adapter = _inert_adapter(
            _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
        )
        adapter._context = replace(
            adapter._context,
            config_orchestrator=FakeConfigOrchestrator(config),
            platform_credentials=lambda _env_var: api_creds,
            environment=SessionEnvironment(
                vars={OIDC_RECOVERY_ENV_VAR: "true"}, cwd=tmp_path
            ),
        )
        adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]
        controller = AccountController(
            _UnifiedAccountHost(adapter._context),
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            credentials=lambda _env_var: api_creds,
            client_entrypoint=lambda: "cli",
        )
        return adapter, controller

    with (
        patch(
            "vibe.setup.auth._oidc_recovery.configured_token_store",
            return_value=TokenStoreKind.KEYRING,
        ),
        patch(
            "vibe.app_server._provider_auth.probe_keyring",
            side_effect=lambda _env: __import__(
                "vibe.app_server._provider_auth", fromlist=["SourceProbe"]
            ).SourceProbe(),
        ),
    ):
        # Launch 1: startup 401 clears whoami_cache.json.
        _adapter_1, controller_1 = _new_launch()
        view_1 = await controller_1.read()
        assert view_1.status is AccountStatus.UNAUTHORIZED
        assert view_1.oidc_recovery is OidcRecoveryKind.STORED_API_KEY
        assert load_cached_whoami(principal) is None

        # Launch 2: brand-new process/context with empty caches and no whoami_cache.json.
        adapter_2, controller_2 = _new_launch()
        assert adapter_2._context.oidc_recovery_eligibility.get(principal) is None
        view_2 = await controller_2.read()
        assert view_2.status is AccountStatus.UNAUTHORIZED
        assert view_2.oidc_recovery is OidcRecoveryKind.STORED_API_KEY

        # Launch 3: brand-new process hitting a turn 401 directly with no account/read.
        adapter_3, _controller_3 = _new_launch()
        previous = _session_state(
            session_id=adapter_3.session_id,
            status=PublicTurnStatus.IN_PROGRESS,
            error=None,
        )
        failed = _session_state(
            session_id=adapter_3.session_id,
            status=PublicTurnStatus.FAILED,
            error=PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Invalid API key",
                details={"provider": "mistral", "httpStatus": 401},
            ),
        )
        enriched = await adapter_3._enrich_auth_turn_failure(previous, failed)
        assert enriched.latest_turn is not None
        assert enriched.latest_turn.error is not None
        assert (
            enriched.latest_turn.error.oidc_recovery is OidcRecoveryKind.STORED_API_KEY
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plan_type", "api_key_scope", "organization_kind"),
    [
        (AccountPlanKind.API, "workspace", None),
        (AccountPlanKind.MISTRAL_CODE, "codestral", None),
        (AccountPlanKind.CHAT, "admin", None),
        (AccountPlanKind.CHAT, "unknown", None),
        (AccountPlanKind.CHAT, "vibe", "P"),
    ],
)
async def test_expired_whoami_ineligible_key_still_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    plan_type: AccountPlanKind,
    api_key_scope: str,
    organization_kind: str | None,
) -> None:
    """A ``workspace`` / ``codestral`` / ``admin`` / ``unknown`` / private-org
    key seen >6h ago still fails closed (``None``) on startup and turn 401s.
    """
    import json

    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )
    from vibe.app_server._unified_harness_backend_adapter import _UnifiedAccountHost
    from vibe.core.paths import WHOAMI_CACHE_FILE
    from vibe.setup.auth.whoami import _WHOAMI_CACHE_TTL_SECONDS, load_cached_whoami

    _clean_env(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text(
        f"MISTRAL_API_KEY=revoked-{api_key_scope}-{organization_kind}\n",
        encoding="utf-8",
    )
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    api_creds = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    principal = await credential_principal(api_creds, config.console_base_url)
    assert principal is not None

    store_cached_whoami(
        principal,
        _vibe_whoami(
            plan_type=plan_type,
            api_key_scope=api_key_scope,
            organization_kind=organization_kind,
        ),
    )
    entries = json.loads(WHOAMI_CACHE_FILE.path.read_text(encoding="utf-8"))
    entries[principal]["stored_at_timestamp"] -= _WHOAMI_CACHE_TTL_SECONDS + 3600
    WHOAMI_CACHE_FILE.path.write_text(json.dumps(entries), encoding="utf-8")
    assert load_cached_whoami(principal) is None

    adapter = _inert_adapter(
        _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
    )
    adapter._context = replace(
        adapter._context,
        config_orchestrator=FakeConfigOrchestrator(config),
        platform_credentials=lambda _env_var: api_creds,
        environment=SessionEnvironment(
            vars={OIDC_RECOVERY_ENV_VAR: "true"}, cwd=tmp_path
        ),
    )
    adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]
    controller = AccountController(
        _UnifiedAccountHost(adapter._context),
        _UnauthorizedGateway(),
        billing_gateway=_NoBilling(),
        credentials=lambda _env_var: api_creds,
        client_entrypoint=lambda: "cli",
    )
    previous = _session_state(
        session_id=adapter.session_id, status=PublicTurnStatus.IN_PROGRESS, error=None
    )
    failed = _session_state(
        session_id=adapter.session_id,
        status=PublicTurnStatus.FAILED,
        error=PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message="Invalid API key",
            details={"provider": "mistral", "httpStatus": 401},
        ),
    )

    with (
        patch(
            "vibe.setup.auth._oidc_recovery.configured_token_store",
            return_value=TokenStoreKind.KEYRING,
        ),
        patch(
            "vibe.app_server._provider_auth.probe_keyring",
            side_effect=lambda _env: __import__(
                "vibe.app_server._provider_auth", fromlist=["SourceProbe"]
            ).SourceProbe(),
        ),
    ):
        startup_view = await controller.read()
        assert startup_view.status is AccountStatus.UNAUTHORIZED
        assert startup_view.oidc_recovery is None

        enriched = await adapter._enrich_auth_turn_failure(previous, failed)
        assert enriched.latest_turn is not None
        assert enriched.latest_turn.error is not None
        assert enriched.latest_turn.error.oidc_recovery is None


@pytest.mark.asyncio
async def test_swapped_api_key_does_not_inherit_persisted_scope_classification(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Swapping to a different API key (different principal) does not inherit
    the prior principal's persisted scope classification and fails closed.
    """
    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )
    from vibe.app_server._unified_harness_backend_adapter import _UnifiedAccountHost
    from vibe.core.paths import API_KEY_SCOPE_CACHE_FILE
    from vibe.setup.auth.api_key_persistence import persist_api_key
    from vibe.setup.auth.whoami import clear_cached_whoami, load_api_key_scope

    _clean_env(monkeypatch, tmp_path)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    (tmp_path / ".env").write_text(
        "MISTRAL_API_KEY=old-vibe-key-principal-a\n", encoding="utf-8"
    )
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    provider = config.get_mistral_provider()
    assert provider is not None
    api_creds = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    principal_a = await credential_principal(api_creds, config.console_base_url)
    assert principal_a is not None
    store_cached_whoami(principal_a, _vibe_whoami())
    clear_cached_whoami(principal_a)
    assert load_api_key_scope(principal_a) is not None

    # Direct swap in .env to an unseen key (different principal) fails closed.
    (tmp_path / ".env").write_text(
        "MISTRAL_API_KEY=brand-new-key-principal-b\n", encoding="utf-8"
    )
    principal_b = await credential_principal(api_creds, config.console_base_url)
    assert principal_b is not None
    assert principal_b != principal_a
    assert load_api_key_scope(principal_b) is None

    adapter = _inert_adapter(
        _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
    )
    adapter._context = replace(
        adapter._context,
        config_orchestrator=FakeConfigOrchestrator(config),
        platform_credentials=lambda _env_var: api_creds,
        environment=SessionEnvironment(
            vars={OIDC_RECOVERY_ENV_VAR: "true"}, cwd=tmp_path
        ),
    )
    adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]
    controller = AccountController(
        _UnifiedAccountHost(adapter._context),
        _UnauthorizedGateway(),
        billing_gateway=_NoBilling(),
        credentials=lambda _env_var: api_creds,
        client_entrypoint=lambda: "cli",
    )
    previous = _session_state(
        session_id=adapter.session_id, status=PublicTurnStatus.IN_PROGRESS, error=None
    )
    failed = _session_state(
        session_id=adapter.session_id,
        status=PublicTurnStatus.FAILED,
        error=PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message="Invalid API key",
            details={"provider": "mistral", "httpStatus": 401},
        ),
    )

    with (
        patch(
            "vibe.setup.auth._oidc_recovery.configured_token_store",
            return_value=TokenStoreKind.KEYRING,
        ),
        patch(
            "vibe.app_server._provider_auth.probe_keyring",
            side_effect=lambda _env: __import__(
                "vibe.app_server._provider_auth", fromlist=["SourceProbe"]
            ).SourceProbe(),
        ),
    ):
        startup_view = await controller.read()
        assert startup_view.status is AccountStatus.UNAUTHORIZED
        assert startup_view.oidc_recovery is None

        enriched = await adapter._enrich_auth_turn_failure(previous, failed)
        assert enriched.latest_turn is not None
        assert enriched.latest_turn.error is not None
        assert enriched.latest_turn.error.oidc_recovery is None

    # Saving a different key via persist_api_key clears the stale prior scope file.
    assert API_KEY_SCOPE_CACHE_FILE.path.exists()
    outcome = persist_api_key(
        provider,
        "brand-new-key-principal-c",
        orchestrator=FakeConfigOrchestrator(config),
    )
    assert outcome == "completed"
    assert not API_KEY_SCOPE_CACHE_FILE.path.exists()


@pytest.mark.asyncio
async def test_turn_401_waits_for_experiments_init_gate_before_evaluating_oidc_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A turn 401 arriving while GrowthBook initialization is still in flight
    awaits ``experiments_init_gate`` instead of failing closed and caching a
    ``sign_in_expired`` error without ``oidcRecovery``.
    """
    import asyncio

    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )

    _clean_env(monkeypatch, tmp_path, enable_recovery=False)
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    orchestrator = FakeConfigOrchestrator(config)
    oidc_creds = _oidc_provider()

    adapter = _inert_adapter(
        _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
    )
    adapter._context = replace(
        adapter._context,
        config_orchestrator=orchestrator,
        platform_credentials=lambda _env_var: oidc_creds,
        environment=SessionEnvironment(vars={}, cwd=tmp_path),
    )
    adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]

    gate_release = asyncio.Event()

    async def _slow_experiments_init() -> None:
        await gate_release.wait()
        layer = GrowthbookLayer()
        layer.set_variants({ExperimentName.OIDC_RECOVERY.value: True})
        orchestrator.insert_layer(layer, 0)

    init_task = asyncio.create_task(_slow_experiments_init())
    adapter._context.experiments_init_gate.track(init_task)

    previous = _session_state(
        session_id=adapter.session_id, status=PublicTurnStatus.IN_PROGRESS, error=None
    )
    failed = _session_state(
        session_id=adapter.session_id,
        status=PublicTurnStatus.FAILED,
        error=PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message="Invalid API key",
            details={"provider": "mistral", "httpStatus": 401},
        ),
    )

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        enrich_task = asyncio.create_task(
            adapter._enrich_auth_turn_failure(previous, failed)
        )
        await asyncio.sleep(0)
        assert not enrich_task.done()
        gate_release.set()
        enriched = await enrich_task

    assert enriched.latest_turn is not None
    assert enriched.latest_turn.error is not None
    assert enriched.latest_turn.error.code == TurnErrorCode.SIGN_IN_EXPIRED
    assert enriched.latest_turn.error.oidc_recovery is OidcRecoveryKind.EXPIRED_SIGN_IN


@pytest.mark.asyncio
async def test_detached_cli_oidc_401_re_evaluates_recovery_when_cli_attaches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A ``cli_oidc`` 401 failing while no client is attached refines to
    ``sign_in_expired`` without caching away recovery; once a CLI client
    attaches, the same turn receives ``expired_sign_in`` recovery.
    """
    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )

    _clean_env(monkeypatch, tmp_path)
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    oidc_creds = _oidc_provider()

    entrypoint: str | None = None
    adapter = _inert_adapter(
        _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
    )
    adapter._context = replace(
        adapter._context,
        config_orchestrator=FakeConfigOrchestrator(config),
        platform_credentials=lambda _env_var: oidc_creds,
        environment=SessionEnvironment(
            vars={OIDC_RECOVERY_ENV_VAR: "true"}, cwd=tmp_path
        ),
    )
    adapter._client_entrypoint = lambda: entrypoint  # type: ignore[method-assign]

    previous = _session_state(
        session_id=adapter.session_id, status=PublicTurnStatus.IN_PROGRESS, error=None
    )
    failed = _session_state(
        session_id=adapter.session_id,
        status=PublicTurnStatus.FAILED,
        error=PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message="Invalid API key",
            details={"provider": "mistral", "httpStatus": 401},
        ),
    )

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        detached_state = await adapter._enrich_auth_turn_failure(previous, failed)
        assert detached_state.latest_turn is not None
        assert detached_state.latest_turn.error is not None
        assert detached_state.latest_turn.error.code == TurnErrorCode.SIGN_IN_EXPIRED
        assert detached_state.latest_turn.error.oidc_recovery is None

        # CLI client reconnects and observes the same failed turn.
        entrypoint = "cli"
        reattached_state = await adapter._enrich_auth_turn_failure(
            detached_state, detached_state
        )
        assert reattached_state.latest_turn is not None
        assert reattached_state.latest_turn.error is not None
        assert (
            reattached_state.latest_turn.error.oidc_recovery
            is OidcRecoveryKind.EXPIRED_SIGN_IN
        )


@pytest.mark.asyncio
async def test_pre_upgrade_expired_whoami_cache_backfills_api_key_scope_across_launches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An upgrading user who only has a pre-PR expired ``whoami_cache.json``
    (no ``api_key_scope.json`` yet) still gets ``stored_api_key`` recovery on
    launch 1, backfills ``api_key_scope.json`` before clearing ``whoami_cache.json``,
    and continues to recover on launch 2.
    """
    import json

    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )
    from vibe.app_server._unified_harness_backend_adapter import _UnifiedAccountHost
    from vibe.core.paths import API_KEY_SCOPE_CACHE_FILE, WHOAMI_CACHE_FILE
    from vibe.setup.auth.whoami import (
        _WHOAMI_CACHE_TTL_SECONDS,
        load_api_key_scope,
        load_cached_whoami,
    )

    _clean_env(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text(
        "MISTRAL_API_KEY=revoked-vibe-pre-upgrade\n", encoding="utf-8"
    )
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    api_creds = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    principal = await credential_principal(api_creds, config.console_base_url)
    assert principal is not None

    # Seed pre-upgrade state: expired whoami_cache.json, NO api_key_scope.json.
    store_cached_whoami(principal, _vibe_whoami())
    entries = json.loads(WHOAMI_CACHE_FILE.path.read_text(encoding="utf-8"))
    entries[principal]["stored_at_timestamp"] -= _WHOAMI_CACHE_TTL_SECONDS + 7200
    WHOAMI_CACHE_FILE.path.write_text(json.dumps(entries), encoding="utf-8")
    API_KEY_SCOPE_CACHE_FILE.path.unlink()
    assert load_cached_whoami(principal) is None
    assert load_api_key_scope(principal) is None

    def _new_controller():
        adapter = _inert_adapter(
            _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
        )
        adapter._context = replace(
            adapter._context,
            config_orchestrator=FakeConfigOrchestrator(config),
            platform_credentials=lambda _env_var: api_creds,
            environment=SessionEnvironment(
                vars={OIDC_RECOVERY_ENV_VAR: "true"}, cwd=tmp_path
            ),
        )
        adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]
        return AccountController(
            _UnifiedAccountHost(adapter._context),
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            credentials=lambda _env_var: api_creds,
            client_entrypoint=lambda: "cli",
        )

    with (
        patch(
            "vibe.setup.auth._oidc_recovery.configured_token_store",
            return_value=TokenStoreKind.KEYRING,
        ),
        patch(
            "vibe.app_server._provider_auth.probe_keyring",
            side_effect=lambda _env: __import__(
                "vibe.app_server._provider_auth", fromlist=["SourceProbe"]
            ).SourceProbe(),
        ),
    ):
        view_1 = await _new_controller().read()
        assert view_1.status is AccountStatus.UNAUTHORIZED
        assert view_1.oidc_recovery is OidcRecoveryKind.STORED_API_KEY
        assert load_cached_whoami(principal) is None
        assert load_api_key_scope(principal) is not None

        # Launch 2 has neither fresh nor expired whoami_cache.json, only backfilled scope.
        view_2 = await _new_controller().read()
        assert view_2.status is AccountStatus.UNAUTHORIZED
        assert view_2.oidc_recovery is OidcRecoveryKind.STORED_API_KEY


@pytest.mark.asyncio
async def test_pre_upgrade_expired_whoami_cache_recovers_after_other_key_creates_scope_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """After upgrade, a one-off key B creating ``api_key_scope.json`` before
    stored Vibe key A is backfilled must not block key A's pre-upgrade expired
    ``whoami_cache.json`` fallback on 401; launch 1 backfills A while keeping B.
    """
    import json

    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )
    from vibe.app_server._unified_harness_backend_adapter import _UnifiedAccountHost
    from vibe.core.paths import API_KEY_SCOPE_CACHE_FILE, WHOAMI_CACHE_FILE
    from vibe.core.platform_auth._api_key import api_key_principal
    from vibe.setup.auth.whoami import (
        _WHOAMI_CACHE_TTL_SECONDS,
        load_api_key_scope,
        load_cached_whoami,
    )

    _clean_env(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text(
        "MISTRAL_API_KEY=revoked-vibe-pre-upgrade-a\n", encoding="utf-8"
    )
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    api_creds = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    principal_a = await credential_principal(api_creds, config.console_base_url)
    assert principal_a is not None
    principal_b = api_key_principal("post-upgrade-one-off-key-b")
    assert principal_b != principal_a

    # 1. Pre-upgrade state: expired whoami_cache.json for A, no api_key_scope.json.
    store_cached_whoami(principal_a, _vibe_whoami())
    entries = json.loads(WHOAMI_CACHE_FILE.path.read_text(encoding="utf-8"))
    entries[principal_a]["stored_at_timestamp"] -= _WHOAMI_CACHE_TTL_SECONDS + 7200
    WHOAMI_CACHE_FILE.path.write_text(json.dumps(entries), encoding="utf-8")
    API_KEY_SCOPE_CACHE_FILE.path.unlink()

    # 2. Post-upgrade: one-off key B runs whoami first and creates api_key_scope.json.
    store_cached_whoami(
        principal_b,
        _vibe_whoami(plan_type=AccountPlanKind.API, api_key_scope="workspace"),
    )
    assert load_cached_whoami(principal_a) is None
    assert load_api_key_scope(principal_a) is None
    assert load_api_key_scope(principal_b) is not None

    def _new_controller():
        adapter = _inert_adapter(
            _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
        )
        adapter._context = replace(
            adapter._context,
            config_orchestrator=FakeConfigOrchestrator(config),
            platform_credentials=lambda _env_var: api_creds,
            environment=SessionEnvironment(
                vars={OIDC_RECOVERY_ENV_VAR: "true"}, cwd=tmp_path
            ),
        )
        adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]
        return AccountController(
            _UnifiedAccountHost(adapter._context),
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            credentials=lambda _env_var: api_creds,
            client_entrypoint=lambda: "cli",
        )

    with (
        patch(
            "vibe.setup.auth._oidc_recovery.configured_token_store",
            return_value=TokenStoreKind.KEYRING,
        ),
        patch(
            "vibe.app_server._provider_auth.probe_keyring",
            side_effect=lambda _env: __import__(
                "vibe.app_server._provider_auth", fromlist=["SourceProbe"]
            ).SourceProbe(),
        ),
    ):
        view_1 = await _new_controller().read()
        assert view_1.status is AccountStatus.UNAUTHORIZED
        assert view_1.oidc_recovery is OidcRecoveryKind.STORED_API_KEY
        assert load_api_key_scope(principal_a) is not None
        assert load_api_key_scope(principal_b) is not None

        # Launch 2 has only the backfilled api_key_scope.json entry for A.
        view_2 = await _new_controller().read()
        assert view_2.status is AccountStatus.UNAUTHORIZED
        assert view_2.oidc_recovery is OidcRecoveryKind.STORED_API_KEY


@pytest.mark.asyncio
async def test_one_off_env_api_key_whoami_does_not_evict_stored_vibe_key_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A one-off ``MISTRAL_API_KEY=<payg>`` whoami for key B must not evict
    stored Vibe key A from ``api_key_scope.json``; once key A's whoami entry is
    past the 6-hour TTL and key A is retired, key A still gets
    ``stored_api_key`` OIDC recovery on startup and turn 401s.
    """
    import json

    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )
    from vibe.app_server._unified_harness_backend_adapter import _UnifiedAccountHost
    from vibe.core.paths import WHOAMI_CACHE_FILE
    from vibe.core.platform_auth._api_key import api_key_principal
    from vibe.setup.auth.whoami import (
        _WHOAMI_CACHE_TTL_SECONDS,
        load_api_key_scope,
        load_cached_whoami,
    )

    _clean_env(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text(
        "MISTRAL_API_KEY=stored-vibe-key-a\n", encoding="utf-8"
    )
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    api_creds = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    principal_a = await credential_principal(api_creds, config.console_base_url)
    assert principal_a is not None
    principal_b = api_key_principal("one-off-payg-shell-key-b")
    assert principal_b != principal_a

    # 1. Stored Vibe key A succeeds whoami, then ages past the 6h TTL (8h ago).
    store_cached_whoami(principal_a, _vibe_whoami())
    entries = json.loads(WHOAMI_CACHE_FILE.path.read_text(encoding="utf-8"))
    entries[principal_a]["stored_at_timestamp"] -= _WHOAMI_CACHE_TTL_SECONDS + 2 * 3600
    WHOAMI_CACHE_FILE.path.write_text(json.dumps(entries), encoding="utf-8")

    # 2. A one-off shell MISTRAL_API_KEY=<payg> run succeeds whoami for key B.
    store_cached_whoami(
        principal_b,
        _vibe_whoami(plan_type=AccountPlanKind.API, api_key_scope="workspace"),
    )

    assert load_cached_whoami(principal_a) is None
    assert load_api_key_scope(principal_a) is not None
    assert load_api_key_scope(principal_b) is not None

    # 3. Key A is later retired and hits 401 on startup and on a turn.
    adapter = _inert_adapter(
        _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
    )
    adapter._context = replace(
        adapter._context,
        config_orchestrator=FakeConfigOrchestrator(config),
        platform_credentials=lambda _env_var: api_creds,
        environment=SessionEnvironment(
            vars={OIDC_RECOVERY_ENV_VAR: "true"}, cwd=tmp_path
        ),
    )
    adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]
    controller = AccountController(
        _UnifiedAccountHost(adapter._context),
        _UnauthorizedGateway(),
        billing_gateway=_NoBilling(),
        credentials=lambda _env_var: api_creds,
        client_entrypoint=lambda: "cli",
    )
    previous = _session_state(
        session_id=adapter.session_id, status=PublicTurnStatus.IN_PROGRESS, error=None
    )
    failed = _session_state(
        session_id=adapter.session_id,
        status=PublicTurnStatus.FAILED,
        error=PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message="Invalid API key",
            details={"provider": "mistral", "httpStatus": 401},
        ),
    )

    with (
        patch(
            "vibe.setup.auth._oidc_recovery.configured_token_store",
            return_value=TokenStoreKind.KEYRING,
        ),
        patch(
            "vibe.app_server._provider_auth.probe_keyring",
            side_effect=lambda _env: __import__(
                "vibe.app_server._provider_auth", fromlist=["SourceProbe"]
            ).SourceProbe(),
        ),
    ):
        startup_view = await controller.read()
        assert startup_view.status is AccountStatus.UNAUTHORIZED
        assert startup_view.oidc_recovery is OidcRecoveryKind.STORED_API_KEY

        enriched = await adapter._enrich_auth_turn_failure(previous, failed)
        assert enriched.latest_turn is not None
        assert enriched.latest_turn.error is not None
        assert (
            enriched.latest_turn.error.oidc_recovery is OidcRecoveryKind.STORED_API_KEY
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_is_vibe", "plan_type", "expected"),
    [
        (True, "CHAT", OidcRecoveryKind.STORED_API_KEY),
        (False, "CHAT", None),
        (False, "API", None),
        ("true", "CHAT", None),
        (1, "CHAT", None),
        (None, "CHAT", OidcRecoveryKind.STORED_API_KEY),
    ],
)
async def test_401_recovery_persisted_is_vibe_api_key_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    raw_is_vibe: object,
    plan_type: str,
    expected: OidcRecoveryKind | None,
) -> None:
    """``is_vibe_api_key`` from ``/api/vibe/whoami`` (no ``api_key_scope``)
    round-trips through ``whoami_cache.json`` and ``api_key_scope.json`` across
    TTL expiry and startup 401 clears, recovering only true Vibe keys and
    failing closed on ``False`` or malformed values.
    """
    import json

    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )
    from vibe.app_server._unified_harness_backend_adapter import _UnifiedAccountHost
    from vibe.core.paths import WHOAMI_CACHE_FILE
    from vibe.setup.auth.whoami import (
        _WHOAMI_CACHE_TTL_SECONDS,
        load_api_key_scope,
        load_cached_whoami,
    )

    _clean_env(monkeypatch, tmp_path)
    key = f"revoked-bool-{raw_is_vibe}-{plan_type}"
    (tmp_path / ".env").write_text(f"MISTRAL_API_KEY={key}\n", encoding="utf-8")
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    api_creds = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    principal = await credential_principal(api_creds, config.console_base_url)
    assert principal is not None

    whoami = WhoAmIResult.from_whoami({
        "plan_type": plan_type,
        "plan_name": "INDIVIDUAL" if plan_type == "CHAT" else "PAY_AS_YOU_GO",
        "is_vibe_api_key": raw_is_vibe,
    })
    store_cached_whoami(principal, whoami)
    # Expire whoami_cache.json so recovery must rely on persisted api_key_scope.json.
    cache_path = WHOAMI_CACHE_FILE.path
    entries = json.loads(cache_path.read_text(encoding="utf-8"))
    entries[principal]["stored_at_timestamp"] -= _WHOAMI_CACHE_TTL_SECONDS + 3600
    cache_path.write_text(json.dumps(entries), encoding="utf-8")

    assert load_cached_whoami(principal) is None
    assert load_api_key_scope(principal) is not None

    adapter = _inert_adapter(
        _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
    )
    adapter._context = replace(
        adapter._context,
        config_orchestrator=FakeConfigOrchestrator(config),
        platform_credentials=lambda _env_var: api_creds,
        environment=SessionEnvironment(
            vars={OIDC_RECOVERY_ENV_VAR: "true"}, cwd=tmp_path
        ),
    )
    adapter._client_entrypoint = lambda: "cli"  # type: ignore[method-assign]
    controller = AccountController(
        _UnifiedAccountHost(adapter._context),
        _UnauthorizedGateway(),
        billing_gateway=_NoBilling(),
        credentials=lambda _env_var: api_creds,
        client_entrypoint=lambda: "cli",
    )
    previous = _session_state(
        session_id=adapter.session_id, status=PublicTurnStatus.IN_PROGRESS, error=None
    )
    failed = _session_state(
        session_id=adapter.session_id,
        status=PublicTurnStatus.FAILED,
        error=PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message="Invalid API key",
            details={"provider": "mistral", "httpStatus": 401},
        ),
    )

    with (
        patch(
            "vibe.setup.auth._oidc_recovery.configured_token_store",
            return_value=TokenStoreKind.KEYRING,
        ),
        patch(
            "vibe.app_server._provider_auth.probe_keyring",
            side_effect=lambda _env: __import__(
                "vibe.app_server._provider_auth", fromlist=["SourceProbe"]
            ).SourceProbe(),
        ),
    ):
        startup_view = await controller.read()
        assert startup_view.status is AccountStatus.UNAUTHORIZED
        assert startup_view.oidc_recovery is expected

        enriched = await adapter._enrich_auth_turn_failure(previous, failed)
        assert enriched.latest_turn is not None
        assert enriched.latest_turn.error is not None
        assert enriched.latest_turn.error.oidc_recovery is expected


@pytest.mark.asyncio
async def test_startup_account_read_surfaces_expired_cli_oidc_recovery_for_mistral_and_connector_users(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When ``auth_mechanism == oidc`` and stored tokens were cleared
    (``credential_presence() is False``), startup ``account/read`` immediately
    surfaces ``oidc_recovery="expired_sign_in"`` for interactive CLI users on
    Mistral models and for non-Mistral model users with connectors enabled,
    while staying silent when the keyring is unread, in CI, on non-CLI surfaces,
    or for API-key users.
    """
    from vibe.core.config import ModelConfig, ProviderConfig
    from vibe.core.platform_auth import AuthTelemetry
    from vibe.core.types import Backend
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    _clean_env(monkeypatch, tmp_path)
    monkeypatch.delenv(OIDC_RECOVERY_ENV_VAR, raising=False)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    mistral_config = build_test_vibe_config(
        providers=DEFAULT_PROVIDERS, enable_connectors=True
    )
    local_provider = ProviderConfig(
        name="local", api_base="http://127.0.0.1:11434/v1", backend=Backend.GENERIC
    )
    non_mistral_config = build_test_vibe_config(
        providers=[*DEFAULT_PROVIDERS, local_provider],
        models=[ModelConfig(name="llama3", provider="local", alias="local-llama")],
        active_model="local-llama",
        enable_connectors=True,
    )

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        # 1. Interactive CLI + Mistral active model -> UNAUTHORIZED + EXPIRED_SIGN_IN.
        mistral_controller = AccountController(
            _FakeAccountHost(mistral_config),
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            client_entrypoint=lambda: "cli",
        )
        view = await mistral_controller.read()
        assert view.status is AccountStatus.UNAUTHORIZED
        assert view.oidc_recovery is OidcRecoveryKind.EXPIRED_SIGN_IN

        # 2. Interactive CLI + non-Mistral model + connectors enabled -> UNAVAILABLE + EXPIRED_SIGN_IN.
        non_mistral_controller = AccountController(
            _FakeAccountHost(non_mistral_config),
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            client_entrypoint=lambda: "cli",
        )
        non_mistral_view = await non_mistral_controller.read()
        assert non_mistral_view.status is AccountStatus.UNAVAILABLE
        assert non_mistral_view.oidc_recovery is OidcRecoveryKind.EXPIRED_SIGN_IN

        # 3. Non-Mistral model + connectors disabled -> no unsolicited recovery prompt.
        no_connectors_config = non_mistral_config.model_copy(
            update={"enable_connectors": False}
        )
        no_connectors_view = await AccountController(
            _FakeAccountHost(no_connectors_config),
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            client_entrypoint=lambda: "cli",
        ).read()
        assert no_connectors_view.status is AccountStatus.UNAVAILABLE
        assert no_connectors_view.oidc_recovery is None

        # 4. Non-CLI entrypoint -> never prompts.
        acp_view = await AccountController(
            _FakeAccountHost(mistral_config),
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            client_entrypoint=lambda: "acp",
        ).read()
        assert acp_view.status is AccountStatus.MISSING_KEY
        assert acp_view.oidc_recovery is None

        # 5. Unread / locked keyring (credential_presence() is None) -> never prompts.
        class _UnreadKeyring:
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

        unread_view = await AccountController(
            _FakeAccountHost(mistral_config),
            _UnauthorizedGateway(),
            billing_gateway=_NoBilling(),
            credentials=lambda _env_var: _UnreadKeyring(),  # type: ignore[arg-type,return-value]
            client_entrypoint=lambda: "cli",
        ).read()
        assert unread_view.status is AccountStatus.MISSING_KEY
        assert unread_view.oidc_recovery is None


@pytest.mark.asyncio
async def test_setup_oidc_start_trigger_login_tags_telemetry_and_refuses_when_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from vibe.app_server._connection_protocol import ClientInfo
    from vibe.app_server._dispatch import RequestFailure
    from vibe.app_server._setup_oidc import SetupOidcHandler
    from vibe.setup.auth._oidc_recovery import cli_login_unavailable_reason

    _clean_env(monkeypatch, tmp_path)
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)

    # Unavailable when OIDC has no registration for custom issuer -> clear message.
    disabled_handler = SetupOidcHandler(
        check_login_supported=lambda _client, env: cli_login_unavailable_reason(
            config=config, environ=env
        )
    )
    with pytest.raises(RequestFailure, match=r"/login.*vibe --setup"):
        await disabled_handler.dispatch(
            "setup/oidc-start",
            {"trigger": "login"},
            client_info=ClientInfo(name="vibe-rs", version="1.0.0", entrypoint="cli"),
            environ={"VIBE_CLI_OIDC_ISSUER": "https://auth.custom.example"},
        )

    # Trigger="login" is accepted and tagged in onboarding telemetry.
    sent: list[tuple[str, dict[str, object]]] = []

    class _FakeTelemetry:
        def current_auth_telemetry(self) -> object:
            return type("_Auth", (), {"auth_mechanism": "oidc"})()

        def send_telemetry_event(
            self, name: str, props: dict[str, object], **_kwargs: object
        ) -> None:
            sent.append((name, dict(props)))

        async def aclose(self) -> None:
            pass

    async def _telemetry_factory(_client: ClientInfo) -> _FakeTelemetry:
        return _FakeTelemetry()

    from vibe.setup.auth._oidc_service import OidcAttempt

    class _FakeService:
        def __init__(self) -> None:
            self.on_attempt_started = None
            self.on_attempt_done = None
            self.on_token_store_fallback = None
            self.on_refresh_rejected = None
            self.on_credentials_changed = None

        async def start(self, **_kwargs: object) -> OidcAttempt:
            attempt = OidcAttempt(attempt_id="login-1", flow="browser")
            if self.on_attempt_started is not None:
                self.on_attempt_started(attempt)
            attempt.status = "completed"
            if self.on_attempt_done is not None:
                self.on_attempt_done(attempt, "success")
            return attempt

        async def cancel(self, *_args: object) -> None:
            pass

    handler = SetupOidcHandler(
        _telemetry_factory,  # type: ignore[arg-type]
        check_login_supported=lambda _client, env: cli_login_unavailable_reason(
            config=config, environ=env
        ),
    )
    handler._service = _FakeService()  # type: ignore[assignment]
    await handler.dispatch(
        "setup/oidc-start",
        {"trigger": "login"},
        client_info=ClientInfo(name="vibe-rs", version="1.0.0", entrypoint="cli"),
    )
    assert any(
        name == "vibe.onboarding_sign_in.done" and props.get("trigger") == "login"
        for name, props in sent
    )


@pytest.mark.asyncio
async def test_live_session_reloads_connectors_automatically_after_in_app_oidc_relogin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When a live session starts with expired CLI OIDC (0 connectors + warning)
    and the user signs back in mid-session via ``/login`` or ``oidc_recovery``,
    the session automatically re-fetches connectors, binds their tools to Core,
    and announces the updated runtime without restarting Vibe.
    """
    import time

    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _NotificationSession,
        _priced_runtime,
    )
    from vibe.app_server._connection_credentials import ConnectionCredentials
    from vibe.app_server._connection_protocol import ClientInfo
    from vibe.app_server._credential_selection import ConnectionCredentialSelection
    from vibe.app_server.connector_catalog import (
        ConnectorCatalogService,
        SharedConnectorCatalog,
    )
    from vibe.core.identity_cache import IdentityCache
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        AuthMechanismSource,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore
    from vibe.setup.auth.whoami import HttpAccountGateway, SharedAccountGateway

    _clean_env(monkeypatch, tmp_path)
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS, enable_connectors=True)
    tenants = OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1", "ws-1")))
    selection = ConnectionCredentialSelection(
        client=ClientInfo(name="vibe-rs", version="1.0.0", entrypoint="cli"),
        connection=None,
        tenants=tenants,
        cli_mechanism=AuthMechanism.OIDC,
        cli_mechanism_source=AuthMechanismSource.EXPLICIT,
    )
    conn_creds = ConnectionCredentials()
    conn_creds.bind(selection)

    fetches = 0

    async def fetch_bootstrap(
        _base_url: str, _credentials: object, _builtins: tuple[str, ...] = ()
    ) -> object:
        nonlocal fetches
        fetches += 1
        return {
            "connectors": [
                {
                    "id": "conn-linear",
                    "name": "linear",
                    "display_name": "Linear",
                    "protocol": "mcp",
                    "status": {"is_ready": True},
                    "tools": [
                        {
                            "name": "list_issues",
                            "description": "List Linear issues",
                            "inputSchema": {"type": "object", "properties": {}},
                        }
                    ],
                }
            ]
        }

    connector_service = ConnectorCatalogService(
        SharedConnectorCatalog(
            identity=IdentityCache(),
            account_reads=SharedAccountGateway(HttpAccountGateway()),
            cache_path=tmp_path / "connectors.json",
            fetch_bootstrap=fetch_bootstrap,  # type: ignore[arg-type]
        ),
        implicit_source_enabled=True,
        credentials=conn_creds,
    )
    adapter = _inert_adapter(
        _NotificationSession(), None, str(tmp_path), runtime=_priced_runtime()
    )
    adapter._context = replace(
        adapter._context,
        config_orchestrator=FakeConfigOrchestrator(config),
        platform_credentials=conn_creds,
        connector_catalog_service=connector_service,
    )
    pushed_capabilities = 0
    announced_runtimes = 0
    reconfigured: list[tuple[str, ...]] = []
    warnings: list[str] = []

    class _FakeRuntimeSession:
        session_id = "sess-live-relogin"
        active_turn_id = None

        def hold_connector_calls(self, *, timeout_s: float) -> object:
            del timeout_s
            import contextlib

            return contextlib.nullcontext()

        async def reconfigure_connectors(
            self, catalog: object, _selection: object, *, push_to_core: bool = False
        ) -> object:
            del push_to_core
            connectors = getattr(catalog, "connectors", ())
            reconfigured.append(tuple(c.alias for c in connectors))
            from vibe.app_server._session_backend_port import SessionConnectorState

            return SessionConnectorState(
                accepted_catalog_revision=getattr(catalog, "revision", ""),
                accepted_selection_revision="sel-1",
                route_revision=str(len(reconfigured)),
                sources=(),
                discovery_errors={},
            )

        async def push_connector_capabilities(self) -> None:
            nonlocal pushed_capabilities
            pushed_capabilities += 1

        async def read_connectors(self) -> object:
            from vibe.app_server._session_backend_port import SessionConnectorState

            return SessionConnectorState(
                accepted_catalog_revision="",
                accepted_selection_revision="",
                route_revision="0",
                sources=(),
                discovery_errors={},
            )

    adapter._session = _FakeRuntimeSession()  # type: ignore[assignment]
    adapter._host = None
    adapter._warn_integrations_unavailable = lambda lines: warnings.extend(lines)  # type: ignore[method-assign]
    adapter._update_connector_projection = lambda _state: None  # type: ignore[method-assign]
    adapter.wait_announced = AsyncMock()  # type: ignore[method-assign]

    async def _announce_runtime() -> None:
        nonlocal announced_runtimes
        announced_runtimes += 1

    adapter._announce_runtime = _announce_runtime  # type: ignore[method-assign]
    adapter._project_connectors = lambda snapshot: snapshot  # type: ignore[method-assign,assignment]
    adapter._resolved_web_fetch_source = lambda *_args, **_kwargs: None  # type: ignore[method-assign]

    # Step 1: Initial background connector load sees expired OIDC -> warns & 0 connectors.
    adapter._start_connector_resolve()
    assert adapter._connector_resolve_task is not None
    await adapter._connector_resolve_task
    assert fetches == 0
    assert any("/login" in warning for warning in warnings)
    assert adapter._connector_catalog.revision == ""

    # Step 2: Simulate in-app OIDC re-login saving fresh tokens & notifying credentials changed.
    oidc_config = OidcConfig.from_env()
    store = OidcCredentialStore()
    await store.save(
        OidcTokens(
            issuer=oidc_config.issuer,
            client_id=oidc_config.client_id,
            audience=oidc_config.audience,
            subject="user-1",
            access_token=SecretStr("fresh-access"),
            refresh_token=SecretStr("fresh-refresh"),
            id_token=SecretStr("fresh-id"),
            expires_at=time.time() + 3600,
            id_token_expires_at=time.time() + 3600,
            session_id="relogin-session",
        )
    )
    selection.invalidate_cli_oidc()
    adapter.refresh_experiments_for_auth_change()
    assert adapter._connector_resolve_task is not None
    await adapter._connector_resolve_task

    assert fetches == 1
    assert reconfigured == [("linear",)]
    assert pushed_capabilities == 1
    assert announced_runtimes >= 1
    assert adapter._connector_error is None
    assert [c.alias for c in adapter._connector_catalog.connectors] == ["linear"]

    # Step 3: Re-scheduling an auth-change connector reload before the prior
    # task even starts must still set the previous ``_connectors_loaded`` event
    # so any waiting caller is released immediately, and must force-refresh
    # rather than serving a cached failure backoff.
    adapter.refresh_experiments_for_auth_change()
    pending_event = adapter._connectors_loaded
    pending_task = adapter._connector_resolve_task
    assert pending_event is not None
    assert pending_task is not None
    assert not pending_event.is_set()

    adapter.refresh_experiments_for_auth_change()
    assert pending_event.is_set()
    assert adapter._connector_resolve_task is not None
    await adapter._connector_resolve_task
    assert fetches == 2
