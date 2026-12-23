from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch

import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.app_server._account import AccountController, AccountGatewayUnavailable
from vibe.app_server._setup_oidc import (
    OidcCancelResponse,
    OidcPollResponse,
    OidcStartResponse,
    SetupOidcHandler,
)
from vibe.app_server.models import AccountPlanKind, AccountStatus
from vibe.app_server.protocol import ClientInfo
from vibe.app_server.provider_auth import ProviderCredentialSourceKind
from vibe.core.config import DEFAULT_PROVIDERS, ModelConfig, ProviderConfig
from vibe.core.config.layers.growthbook import GrowthbookLayer
from vibe.core.experiments.active import ExperimentName
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    AuthTelemetry,
    PlatformCredentialProvider,
)
from vibe.core.telemetry.types import AgentEntrypoint
from vibe.core.types import Backend
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    AuthMechanismSource,
    clear_auth_mechanism_cache,
    read_persisted_auth_mechanism,
    read_persisted_auth_mechanism_with_source,
    resolve_cli_auth_mechanism,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth._oidc_migration import (
    OIDC_MIGRATION_ENV_VAR,
    OIDC_MIGRATION_MODE_ENV_VAR,
    VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR,
    VSCODE_OIDC_MIGRATION_MODE_ENV_VAR,
    OidcMigrationEligibility,
)
from vibe.setup.auth.whoami import NO_PLAN_DATA, WhoAmIResult


class _FakeAccountHost:
    def __init__(
        self, config, *, growthbook_variants: dict[str, object] | None = None
    ) -> None:
        self._orchestrator = FakeConfigOrchestrator(config)
        if growthbook_variants is not None:
            layer = GrowthbookLayer()
            layer.set_variants(growthbook_variants)
            self._orchestrator.insert_layer(layer, 0)
        self.user_plan: str | None = None

    @property
    def config(self):
        return self._orchestrator.config

    @property
    def config_orchestrator(self):
        return self._orchestrator

    def set_user_plan(self, user_plan: str | None) -> None:
        self.user_plan = user_plan

    def peek_account_whoami(
        self, *, console_base_url: str, principal: str
    ) -> WhoAmIResult | None:
        return None

    def peek_oidc_recovery_eligibility(self, *, principal: str) -> Any:
        return None

    def record_oidc_recovery_eligibility(
        self, *, principal: str | None, recovery: Any
    ) -> None:
        pass

    async def apply_account_whoami(
        self, *, console_base_url: str, principal: str | None, whoami: WhoAmIResult
    ) -> None:
        pass

    async def clear_account_whoami(self, *, principal: str | None) -> None:
        pass

    async def mark_account_without_plan(self) -> None:
        self.user_plan = NO_PLAN_DATA


class _StubGateway:
    def __init__(self, result: WhoAmIResult | Exception) -> None:
        self._result = result

    async def read(
        self,
        *,
        base_url: str,
        credentials: PlatformCredentialProvider,
        timeout: float | None = None,
    ) -> WhoAmIResult:
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _NoBilling:
    async def read(self, **kwargs):
        from vibe.app_server._billing import BillingRead

        return BillingRead()


def _clean_account_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for var in (
        "CI",
        "GITHUB_ACTIONS",
        "BUILDKITE",
        "GITLAB_CI",
        "JENKINS_URL",
        "CIRCLECI",
        "TF_BUILD",
        "VIBE_CUSTOM_CONSOLE_URL",
        "VIBE_TOKEN_STORE",
        "MISTRAL_API_KEY",
        OIDC_MIGRATION_ENV_VAR,
        OIDC_MIGRATION_MODE_ENV_VAR,
        VSCODE_OIDC_MIGRATION_MODE_ENV_VAR,
        VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR,
    ):
        monkeypatch.delenv(var, raising=False)
    clear_auth_mechanism_cache()
    monkeypatch.setattr(
        "vibe.setup.auth._auth_mechanism.AUTH_MECHANISM_FILE",
        type("_Path", (), {"path": tmp_path / "auth_mechanism.json"})(),
    )


@pytest.mark.asyncio
async def test_account_controller_exposes_offer_oidc_migration_gated_by_growthbook_and_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_account_env(monkeypatch, tmp_path)
    config = build_test_vibe_config()
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT, plan_name="FREE", customer_id="cust-1"
    )
    creds = lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
        "vibe-secret-key-012345"
    )

    # GrowthBook flag off (default) -> offer_oidc_migration is False.
    controller_off = AccountController(
        _FakeAccountHost(config),
        _StubGateway(whoami),
        billing_gateway=_NoBilling(),
        credentials=creds,
        client_entrypoint=lambda: "cli",
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        view_off = await controller_off.read()
        check_off = await controller_off.check_oidc_migration_eligibility()
    assert view_off.status is AccountStatus.READY
    assert view_off.offer_oidc_migration is False
    assert check_off == OidcMigrationEligibility(eligible=False)

    # GrowthBook flag on -> offer_oidc_migration is True and check returns customer_id.
    controller_gb = AccountController(
        _FakeAccountHost(
            config, growthbook_variants={ExperimentName.OIDC_MIGRATION.value: True}
        ),
        _StubGateway(whoami),
        billing_gateway=_NoBilling(),
        credentials=creds,
        client_entrypoint=lambda: "cli",
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        view_gb = await controller_gb.read()
        check_gb = await controller_gb.check_oidc_migration_eligibility()
    assert view_gb.status is AccountStatus.READY
    assert view_gb.offer_oidc_migration is True
    assert view_gb.model_dump(mode="json", by_alias=True)["offerOidcMigration"] is True
    assert check_gb == OidcMigrationEligibility(
        eligible=True, expected_customer_id="cust-1"
    )

    # Local env override = 0 forces OFF even when GrowthBook is ON.
    monkeypatch.setenv(OIDC_MIGRATION_ENV_VAR, "0")
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        view_override_off = await controller_gb.read()
        check_override_off = await controller_gb.check_oidc_migration_eligibility()
    assert view_override_off.offer_oidc_migration is False
    assert check_override_off == OidcMigrationEligibility(eligible=False)

    # Local env override = 1 forces ON even when GrowthBook is OFF.
    monkeypatch.setenv(OIDC_MIGRATION_ENV_VAR, "1")
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        view_override_on = await controller_off.read()
    assert view_override_on.offer_oidc_migration is True


@pytest.mark.asyncio
async def test_each_client_on_a_shared_server_is_offered_the_migration_from_its_own_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A shared server with the migration rollout on; client A's
      shell is a CI run, client B's shell turns the migration off, client C's
      sets neither, and the server's process environment sets both.
    *Do*: Read the account and check eligibility as each client.
    *Assert*: Only C is offered the migration: each client's own variables
      decide, never the server's.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv("CI", "1")
    monkeypatch.setenv(OIDC_MIGRATION_ENV_VAR, "0")
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT, plan_name="FREE", customer_id="cust-1"
    )
    controller = AccountController(
        _FakeAccountHost(
            build_test_vibe_config(),
            growthbook_variants={ExperimentName.OIDC_MIGRATION.value: True},
        ),
        _StubGateway(whoami),
        billing_gateway=_NoBilling(),
        credentials=lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
            "vibe-secret-key-012345"
        ),
        client_entrypoint=lambda: "cli",
    )
    clients = {
        "a": SessionEnvironment.from_client({"CI": "true"}),
        "b": SessionEnvironment.from_client({OIDC_MIGRATION_ENV_VAR: "0"}),
        "c": SessionEnvironment.from_client({}),
    }

    # Do
    offered: dict[str, tuple[bool, bool]] = {}
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        for name, environment in clients.items():
            with using_session_environment(environment):
                view = await controller.read()
                check = await controller.check_oidc_migration_eligibility()
            offered[name] = (view.offer_oidc_migration, check.eligible)

    # Assert
    assert offered == {"a": (False, False), "b": (False, False), "c": (True, True)}


@pytest.mark.asyncio
async def test_account_controller_omits_offer_oidc_migration_when_ineligible_or_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    config = build_test_vibe_config()
    controller = AccountController(
        _FakeAccountHost(config),
        _StubGateway(WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="FREE")),
        billing_gateway=_NoBilling(),
        credentials=lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
            "vibe-secret-key-012345"
        ),
        client_entrypoint=lambda: "cli",
    )
    view = await controller.read()
    assert view.offer_oidc_migration is False
    assert "offerOidcMigration" not in view.model_dump(mode="json", by_alias=True)

    # Fail-closed when whoami is unavailable even with OIDC enabled.
    offline = AccountController(
        _FakeAccountHost(config),
        _StubGateway(AccountGatewayUnavailable("offline")),
        billing_gateway=_NoBilling(),
        credentials=lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
            "vibe-secret-key-012345"
        ),
        client_entrypoint=lambda: "cli",
    )
    offline_view = await offline.read()
    assert offline_view.status is AccountStatus.UNAVAILABLE
    assert offline_view.offer_oidc_migration is False


@dataclass
class _FakeAttempt:
    attempt_id: str = "attempt-1"
    status: Literal["waiting", "exchanging", "completed", "failed"] = "waiting"
    authorization_url: str | None = "https://auth.example/authorize"
    detail: str | None = None
    flow: str = "browser"
    started_timestamp: float = 1_700_000_000.0
    started_at: float = 0.0
    error_type: str | None = None
    error_reason: str | None = None
    storage_notice: str | None = None


class _FakeOidcService:
    def __init__(self, attempt: _FakeAttempt) -> None:
        self.attempt = attempt
        self.cancelled: list[str | None] = []
        self.on_attempt_started: Any = None
        self.on_attempt_done: Any = None
        self.on_credentials_changed: Any = None

    async def start(self, flow: str | None = None) -> _FakeAttempt:
        del flow
        if self.on_attempt_started is not None:
            self.on_attempt_started(self.attempt)
        return self.attempt

    def poll(self, attempt_id: str) -> _FakeAttempt:
        assert attempt_id == self.attempt.attempt_id
        return self.attempt

    async def cancel(self, attempt_id: str | None = None) -> None:
        self.cancelled.append(attempt_id)


def _eligible_check(
    customer_id: str | None = "cust-1", *, is_process_env: bool = False
):
    async def _check(_client: ClientInfo) -> OidcMigrationEligibility:
        return OidcMigrationEligibility(
            eligible=True,
            expected_customer_id=customer_id,
            is_process_env=is_process_env,
        )

    return _check


def _ineligible_check():
    async def _check(_client: ClientInfo) -> OidcMigrationEligibility:
        return OidcMigrationEligibility(eligible=False)

    return _check


def _oidc_customer(customer_id: str | None):
    async def _fetch() -> str | None:
        return customer_id

    return _fetch


def _cli_client(entrypoint: AgentEntrypoint = "cli") -> ClientInfo:
    return ClientInfo(name="vibe_rs", version="1.0.0", entrypoint=entrypoint)


@pytest.mark.asyncio
async def test_oidc_migration_removes_stored_api_key_only_after_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    clear_auth_mechanism_cache()
    auth_file = tmp_path / "auth_mechanism.json"
    monkeypatch.setattr(
        "vibe.setup.auth._auth_mechanism.AUTH_MECHANISM_FILE",
        type("_Path", (), {"path": auth_file})(),
    )
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    attempt = _FakeAttempt(status="waiting")
    service = _FakeOidcService(attempt)
    rebound: list[AuthMechanism] = []
    migrated: list[str | None] = []
    removed: list[str] = []
    cleared_whoami: list[str | None] = []

    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: rebound.append(mech) or mech,
        on_api_key_migrated=lambda principal: migrated.append(principal),
        check_migration_eligibility=_eligible_check("cust-1"),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = service  # type: ignore[assignment]

    with (
        patch(
            "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
            autospec=True,
            side_effect=lambda env_key: removed.append(env_key) or True,
        ),
        patch(
            "vibe.setup.auth.whoami.clear_cached_whoami",
            side_effect=lambda principal: cleared_whoami.append(principal),
        ),
        patch(
            "vibe.setup.auth.whoami.clear_all_cached_whoami",
            side_effect=lambda: cleared_whoami.append(None) or True,
        ),
    ):
        start = await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        assert isinstance(start, OidcStartResponse)
        assert start.attempt_id == "attempt-1"

        # While waiting, API key is untouched.
        poll_waiting = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )
        assert isinstance(poll_waiting, OidcPollResponse)
        assert poll_waiting.status == "waiting"
        assert poll_waiting.stored_api_key_removal is None
        assert removed == []
        assert rebound == []

        # OIDC completes and persists auth_mechanism.json = oidc.
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        attempt.status = "completed"
        poll_done = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )
        assert isinstance(poll_done, OidcPollResponse)
        assert poll_done.status == "completed"
        assert poll_done.cli_auth_mechanism == AuthMechanism.OIDC
        assert poll_done.stored_api_key_removal == "removed"
        assert rebound == [AuthMechanism.OIDC]
        assert removed == ["MISTRAL_API_KEY"]
        assert len(cleared_whoami) == 1
        assert len(migrated) == 1

        # Second poll is idempotent and does not delete again.
        poll_again = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )
        assert isinstance(poll_again, OidcPollResponse)
        assert poll_again.stored_api_key_removal == "removed"
        assert len(removed) == 1


@pytest.mark.asyncio
async def test_oidc_migration_takes_the_old_keyring_key_from_children(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: An API key setup saved to the keyring in this process, so
        children get it (``child_process_environ``).
    *Do*: Migrate to OIDC, removing the stored key, with the real removal.
    *Assert*: Children no longer get the old key.
    """
    # Prepare
    import keyring

    from vibe.core.config import ProviderConfig
    from vibe.core.types import Backend
    from vibe.setup.auth.api_key_persistence import persist_api_key
    from vibe.utils.api_keys import child_process_environ

    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
    monkeypatch.setattr(keyring, "delete_password", lambda s, u: None)
    provider = ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.MISTRAL,
    )
    assert (
        persist_api_key(provider, "old-key", persist_cli_auth_mechanism=False)
        == "completed"
    )
    assert child_process_environ().get("MISTRAL_API_KEY") == "old-key"
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    attempt = _FakeAttempt(status="waiting")
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        on_api_key_migrated=lambda principal: None,
        check_migration_eligibility=_eligible_check("cust-1"),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = _FakeOidcService(attempt)  # type: ignore[assignment]

    # Do
    with (
        patch("vibe.setup.auth.whoami.clear_cached_whoami"),
        patch("vibe.setup.auth.whoami.clear_all_cached_whoami"),
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        attempt.status = "completed"
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    # Assert
    assert isinstance(poll, OidcPollResponse)
    assert poll.stored_api_key_removal == "removed"
    assert child_process_environ().get("MISTRAL_API_KEY") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["cancel", "failed", "unpersisted_oidc", "desktop"])
async def test_oidc_migration_preserves_api_key_when_not_completed_or_not_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str
) -> None:
    clear_auth_mechanism_cache()
    auth_file = tmp_path / "auth_mechanism.json"
    monkeypatch.setattr(
        "vibe.setup.auth._auth_mechanism.AUTH_MECHANISM_FILE",
        type("_Path", (), {"path": auth_file})(),
    )
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    attempt = _FakeAttempt(status="waiting")
    service = _FakeOidcService(attempt)
    removed: list[str] = []
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: None if outcome == "desktop" else mech,
        check_migration_eligibility=_eligible_check("cust-1"),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = service  # type: ignore[assignment]
    client = _cli_client("desktop" if outcome == "desktop" else "cli")

    with patch(
        "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
        side_effect=lambda env_key, **_kw: removed.append(env_key) or True,
    ):
        await handler.dispatch(
            "setup/oidc-start", {"removeStoredApiKey": True}, client_info=client
        )
        if outcome == "cancel":
            await handler.dispatch(
                "setup/oidc-cancel", {"attemptId": "attempt-1"}, client_info=client
            )
        elif outcome == "failed":
            attempt.status = "failed"
            attempt.detail = "denied"
            await handler.dispatch(
                "setup/oidc-poll", {"attemptId": "attempt-1"}, client_info=client
            )
        elif outcome == "unpersisted_oidc":
            # Simulate auth_mechanism.json failing to persist oidc.
            attempt.status = "completed"
            await handler.dispatch(
                "setup/oidc-poll", {"attemptId": "attempt-1"}, client_info=client
            )
        elif outcome == "desktop":
            write_persisted_auth_mechanism(AuthMechanism.OIDC)
            attempt.status = "completed"
            await handler.dispatch(
                "setup/oidc-poll", {"attemptId": "attempt-1"}, client_info=client
            )

    assert removed == []


@pytest.mark.asyncio
async def test_oidc_migration_poll_still_succeeds_if_principal_or_cache_cleanup_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_auth_mechanism_cache()
    monkeypatch.setattr(
        "vibe.setup.auth._auth_mechanism.AUTH_MECHANISM_FILE",
        type("_Path", (), {"path": tmp_path / "auth_mechanism.json"})(),
    )
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    attempt = _FakeAttempt(status="completed")
    service = _FakeOidcService(attempt)
    removed: list[str] = []
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=_eligible_check("cust-1"),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = service  # type: ignore[assignment]

    with (
        patch(
            "vibe.core.platform_auth.ApiKeyPlatformCredentialProvider.cached_principal",
            side_effect=RuntimeError("keyring locked"),
        ),
        patch(
            "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
            side_effect=lambda env_key, **_kw: removed.append(env_key) or True,
        ),
        patch(
            "vibe.setup.auth.whoami.clear_all_cached_whoami",
            side_effect=OSError("disk error"),
        ),
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(poll, OidcPollResponse)
    assert poll.status == "completed"
    assert poll.cli_auth_mechanism == AuthMechanism.OIDC
    assert poll.stored_api_key_removal == "removed"
    assert removed == ["MISTRAL_API_KEY"]


@pytest.mark.asyncio
async def test_oidc_cancel_after_background_completion_still_cleans_up_and_reports_rebind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    clear_auth_mechanism_cache()
    monkeypatch.setattr(
        "vibe.setup.auth._auth_mechanism.AUTH_MECHANISM_FILE",
        type("_Path", (), {"path": tmp_path / "auth_mechanism.json"})(),
    )
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    attempt = _FakeAttempt(status="waiting")
    service = _FakeOidcService(attempt)
    rebound: list[AuthMechanism] = []
    removed: list[str] = []
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: rebound.append(mech) or mech,
        check_migration_eligibility=_eligible_check("cust-1"),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = service  # type: ignore[assignment]

    with (
        patch(
            "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
            side_effect=lambda env_key, **_kw: removed.append(env_key) or True,
        ),
        patch("vibe.setup.auth.whoami.clear_cached_whoami"),
        patch("vibe.setup.auth.whoami.clear_all_cached_whoami"),
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        # Background task finishes token exchange & persists OIDC before next poll,
        # then user presses Esc and client sends setup/oidc-cancel.
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        attempt.status = "completed"
        cancel_resp = await handler.dispatch(
            "setup/oidc-cancel",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(cancel_resp, OidcCancelResponse)
    assert cancel_resp.cli_auth_mechanism == AuthMechanism.OIDC
    assert cancel_resp.stored_api_key_removal == "removed"
    assert cancel_resp.model_dump(mode="json", by_alias=True) == {
        "cliAuthMechanism": "oidc",
        "storedApiKeyRemoval": "removed",
    }
    assert rebound == [AuthMechanism.OIDC]
    assert removed == ["MISTRAL_API_KEY"]


@pytest.mark.asyncio
async def test_oidc_cancel_while_waiting_serializes_empty_and_keeps_api_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_auth_mechanism_cache()
    monkeypatch.setattr(
        "vibe.setup.auth._auth_mechanism.AUTH_MECHANISM_FILE",
        type("_Path", (), {"path": tmp_path / "auth_mechanism.json"})(),
    )
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    attempt = _FakeAttempt(status="waiting")
    service = _FakeOidcService(attempt)
    removed: list[str] = []
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=_eligible_check("cust-1"),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = service  # type: ignore[assignment]

    with patch(
        "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
        side_effect=lambda env_key, **_kw: removed.append(env_key) or True,
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        cancel_resp = await handler.dispatch(
            "setup/oidc-cancel",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(cancel_resp, OidcCancelResponse)
    assert cancel_resp.cli_auth_mechanism is None
    assert cancel_resp.stored_api_key_removal is None
    assert cancel_resp.model_dump(mode="json", by_alias=True) == {}
    assert removed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["poll", "cancel"])
async def test_oidc_migration_keeps_api_key_on_account_mismatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, via: Literal["poll", "cancel"]
) -> None:
    clear_auth_mechanism_cache()
    monkeypatch.setattr(
        "vibe.setup.auth._auth_mechanism.AUTH_MECHANISM_FILE",
        type("_Path", (), {"path": tmp_path / "auth_mechanism.json"})(),
    )
    write_persisted_auth_mechanism(
        AuthMechanism.API_KEY, source=AuthMechanismSource.INFERRED
    )

    attempt = _FakeAttempt(status="waiting")
    service = _FakeOidcService(attempt)
    removed: list[str] = []
    rebound: list[AuthMechanism] = []
    cred_changes = 0

    def _on_cred_changed() -> None:
        nonlocal cred_changes
        cred_changes += 1

    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: rebound.append(mech) or mech,
        on_credentials_changed=_on_cred_changed,
        check_migration_eligibility=_eligible_check("cust-paid-vibe"),
        fetch_oidc_customer_id=_oidc_customer("cust-other-org"),
    )
    handler._service = service  # type: ignore[assignment]

    with patch(
        "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
        side_effect=lambda env_key, **_kw: removed.append(env_key) or True,
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
        attempt.status = "completed"
        method = "setup/oidc-poll" if via == "poll" else "setup/oidc-cancel"
        resp = await handler.dispatch(
            method, {"attemptId": "attempt-1"}, client_info=_cli_client("cli")
        )

    assert isinstance(resp, (OidcPollResponse, OidcCancelResponse))
    assert resp.cli_auth_mechanism == AuthMechanism.API_KEY
    assert resp.stored_api_key_removal == "account_mismatch"
    assert resp.shell_api_key_preserved is False
    wire = resp.model_dump(mode="json", by_alias=True)
    assert wire["cliAuthMechanism"] == "api_key"
    assert wire["storedApiKeyRemoval"] == "account_mismatch"
    assert "shellApiKeyPreserved" not in wire
    assert rebound == [AuthMechanism.OIDC, AuthMechanism.API_KEY]
    assert cred_changes >= 1
    persisted = read_persisted_auth_mechanism_with_source()
    assert persisted is not None
    assert persisted.mechanism is AuthMechanism.API_KEY
    assert persisted.source is AuthMechanismSource.INFERRED
    assert persisted.ignore_shell_api_key is False
    assert removed == []

    # A follow-up poll is idempotent and stays on API_KEY without rebinding to OIDC.
    if via == "poll":
        resp_again = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )
        assert isinstance(resp_again, OidcPollResponse)
        assert resp_again.cli_auth_mechanism == AuthMechanism.API_KEY
        assert resp_again.stored_api_key_removal == "account_mismatch"
        assert rebound == [AuthMechanism.OIDC, AuthMechanism.API_KEY]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["missing_expected", "missing_actual", "fetch_raises", "empty_actual"]
)
async def test_oidc_migration_keeps_api_key_when_account_ownership_unverified(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    clear_auth_mechanism_cache()
    monkeypatch.setattr(
        "vibe.setup.auth._auth_mechanism.AUTH_MECHANISM_FILE",
        type("_Path", (), {"path": tmp_path / "auth_mechanism.json"})(),
    )
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    async def _raising_fetch() -> str | None:
        raise RuntimeError("network down")

    expected = None if case == "missing_expected" else "cust-1"
    fetcher = (
        _raising_fetch
        if case == "fetch_raises"
        else _oidc_customer("" if case == "empty_actual" else None)
        if case in {"missing_actual", "empty_actual"}
        else _oidc_customer("cust-1")
    )

    attempt = _FakeAttempt(status="completed")
    service = _FakeOidcService(attempt)
    removed: list[str] = []
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=_eligible_check(expected),
        fetch_oidc_customer_id=fetcher,
    )
    handler._service = service  # type: ignore[assignment]

    with patch(
        "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
        side_effect=lambda env_key, **_kw: removed.append(env_key) or True,
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(poll, OidcPollResponse)
    assert poll.cli_auth_mechanism == AuthMechanism.OIDC
    assert poll.stored_api_key_removal == "unverified"
    assert removed == []


@pytest.mark.asyncio
async def test_oidc_migration_reports_failed_when_local_key_removal_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_auth_mechanism_cache()
    monkeypatch.setattr(
        "vibe.setup.auth._auth_mechanism.AUTH_MECHANISM_FILE",
        type("_Path", (), {"path": tmp_path / "auth_mechanism.json"})(),
    )
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    attempt = _FakeAttempt(status="completed")
    service = _FakeOidcService(attempt)
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=_eligible_check("cust-1"),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = service  # type: ignore[assignment]

    with patch(
        "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
        side_effect=OSError("read-only .env"),
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(poll, OidcPollResponse)
    assert poll.cli_auth_mechanism == AuthMechanism.OIDC
    assert poll.stored_api_key_removal == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("has_checker", [True, False])
async def test_oidc_start_ignores_remove_stored_api_key_when_server_ineligible(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, has_checker: bool
) -> None:
    clear_auth_mechanism_cache()
    monkeypatch.setattr(
        "vibe.setup.auth._auth_mechanism.AUTH_MECHANISM_FILE",
        type("_Path", (), {"path": tmp_path / "auth_mechanism.json"})(),
    )
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    attempt = _FakeAttempt(status="completed")
    service = _FakeOidcService(attempt)
    removed: list[str] = []
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=_ineligible_check() if has_checker else None,
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = service  # type: ignore[assignment]

    with patch(
        "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
        side_effect=lambda env_key, **_kw: removed.append(env_key) or True,
    ):
        start = await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        assert isinstance(start, OidcStartResponse)
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(poll, OidcPollResponse)
    assert poll.status == "completed"
    assert poll.cli_auth_mechanism == AuthMechanism.OIDC
    assert poll.stored_api_key_removal == "skipped"
    assert poll.model_dump(mode="json", by_alias=True)["storedApiKeyRemoval"] == (
        "skipped"
    )
    assert removed == []


@pytest.mark.asyncio
async def test_migration_onboarding_telemetry_tags_trigger_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emitted: list[tuple[str, dict[str, Any]]] = []

    class _FakeTelemetry:
        def current_auth_telemetry(self) -> AuthTelemetry:
            return AuthTelemetry(auth_mechanism="oidc")

        def send_telemetry_event(
            self, event_name: str, properties: dict[str, Any]
        ) -> None:
            emitted.append((event_name, dict(properties)))

        async def aclose(self) -> None:
            pass

    async def _telemetry_factory(_client: ClientInfo):
        return _FakeTelemetry()

    attempt_mig = _FakeAttempt(attempt_id="mig-1", status="waiting")
    service_mig = _FakeOidcService(attempt_mig)
    handler_mig = SetupOidcHandler(
        telemetry_factory=_telemetry_factory,  # type: ignore[arg-type]
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=_eligible_check("cust-1"),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler_mig._service = service_mig  # type: ignore[assignment]
    await handler_mig.dispatch(
        "setup/oidc-start", {"removeStoredApiKey": True}, client_info=_cli_client("cli")
    )
    assert service_mig.on_attempt_done is not None
    service_mig.on_attempt_done(attempt_mig, "success")

    assert [name for name, _ in emitted] == [
        "vibe.onboarding_sign_in.started",
        "vibe.onboarding_sign_in.done",
    ]
    assert emitted[0][1]["trigger"] == "migration"
    assert emitted[1][1]["trigger"] == "migration"

    # Regular setup attempt without removeStoredApiKey omits trigger.
    emitted.clear()
    attempt_setup = _FakeAttempt(attempt_id="setup-1", status="waiting")
    service_setup = _FakeOidcService(attempt_setup)
    handler_setup = SetupOidcHandler(
        telemetry_factory=_telemetry_factory,  # type: ignore[arg-type]
        on_auth_mechanism_selected=lambda mech: mech,
    )
    handler_setup._service = service_setup  # type: ignore[assignment]
    await handler_setup.dispatch("setup/oidc-start", {}, client_info=_cli_client("cli"))
    assert service_setup.on_attempt_done is not None
    service_setup.on_attempt_done(attempt_setup, "success")
    assert len(emitted) == 2
    assert "trigger" not in emitted[0][1]
    assert "trigger" not in emitted[1][1]


@pytest.mark.asyncio
async def test_failed_migration_exposes_poll_error_fields_and_emits_telemetry_on_api_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Failed OIDC migration polls expose closed-vocabulary ``errorType`` /
    ``errorReason`` (omitted on non-failed states) and emit
    ``vibe.onboarding_sign_in.done`` immediately over the existing ``api_key``
    telemetry auth instead of dropping it on session exit.
    """
    from vibe.core.platform_auth import AuthTelemetry

    _clean_account_env(monkeypatch, tmp_path)
    emitted: list[tuple[str, dict[str, Any]]] = []

    class _ApiKeyTelemetry:
        def current_auth_telemetry(self) -> AuthTelemetry:
            return AuthTelemetry(
                auth_mechanism="api_key", auth_mechanism_source="inferred"
            )

        def send_telemetry_event(
            self, event_name: str, properties: dict[str, Any]
        ) -> None:
            emitted.append((event_name, dict(properties)))

        async def aclose(self) -> None:
            pass

    async def _telemetry_factory(_client: ClientInfo):
        return _ApiKeyTelemetry()

    attempt = _FakeAttempt(attempt_id="mig-fail-1", status="waiting")
    service = _FakeOidcService(attempt)
    handler = SetupOidcHandler(
        telemetry_factory=_telemetry_factory,  # type: ignore[arg-type]
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=_eligible_check("cust-1"),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = service  # type: ignore[assignment]
    await handler.dispatch(
        "setup/oidc-start", {"removeStoredApiKey": True}, client_info=_cli_client("cli")
    )

    waiting = await handler.dispatch(
        "setup/oidc-poll", {"attemptId": "mig-fail-1"}, client_info=_cli_client("cli")
    )
    assert isinstance(waiting, OidcPollResponse)
    waiting_wire = waiting.model_dump(mode="json", by_alias=True)
    assert "errorType" not in waiting_wire
    assert "errorReason" not in waiting_wire

    attempt.status = "failed"
    attempt.detail = "OIDC sign-in failed"
    attempt.error_type = "storage_error"  # type: ignore[attr-defined]
    attempt.error_reason = "storage_error"  # type: ignore[attr-defined]
    assert service.on_attempt_done is not None
    service.on_attempt_done(attempt, "error")

    failed = await handler.dispatch(
        "setup/oidc-poll", {"attemptId": "mig-fail-1"}, client_info=_cli_client("cli")
    )
    assert isinstance(failed, OidcPollResponse)
    failed_wire = failed.model_dump(mode="json", by_alias=True)
    assert failed_wire["errorType"] == "storage_error"
    assert failed_wire["errorReason"] == "storage_error"

    assert [name for name, _ in emitted] == [
        "vibe.onboarding_sign_in.started",
        "vibe.onboarding_sign_in.done",
    ]
    assert emitted[1][1]["trigger"] == "migration"
    assert emitted[1][1]["status"] == "error"
    assert emitted[1][1]["error_type"] == "storage_error"
    assert emitted[1][1]["error_reason"] == "storage_error"


def _dual_provider_config(
    *,
    external_provider: ProviderConfig,
    external_model_alias: str,
    mistral_provider: ProviderConfig | None = None,
):
    mistral = mistral_provider or next(
        p for p in DEFAULT_PROVIDERS if p.name == "mistral"
    )
    return build_test_vibe_config(
        active_model=external_model_alias,
        providers=[mistral, external_provider],
        models=[
            ModelConfig(
                name="external-model",
                provider=external_provider.name,
                alias=external_model_alias,
            )
        ],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("external_provider", "model_alias"),
    [
        (
            ProviderConfig(
                name="internal-ai-gateway",
                api_base="https://internal-ai-gateway.mistralai.com/v1",
                api_key_env_var="LITELLM_API_KEY",
                backend=Backend.GENERIC,
            ),
            "gateway-model",
        ),
        (
            ProviderConfig(
                name="openai",
                api_base="https://api.openai.com/v1",
                api_key_env_var="OPENAI_API_KEY",
                backend=Backend.GENERIC,
            ),
            "gpt-5",
        ),
    ],
)
async def test_dual_provider_user_triggers_oidc_migration_and_preserves_external_provider(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    external_provider: ProviderConfig,
    model_alias: str,
) -> None:
    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv(external_provider.api_key_env_var, "external-secret-key")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    config = _dual_provider_config(
        external_provider=external_provider, external_model_alias=model_alias
    )
    assert config.is_active_model_mistral() is False

    host = _FakeAccountHost(
        config, growthbook_variants={ExperimentName.OIDC_MIGRATION.value: True}
    )
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL", customer_id="cust-1"
    )
    controller = AccountController(
        host,
        _StubGateway(whoami),
        billing_gateway=_NoBilling(),
        credentials=lambda env_var: (
            ApiKeyPlatformCredentialProvider.from_api_key("vibe-secret-key-012345")
            if env_var == "MISTRAL_API_KEY"
            else ApiKeyPlatformCredentialProvider(env_var, bypass_oidc=True)
        ),
        client_entrypoint=lambda: "cli",
    )

    attempt = _FakeAttempt(status="waiting")
    service = _FakeOidcService(attempt)
    removed: list[tuple[str, bool]] = []
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=lambda _client: (
            controller.check_oidc_migration_eligibility()
        ),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = service  # type: ignore[assignment]

    with (
        patch(
            "vibe.app_server._provider_auth.active_credential_source",
            return_value=ProviderCredentialSourceKind.OS_KEYRING,
        ),
        patch(
            "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
            side_effect=lambda env_key, *, pop_process_env=True: (
                removed.append((env_key, pop_process_env)) or True
            ),
        ),
        patch("vibe.setup.auth.whoami.clear_cached_whoami"),
        patch("vibe.setup.auth.whoami.clear_all_cached_whoami"),
    ):
        view = await controller.read()
        eligibility = await controller.check_oidc_migration_eligibility()

        assert view.status is AccountStatus.UNAVAILABLE
        assert view.plan is not None
        assert view.plan.kind is AccountPlanKind.CHAT
        assert view.api_key is not None
        assert view.api_key.scope == "vibe"
        assert view.plan_offer is None
        assert view.rate_limit_action is None
        assert view.budget is None
        assert view.offer_oidc_migration is True
        assert view.model_dump(mode="json", by_alias=True)["offerOidcMigration"] is True
        assert eligibility == OidcMigrationEligibility(
            eligible=True, expected_customer_id="cust-1"
        )

        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        attempt.status = "completed"
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(poll, OidcPollResponse)
    assert poll.status == "completed"
    assert poll.cli_auth_mechanism == AuthMechanism.OIDC
    assert poll.stored_api_key_removal == "removed"
    assert removed == [("MISTRAL_API_KEY", True)]
    assert os.environ[external_provider.api_key_env_var] == "external-secret-key"
    assert host.config.active_model == model_alias
    assert host.config.get_active_provider().name == external_provider.name


@pytest.mark.asyncio
async def test_dual_provider_customer_id_mismatch_keeps_stored_mistral_key_and_external_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_account_env(monkeypatch, tmp_path)
    external = ProviderConfig(
        name="internal-ai-gateway",
        api_base="https://internal-ai-gateway.mistralai.com/v1",
        api_key_env_var="LITELLM_API_KEY",
        backend=Backend.GENERIC,
    )
    monkeypatch.setenv(external.api_key_env_var, "external-secret-key")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    config = _dual_provider_config(
        external_provider=external, external_model_alias="gateway-model"
    )
    host = _FakeAccountHost(
        config, growthbook_variants={ExperimentName.OIDC_MIGRATION.value: True}
    )
    controller = AccountController(
        host,
        _StubGateway(
            WhoAmIResult(
                plan_type=AccountPlanKind.CHAT,
                plan_name="INDIVIDUAL",
                customer_id="cust-key",
            )
        ),
        billing_gateway=_NoBilling(),
        credentials=lambda env_var: (
            ApiKeyPlatformCredentialProvider.from_api_key("vibe-secret-key-012345")
            if env_var == "MISTRAL_API_KEY"
            else ApiKeyPlatformCredentialProvider(env_var, bypass_oidc=True)
        ),
        client_entrypoint=lambda: "cli",
    )

    attempt = _FakeAttempt(status="waiting")
    service = _FakeOidcService(attempt)
    removed: list[tuple[str, bool]] = []
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=lambda _client: (
            controller.check_oidc_migration_eligibility()
        ),
        fetch_oidc_customer_id=_oidc_customer("cust-different-workspace"),
    )
    handler._service = service  # type: ignore[assignment]

    with (
        patch(
            "vibe.app_server._provider_auth.active_credential_source",
            return_value=ProviderCredentialSourceKind.OS_KEYRING,
        ),
        patch(
            "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
            side_effect=lambda env_key, *, pop_process_env=True: (
                removed.append((env_key, pop_process_env)) or True
            ),
        ),
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        attempt.status = "completed"
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(poll, OidcPollResponse)
    assert poll.status == "completed"
    assert poll.cli_auth_mechanism == AuthMechanism.API_KEY
    assert poll.stored_api_key_removal == "account_mismatch"
    assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
    assert removed == []
    assert os.environ[external.api_key_env_var] == "external-secret-key"
    assert host.config.active_model == "gateway-model"
    assert host.config.get_active_provider().name == external.name


@pytest.mark.asyncio
@pytest.mark.parametrize("has_mistral_provider", [False, True])
async def test_pure_third_party_user_without_stored_mistral_key_is_not_offered_migration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, has_mistral_provider: bool
) -> None:
    _clean_account_env(monkeypatch, tmp_path)
    external = ProviderConfig(
        name="openai",
        api_base="https://api.openai.com/v1",
        api_key_env_var="OPENAI_API_KEY",
        backend=Backend.GENERIC,
    )
    providers = (
        [next(p for p in DEFAULT_PROVIDERS if p.name == "mistral"), external]
        if has_mistral_provider
        else [external]
    )
    config = build_test_vibe_config(
        active_model="gpt-5",
        providers=providers,
        models=[ModelConfig(name="gpt-5", provider="openai", alias="gpt-5")],
    )
    # No MISTRAL_API_KEY exists in env, .env, or keyring -> ApiKeyPlatformCredentialProvider
    # reports has_credential() == False so mistral_credentials() returns None.
    with patch("vibe.utils.keyring_reads.get_api_key_from_keyring", return_value=None):
        controller = AccountController(
            _FakeAccountHost(
                config, growthbook_variants={ExperimentName.OIDC_MIGRATION.value: True}
            ),
            _StubGateway(
                WhoAmIResult(
                    plan_type=AccountPlanKind.CHAT, plan_name="FREE", customer_id="c-1"
                )
            ),
            billing_gateway=_NoBilling(),
            credentials=lambda env_var: ApiKeyPlatformCredentialProvider(
                env_var, bypass_oidc=True
            ),
            client_entrypoint=lambda: "cli",
        )
        view = await controller.read()
        eligibility = await controller.check_oidc_migration_eligibility()

    assert view.status is AccountStatus.UNAVAILABLE
    assert view.offer_oidc_migration is False
    assert "offerOidcMigration" not in view.model_dump(mode="json", by_alias=True)
    assert eligibility == OidcMigrationEligibility(eligible=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "custom_mistral_api_base",
        "workspace_key",
        "codestral_key",
        "vibe_auth_mechanism_api_key",
        "ci_env",
        "desktop_entrypoint",
    ],
)
async def test_dual_provider_safety_invariants_remain_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    _clean_account_env(monkeypatch, tmp_path)
    external = ProviderConfig(
        name="internal-ai-gateway",
        api_base="https://internal-ai-gateway.mistralai.com/v1",
        api_key_env_var="LITELLM_API_KEY",
        backend=Backend.GENERIC,
    )
    mistral = next(p for p in DEFAULT_PROVIDERS if p.name == "mistral")
    if case == "custom_mistral_api_base":
        mistral = mistral.model_copy(
            update={"api_base": "https://api.eu.mistral.ai/v1"}
        )

    whoami = WhoAmIResult(
        plan_type=(
            AccountPlanKind.API
            if case == "workspace_key"
            else AccountPlanKind.MISTRAL_CODE
            if case == "codestral_key"
            else AccountPlanKind.CHAT
        ),
        plan_name="PAYG" if case == "workspace_key" else "INDIVIDUAL",
        customer_id="cust-1",
    )
    source = ProviderCredentialSourceKind.OS_KEYRING
    if case == "ci_env":
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    if case == "vibe_auth_mechanism_api_key":
        monkeypatch.setenv("VIBE_AUTH_MECHANISM", "api_key")
    entrypoint = "desktop" if case == "desktop_entrypoint" else "cli"

    config = _dual_provider_config(
        external_provider=external,
        external_model_alias="gateway-model",
        mistral_provider=mistral,
    )
    controller = AccountController(
        _FakeAccountHost(
            config, growthbook_variants={ExperimentName.OIDC_MIGRATION.value: True}
        ),
        _StubGateway(whoami),
        billing_gateway=_NoBilling(),
        credentials=lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
            "vibe-secret-key-012345"
        ),
        client_entrypoint=lambda: entrypoint,
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source", return_value=source
    ):
        view = await controller.read()
        eligibility = await controller.check_oidc_migration_eligibility()

    assert view.status is AccountStatus.UNAVAILABLE
    assert view.offer_oidc_migration is False
    assert "offerOidcMigration" not in view.model_dump(mode="json", by_alias=True)
    assert eligibility == OidcMigrationEligibility(eligible=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy_active", [True, False])
async def test_generic_provider_reusing_mistral_api_key_is_ineligible_and_never_deletes_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proxy_active: bool
) -> None:
    _clean_account_env(monkeypatch, tmp_path)
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    mistral = next(p for p in DEFAULT_PROVIDERS if p.name == "mistral")
    proxy = ProviderConfig(
        name="my-proxy",
        api_base="https://proxy.example.com/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.GENERIC,
    )
    config = build_test_vibe_config(
        active_model="proxy-model" if proxy_active else "mistral-model",
        providers=[mistral, proxy],
        models=[
            ModelConfig(
                name="mistral-large-latest", provider="mistral", alias="mistral-model"
            ),
            ModelConfig(name="proxy-model", provider="my-proxy", alias="proxy-model"),
        ],
    )
    host = _FakeAccountHost(
        config, growthbook_variants={ExperimentName.OIDC_MIGRATION.value: True}
    )
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL", customer_id="cust-1"
    )
    controller = AccountController(
        host,
        _StubGateway(whoami),
        billing_gateway=_NoBilling(),
        credentials=lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
            "vibe-secret-key-012345"
        ),
        client_entrypoint=lambda: "cli",
    )

    attempt = _FakeAttempt(status="waiting")
    service = _FakeOidcService(attempt)
    removed: list[tuple[str, bool]] = []
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=lambda _client: (
            controller.check_oidc_migration_eligibility()
        ),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = service  # type: ignore[assignment]

    with (
        patch(
            "vibe.app_server._provider_auth.active_credential_source",
            return_value=ProviderCredentialSourceKind.OS_KEYRING,
        ),
        patch(
            "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
            side_effect=lambda env_key, *, pop_process_env=True: (
                removed.append((env_key, pop_process_env)) or True
            ),
        ),
    ):
        view = await controller.read()
        eligibility = await controller.check_oidc_migration_eligibility()

        assert view.status is (
            AccountStatus.UNAVAILABLE if proxy_active else AccountStatus.READY
        )
        assert view.offer_oidc_migration is False
        assert "offerOidcMigration" not in view.model_dump(mode="json", by_alias=True)
        assert eligibility == OidcMigrationEligibility(eligible=False)

        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        attempt.status = "completed"
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(poll, OidcPollResponse)
    assert poll.status == "completed"
    assert poll.stored_api_key_removal == "skipped"
    assert removed == []


@pytest.mark.asyncio
async def test_oidc_migration_skips_symlinked_env_file_and_reports_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from keyring.errors import NoKeyringError

    from vibe.core.paths import GLOBAL_ENV_FILE

    _clean_account_env(monkeypatch, tmp_path)

    target = tmp_path / "dotfiles.env"
    original_content = "MISTRAL_API_KEY=dotfiles-key\nOTHER_VAR=keep\n"
    target.write_text(original_content, encoding="utf-8")

    env_path = GLOBAL_ENV_FILE.path
    env_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        env_path.symlink_to(target)
    except OSError as err:
        pytest.skip(f"symlinks not supported in this environment: {err}")

    def _no_keyring(env_key: str) -> None:
        raise NoKeyringError("no keyring")

    monkeypatch.setattr(
        "vibe.setup.auth.api_key_persistence.delete_api_key_from_keyring", _no_keyring
    )
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    attempt = _FakeAttempt(status="waiting")
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        on_api_key_migrated=lambda principal: None,
        check_migration_eligibility=_eligible_check("cust-1"),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = _FakeOidcService(attempt)  # type: ignore[assignment]

    with (
        patch("vibe.setup.auth.whoami.clear_cached_whoami"),
        patch("vibe.setup.auth.whoami.clear_all_cached_whoami"),
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        attempt.status = "completed"
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(poll, OidcPollResponse)
    assert poll.status == "completed"
    assert poll.cli_auth_mechanism == AuthMechanism.OIDC
    assert poll.stored_api_key_removal == "skipped"
    assert env_path.is_symlink()
    assert target.read_text(encoding="utf-8") == original_content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target_content", "expected_removal"),
    [
        ("MISTRAL_API_KEY=dotfiles-key\nOTHER_VAR=keep\n", "skipped"),
        ("OTHER_VAR=keep\n", "removed"),
    ],
)
async def test_oidc_migration_reports_skipped_when_keyring_removed_but_symlink_still_holds_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    target_content: str,
    expected_removal: Literal["removed", "skipped"],
) -> None:
    from vibe.core.paths import GLOBAL_ENV_FILE

    _clean_account_env(monkeypatch, tmp_path)

    target = tmp_path / "dotfiles.env"
    target.write_text(target_content, encoding="utf-8")

    env_path = GLOBAL_ENV_FILE.path
    env_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        env_path.symlink_to(target)
    except OSError as err:
        pytest.skip(f"symlinks not supported in this environment: {err}")

    deleted: list[str] = []
    monkeypatch.setattr(
        "vibe.setup.auth.api_key_persistence.delete_api_key_from_keyring",
        lambda env_key: deleted.append(env_key),
    )
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    attempt = _FakeAttempt(status="waiting")
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        on_api_key_migrated=lambda principal: None,
        check_migration_eligibility=_eligible_check("cust-1"),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = _FakeOidcService(attempt)  # type: ignore[assignment]

    with (
        patch("vibe.setup.auth.whoami.clear_cached_whoami"),
        patch("vibe.setup.auth.whoami.clear_all_cached_whoami"),
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        attempt.status = "completed"
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(poll, OidcPollResponse)
    assert poll.status == "completed"
    assert poll.cli_auth_mechanism == AuthMechanism.OIDC
    assert poll.stored_api_key_removal == expected_removal
    assert deleted != []
    assert env_path.is_symlink()
    assert target.read_text(encoding="utf-8") == target_content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored_env_key", "expected_removal", "expect_stored_kept"),
    [
        pytest.param(None, None, False, id="pure-shell-key"),
        pytest.param("unrelated-stored-key", None, True, id="unrelated-stored-key"),
        pytest.param(
            "shell-vibe-key-012345", "removed", False, id="identical-stored-key"
        ),
    ],
)
async def test_process_env_migration_persists_ignore_shell_and_preserves_shell_and_unrelated_keys(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stored_env_key: str | None,
    expected_removal: Literal["removed", "skipped"] | None,
    expect_stored_kept: bool,
) -> None:
    from dotenv import dotenv_values
    from keyring.errors import NoKeyringError

    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.setup.auth._auth_mechanism import (
        read_persisted_auth_mechanism_with_source,
        resolve_cli_auth_mechanism,
    )

    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-vibe-key-012345")
    monkeypatch.setattr(
        "vibe.setup.auth.api_key_persistence.delete_api_key_from_keyring",
        lambda _k: (_ for _ in ()).throw(NoKeyringError("no keyring")),
    )
    monkeypatch.setattr(
        "vibe.utils.keyring.probe_api_key_from_keyring", lambda _k: None
    )
    if stored_env_key is not None:
        GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
        GLOBAL_ENV_FILE.path.write_text(
            f"MISTRAL_API_KEY={stored_env_key}\n", encoding="utf-8"
        )

    config = build_test_vibe_config()
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL", customer_id="cust-1"
    )
    controller = AccountController(
        _FakeAccountHost(
            config, growthbook_variants={ExperimentName.OIDC_MIGRATION.value: True}
        ),
        _StubGateway(whoami),
        billing_gateway=_NoBilling(),
        credentials=lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
            "shell-vibe-key-012345"
        ),
        client_entrypoint=lambda: "cli",
    )

    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.PROCESS_ENV,
    ):
        view = await controller.read()
        eligibility = await controller.check_oidc_migration_eligibility()

    assert view.offer_oidc_migration is True
    assert eligibility == OidcMigrationEligibility(
        eligible=True, expected_customer_id="cust-1", is_process_env=True
    )

    import time

    from pydantic import SecretStr

    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens
    from vibe.setup.auth._oidc_service import OidcAttempt, OidcService

    monkeypatch.setenv("VIBE_TOKEN_STORE", "file")

    class _RealPersistOidcService(OidcService):
        """Drives the real ``OidcService._save_and_notify_credentials`` path
        so mutating ``_persist_oidc_mechanism_on_complete`` fails this test.
        """

        def __init__(self) -> None:
            config = OidcConfig(
                issuer="https://auth.example.test",
                client_id="vibe-cli",
                audience="https://api.mistral.ai",
                redirect_uri="http://127.0.0.1:0/callback",
            )
            super().__init__(OidcClient(config), OidcCredentialStore())
            self._real_attempt = OidcAttempt(attempt_id="attempt-1", flow="browser")

        async def start(
            self,
            *,
            flow: Literal["auto", "browser", "device"] | None = None,
            delegated: bool = False,
        ) -> OidcAttempt:
            del flow, delegated
            self._attempt = self._real_attempt
            return self._real_attempt

        async def complete_with_real_persist(self) -> None:
            tokens = OidcTokens(
                issuer=self.client.config.issuer,
                client_id=self.client.config.client_id,
                audience=self.client.config.audience,
                subject="user-1",
                access_token=SecretStr("access-tok"),
                id_token=SecretStr("id-tok"),
                refresh_token=None,
                expires_at=time.time() + 3600,
            )
            await self._save_and_notify_credentials(tokens)
            self._real_attempt.status = "completed"

    rebound: list[AuthMechanism] = []
    real_service = _RealPersistOidcService()
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: rebound.append(mech) or mech,
        on_api_key_migrated=lambda _principal: None,
        check_migration_eligibility=lambda _client: (
            controller.check_oidc_migration_eligibility()
        ),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = real_service

    with (
        patch(
            "vibe.app_server._provider_auth.active_credential_source",
            return_value=ProviderCredentialSourceKind.PROCESS_ENV,
        ),
        patch("vibe.setup.auth.whoami.clear_cached_whoami"),
        patch("vibe.setup.auth.whoami.clear_all_cached_whoami"),
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        await real_service.complete_with_real_persist()
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(poll, OidcPollResponse)
    assert poll.status == "completed"
    assert poll.cli_auth_mechanism == AuthMechanism.OIDC
    assert poll.stored_api_key_removal == expected_removal
    assert poll.shell_api_key_preserved is True
    assert rebound == [AuthMechanism.OIDC]
    # Shell MISTRAL_API_KEY is untouched in os.environ, yet interactive CLI resolves OIDC.
    assert os.environ["MISTRAL_API_KEY"] == "shell-vibe-key-012345"
    record = read_persisted_auth_mechanism_with_source()
    assert record is not None and record.ignore_shell_api_key is True
    assert resolve_cli_auth_mechanism(entrypoint="cli").mechanism is AuthMechanism.OIDC
    assert (
        resolve_cli_auth_mechanism(entrypoint="programmatic").mechanism
        is AuthMechanism.API_KEY
    )
    if expect_stored_kept:
        assert dotenv_values(GLOBAL_ENV_FILE.path)["MISTRAL_API_KEY"] == stored_env_key
    elif stored_env_key is not None:
        assert "MISTRAL_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)


@pytest.mark.asyncio
async def test_process_env_migration_reports_skipped_when_matching_symlink_env_key_unremovable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When a ``process_env`` migration finds a matching stored key in a symlinked
    ``.env`` file that cannot be removed, it reports ``stored_api_key_removal="skipped"``
    alongside ``shell_api_key_preserved=True`` so the TUI still surfaces a warning.
    """
    from keyring.errors import NoKeyringError

    from vibe.core.paths import GLOBAL_ENV_FILE

    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-vibe-key-012345")
    monkeypatch.setattr(
        "vibe.setup.auth.api_key_persistence.delete_api_key_from_keyring",
        lambda _k: (_ for _ in ()).throw(NoKeyringError("no keyring")),
    )
    monkeypatch.setattr(
        "vibe.utils.keyring.probe_api_key_from_keyring", lambda _k: None
    )
    target = tmp_path / "external.env"
    target.write_text("MISTRAL_API_KEY=shell-vibe-key-012345\n", encoding="utf-8")
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    GLOBAL_ENV_FILE.path.symlink_to(target)

    config = build_test_vibe_config()
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL", customer_id="cust-1"
    )
    controller = AccountController(
        _FakeAccountHost(
            config, growthbook_variants={ExperimentName.OIDC_MIGRATION.value: True}
        ),
        _StubGateway(whoami),
        billing_gateway=_NoBilling(),
        credentials=lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
            "shell-vibe-key-012345"
        ),
        client_entrypoint=lambda: "cli",
    )

    attempt = _FakeAttempt(status="waiting")
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        on_api_key_migrated=lambda _principal: None,
        check_migration_eligibility=lambda _client: (
            controller.check_oidc_migration_eligibility()
        ),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = _FakeOidcService(attempt)  # type: ignore[assignment]

    with (
        patch(
            "vibe.app_server._provider_auth.active_credential_source",
            return_value=ProviderCredentialSourceKind.PROCESS_ENV,
        ),
        patch("vibe.setup.auth.whoami.clear_cached_whoami"),
        patch("vibe.setup.auth.whoami.clear_all_cached_whoami"),
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
        attempt.status = "completed"
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(poll, OidcPollResponse)
    assert poll.stored_api_key_removal == "skipped"
    assert poll.shell_api_key_preserved is True


@pytest.mark.asyncio
async def test_account_controller_payg_migration_gated_by_include_payg_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_account_env(monkeypatch, tmp_path)
    config = build_test_vibe_config()
    payg_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.API, plan_name="PAYG", customer_id="cust-payg"
    )
    creds = lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
        "payg-secret-key-012345"
    )

    # Only main flag ON -> PAYG excluded.
    ctrl_main_only = AccountController(
        _FakeAccountHost(
            config, growthbook_variants={ExperimentName.OIDC_MIGRATION.value: True}
        ),
        _StubGateway(payg_whoami),
        billing_gateway=_NoBilling(),
        credentials=creds,
        client_entrypoint=lambda: "cli",
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.PROCESS_ENV,
    ):
        view_excluded = await ctrl_main_only.read()
    assert view_excluded.offer_oidc_migration is False

    # Main flag OFF + include_payg ON -> PAYG still excluded.
    ctrl_payg_only = AccountController(
        _FakeAccountHost(
            config,
            growthbook_variants={
                ExperimentName.OIDC_MIGRATION.value: False,
                ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value: True,
            },
        ),
        _StubGateway(payg_whoami),
        billing_gateway=_NoBilling(),
        credentials=creds,
        client_entrypoint=lambda: "cli",
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.PROCESS_ENV,
    ):
        view_still_excluded = await ctrl_payg_only.read()
    assert view_still_excluded.offer_oidc_migration is False

    # Both main flag ON + include_payg ON -> PAYG eligible with plan.kind == API.
    ctrl_both = AccountController(
        _FakeAccountHost(
            config,
            growthbook_variants={
                ExperimentName.OIDC_MIGRATION.value: True,
                ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value: True,
            },
        ),
        _StubGateway(payg_whoami),
        billing_gateway=_NoBilling(),
        credentials=creds,
        client_entrypoint=lambda: "cli",
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.PROCESS_ENV,
    ):
        view_offered = await ctrl_both.read()
        eligibility = await ctrl_both.check_oidc_migration_eligibility()
    assert view_offered.offer_oidc_migration is True
    assert view_offered.plan is not None
    assert view_offered.plan.kind is AccountPlanKind.API
    assert eligibility == OidcMigrationEligibility(
        eligible=True, expected_customer_id="cust-payg", is_process_env=True
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_env_key",
    [
        pytest.param(None, id="pure-shell-key"),
        pytest.param("unrelated-stored-key", id="unrelated-stored-key"),
    ],
)
@pytest.mark.parametrize(
    ("oidc_customer_id", "expected_removal"),
    [
        pytest.param("cust-other-org", "account_mismatch", id="account-mismatch"),
        pytest.param(None, "unverified", id="unverified"),
    ],
)
async def test_process_env_migration_verifies_account_ownership_even_without_matching_stored_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stored_env_key: str | None,
    oidc_customer_id: str | None,
    expected_removal: Literal["account_mismatch", "unverified"],
) -> None:
    """Even when ``should_remove`` is False (pure shell key or unrelated stored key),
    ``_cleanup_migrated_api_key`` still verifies ``expected_customer_id`` so signing
    into a different org/account surfaces ``account_mismatch`` / ``unverified``
    alongside ``shell_api_key_preserved=True``.
    """
    from dotenv import dotenv_values
    from keyring.errors import NoKeyringError

    from vibe.core.paths import GLOBAL_ENV_FILE

    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-vibe-key-012345")
    monkeypatch.setattr(
        "vibe.setup.auth.api_key_persistence.delete_api_key_from_keyring",
        lambda _k: (_ for _ in ()).throw(NoKeyringError("no keyring")),
    )
    monkeypatch.setattr(
        "vibe.utils.keyring.probe_api_key_from_keyring", lambda _k: None
    )
    if stored_env_key is not None:
        GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
        GLOBAL_ENV_FILE.path.write_text(
            f"MISTRAL_API_KEY={stored_env_key}\n", encoding="utf-8"
        )

    attempt = _FakeAttempt(status="waiting")
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=_eligible_check("cust-1", is_process_env=True),
        fetch_oidc_customer_id=_oidc_customer(oidc_customer_id),
    )
    handler._service = _FakeOidcService(attempt)  # type: ignore[assignment]

    await handler.dispatch(
        "setup/oidc-start", {"removeStoredApiKey": True}, client_info=_cli_client("cli")
    )
    write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
    attempt.status = "completed"
    poll = await handler.dispatch(
        "setup/oidc-poll", {"attemptId": "attempt-1"}, client_info=_cli_client("cli")
    )

    assert isinstance(poll, OidcPollResponse)
    assert poll.status == "completed"
    assert poll.stored_api_key_removal == expected_removal
    if expected_removal == "account_mismatch":
        assert poll.cli_auth_mechanism == AuthMechanism.API_KEY
        assert poll.shell_api_key_preserved is False
        assert read_persisted_auth_mechanism() is None
        assert (
            resolve_cli_auth_mechanism(entrypoint="cli").mechanism
            is AuthMechanism.API_KEY
        )
    else:
        assert poll.cli_auth_mechanism == AuthMechanism.OIDC
        assert poll.shell_api_key_preserved is True
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
    if stored_env_key is not None:
        assert dotenv_values(GLOBAL_ENV_FILE.path)["MISTRAL_API_KEY"] == stored_env_key


@pytest.mark.asyncio
async def test_setup_oidc_captures_client_session_env_for_shell_key_preservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ADR 0023: ``SetupOidcHandler`` captures the client's shell key state at
    ``setup/oidc-start`` from ``SessionEnvironment`` / ``environ`` rather than
    reading ambient server ``os.environ`` during poll/cleanup.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    _clean_account_env(monkeypatch, tmp_path)
    # Shared server strips MISTRAL_API_KEY from its own process environment.
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    attempt_with_shell = _FakeAttempt(status="waiting")
    handler_with_shell = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=_eligible_check("cust-1", is_process_env=True),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler_with_shell._service = _FakeOidcService(attempt_with_shell)  # type: ignore[assignment]

    client_env = SessionEnvironment.from_client({"MISTRAL_API_KEY": "client-shell-key"})
    with using_session_environment(client_env):
        await handler_with_shell.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
    write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
    attempt_with_shell.status = "completed"
    # Poll outside using_session_environment still reflects the captured client env.
    poll_with_shell = await handler_with_shell.dispatch(
        "setup/oidc-poll", {"attemptId": "attempt-1"}, client_info=_cli_client("cli")
    )
    assert isinstance(poll_with_shell, OidcPollResponse)
    assert poll_with_shell.shell_api_key_preserved is True

    # Conversely, when server os.environ has a key but the client's SessionEnvironment
    # does NOT, shell_api_key_preserved stays False even though ignore_shell_api_key=True.
    monkeypatch.setenv("MISTRAL_API_KEY", "other-terminal-key")
    attempt_no_shell = _FakeAttempt(status="waiting")
    handler_no_shell = SetupOidcHandler(on_auth_mechanism_selected=lambda mech: mech)
    handler_no_shell._service = _FakeOidcService(attempt_no_shell)  # type: ignore[assignment]
    empty_client_env = SessionEnvironment.from_client({})
    with using_session_environment(empty_client_env):
        await handler_no_shell.dispatch(
            "setup/oidc-start", {}, client_info=_cli_client("cli")
        )
    write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
    attempt_no_shell.status = "completed"
    poll_no_shell = await handler_no_shell.dispatch(
        "setup/oidc-poll", {"attemptId": "attempt-1"}, client_info=_cli_client("cli")
    )
    assert isinstance(poll_no_shell, OidcPollResponse)
    assert poll_no_shell.shell_api_key_preserved is False


@pytest.mark.asyncio
async def test_account_view_serializes_oidc_migration_mode_and_omits_when_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_account_env(monkeypatch, tmp_path)
    config = build_test_vibe_config()
    creds = lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
        "vibe-secret-key-012345"
    )
    vibe_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        customer_id="cust-1",
        api_key_scope="vibe",
    )

    # Off -> both offerOidcMigration and oidcMigrationMode omitted.
    ctrl_off = AccountController(
        _FakeAccountHost(config),
        _StubGateway(vibe_whoami),
        billing_gateway=_NoBilling(),
        credentials=creds,
        client_entrypoint=lambda: "cli",
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        view_off = await ctrl_off.read()
    wire_off = view_off.model_dump(mode="json", by_alias=True)
    assert view_off.offer_oidc_migration is False
    assert view_off.oidc_migration_mode is None
    assert "offerOidcMigration" not in wire_off
    assert "oidcMigrationMode" not in wire_off

    # Soft -> offerOidcMigration=True and oidcMigrationMode="soft".
    ctrl_soft = AccountController(
        _FakeAccountHost(
            config, growthbook_variants={ExperimentName.OIDC_MIGRATION.value: True}
        ),
        _StubGateway(vibe_whoami),
        billing_gateway=_NoBilling(),
        credentials=creds,
        client_entrypoint=lambda: "cli",
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        view_soft = await ctrl_soft.read()
    wire_soft = view_soft.model_dump(mode="json", by_alias=True)
    assert view_soft.offer_oidc_migration is True
    assert view_soft.oidc_migration_mode == "soft"
    assert wire_soft["offerOidcMigration"] is True
    assert wire_soft["oidcMigrationMode"] == "soft"

    # Forced with explicit api_key_scope="vibe" -> oidcMigrationMode="forced".
    ctrl_forced = AccountController(
        _FakeAccountHost(
            config,
            growthbook_variants={ExperimentName.OIDC_MIGRATION_MODE.value: "forced"},
        ),
        _StubGateway(vibe_whoami),
        billing_gateway=_NoBilling(),
        credentials=creds,
        client_entrypoint=lambda: "cli",
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        view_forced = await ctrl_forced.read()
        check_forced = await ctrl_forced.check_oidc_migration_eligibility()
    wire_forced = view_forced.model_dump(mode="json", by_alias=True)
    assert view_forced.offer_oidc_migration is True
    assert view_forced.oidc_migration_mode == "forced"
    assert wire_forced["offerOidcMigration"] is True
    assert wire_forced["oidcMigrationMode"] == "forced"
    assert check_forced == OidcMigrationEligibility(
        eligible=True, expected_customer_id="cust-1"
    )

    # Forced rollout with legacy backend omitting api_key_scope -> downgraded to "soft".
    legacy_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        customer_id="cust-1",
        api_key_scope=None,
    )
    ctrl_legacy = AccountController(
        _FakeAccountHost(
            config,
            growthbook_variants={ExperimentName.OIDC_MIGRATION_MODE.value: "forced"},
        ),
        _StubGateway(legacy_whoami),
        billing_gateway=_NoBilling(),
        credentials=creds,
        client_entrypoint=lambda: "cli",
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        view_legacy = await ctrl_legacy.read()
    assert view_legacy.offer_oidc_migration is True
    assert view_legacy.oidc_migration_mode == "soft"

    # Forced rollout with workspace PAYG key + include_payg -> downgraded to "soft".
    payg_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="PAY_AS_YOU_GO",
        customer_id="cust-2",
        api_key_scope="workspace",
    )
    ctrl_payg = AccountController(
        _FakeAccountHost(
            config,
            growthbook_variants={
                ExperimentName.OIDC_MIGRATION_MODE.value: "forced",
                ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value: True,
            },
        ),
        _StubGateway(payg_whoami),
        billing_gateway=_NoBilling(),
        credentials=creds,
        client_entrypoint=lambda: "cli",
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        view_payg = await ctrl_payg.read()
    assert view_payg.offer_oidc_migration is True
    assert view_payg.oidc_migration_mode == "soft"

    # Forced rollout with PR #100731 is_vibe_api_key=True (no api_key_scope) -> "forced".
    vibe_bool_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        customer_id="cust-3",
        is_vibe_api_key=True,
    )
    ctrl_bool_forced = AccountController(
        _FakeAccountHost(
            config,
            growthbook_variants={ExperimentName.OIDC_MIGRATION_MODE.value: "forced"},
        ),
        _StubGateway(vibe_bool_whoami),
        billing_gateway=_NoBilling(),
        credentials=creds,
        client_entrypoint=lambda: "cli",
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        view_bool_forced = await ctrl_bool_forced.read()
    assert view_bool_forced.offer_oidc_migration is True
    assert view_bool_forced.oidc_migration_mode == "forced"

    # PR #100731 is_vibe_api_key=False on API plan + include_payg -> "soft" (never forced).
    payg_bool_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="PAY_AS_YOU_GO",
        customer_id="cust-4",
        is_vibe_api_key=False,
    )
    ctrl_bool_payg = AccountController(
        _FakeAccountHost(
            config,
            growthbook_variants={
                ExperimentName.OIDC_MIGRATION_MODE.value: "forced",
                ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value: True,
            },
        ),
        _StubGateway(payg_bool_whoami),
        billing_gateway=_NoBilling(),
        credentials=creds,
        client_entrypoint=lambda: "cli",
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        view_bool_payg = await ctrl_bool_payg.read()
    assert view_bool_payg.offer_oidc_migration is True
    assert view_bool_payg.oidc_migration_mode == "soft"

    # PR #100731 is_vibe_api_key=False on CHAT plan -> fails closed (None).
    contradictory_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        customer_id="cust-5",
        is_vibe_api_key=False,
    )
    ctrl_bool_false = AccountController(
        _FakeAccountHost(
            config,
            growthbook_variants={
                ExperimentName.OIDC_MIGRATION_MODE.value: "forced",
                ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value: True,
            },
        ),
        _StubGateway(contradictory_whoami),
        billing_gateway=_NoBilling(),
        credentials=creds,
        client_entrypoint=lambda: "cli",
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        view_bool_false = await ctrl_bool_false.read()
    assert view_bool_false.offer_oidc_migration is False
    assert view_bool_false.oidc_migration_mode is None


@pytest.mark.asyncio
async def test_forced_mode_account_read_does_not_wait_for_slow_billing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncio
    import time

    _clean_account_env(monkeypatch, tmp_path)

    slow = [True]

    class _SlowBilling:
        async def read(self, **kwargs):
            from vibe.app_server._billing import BillingRead, BudgetDetail, BudgetResult

            if slow[0]:
                await asyncio.sleep(10.0)
                return BillingRead()
            await asyncio.sleep(0.05)
            return BillingRead(
                budget=BudgetResult(
                    vibe_budget=BudgetDetail(usage_percentage=25.0, initial_budget=10.0)
                )
            )

    config = build_test_vibe_config()
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        customer_id="cust-1",
        api_key_scope="vibe",
    )
    controller = AccountController(
        _FakeAccountHost(
            config,
            growthbook_variants={ExperimentName.OIDC_MIGRATION_MODE.value: "forced"},
        ),
        _StubGateway(whoami),
        billing_gateway=_SlowBilling(),
        credentials=lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
            "vibe-secret-key-012345"
        ),
        client_entrypoint=lambda: "cli",
    )
    started = time.monotonic()
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        view = await controller.read()
        elapsed = time.monotonic() - started
        slow[0] = False
        follow_up = await controller.read()
    assert elapsed < 0.5
    assert view.status is AccountStatus.READY
    assert view.offer_oidc_migration is True
    assert view.oidc_migration_mode == "forced"
    assert view.plan is not None
    assert view.plan.title == "Pro"
    assert view.budget is None
    assert follow_up.budget is not None
    assert follow_up.budget.usage_percentage == 25.0


@pytest.mark.asyncio
async def test_forced_mode_setup_oidc_start_rechecks_eligibility_and_customer_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_account_env(monkeypatch, tmp_path)
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    config = build_test_vibe_config()
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        customer_id="cust-expected",
        api_key_scope="vibe",
    )
    # Only vibe_cli_oidc_migration_mode="forced" is enabled (legacy boolean is False).
    controller = AccountController(
        _FakeAccountHost(
            config,
            growthbook_variants={ExperimentName.OIDC_MIGRATION_MODE.value: "forced"},
        ),
        _StubGateway(whoami),
        billing_gateway=_NoBilling(),
        credentials=lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
            "vibe-secret-key-012345"
        ),
        client_entrypoint=lambda: "cli",
    )

    attempt = _FakeAttempt(status="waiting")
    removed: list[str] = []
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=lambda _client: (
            controller.check_oidc_migration_eligibility()
        ),
        fetch_oidc_customer_id=_oidc_customer("cust-different"),
    )
    handler._service = _FakeOidcService(attempt)  # type: ignore[assignment]

    with (
        patch(
            "vibe.app_server._provider_auth.active_credential_source",
            return_value=ProviderCredentialSourceKind.OS_KEYRING,
        ),
        patch(
            "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
            side_effect=lambda env_key, **_kw: removed.append(env_key) or True,
        ),
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True},
            client_info=_cli_client("cli"),
        )
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        attempt.status = "completed"
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )

    assert isinstance(poll, OidcPollResponse)
    assert poll.status == "completed"
    assert poll.stored_api_key_removal == "account_mismatch"
    assert removed == []


@pytest.mark.asyncio
async def test_account_controller_downgrades_disk_cached_forced_variant_to_soft(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from vibe.app_server._cached_layers import _apply_cached_experiment_variants
    from vibe.core.experiments.models import EvalResponse, FeatureDefinition

    _clean_account_env(monkeypatch, tmp_path)
    config = build_test_vibe_config()
    host = _FakeAccountHost(config)
    layer = GrowthbookLayer()
    host.config_orchestrator.insert_layer(layer, 0)

    cached_eval = EvalResponse(
        features={
            ExperimentName.OIDC_MIGRATION_MODE.value: FeatureDefinition(
                defaultValue="forced"
            )
        }
    )
    with patch(
        "vibe.app_server._cached_layers.load_cached_eval_response",
        return_value=cached_eval,
    ):
        await _apply_cached_experiment_variants(host.config_orchestrator)

    assert layer.from_cache is True
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        customer_id="cust-1",
        api_key_scope="vibe",
    )
    controller = AccountController(
        host,
        _StubGateway(whoami),
        billing_gateway=_NoBilling(),
        credentials=lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
            "vibe-secret-key-012345"
        ),
        client_entrypoint=lambda: "cli",
    )

    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        cached_view = await controller.read()
    assert cached_view.offer_oidc_migration is True
    assert cached_view.oidc_migration_mode == "soft"

    # Explicit local env var still activates forced mode for QA/testing.
    monkeypatch.setenv(OIDC_MIGRATION_MODE_ENV_VAR, "forced")
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        env_view = await controller.read()
    assert env_view.oidc_migration_mode == "forced"
    monkeypatch.delenv(OIDC_MIGRATION_MODE_ENV_VAR)

    # Once live eval confirms the variants, forced mode activates.
    layer.set_variants(
        {ExperimentName.OIDC_MIGRATION_MODE.value: "forced"}, from_cache=False
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        live_view = await controller.read()
    assert live_view.oidc_migration_mode == "forced"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_process_env", "prior_mechanism"),
    [
        pytest.param(False, AuthMechanism.API_KEY, id="stored-key-with-prior-file"),
        pytest.param(False, None, id="stored-key-without-prior-file"),
        pytest.param(True, None, id="process-env-without-prior-file"),
    ],
)
async def test_oidc_migration_account_mismatch_rolls_back_tokens_mechanism_and_connection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    is_process_env: bool,
    prior_mechanism: AuthMechanism | None,
) -> None:
    """Confirmed ``account_mismatch`` during OIDC migration clears the newly
    stored OIDC tokens, restores ``auth_mechanism.json`` (never leaving it on
    ``oidc``), keeps the existing API key untouched, rebinds the connection
    back to ``api_key``, and does not break a later non-migration OIDC sign-in.
    """
    import time

    from dotenv import dotenv_values
    from pydantic import SecretStr

    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens
    from vibe.setup.auth._oidc_service import OidcAttempt, OidcService

    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv("VIBE_TOKEN_STORE", "file")
    if is_process_env:
        monkeypatch.setenv("MISTRAL_API_KEY", "shell-paid-key-012345")
    else:
        GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
        GLOBAL_ENV_FILE.path.write_text(
            "MISTRAL_API_KEY=stored-paid-key-012345\n", encoding="utf-8"
        )
    if prior_mechanism is not None:
        write_persisted_auth_mechanism(
            prior_mechanism, source=AuthMechanismSource.EXPLICIT
        )

    class _RealPersistOidcService(OidcService):
        def __init__(self) -> None:
            config = OidcConfig(
                issuer="https://auth.example.test",
                client_id="vibe-cli",
                audience="https://api.mistral.ai",
                redirect_uri="http://127.0.0.1:0/callback",
            )
            super().__init__(OidcClient(config), OidcCredentialStore())
            self._counter = 0

        async def start(
            self,
            *,
            flow: Literal["auto", "browser", "device"] | None = None,
            delegated: bool = False,
        ) -> OidcAttempt:
            del flow, delegated
            self._counter += 1
            attempt = OidcAttempt(attempt_id=f"attempt-{self._counter}", flow="browser")
            self._attempt = attempt
            return attempt

        async def complete_with_real_persist(self, subject: str = "user-1") -> None:
            assert self._attempt is not None
            tokens = OidcTokens(
                issuer=self.client.config.issuer,
                client_id=self.client.config.client_id,
                audience=self.client.config.audience,
                subject=subject,
                access_token=SecretStr(f"access-{subject}"),
                id_token=SecretStr(f"id-{subject}"),
                refresh_token=None,
                expires_at=time.time() + 3600,
            )
            await self._save_and_notify_credentials(tokens)
            self._attempt.status = "completed"

    rebound: list[AuthMechanism] = []
    cred_changes = 0

    def _on_cred_changed() -> None:
        nonlocal cred_changes
        cred_changes += 1

    real_service = _RealPersistOidcService()
    real_service.on_credentials_changed = _on_cred_changed
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: rebound.append(mech) or mech,
        on_credentials_changed=_on_cred_changed,
        check_migration_eligibility=_eligible_check(
            "cust-paid-org", is_process_env=is_process_env
        ),
        fetch_oidc_customer_id=_oidc_customer("cust-free-personal-org"),
    )
    handler._service = real_service

    start = await handler.dispatch(
        "setup/oidc-start", {"removeStoredApiKey": True}, client_info=_cli_client("cli")
    )
    assert isinstance(start, OidcStartResponse)
    await real_service.complete_with_real_persist("wrong-org-user")
    assert await OidcCredentialStore().load() is not None
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC

    poll = await handler.dispatch(
        "setup/oidc-poll",
        {"attemptId": start.attempt_id},
        client_info=_cli_client("cli"),
    )
    assert isinstance(poll, OidcPollResponse)
    assert poll.status == "completed"
    assert poll.cli_auth_mechanism == AuthMechanism.API_KEY
    assert poll.stored_api_key_removal == "account_mismatch"
    assert poll.shell_api_key_preserved is False
    assert rebound == [AuthMechanism.OIDC, AuthMechanism.API_KEY]
    assert cred_changes >= 2

    # Stored OIDC tokens were removed so a restart cannot re-enter OIDC on the wrong org.
    assert await OidcCredentialStore().load() is None
    if is_process_env:
        assert read_persisted_auth_mechanism() is None
        assert os.environ["MISTRAL_API_KEY"] == "shell-paid-key-012345"
    else:
        persisted = read_persisted_auth_mechanism_with_source()
        assert persisted is not None
        assert persisted.mechanism is AuthMechanism.API_KEY
        assert persisted.ignore_shell_api_key is False
        expected_source = (
            AuthMechanismSource.EXPLICIT
            if prior_mechanism is not None
            else AuthMechanismSource.INFERRED
        )
        assert persisted.source is expected_source
        assert (
            dotenv_values(GLOBAL_ENV_FILE.path)["MISTRAL_API_KEY"]
            == "stored-paid-key-012345"
        )
    assert (
        resolve_cli_auth_mechanism(entrypoint="cli").mechanism is AuthMechanism.API_KEY
    )

    # Idempotent follow-up poll returns the same rolled-back state without error.
    poll_again = await handler.dispatch(
        "setup/oidc-poll",
        {"attemptId": start.attempt_id},
        client_info=_cli_client("cli"),
    )
    assert isinstance(poll_again, OidcPollResponse)
    assert poll_again.cli_auth_mechanism == AuthMechanism.API_KEY
    assert poll_again.stored_api_key_removal == "account_mismatch"
    assert rebound == [AuthMechanism.OIDC, AuthMechanism.API_KEY]

    # A subsequent non-migration OIDC sign-in still persists OIDC normally.
    start_direct = await handler.dispatch(
        "setup/oidc-start", {}, client_info=_cli_client("cli")
    )
    assert isinstance(start_direct, OidcStartResponse)
    await real_service.complete_with_real_persist("direct-login-user")
    poll_direct = await handler.dispatch(
        "setup/oidc-poll",
        {"attemptId": start_direct.attempt_id},
        client_info=_cli_client("cli"),
    )
    assert isinstance(poll_direct, OidcPollResponse)
    assert poll_direct.cli_auth_mechanism == AuthMechanism.OIDC
    assert poll_direct.stored_api_key_removal is None
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
    loaded = await OidcCredentialStore().load()
    assert loaded is not None and loaded.subject == "direct-login-user"


@pytest.mark.asyncio
async def test_migration_eligibility_captures_identity_org_and_workspace_and_defers_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import time
    from unittest.mock import AsyncMock

    from pydantic import SecretStr

    from vibe.core.identity import IdentityResult
    from vibe.core.identity_cache import IdentityCache
    from vibe.setup.auth import _oidc_tenant
    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcTenant as StoredOidcTenant,
        OidcTokens,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenantOption

    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv(OIDC_MIGRATION_ENV_VAR, "1")
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)

    # 1. AccountController.check_oidc_migration_eligibility captures org & workspace
    #    from IdentityCache alongside customer_id.
    config = build_test_vibe_config()

    class _FakeIdentityGateway:
        async def read(self, *, base_url, credentials, timeout=None) -> IdentityResult:
            del base_url, credentials, timeout
            return IdentityResult.model_validate({
                "id": "user-1",
                "organization": {"id": "org-api", "name": "Acme"},
                "workspace": {"id": "ws-api", "name": "Main"},
            })

    controller = AccountController(
        _FakeAccountHost(config),
        _StubGateway(
            WhoAmIResult(
                plan_type=AccountPlanKind.CHAT, plan_name="FREE", customer_id="cust-1"
            )
        ),
        billing_gateway=_NoBilling(),
        credentials=lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
            "vibe-secret-key-012345"
        ),
        client_entrypoint=lambda: "cli",
        identity_cache=IdentityCache(),
        identity_gateway=_FakeIdentityGateway(),
    )
    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        AsyncMock(return_value=ProviderCredentialSourceKind.OS_KEYRING),
    ):
        eligibility = await controller.check_oidc_migration_eligibility()
    assert eligibility == OidcMigrationEligibility(
        eligible=True,
        expected_customer_id="cust-1",
        expected_organization_id="org-api",
        expected_workspace_id="ws-api",
        is_process_env=False,
    )

    # 2. deferApiKeyCleanup=True defers removal from oidc-poll to oidc-select-tenant,
    #    and oidc-list-tenants surfaces suggested={organizationId, workspaceId}.
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    store = OidcCredentialStore()
    tokens = OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="client-id",
        audience="https://api.mistral.ai",
        subject="sub-1",
        access_token=SecretStr("access"),
        refresh_token=SecretStr("refresh"),
        id_token=SecretStr("id-token"),
        expires_at=time.time() + 3600,
        id_token_expires_at=time.time() + 3600,
    )
    await store.save(tokens)

    attempt = _FakeAttempt(status="waiting")
    fake_service = _FakeOidcService(attempt)
    fake_service.store = store  # type: ignore[attr-defined]
    fake_service.access_tokens = AsyncMock(return_value=tokens)  # type: ignore[attr-defined]
    removed: list[str] = []

    async def _check_elig(_client: ClientInfo) -> OidcMigrationEligibility:
        return eligibility

    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        on_api_key_migrated=lambda _principal: None,
        check_migration_eligibility=_check_elig,
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = fake_service  # type: ignore[assignment]
    monkeypatch.setattr(
        _oidc_tenant,
        "list_oidc_tenants",
        AsyncMock(
            return_value=[
                OidcTenantOption("org-api", "Acme", "ws-api", "Main"),
                OidcTenantOption("org-other", "Other", "ws-other", "Lab"),
            ]
        ),
    )

    with (
        patch(
            "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
            side_effect=lambda env_var: removed.append(env_var) or True,
        ),
        patch(
            "vibe.setup.auth.api_key_persistence.has_unremovable_env_file_api_key",
            return_value=False,
        ),
        patch("vibe.setup.auth.whoami.clear_cached_whoami"),
        patch("vibe.setup.auth.whoami.clear_all_cached_whoami"),
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True, "deferApiKeyCleanup": True},
            client_info=_cli_client("cli"),
        )
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        attempt.status = "completed"
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )
        assert isinstance(poll, OidcPollResponse)
        assert poll.status == "completed"
        assert poll.stored_api_key_removal is None
        assert removed == []

        listed = (await handler.dispatch("setup/oidc-list-tenants", {})).model_dump()
        assert listed["suggested"] == {
            "organizationId": "org-api",
            "workspaceId": "ws-api",
        }

        selected = (
            await handler.dispatch(
                "setup/oidc-select-tenant",
                {
                    "organizationId": "org-api",
                    "workspaceId": "ws-api",
                    "attemptId": "attempt-1",
                },
            )
        ).model_dump()
        assert selected == {
            "organizationId": "org-api",
            "workspaceId": "ws-api",
            "cliAuthMechanism": "oidc",
            "storedApiKeyRemoval": "removed",
            "shellApiKeyPreserved": False,
        }
        assert removed == ["MISTRAL_API_KEY"]
        reloaded = await store.reload()
        assert reloaded is not None
        assert reloaded.tenant == StoredOidcTenant(
            selection="", organization_id="org-api", workspace_id="ws-api"
        )


@pytest.mark.asyncio
async def test_deferred_migration_select_tenant_rolls_back_on_account_mismatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PR #103206 rollback works through setup/oidc-select-tenant when cleanup was deferred."""
    import time
    from unittest.mock import AsyncMock

    from pydantic import SecretStr

    from vibe.setup.auth._auth_mechanism import read_persisted_auth_mechanism
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens

    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv(OIDC_MIGRATION_ENV_VAR, "1")
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    store = OidcCredentialStore()
    tokens = OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="client-id",
        audience="https://api.mistral.ai",
        subject="sub-1",
        access_token=SecretStr("access"),
        refresh_token=SecretStr("refresh"),
        id_token=SecretStr("id-token"),
        expires_at=time.time() + 3600,
        id_token_expires_at=time.time() + 3600,
    )
    await store.save(tokens)

    attempt = _FakeAttempt(status="waiting")
    fake_service = _FakeOidcService(attempt)
    clear_mock = AsyncMock(side_effect=lambda **_: store._clear_locked() or True)
    fake_service.store = store  # type: ignore[attr-defined]
    fake_service.clear_session = clear_mock  # type: ignore[attr-defined]
    rebound_mechs: list[AuthMechanism] = []

    def _on_select(mech: AuthMechanism) -> AuthMechanism:
        rebound_mechs.append(mech)
        return mech

    handler = SetupOidcHandler(
        on_auth_mechanism_selected=_on_select,
        check_migration_eligibility=_eligible_check("cust-paid"),
        fetch_oidc_customer_id=_oidc_customer("cust-free"),
    )
    handler._service = fake_service  # type: ignore[assignment]

    await handler.dispatch(
        "setup/oidc-start",
        {"removeStoredApiKey": True, "deferApiKeyCleanup": True},
        client_info=_cli_client("cli"),
    )
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    attempt.status = "completed"
    poll = await handler.dispatch(
        "setup/oidc-poll", {"attemptId": "attempt-1"}, client_info=_cli_client("cli")
    )
    assert isinstance(poll, OidcPollResponse)
    assert poll.stored_api_key_removal is None

    selected = (
        await handler.dispatch(
            "setup/oidc-select-tenant",
            {
                "organizationId": "org-free",
                "workspaceId": "ws-free",
                "attemptId": "attempt-1",
            },
        )
    ).model_dump()
    assert selected == {
        "organizationId": "org-free",
        "workspaceId": "ws-free",
        "cliAuthMechanism": "api_key",
        "storedApiKeyRemoval": "account_mismatch",
        "shellApiKeyPreserved": False,
    }
    assert rebound_mechs[-1] is AuthMechanism.API_KEY
    assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
    assert await store.reload() is None
    assert handler._migration is None

    # Retrying select-tenant with the same attemptId after rollback cleared tokens
    # must idempotently return the cached rollback result instead of failing on missing tokens.
    retried = (
        await handler.dispatch(
            "setup/oidc-select-tenant",
            {
                "organizationId": "org-free",
                "workspaceId": "ws-free",
                "attemptId": "attempt-1",
            },
        )
    ).model_dump()
    assert retried == selected
    assert await store.reload() is None


@pytest.mark.asyncio
async def test_select_tenant_rejects_unfinished_or_unknown_attempt_without_rebinding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import time

    from pydantic import SecretStr

    from vibe.app_server._dispatch import RequestFailure
    from vibe.setup.auth._oidc_config import OidcError
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens

    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv(OIDC_MIGRATION_ENV_VAR, "1")
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")

    store = OidcCredentialStore()
    tokens = OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="client-id",
        audience="https://api.mistral.ai",
        subject="sub-1",
        access_token=SecretStr("access"),
        refresh_token=SecretStr("refresh"),
        id_token=SecretStr("id-token"),
        expires_at=time.time() + 3600,
        id_token_expires_at=time.time() + 3600,
    )
    await store.save(tokens)

    attempt = _FakeAttempt(status="waiting")
    fake_service = _FakeOidcService(attempt)
    fake_service.store = store  # type: ignore[attr-defined]

    def _poll(attempt_id: str) -> _FakeAttempt:
        if attempt_id != attempt.attempt_id:
            raise OidcError("Unknown OIDC sign-in attempt")
        return attempt

    fake_service.poll = _poll  # type: ignore[method-assign]
    rebound_mechs: list[AuthMechanism] = []
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: rebound_mechs.append(mech) or mech,
        check_migration_eligibility=_eligible_check("cust-1"),
    )
    handler._service = fake_service  # type: ignore[assignment]

    await handler.dispatch(
        "setup/oidc-start",
        {"removeStoredApiKey": True, "deferApiKeyCleanup": True},
        client_info=_cli_client("cli"),
    )
    for attempt_id, expected_err in (
        ("attempt-1", "has not completed"),
        ("stale-unknown", "no longer active"),
    ):
        with pytest.raises(RequestFailure, match=expected_err):
            await handler.dispatch(
                "setup/oidc-select-tenant",
                {
                    "organizationId": "org-1",
                    "workspaceId": "ws-1",
                    "attemptId": attempt_id,
                },
            )
    assert rebound_mechs == []
    reloaded = await store.reload()
    assert reloaded is not None
    assert reloaded.tenant is None


@pytest.mark.asyncio
async def test_select_tenant_rejects_stale_completed_attempt_and_session_swap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Delayed select-tenant from a superseded attempt or swapped OIDC session must not mutate the newer session."""
    import time

    from pydantic import SecretStr

    from vibe.app_server._dispatch import RequestFailure
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens

    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv(OIDC_MIGRATION_ENV_VAR, "1")
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")

    def _tokens(subject: str, session_id: str) -> OidcTokens:
        return OidcTokens(
            issuer="https://auth.mistral.ai",
            client_id="client-id",
            audience="https://api.mistral.ai",
            subject=subject,
            session_id=session_id,
            access_token=SecretStr(f"access-{session_id}"),
            refresh_token=SecretStr(f"refresh-{session_id}"),
            id_token=SecretStr(f"id-{session_id}"),
            expires_at=time.time() + 3600,
            id_token_expires_at=time.time() + 3600,
        )

    store = OidcCredentialStore()
    await store.save(_tokens("sub-1", "sess-1"))

    attempts = [
        _FakeAttempt(attempt_id="attempt-1", status="waiting"),
        _FakeAttempt(attempt_id="attempt-2", status="waiting"),
    ]
    start_idx = 0

    class _MultiAttemptService:
        def __init__(self) -> None:
            self.store = store
            self.on_attempt_started = None
            self.on_attempt_done = None
            self.on_credentials_changed = None

        async def start(self, **_: Any) -> _FakeAttempt:
            nonlocal start_idx
            att = attempts[start_idx]
            start_idx += 1
            return att

        def poll(self, attempt_id: str) -> _FakeAttempt:
            for att in attempts:
                if att.attempt_id == attempt_id:
                    return att
            raise AssertionError(f"unexpected {attempt_id}")

        async def cancel(self, attempt_id: str | None = None) -> None:
            pass

    rebound_mechs: list[AuthMechanism] = []
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: rebound_mechs.append(mech) or mech,
        check_migration_eligibility=_eligible_check("cust-1"),
    )
    handler._service = _MultiAttemptService()  # type: ignore[assignment]

    # 1. Attempt 1 completes under sess-1 (sub-1).
    await handler.dispatch(
        "setup/oidc-start",
        {"removeStoredApiKey": True, "deferApiKeyCleanup": True},
        client_info=_cli_client("cli"),
    )
    attempts[0].status = "completed"
    await handler.dispatch(
        "setup/oidc-poll", {"attemptId": "attempt-1"}, client_info=_cli_client("cli")
    )

    # 2. Before select-tenant arrives for attempt-1, another sign-in replaces stored tokens with sub-2/sess-2.
    await store.save(_tokens("sub-2", "sess-2"))
    rebound_before = len(rebound_mechs)
    with pytest.raises(RequestFailure, match="OIDC session changed"):
        await handler.dispatch(
            "setup/oidc-select-tenant",
            {
                "organizationId": "org-1",
                "workspaceId": "ws-1",
                "attemptId": "attempt-1",
            },
        )
    reloaded = await store.reload()
    assert reloaded is not None
    assert reloaded.subject == "sub-2"
    assert reloaded.tenant is None
    assert len(rebound_mechs) == rebound_before

    # 3. Starting attempt-2 supersedes attempt-1: a delayed select-tenant for attempt-1 is rejected.
    await handler.dispatch(
        "setup/oidc-start",
        {"removeStoredApiKey": True, "deferApiKeyCleanup": True},
        client_info=_cli_client("cli"),
    )
    with pytest.raises(RequestFailure, match="no longer active"):
        await handler.dispatch(
            "setup/oidc-select-tenant",
            {
                "organizationId": "org-1",
                "workspaceId": "ws-1",
                "attemptId": "attempt-1",
            },
        )
    reloaded = await store.reload()
    assert reloaded is not None
    assert reloaded.tenant is None


@pytest.mark.asyncio
async def test_new_oidc_start_finalizes_superseded_deferred_migration_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv(OIDC_MIGRATION_ENV_VAR, "1")

    removed: list[str] = []
    attempt = _FakeAttempt(status="waiting")
    fake_service = _FakeOidcService(attempt)
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=_eligible_check("cust-1"),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = fake_service  # type: ignore[assignment]

    with (
        patch(
            "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
            side_effect=lambda env_var: removed.append(env_var) or True,
        ),
        patch(
            "vibe.setup.auth.api_key_persistence.has_unremovable_env_file_api_key",
            return_value=False,
        ),
        patch("vibe.setup.auth.whoami.clear_cached_whoami"),
        patch("vibe.setup.auth.whoami.clear_all_cached_whoami"),
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True, "deferApiKeyCleanup": True},
            client_info=_cli_client("cli"),
        )
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        attempt.status = "completed"
        poll = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )
        assert isinstance(poll, OidcPollResponse)
        assert poll.stored_api_key_removal is None
        assert removed == []

        # Starting another OIDC flow before select-tenant must finalize the prior deferred cleanup.
        await handler.dispatch("setup/oidc-start", {}, client_info=_cli_client("cli"))
        assert removed == ["MISTRAL_API_KEY"]


@pytest.mark.asyncio
async def test_select_tenant_after_non_mismatch_cleanup_still_persists_new_tenant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When cleanup already ran with a non-mismatch outcome, select-tenant must still persist
    updated tenant IDs while returning the cached cleanup status without re-running removal.
    """
    import time

    from pydantic import SecretStr

    from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens

    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv(OIDC_MIGRATION_ENV_VAR, "1")
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")

    store = OidcCredentialStore()
    tokens = OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="client-id",
        audience="https://api.mistral.ai",
        subject="sub-1",
        session_id="sess-1",
        access_token=SecretStr("access-1"),
        refresh_token=SecretStr("refresh-1"),
        id_token=SecretStr("id-1"),
        expires_at=time.time() + 3600,
        id_token_expires_at=time.time() + 3600,
    )
    await store.save(tokens)

    removed: list[str] = []
    attempt = _FakeAttempt(status="waiting")
    fake_service = _FakeOidcService(attempt)
    fake_service.store = store  # type: ignore[attr-defined]
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=_eligible_check("cust-1"),
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
    )
    handler._service = fake_service  # type: ignore[assignment]

    with (
        patch(
            "vibe.setup.auth.api_key_persistence.remove_stored_api_key",
            side_effect=lambda env_var: removed.append(env_var) or True,
        ),
        patch(
            "vibe.setup.auth.api_key_persistence.has_unremovable_env_file_api_key",
            return_value=False,
        ),
        patch("vibe.setup.auth.whoami.clear_cached_whoami"),
        patch("vibe.setup.auth.whoami.clear_all_cached_whoami"),
    ):
        await handler.dispatch(
            "setup/oidc-start",
            {"removeStoredApiKey": True, "deferApiKeyCleanup": True},
            client_info=_cli_client("cli"),
        )
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        attempt.completed_tokens = tokens  # type: ignore[attr-defined]
        attempt.status = "completed"
        await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": "attempt-1"},
            client_info=_cli_client("cli"),
        )
        first = (
            await handler.dispatch(
                "setup/oidc-select-tenant",
                {
                    "organizationId": "org-1",
                    "workspaceId": "ws-1",
                    "attemptId": "attempt-1",
                },
            )
        ).model_dump()
        assert first["storedApiKeyRemoval"] == "removed"
        assert removed == ["MISTRAL_API_KEY"]

        # A follow-up select-tenant with different IDs on the same active attempt must update
        # stored tenant rather than silently returning the requested IDs without saving them.
        second = (
            await handler.dispatch(
                "setup/oidc-select-tenant",
                {
                    "organizationId": "org-2",
                    "workspaceId": "ws-2",
                    "attemptId": "attempt-1",
                },
            )
        ).model_dump()
        assert second["organizationId"] == "org-2"
        assert second["workspaceId"] == "ws-2"
        assert second["storedApiKeyRemoval"] == "removed"
        assert removed == ["MISTRAL_API_KEY"]

    reloaded = await store.reload()
    assert reloaded is not None and reloaded.tenant is not None
    assert reloaded.tenant.organization_id == "org-2"
    assert reloaded.tenant.workspace_id == "ws-2"


@pytest.mark.asyncio
async def test_poll_does_not_snapshot_replacement_session_when_attempt_captured_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When attempt.completed_tokens recorded the attempt's own session, a later poll after
    another sign-in replaced stored credentials must not adopt the replacement session.
    """
    import time

    from pydantic import SecretStr

    from vibe.app_server._dispatch import RequestFailure
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens

    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv(OIDC_MIGRATION_ENV_VAR, "1")
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")

    def _tokens(subject: str, session_id: str) -> OidcTokens:
        return OidcTokens(
            issuer="https://auth.mistral.ai",
            client_id="client-id",
            audience="https://api.mistral.ai",
            subject=subject,
            session_id=session_id,
            access_token=SecretStr(f"access-{session_id}"),
            refresh_token=SecretStr(f"refresh-{session_id}"),
            id_token=SecretStr(f"id-{session_id}"),
            expires_at=time.time() + 3600,
            id_token_expires_at=time.time() + 3600,
        )

    store = OidcCredentialStore()
    orig_tokens = _tokens("sub-1", "sess-1")
    await store.save(orig_tokens)

    attempt = _FakeAttempt(status="waiting")
    fake_service = _FakeOidcService(attempt)
    fake_service.store = store  # type: ignore[attr-defined]
    handler = SetupOidcHandler(
        on_auth_mechanism_selected=lambda mech: mech,
        check_migration_eligibility=_eligible_check("cust-1"),
    )
    handler._service = fake_service  # type: ignore[assignment]

    await handler.dispatch(
        "setup/oidc-start",
        {"removeStoredApiKey": True, "deferApiKeyCleanup": True},
        client_info=_cli_client("cli"),
    )
    attempt.completed_tokens = orig_tokens  # type: ignore[attr-defined]
    attempt.status = "completed"

    # Another sign-in replaces stored tokens BEFORE the first poll runs!
    await store.save(_tokens("sub-2", "sess-2"))

    await handler.dispatch(
        "setup/oidc-poll", {"attemptId": "attempt-1"}, client_info=_cli_client("cli")
    )
    with pytest.raises(RequestFailure, match="OIDC session changed"):
        await handler.dispatch(
            "setup/oidc-select-tenant",
            {
                "organizationId": "org-1",
                "workspaceId": "ws-1",
                "attemptId": "attempt-1",
            },
        )
    reloaded = await store.reload()
    assert reloaded is not None
    assert reloaded.subject == "sub-2"
    assert reloaded.tenant is None


@pytest.mark.asyncio
async def test_migration_legacy_api_key_cleanup_ignores_skip_keyring_sign_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """OIDC migration's legacy-key cleanup must never honor
    ``VIBE_SKIP_KEYRING_SIGN_OUT=1``:
    - With a working keyring, it deletes the legacy key and reports ``"removed"``
      (never ``"skipped"``).
    - With a broken keyring, it fails with ``"failed"`` instead of silently
      swallowing the keyring error.
    """
    import keyring
    from keyring.errors import KeyringError, PasswordDeleteError

    from vibe.app_server._setup_oidc_migration import cleanup_migrated_api_key
    from vibe.utils.keyring import (
        SKIP_KEYRING_SIGN_OUT_ENV_VAR,
        get_api_key_from_keyring,
        set_api_key_in_keyring,
    )

    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)
    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")

    stored: dict[tuple[str, str], str] = {}

    def _get(service: str, username: str) -> str | None:
        return stored.get((service, username))

    def _set(service: str, username: str, password: str) -> None:
        stored[(service, username)] = password

    def _delete(service: str, username: str) -> None:
        if (service, username) not in stored:
            raise PasswordDeleteError("missing")
        del stored[(service, username)]

    monkeypatch.setattr(keyring, "get_password", _get)
    monkeypatch.setattr(keyring, "set_password", _set)
    monkeypatch.setattr(keyring, "delete_password", _delete)

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    set_api_key_in_keyring("MISTRAL_API_KEY", "sk-legacy-keyring")

    removal, shell_preserved = await cleanup_migrated_api_key(
        bound=AuthMechanism.OIDC,
        expected_customer_id="cust-1",
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
        on_api_key_migrated=None,
    )
    assert removal == "removed"
    assert shell_preserved is False
    assert get_api_key_from_keyring("MISTRAL_API_KEY") is None
    assert stored == {}

    # Broken keyring: migration cleanup must report "failed", NOT honor skip flag.
    def _broken_delete(_service: str, _username: str) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setattr(keyring, "delete_password", _broken_delete)
    removal_failed, _ = await cleanup_migrated_api_key(
        bound=AuthMechanism.OIDC,
        expected_customer_id="cust-1",
        fetch_oidc_customer_id=_oidc_customer("cust-1"),
        on_api_key_migrated=None,
    )
    assert removal_failed == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entrypoint", "fallback_env"), [("vscode", None), ("desktop", "true")]
)
async def test_account_controller_exposes_vscode_forced_migration_live_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    entrypoint: AgentEntrypoint,
    fallback_env: str | None,
) -> None:
    """VS Code connections (dedicated ``"vscode"`` or transitional
    ``"desktop"`` + ``VIBE_EXTENSION_KEY_FALLBACK``) expose
    ``offerOidcMigration=True`` and ``oidcMigrationMode="forced"`` on
    ``account/read`` only when ``vibe_vscode_oidc_migration_mode="forced"``
    evaluates live (never from cache, never from CLI flags, and never on
    Electron Desktop or PAYG keys).
    """
    _clean_account_env(monkeypatch, tmp_path)
    if fallback_env is not None:
        monkeypatch.setenv(VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR, fallback_env)
    config = build_test_vibe_config()
    vibe_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        customer_id="cust-vscode-1",
        is_vibe_api_key=True,
        api_key_scope="vibe",
    )
    creds = lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
        "vibe-secret-key-012345"
    )

    with patch(
        "vibe.app_server._provider_auth.active_credential_source",
        return_value=ProviderCredentialSourceKind.OS_KEYRING,
    ):
        # Live forced eval activates migration on account/read and eligibility check.
        live_host = _FakeAccountHost(
            config,
            growthbook_variants={
                ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "forced"
            },
        )
        controller = AccountController(
            live_host,
            _StubGateway(vibe_whoami),
            billing_gateway=_NoBilling(),
            credentials=creds,
            client_entrypoint=lambda: entrypoint,
        )
        view = await controller.read()
        wire = view.model_dump(mode="json", by_alias=True)
        assert wire["offerOidcMigration"] is True
        assert wire["oidcMigrationMode"] == "forced"
        eligibility = await controller.check_oidc_migration_eligibility()
        assert eligibility.eligible is True
        assert eligibility.expected_customer_id == "cust-vscode-1"

        # Cached "forced" is NEVER honored for VS Code.
        cached_host = _FakeAccountHost(config)
        cached_layer = GrowthbookLayer()
        cached_layer.set_variants(
            {ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "forced"}, from_cache=True
        )
        cached_host.config_orchestrator.insert_layer(cached_layer, 0)
        cached_controller = AccountController(
            cached_host,
            _StubGateway(vibe_whoami),
            billing_gateway=_NoBilling(),
            credentials=creds,
            client_entrypoint=lambda: entrypoint,
        )
        cached_view = await cached_controller.read()
        assert cached_view.offer_oidc_migration is False
        assert cached_view.oidc_migration_mode is None
        assert (
            await cached_controller.check_oidc_migration_eligibility()
        ).eligible is False

        # CLI flag alone never triggers VS Code forced migration.
        cli_flag_host = _FakeAccountHost(
            config,
            growthbook_variants={ExperimentName.OIDC_MIGRATION_MODE.value: "forced"},
        )
        cli_flag_controller = AccountController(
            cli_flag_host,
            _StubGateway(vibe_whoami),
            billing_gateway=_NoBilling(),
            credentials=creds,
            client_entrypoint=lambda: entrypoint,
        )
        cli_flag_view = await cli_flag_controller.read()
        assert cli_flag_view.offer_oidc_migration is False
        assert cli_flag_view.oidc_migration_mode is None

        # PAYG workspace key is excluded even when live forced flag is on.
        payg_whoami = WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAYG",
            customer_id="cust-payg",
            is_vibe_api_key=False,
            api_key_scope="workspace",
        )
        payg_controller = AccountController(
            live_host,
            _StubGateway(payg_whoami),
            billing_gateway=_NoBilling(),
            credentials=creds,
            client_entrypoint=lambda: entrypoint,
        )
        payg_view = await payg_controller.read()
        assert payg_view.offer_oidc_migration is False
        assert payg_view.oidc_migration_mode is None


@pytest.mark.asyncio
async def test_vscode_migration_removes_api_key_emits_vscode_telemetry_and_rolls_back_on_mismatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """End-to-end ``SetupOidcHandler`` migration for ``entrypoint="vscode"``:
    - Matching ``customer_id`` removes stored API key, rebinds to OIDC, and
      emits ``vibe.onboarding_sign_in.done`` with ``agent_entrypoint="vscode"``
      and ``trigger="migration"``.
    - Mismatched ``customer_id`` preserves stored API key, rolls back OIDC
      tokens and ``auth_mechanism.json``, and rebinds back to ``api_key``.
    """
    from vibe.app_server._credential_selection import ConnectionCredentialSelection
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.core.telemetry.send import TelemetryClient
    from vibe.core.telemetry.types import LaunchContext
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    _clean_account_env(monkeypatch, tmp_path)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    env_file = GLOBAL_ENV_FILE.path
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("MISTRAL_API_KEY=sk-vscode-legacy\n", encoding="utf-8")

    client_info = ClientInfo(
        name="mistral-vibe-vscode", version="2.0.0", entrypoint="vscode"
    )
    selection = ConnectionCredentialSelection(
        client=client_info, connection=None, tenants=OidcTenantResolver()
    )
    sent_events: list[tuple[str, dict[str, Any]]] = []
    config = build_test_vibe_config(enable_telemetry=True)

    async def _telemetry_factory(info: ClientInfo) -> TelemetryClient:
        tc = TelemetryClient(
            config_getter=lambda: config,
            launch_context=LaunchContext(
                agent_entrypoint=info.entrypoint,
                agent_version="3.2.7",
                client_name=info.name,
                client_version=info.version,
            ),
            credentials=selection,
        )

        def _capture(
            event_name: str, properties: dict[str, Any], **_kwargs: Any
        ) -> None:
            merged = (
                tc.build_client_event_metadata(
                    auth_telemetry=tc.current_auth_telemetry()
                )
                | properties
            )
            sent_events.append((event_name, merged))

        monkeypatch.setattr(tc, "send_telemetry_event", _capture)
        return tc

    # 1. Matching account ownership: removes stored API key & emits vscode telemetry.
    attempt = _FakeAttempt(attempt_id="vscode-match", status="waiting")
    service = _FakeOidcService(attempt)
    handler = SetupOidcHandler(
        telemetry_factory=_telemetry_factory,
        on_auth_mechanism_selected=selection.select_mechanism,
        check_migration_eligibility=_eligible_check("cust-vscode"),
        fetch_oidc_customer_id=_oidc_customer("cust-vscode"),
    )
    handler._service = service  # type: ignore[assignment]

    started = await handler.dispatch(
        "setup/oidc-start", {"removeStoredApiKey": True}, client_info=client_info
    )
    assert isinstance(started, OidcStartResponse)

    write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
    attempt.status = "completed"
    if service.on_attempt_done is not None:
        service.on_attempt_done(attempt, "success")

    polled = await handler.dispatch("setup/oidc-poll", {"attemptId": "vscode-match"})
    assert isinstance(polled, OidcPollResponse)
    assert polled.cli_auth_mechanism is AuthMechanism.OIDC
    assert polled.stored_api_key_removal == "removed"
    assert "MISTRAL_API_KEY" not in env_file.read_text(encoding="utf-8")

    done_events = [
        props for name, props in sent_events if name == "vibe.onboarding_sign_in.done"
    ]
    assert len(done_events) == 1
    assert done_events[0]["agent_entrypoint"] == "vscode"
    assert done_events[0]["trigger"] == "migration"
    assert done_events[0]["status"] == "success"
    assert done_events[0]["auth_mechanism"] == "oidc"

    # 2. Mismatched account ownership: rolls back OIDC & preserves API key.
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_credentials.is_oidc_storage_disabled", lambda: False
    )
    env_file.write_text("MISTRAL_API_KEY=sk-vscode-keep\n", encoding="utf-8")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    cleared_sessions: list[bool] = []

    class _ClearTrackingService(_FakeOidcService):
        async def clear_session(self, *, cancel_attempt: bool = True) -> bool:
            cleared_sessions.append(cancel_attempt)
            return True

    mismatch_attempt = _FakeAttempt(attempt_id="vscode-mismatch", status="waiting")
    mismatch_service = _ClearTrackingService(mismatch_attempt)
    mismatch_handler = SetupOidcHandler(
        on_auth_mechanism_selected=selection.select_mechanism,
        check_migration_eligibility=_eligible_check("cust-expected"),
        fetch_oidc_customer_id=_oidc_customer("cust-wrong"),
    )
    mismatch_handler._service = mismatch_service  # type: ignore[assignment]

    await mismatch_handler.dispatch(
        "setup/oidc-start", {"removeStoredApiKey": True}, client_info=client_info
    )
    write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
    mismatch_attempt.status = "completed"

    polled_mismatch = await mismatch_handler.dispatch(
        "setup/oidc-poll", {"attemptId": "vscode-mismatch"}
    )
    assert isinstance(polled_mismatch, OidcPollResponse)
    assert polled_mismatch.cli_auth_mechanism is AuthMechanism.API_KEY
    assert polled_mismatch.stored_api_key_removal == "account_mismatch"
    assert cleared_sessions == [False]
    assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
    assert "sk-vscode-keep" in env_file.read_text(encoding="utf-8")
