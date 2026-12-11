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
    clear_auth_mechanism_cache,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth._oidc_migration import (
    OIDC_MIGRATION_ENV_VAR,
    OidcMigrationEligibility,
)
from vibe.setup.auth.whoami import WhoAmIResult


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

    async def apply_account_whoami(
        self, *, console_base_url: str, principal: str | None, whoami: WhoAmIResult
    ) -> None:
        pass

    async def clear_account_whoami(self, *, principal: str | None) -> None:
        pass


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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        attempt.status = "completed"
        method = "setup/oidc-poll" if via == "poll" else "setup/oidc-cancel"
        resp = await handler.dispatch(
            method, {"attemptId": "attempt-1"}, client_info=_cli_client("cli")
        )

    assert isinstance(resp, (OidcPollResponse, OidcCancelResponse))
    assert resp.cli_auth_mechanism == AuthMechanism.OIDC
    assert resp.stored_api_key_removal == "account_mismatch"
    assert resp.model_dump(mode="json", by_alias=True)["storedApiKeyRemoval"] == (
        "account_mismatch"
    )
    assert removed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["missing_expected", "missing_actual", "fetch_raises", "empty_actual"]
)
async def test_oidc_migration_keeps_api_key_when_account_ownership_unverified(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    assert poll.cli_auth_mechanism == AuthMechanism.OIDC
    assert poll.stored_api_key_removal == "account_mismatch"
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
    assert poll.cli_auth_mechanism == AuthMechanism.OIDC
    assert poll.stored_api_key_removal == expected_removal
    assert poll.shell_api_key_preserved is True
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
