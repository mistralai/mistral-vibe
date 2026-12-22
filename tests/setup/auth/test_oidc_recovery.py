from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from tests.conftest import build_test_vibe_config
from vibe.app_server.models import (
    AccountPlanKind,
    OidcRecoveryKind,
    PublicError,
    TurnErrorCode,
)
from vibe.app_server.provider_auth import ProviderCredentialSourceKind
from vibe.core.config import DEFAULT_PROVIDERS, ModelConfig, ProviderConfig
from vibe.core.experiments.active import ExperimentName
from vibe.core.types import Backend
from vibe.setup.auth._auth_mechanism import (
    AUTH_MECHANISM_ENV_VAR,
    AuthMechanism,
    AuthMechanismSource,
    clear_auth_mechanism_cache,
    write_persisted_auth_mechanism,
)
import vibe.setup.auth._oidc_recovery as oidc_recovery_mod
from vibe.setup.auth._oidc_recovery import (
    CLI_OIDC_SIGN_IN_EXPIRED_OR_REVOKED_MESSAGE,
    CLI_OIDC_SIGN_IN_EXPIRED_OR_REVOKED_SHELL_IGNORED_MESSAGE,
    OIDC_RECOVERY_ENV_VAR,
    evaluate_oidc_recovery_eligibility,
    is_unauthorized_turn_error,
    oidc_recovery_rollout_enabled,
    refine_cli_oidc_turn_error,
)
from vibe.setup.auth.whoami import (
    UNKNOWN_API_KEY_SCOPE,
    ApiKeyScopeClassification,
    WhoAmIResult,
)
from vibe.utils.token_store import TokenStoreKind


def _vibe_whoami(
    *,
    plan_type: AccountPlanKind = AccountPlanKind.CHAT,
    api_key_scope: str | None = "vibe",
    organization_kind: str | None = None,
    api_base: str | None = None,
    vibe_base: str | None = None,
) -> WhoAmIResult:
    return WhoAmIResult(
        plan_type=plan_type,
        plan_name="INDIVIDUAL",
        api_key_scope=api_key_scope,
        organization_kind=organization_kind,
        api_base=api_base,
        vibe_base=vibe_base,
    )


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


def _public_mistral_config_and_provider():
    config = build_test_vibe_config(providers=DEFAULT_PROVIDERS)
    provider = config.get_mistral_provider()
    assert provider is not None
    return config, provider


def test_unused_turn_error_http_status_wrapper_removed() -> None:
    assert not hasattr(oidc_recovery_mod, "turn_error_http_status")
    assert "turn_error_http_status" not in oidc_recovery_mod.__all__


def test_rollout_flag_fails_closed_and_honors_growthbook_and_env_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_env(monkeypatch, tmp_path, enable_recovery=False)
    gb_key = ExperimentName.OIDC_RECOVERY.value

    # Unread / missing variants fail closed.
    assert oidc_recovery_rollout_enabled(variants=None, environ={}) is False
    assert oidc_recovery_rollout_enabled(variants={}, environ={}) is False
    assert oidc_recovery_rollout_enabled(variants={gb_key: False}, environ={}) is False

    # GrowthBook True enables recovery.
    assert oidc_recovery_rollout_enabled(variants={gb_key: True}, environ={}) is True
    assert oidc_recovery_rollout_enabled(variants={gb_key: "on"}, environ={}) is True

    # Explicit env override wins in both directions.
    assert (
        oidc_recovery_rollout_enabled(
            variants={gb_key: True}, environ={OIDC_RECOVERY_ENV_VAR: "0"}
        )
        is False
    )
    assert (
        oidc_recovery_rollout_enabled(
            variants={gb_key: False}, environ={OIDC_RECOVERY_ENV_VAR: "1"}
        )
        is True
    )


@pytest.mark.asyncio
async def test_recovery_eligibility_fails_closed_when_rollout_flag_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_env(monkeypatch, tmp_path, enable_recovery=False)
    config, provider = _public_mistral_config_and_provider()

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        assert (
            await evaluate_oidc_recovery_eligibility(
                client_entrypoint="cli",
                config=config,
                provider=provider,
                uses_cli_oidc=False,
                whoami=_vibe_whoami(),
                credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            )
            is None
        )
        assert (
            await evaluate_oidc_recovery_eligibility(
                client_entrypoint="cli",
                config=config,
                provider=provider,
                uses_cli_oidc=True,
            )
            is None
        )
        # Enabling via GrowthBook variants allows both kinds.
        variants = {ExperimentName.OIDC_RECOVERY.value: True}
        assert (
            await evaluate_oidc_recovery_eligibility(
                client_entrypoint="cli",
                config=config,
                provider=provider,
                uses_cli_oidc=False,
                whoami=_vibe_whoami(),
                credential_source=ProviderCredentialSourceKind.OS_KEYRING,
                growthbook_variants=variants,
            )
            is OidcRecoveryKind.STORED_API_KEY
        )
        assert (
            await evaluate_oidc_recovery_eligibility(
                client_entrypoint="cli",
                config=config,
                provider=provider,
                uses_cli_oidc=True,
                growthbook_variants=variants,
            )
            is OidcRecoveryKind.EXPIRED_SIGN_IN
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source",
    [
        ProviderCredentialSourceKind.OS_KEYRING,
        ProviderCredentialSourceKind.VIBE_HOME_ENV_FILE,
    ],
)
async def test_eligible_stored_api_key_sources_offer_recovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source: ProviderCredentialSourceKind,
) -> None:
    _clean_env(monkeypatch, tmp_path)
    config, provider = _public_mistral_config_and_provider()

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        result = await evaluate_oidc_recovery_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            uses_cli_oidc=False,
            whoami=_vibe_whoami(),
            credential_source=source,
        )

    assert result is OidcRecoveryKind.STORED_API_KEY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("whoami", "expected"),
    [
        (
            _vibe_whoami(api_key_scope="vibe", plan_type=AccountPlanKind.CHAT),
            OidcRecoveryKind.STORED_API_KEY,
        ),
        (
            _vibe_whoami(api_key_scope="vibe", plan_type=AccountPlanKind.API),
            OidcRecoveryKind.STORED_API_KEY,
        ),
        (
            _vibe_whoami(api_key_scope=None, plan_type=AccountPlanKind.CHAT),
            OidcRecoveryKind.STORED_API_KEY,
        ),
        # Explicit is_vibe_api_key boolean from PR #100731 takes precedence.
        (
            WhoAmIResult(
                plan_type=AccountPlanKind.CHAT,
                plan_name="INDIVIDUAL",
                is_vibe_api_key=True,
            ),
            OidcRecoveryKind.STORED_API_KEY,
        ),
        (
            WhoAmIResult(
                plan_type=AccountPlanKind.API,
                plan_name="PAY_AS_YOU_GO",
                is_vibe_api_key=True,
            ),
            OidcRecoveryKind.STORED_API_KEY,
        ),
        (
            WhoAmIResult(
                plan_type=AccountPlanKind.CHAT,
                plan_name="INDIVIDUAL",
                is_vibe_api_key=False,
            ),
            None,
        ),
        (
            WhoAmIResult(
                plan_type=AccountPlanKind.CHAT,
                plan_name="INDIVIDUAL",
                api_key_scope="vibe",
                is_vibe_api_key=False,
            ),
            None,
        ),
        (
            WhoAmIResult(
                plan_type=AccountPlanKind.API,
                plan_name="PAY_AS_YOU_GO",
                is_vibe_api_key=False,
            ),
            None,
        ),
        (
            WhoAmIResult(
                plan_type=AccountPlanKind.MISTRAL_CODE,
                plan_name="E",
                is_vibe_api_key=False,
            ),
            None,
        ),
        (
            WhoAmIResult.from_whoami({
                "plan_type": "CHAT",
                "plan_name": "INDIVIDUAL",
                "is_vibe_api_key": "true",
            }),
            None,
        ),
        (
            WhoAmIResult.from_whoami({
                "plan_type": "CHAT",
                "plan_name": "INDIVIDUAL",
                "api_key_scope": "vibe",
                "is_vibe_api_key": 1,
            }),
            None,
        ),
        (
            WhoAmIResult(
                plan_type=AccountPlanKind.CHAT,
                plan_name="INDIVIDUAL",
                is_vibe_api_key=True,
                organization_kind="P",
            ),
            None,
        ),
        # PAYG / workspace / codestral / admin / unknown / private-org / missing whoami fail closed.
        (_vibe_whoami(api_key_scope="workspace", plan_type=AccountPlanKind.CHAT), None),
        (_vibe_whoami(api_key_scope="workspace", plan_type=AccountPlanKind.API), None),
        (_vibe_whoami(api_key_scope="codestral", plan_type=AccountPlanKind.CHAT), None),
        (_vibe_whoami(api_key_scope="admin", plan_type=AccountPlanKind.CHAT), None),
        (
            _vibe_whoami(
                api_key_scope=UNKNOWN_API_KEY_SCOPE, plan_type=AccountPlanKind.CHAT
            ),
            None,
        ),
        (_vibe_whoami(api_key_scope=None, plan_type=AccountPlanKind.API), None),
        (
            _vibe_whoami(api_key_scope=None, plan_type=AccountPlanKind.MISTRAL_CODE),
            None,
        ),
        (_vibe_whoami(api_key_scope="vibe", organization_kind="P"), None),
        (_vibe_whoami(api_key_scope="vibe", organization_kind="p"), None),
        (
            _vibe_whoami(api_key_scope="vibe", api_base="https://api.tenant.example"),
            None,
        ),
        (
            _vibe_whoami(api_key_scope="vibe", vibe_base="https://vibe.tenant.example"),
            None,
        ),
        (None, None),
    ],
)
async def test_stored_api_key_recovery_gates_strictly_on_legacy_vibe_key_scope(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    whoami: WhoAmIResult | None,
    expected: OidcRecoveryKind | None,
) -> None:
    _clean_env(monkeypatch, tmp_path)
    config, provider = _public_mistral_config_and_provider()

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        result = await evaluate_oidc_recovery_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            uses_cli_oidc=False,
            whoami=whoami,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
        )

    assert result is expected


@pytest.mark.asyncio
async def test_eligible_cli_oidc_offers_expired_sign_in_recovery_without_whoami(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_env(monkeypatch, tmp_path)
    config, provider = _public_mistral_config_and_provider()

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        result = await evaluate_oidc_recovery_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            uses_cli_oidc=True,
            whoami=None,
        )

    assert result is OidcRecoveryKind.EXPIRED_SIGN_IN


@pytest.mark.asyncio
async def test_process_env_shell_api_key_is_excluded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_env(monkeypatch, tmp_path)
    config, provider = _public_mistral_config_and_provider()

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        by_source = await evaluate_oidc_recovery_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            uses_cli_oidc=False,
            whoami=_vibe_whoami(),
            credential_source=ProviderCredentialSourceKind.PROCESS_ENV,
        )
        by_env = await evaluate_oidc_recovery_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            uses_cli_oidc=False,
            whoami=_vibe_whoami(),
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ={OIDC_RECOVERY_ENV_VAR: "true", "MISTRAL_API_KEY": "shell-key"},
        )

    assert by_source is None
    assert by_env is None


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["desktop", "acp", "programmatic", None])
async def test_non_cli_entrypoints_are_excluded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entrypoint: str | None
) -> None:
    _clean_env(monkeypatch, tmp_path)
    config, provider = _public_mistral_config_and_provider()

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        for uses_cli_oidc in (False, True):
            result = await evaluate_oidc_recovery_eligibility(
                client_entrypoint=entrypoint,
                config=config,
                provider=provider,
                uses_cli_oidc=uses_cli_oidc,
                whoami=_vibe_whoami(),
                credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            )
            assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_key", "env_val"),
    [
        ("CI", "1"),
        ("GITHUB_ACTIONS", "true"),
        ("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example"),
        (OIDC_RECOVERY_ENV_VAR, "0"),
        (AUTH_MECHANISM_ENV_VAR, "api_key"),
        ("VIBE_CUSTOM_CONSOLE_URL", "https://console.private.example"),
        ("VIBE_CLI_OIDC_AUDIENCE", "https://api.private.example"),
    ],
)
async def test_env_exclusions_block_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env_key: str, env_val: str
) -> None:
    _clean_env(monkeypatch, tmp_path)
    monkeypatch.setenv(env_key, env_val)
    config, provider = _public_mistral_config_and_provider()

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        for uses_cli_oidc in (False, True):
            result = await evaluate_oidc_recovery_eligibility(
                client_entrypoint="cli",
                config=config,
                provider=provider,
                uses_cli_oidc=uses_cli_oidc,
                whoami=_vibe_whoami(),
                credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            )
            assert result is None


@pytest.mark.asyncio
async def test_custom_mais_and_third_party_providers_are_excluded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_env(monkeypatch, tmp_path)
    mais_provider = ProviderConfig(
        name="mistral",
        api_base="https://api.mais.internal/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.MISTRAL,
    )
    mais_config = build_test_vibe_config(providers=[mais_provider])

    preserved_provider = ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.MISTRAL,
        preserve_api_base=True,
    )
    preserved_config = build_test_vibe_config(providers=[preserved_provider])

    third_party_provider = ProviderConfig(
        name="openai",
        api_base="https://api.openai.com/v1",
        api_key_env_var="OPENAI_API_KEY",
        backend=Backend.GENERIC,
    )
    third_party_config = build_test_vibe_config(
        providers=[third_party_provider],
        models=[
            ModelConfig(
                name="gpt-4o",
                provider="openai",
                alias="gpt-4o",
                input_price=0,
                output_price=0,
            )
        ],
        active_model="gpt-4o",
    )

    reused_key_provider = ProviderConfig(
        name="proxy",
        api_base="https://proxy.example/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.GENERIC,
    )
    reused_config = build_test_vibe_config(
        providers=[*DEFAULT_PROVIDERS, reused_key_provider]
    )
    reused_mistral = reused_config.get_mistral_provider()
    assert reused_mistral is not None

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        for cfg, prov in (
            (mais_config, mais_provider),
            (preserved_config, preserved_provider),
            (third_party_config, third_party_provider),
            (reused_config, reused_mistral),
        ):
            assert (
                await evaluate_oidc_recovery_eligibility(
                    client_entrypoint="cli",
                    config=cfg,
                    provider=prov,
                    uses_cli_oidc=False,
                    whoami=_vibe_whoami(),
                    credential_source=ProviderCredentialSourceKind.OS_KEYRING,
                )
                is None
            )


@pytest.mark.asyncio
async def test_memory_token_store_is_excluded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_env(monkeypatch, tmp_path)
    config, provider = _public_mistral_config_and_provider()

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.MEMORY,
    ):
        result = await evaluate_oidc_recovery_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            uses_cli_oidc=False,
            whoami=_vibe_whoami(),
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
        )

    assert result is None


@pytest.mark.parametrize(
    ("error", "uses_cli_oidc", "expected"),
    [
        (
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Invalid API key",
                details={"httpStatus": 401},
            ),
            False,
            True,
        ),
        (
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Unauthorized",
                details={"status_code": 401},
            ),
            True,
            True,
        ),
        (
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Unauthorized",
                details={"statusCode": 401},
            ),
            False,
            True,
        ),
        (
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Forbidden",
                details={"httpStatus": 403},
            ),
            False,
            False,
        ),
        (
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Forbidden",
                details={"status_code": 403},
            ),
            True,
            False,
        ),
        (
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Missing MISTRAL_API_KEY",
                details={"reason": "missing"},
            ),
            False,
            False,
        ),
        (
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Not signed in",
                details={"reason": "missing"},
            ),
            True,
            True,
        ),
        (
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Cannot use sign-in for custom host",
                details={"reason": "invalid"},
            ),
            True,
            False,
        ),
        (
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Rejected",
                details={"reason": "rejected"},
            ),
            False,
            True,
        ),
        (
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Expired",
                details={"reason": "expired"},
            ),
            True,
            True,
        ),
        (
            PublicError(
                code=TurnErrorCode.RATE_LIMIT,
                message="Too many requests",
                details={"httpStatus": 429},
            ),
            False,
            False,
        ),
        (
            PublicError(
                code=TurnErrorCode.CREDENTIAL_UNAVAILABLE,
                message="Asleep",
                details={"reason": "unavailable"},
            ),
            True,
            False,
        ),
        (
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message=(
                    "Conflicting authentication configuration: per-run credential "
                    "MISTRAL_API_KEY cannot be used while OIDC authentication is active."
                ),
                details={"provider": "mistral", "reason": "rejected"},
            ),
            True,
            False,
        ),
    ],
)
def test_is_unauthorized_turn_error_classification(
    error: PublicError, uses_cli_oidc: bool, expected: bool
) -> None:
    assert is_unauthorized_turn_error(error, uses_cli_oidc=uses_cli_oidc) is expected


@pytest.mark.asyncio
async def test_ineligible_when_session_environ_has_invalid_oidc_flow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_env(monkeypatch, tmp_path)
    config, provider = _public_mistral_config_and_provider()

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        result = await evaluate_oidc_recovery_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            uses_cli_oidc=True,
            environ={OIDC_RECOVERY_ENV_VAR: "true", "VIBE_CLI_OIDC_FLOW": "not-a-flow"},
        )
    assert result is None


def test_refine_cli_oidc_turn_error_rewording_and_original_cause_preservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_env(monkeypatch, tmp_path)
    raw = PublicError(
        code=TurnErrorCode.INVALID_API_KEY,
        message="Invalid API key",
        details={"provider": "mistral", "httpStatus": 401},
    )
    refined = refine_cli_oidc_turn_error(raw)
    assert refined.code == TurnErrorCode.SIGN_IN_EXPIRED
    assert refined.message == CLI_OIDC_SIGN_IN_EXPIRED_OR_REVOKED_MESSAGE
    assert "expired or was revoked" in refined.message
    assert "Invalid API key" not in refined.message
    assert isinstance(refined.details, dict)
    assert refined.details["originalMessage"] == "Invalid API key"

    # Non-generic upstream 401 causes (wrong org, gateway rejection) are
    # preserved both in details["originalMessage"] and in the transcript copy.
    wrong_org = PublicError(
        code=TurnErrorCode.INVALID_API_KEY,
        message="Token belongs to wrong organization",
        details={"provider": "mistral", "httpStatus": 401},
    )
    refined_wrong_org = refine_cli_oidc_turn_error(wrong_org)
    assert refined_wrong_org.code == TurnErrorCode.SIGN_IN_EXPIRED
    assert "expired or was revoked" in refined_wrong_org.message
    assert "Token belongs to wrong organization" in refined_wrong_org.message
    assert isinstance(refined_wrong_org.details, dict)
    assert (
        refined_wrong_org.details["originalMessage"]
        == "Token belongs to wrong organization"
    )

    # Already-clear OIDC message is preserved verbatim while code updates.
    already_clear = PublicError(
        code=TurnErrorCode.INVALID_API_KEY,
        message="Your Mistral sign-in was rejected. Run `vibe --setup` to sign in again, then retry.",
        details={"provider": "mistral", "httpStatus": 401},
    )
    refined_clear = refine_cli_oidc_turn_error(already_clear)
    assert refined_clear.code == TurnErrorCode.SIGN_IN_EXPIRED
    assert refined_clear.message == already_clear.message

    # When an explicit shell API key is ignored in favor of OIDC, use the shell-ignored copy.
    write_persisted_auth_mechanism(
        AuthMechanism.OIDC,
        source=AuthMechanismSource.EXPLICIT,
        ignore_shell_api_key=True,
    )
    refined_shell = refine_cli_oidc_turn_error(
        raw, environ={"MISTRAL_API_KEY": "shell-key"}
    )
    assert refined_shell.code == TurnErrorCode.SIGN_IN_EXPIRED
    assert (
        refined_shell.message
        == CLI_OIDC_SIGN_IN_EXPIRED_OR_REVOKED_SHELL_IGNORED_MESSAGE
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("classification", "expected"),
    [
        (
            ApiKeyScopeClassification(
                api_key_scope="vibe", plan_type=AccountPlanKind.CHAT
            ),
            OidcRecoveryKind.STORED_API_KEY,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope=None, plan_type=AccountPlanKind.CHAT
            ),
            OidcRecoveryKind.STORED_API_KEY,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope=None, plan_type=AccountPlanKind.CHAT, is_vibe_api_key=True
            ),
            OidcRecoveryKind.STORED_API_KEY,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope="vibe",
                plan_type=AccountPlanKind.CHAT,
                is_vibe_api_key=False,
            ),
            None,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope=None,
                plan_type=AccountPlanKind.CHAT,
                is_vibe_api_key=False,
            ),
            None,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope=None, plan_type=AccountPlanKind.API, is_vibe_api_key=False
            ),
            None,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope="vibe",
                plan_type=AccountPlanKind.CHAT,
                is_vibe_api_key=False,
                is_vibe_api_key_malformed=True,
            ),
            None,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope="workspace", plan_type=AccountPlanKind.API
            ),
            None,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope="codestral", plan_type=AccountPlanKind.MISTRAL_CODE
            ),
            None,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope="admin", plan_type=AccountPlanKind.CHAT
            ),
            None,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope=UNKNOWN_API_KEY_SCOPE, plan_type=AccountPlanKind.CHAT
            ),
            None,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope="vibe",
                plan_type=AccountPlanKind.CHAT,
                organization_kind="P",
            ),
            None,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope="vibe",
                plan_type=AccountPlanKind.CHAT,
                api_base="https://api.acme.corp",
            ),
            None,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope="vibe",
                plan_type=AccountPlanKind.CHAT,
                vibe_base="https://chat.acme.corp",
            ),
            None,
        ),
        (
            ApiKeyScopeClassification(
                api_key_scope=None, plan_type=AccountPlanKind.API
            ),
            None,
        ),
        (None, None),
    ],
)
async def test_scope_classification_fallback_gates_stored_api_key_recovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    classification: ApiKeyScopeClassification | None,
    expected: OidcRecoveryKind | None,
) -> None:
    _clean_env(monkeypatch, tmp_path)
    config, provider = _public_mistral_config_and_provider()

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        result = await evaluate_oidc_recovery_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            uses_cli_oidc=False,
            whoami=classification,
            credential_source=ProviderCredentialSourceKind.VIBE_HOME_ENV_FILE,
        )
    assert result is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_api_base", "config_console_base", "config_vibe_base"),
    [
        (
            "https://api.acme.corp/v1",
            "https://console.mistral.ai",
            "https://chat.mistral.ai",
        ),
        (
            "https://api.mistral.ai/v1",
            "https://console.acme.corp",
            "https://chat.mistral.ai",
        ),
        (
            "https://api.mistral.ai/v1",
            "https://console.mistral.ai",
            "https://chat.acme.corp",
        ),
    ],
)
async def test_saas_scope_classification_fails_closed_after_reconfiguring_custom_urls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    provider_api_base: str,
    config_console_base: str,
    config_vibe_base: str,
) -> None:
    """A key previously classified on public SaaS must still fail closed if the
    user later reconfigures their Mistral provider or runtime URLs to a custom
    deployment.
    """
    _clean_env(monkeypatch, tmp_path)
    config, base_provider = _public_mistral_config_and_provider()
    custom_provider = base_provider.model_copy(update={"api_base": provider_api_base})
    custom_config = config.model_copy(
        update={
            "providers": [custom_provider],
            "console_base_url": config_console_base,
            "vibe_base_url": config_vibe_base,
        }
    )
    saas_classification = ApiKeyScopeClassification(
        api_key_scope="vibe",
        plan_type=AccountPlanKind.CHAT,
        organization_kind="B",
        api_base="https://api.mistral.ai",
        vibe_base="https://chat.mistral.ai",
    )

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        result = await evaluate_oidc_recovery_eligibility(
            client_entrypoint="cli",
            config=custom_config,
            provider=custom_provider,
            uses_cli_oidc=False,
            whoami=saas_classification,
            credential_source=ProviderCredentialSourceKind.VIBE_HOME_ENV_FILE,
        )
    assert result is None


def test_expired_cli_oidc_recovery_eligibility_works_without_growthbook_and_honors_gates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from vibe.setup.auth._oidc_recovery import (
        evaluate_expired_cli_oidc_recovery_eligibility,
    )

    _clean_env(monkeypatch, tmp_path, enable_recovery=False)
    monkeypatch.delenv(OIDC_RECOVERY_ENV_VAR, raising=False)
    config, provider = _public_mistral_config_and_provider()

    with patch(
        "vibe.setup.auth._oidc_recovery.configured_token_store",
        return_value=TokenStoreKind.KEYRING,
    ):
        assert (
            evaluate_expired_cli_oidc_recovery_eligibility(
                client_entrypoint="cli", config=config, provider=provider
            )
            is OidcRecoveryKind.EXPIRED_SIGN_IN
        )
        # Explicit kill-switch still disables it.
        assert (
            evaluate_expired_cli_oidc_recovery_eligibility(
                client_entrypoint="cli",
                config=config,
                provider=provider,
                environ={OIDC_RECOVERY_ENV_VAR: "0"},
            )
            is None
        )
        # Non-CLI entrypoints, CI, disabled OIDC, and api_key override are blocked.
        for entrypoint in ("desktop", "acp", "programmatic", None):
            assert (
                evaluate_expired_cli_oidc_recovery_eligibility(
                    client_entrypoint=entrypoint, config=config, provider=provider
                )
                is None
            )
        for env_override in (
            {"CI": "1"},
            {"VIBE_CLI_OIDC_ISSUER": "https://auth.custom.example"},
            {"VIBE_AUTH_MECHANISM": "api_key"},
            {"VIBE_CUSTOM_CONSOLE_URL": "https://console.internal.example"},
        ):
            assert (
                evaluate_expired_cli_oidc_recovery_eligibility(
                    client_entrypoint="cli",
                    config=config,
                    provider=provider,
                    environ=env_override,
                )
                is None
            )


def test_cli_login_unavailable_reason_checks_oidc_and_provider_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from vibe.setup.auth._oidc_recovery import cli_login_unavailable_reason

    _clean_env(monkeypatch, tmp_path)
    config, provider = _public_mistral_config_and_provider()
    assert cli_login_unavailable_reason(config=config) is None
    # Legacy VIBE_CLI_OIDC_ENABLED=0 kill-switch was removed and is ignored.
    assert (
        cli_login_unavailable_reason(
            config=config, environ={"VIBE_CLI_OIDC_ENABLED": "0"}
        )
        is None
    )

    unregistered_issuer = cli_login_unavailable_reason(
        config=config, environ={"VIBE_CLI_OIDC_ISSUER": "https://auth.custom.example"}
    )
    assert unregistered_issuer is not None
    assert "/login" in unregistered_issuer
    assert "VIBE_CLI_OIDC_CLIENT_ID" in unregistered_issuer
    assert "vibe --setup" in unregistered_issuer

    api_key_forced = cli_login_unavailable_reason(
        config=config, environ={"VIBE_AUTH_MECHANISM": "api_key"}
    )
    assert api_key_forced is not None
    assert "VIBE_AUTH_MECHANISM=api_key" in api_key_forced

    pinned_console = cli_login_unavailable_reason(
        config=config,
        environ={"VIBE_CUSTOM_CONSOLE_URL": "https://console.internal.example"},
    )
    assert pinned_console is not None
    assert "custom or self-hosted" in pinned_console
    assert "vibe --setup" in pinned_console

    custom_provider = provider.model_copy(
        update={"api_base": "https://api.internal.example/v1"}
    )
    custom_config = config.model_copy(update={"providers": [custom_provider]})
    custom_reason = cli_login_unavailable_reason(config=custom_config)
    assert custom_reason is not None
    assert "custom or self-hosted" in custom_reason
    assert "vibe --setup" in custom_reason
