from __future__ import annotations

import logging
from pathlib import Path

import pytest

from tests.conftest import build_test_vibe_config
from vibe.app_server.models import AccountPlanKind
from vibe.app_server.provider_auth import ProviderCredentialSourceKind
from vibe.core.config import DEFAULT_PROVIDERS, ProviderConfig
from vibe.core.experiments.active import ExperimentName
from vibe.core.types import Backend
from vibe.setup.auth._auth_mechanism import (
    AUTH_MECHANISM_ENV_VAR,
    AuthMechanism,
    clear_auth_mechanism_cache,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth._oidc_migration import (
    OIDC_MIGRATION_ENV_VAR,
    OIDC_MIGRATION_INCLUDE_PAYG_ENV_VAR,
    OIDC_MIGRATION_MODE_ENV_VAR,
    VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR,
    VSCODE_OIDC_MIGRATION_MODE_ENV_VAR,
    evaluate_oidc_migration_eligibility,
    evaluate_oidc_migration_mode,
    is_ci_env,
    is_vscode_migration_entrypoint,
    oidc_migration_include_payg_enabled,
    oidc_migration_rollout_enabled,
    oidc_migration_rollout_mode,
    vscode_oidc_migration_rollout_mode,
)
from vibe.setup.auth.whoami import UNKNOWN_API_KEY_SCOPE, WhoAmIResult

_CI_VARS = (
    "CI",
    "GITHUB_ACTIONS",
    "BUILDKITE",
    "GITLAB_CI",
    "JENKINS_URL",
    "CIRCLECI",
    "TF_BUILD",
)


@pytest.fixture
def clean_migration_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> dict[str, str]:
    for var in _CI_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv(OIDC_MIGRATION_ENV_VAR, "true")
    monkeypatch.delenv(OIDC_MIGRATION_INCLUDE_PAYG_ENV_VAR, raising=False)
    monkeypatch.delenv(OIDC_MIGRATION_MODE_ENV_VAR, raising=False)
    monkeypatch.delenv(VSCODE_OIDC_MIGRATION_MODE_ENV_VAR, raising=False)
    monkeypatch.delenv(VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR, raising=False)
    monkeypatch.delenv(AUTH_MECHANISM_ENV_VAR, raising=False)
    monkeypatch.delenv("VIBE_CUSTOM_CONSOLE_URL", raising=False)
    monkeypatch.delenv("VIBE_TOKEN_STORE", raising=False)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    clear_auth_mechanism_cache()
    monkeypatch.setattr(
        "vibe.setup.auth._auth_mechanism.AUTH_MECHANISM_FILE",
        type("_Path", (), {"path": tmp_path / "auth_mechanism.json"})(),
    )
    return {OIDC_MIGRATION_ENV_VAR: "true"}


def _chat_whoami(organization_kind: str | None = "I") -> WhoAmIResult:
    return WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        organization_kind=organization_kind,
    )


def _default_mistral() -> ProviderConfig:
    return next(p for p in DEFAULT_PROVIDERS if p.name == "mistral")


@pytest.mark.parametrize("var", _CI_VARS)
@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "https://ci.example"])
def test_is_ci_env_detects_truthy_ci_vars(var: str, value: str) -> None:
    assert is_ci_env({var: value}) is True


@pytest.mark.parametrize("var", _CI_VARS)
@pytest.mark.parametrize("value", ["", "   ", "0", "false", "FALSE", "False"])
def test_is_ci_env_ignores_empty_or_falsy_ci_vars(var: str, value: str) -> None:
    assert is_ci_env({var: value}) is False


def test_is_ci_env_false_when_empty() -> None:
    assert is_ci_env({}) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source",
    [
        ProviderCredentialSourceKind.OS_KEYRING,
        ProviderCredentialSourceKind.VIBE_HOME_ENV_FILE,
    ],
)
async def test_eligible_stored_vibe_key_cli_user(
    clean_migration_env: dict[str, str], source: ProviderCredentialSourceKind
) -> None:
    config = build_test_vibe_config()
    provider = _default_mistral()
    eligible = await evaluate_oidc_migration_eligibility(
        client_entrypoint="cli",
        config=config,
        provider=provider,
        whoami=_chat_whoami(),
        auth_mechanism=AuthMechanism.API_KEY,
        credential_source=source,
        environ=clean_migration_env,
    )
    assert eligible is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entrypoint", ["desktop", "programmatic", "acp", "a2a", "", None]
)
async def test_excludes_non_cli_entrypoints(
    clean_migration_env: dict[str, str], entrypoint: str | None
) -> None:
    config = build_test_vibe_config()
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint=entrypoint,
            config=config,
            provider=_default_mistral(),
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )


@pytest.mark.asyncio
async def test_excludes_when_oidc_issuer_unregistered(
    clean_migration_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=build_test_vibe_config(),
            provider=_default_mistral(),
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )


@pytest.mark.asyncio
async def test_rollout_gate_growthbook_and_env_override(
    clean_migration_env: dict[str, str],
) -> None:
    del clean_migration_env
    config = build_test_vibe_config()
    provider = _default_mistral()
    gb_key = ExperimentName.OIDC_MIGRATION.value

    # Default (no GrowthBook variant, no env override) -> False
    assert oidc_migration_rollout_enabled(variants={}, environ={}) is False
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants={},
            environ={},
        )
        is False
    )

    # GrowthBook flag on -> True
    for on_val in (True, "true", "on", "1"):
        assert oidc_migration_rollout_enabled(variants={gb_key: on_val}, environ={})
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants={gb_key: True},
            environ={},
        )
        is True
    )

    # Local env override = 0 / false forces OFF even when GrowthBook is ON
    assert (
        oidc_migration_rollout_enabled(
            variants={gb_key: True}, environ={OIDC_MIGRATION_ENV_VAR: "0"}
        )
        is False
    )
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants={gb_key: True},
            environ={OIDC_MIGRATION_ENV_VAR: "false"},
        )
        is False
    )

    # Local env override = 1 / true forces ON even when GrowthBook is OFF
    assert (
        oidc_migration_rollout_enabled(
            variants={gb_key: False}, environ={OIDC_MIGRATION_ENV_VAR: "1"}
        )
        is True
    )
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants={gb_key: False},
            environ={OIDC_MIGRATION_ENV_VAR: "1"},
        )
        is True
    )


@pytest.mark.asyncio
async def test_excludes_ci_env(clean_migration_env: dict[str, str]) -> None:
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=build_test_vibe_config(),
            provider=_default_mistral(),
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ={**clean_migration_env, "GITHUB_ACTIONS": "true"},
        )
        is False
    )


@pytest.mark.asyncio
async def test_excludes_oidc_mechanism_or_persisted_oidc(
    clean_migration_env: dict[str, str],
) -> None:
    config = build_test_vibe_config()
    provider = _default_mistral()
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.OIDC,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "whoami",
    [
        None,
        WhoAmIResult(plan_type=AccountPlanKind.API, plan_name="PAYG"),
        WhoAmIResult(plan_type=AccountPlanKind.MISTRAL_CODE, plan_name="E"),
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT, plan_name="TEAM", organization_kind="P"
        ),
    ],
)
async def test_excludes_non_chat_or_private_org_or_missing_whoami(
    clean_migration_env: dict[str, str], whoami: WhoAmIResult | None
) -> None:
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=build_test_vibe_config(),
            provider=_default_mistral(),
            whoami=whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_key_scope", "plan_type", "include_payg", "expected"),
    [
        # Explicit api_key_scope == "vibe" is always eligible, independent of plan_type.
        ("vibe", AccountPlanKind.CHAT, False, True),
        ("vibe", AccountPlanKind.API, False, True),
        ("vibe", AccountPlanKind.CHAT, True, True),
        ("vibe", AccountPlanKind.API, True, True),
        # Explicit api_key_scope == "workspace" is eligible only when include_payg=True.
        ("workspace", AccountPlanKind.CHAT, False, False),
        ("workspace", AccountPlanKind.API, False, False),
        ("workspace", AccountPlanKind.CHAT, True, True),
        ("workspace", AccountPlanKind.API, True, True),
        # Non-migratable scopes always fail closed, regardless of plan_type or include_payg.
        ("codestral", AccountPlanKind.CHAT, False, False),
        ("codestral", AccountPlanKind.API, False, False),
        ("codestral", AccountPlanKind.CHAT, True, False),
        ("codestral", AccountPlanKind.API, True, False),
        ("admin", AccountPlanKind.CHAT, False, False),
        ("admin", AccountPlanKind.API, False, False),
        ("admin", AccountPlanKind.CHAT, True, False),
        ("admin", AccountPlanKind.API, True, False),
        # Unknown future scopes fail closed (neither "vibe" nor "workspace").
        ("future_unknown_scope", AccountPlanKind.CHAT, False, False),
        ("future_unknown_scope", AccountPlanKind.API, False, False),
        ("future_unknown_scope", AccountPlanKind.CHAT, True, False),
        ("future_unknown_scope", AccountPlanKind.API, True, False),
        # Legacy backend omitting api_key_scope falls back to plan_type (ADR 0014).
        (None, AccountPlanKind.CHAT, False, True),
        (None, AccountPlanKind.API, False, False),
        (None, AccountPlanKind.MISTRAL_CODE, False, False),
        (None, AccountPlanKind.CHAT, True, True),
        (None, AccountPlanKind.API, True, True),
        (None, AccountPlanKind.MISTRAL_CODE, True, False),
    ],
)
async def test_api_key_scope_gating_and_legacy_fallback(
    clean_migration_env: dict[str, str],
    api_key_scope: str | None,
    plan_type: AccountPlanKind,
    include_payg: bool,
    expected: bool,
) -> None:
    plan_names = {
        AccountPlanKind.CHAT: "INDIVIDUAL",
        AccountPlanKind.API: "PAY_AS_YOU_GO",
        AccountPlanKind.MISTRAL_CODE: "E",
    }
    whoami = WhoAmIResult(
        plan_type=plan_type,
        plan_name=plan_names[plan_type],
        organization_kind="I",
        api_key_scope=api_key_scope,
    )
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=build_test_vibe_config(),
            provider=_default_mistral(),
            whoami=whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants={
                ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value: include_payg
            },
            environ=clean_migration_env,
        )
        is expected
    )


_OMIT = object()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_scope", "include_payg", "expected"),
    [
        # Absent / None / blank fall back to plan_type (CHAT -> eligible).
        (_OMIT, False, True),
        (None, False, True),
        ("", False, True),
        ("   ", False, True),
        # Present-but-malformed non-string values fail closed even for CHAT/PAYG.
        (123, False, False),
        (123, True, False),
        (True, False, False),
        (True, True, False),
        (["vibe"], False, False),
        (["vibe"], True, False),
        ({}, False, False),
        ({}, True, False),
    ],
)
async def test_malformed_non_string_api_key_scope_fails_closed(
    clean_migration_env: dict[str, str],
    raw_scope: object,
    include_payg: bool,
    expected: bool,
) -> None:
    payload: dict[str, object] = {
        "plan_type": "CHAT",
        "plan_name": "INDIVIDUAL",
        "organization_kind": "I",
    }
    if raw_scope is not _OMIT:
        payload["api_key_scope"] = raw_scope
    whoami = WhoAmIResult.from_whoami(payload)
    if (
        raw_scope is _OMIT
        or raw_scope is None
        or (isinstance(raw_scope, str) and not raw_scope.strip())
    ):
        assert whoami.api_key_scope is None
    else:
        assert whoami.api_key_scope == UNKNOWN_API_KEY_SCOPE
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=build_test_vibe_config(),
            provider=_default_mistral(),
            whoami=whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants={
                ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value: include_payg
            },
            environ=clean_migration_env,
        )
        is expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_vibe_api_key", "api_key_scope", "plan_type", "include_payg", "expected"),
    [
        # is_vibe_api_key=True is always eligible, taking precedence over scope/plan_type.
        (True, None, AccountPlanKind.CHAT, False, True),
        (True, None, AccountPlanKind.API, False, True),
        (True, None, AccountPlanKind.MISTRAL_CODE, False, True),
        (True, None, AccountPlanKind.CHAT, True, True),
        (True, "workspace", AccountPlanKind.API, False, True),
        (True, "codestral", AccountPlanKind.MISTRAL_CODE, False, True),
        # is_vibe_api_key=False with include_payg=False always fails closed.
        (False, None, AccountPlanKind.CHAT, False, False),
        (False, "vibe", AccountPlanKind.CHAT, False, False),
        (False, None, AccountPlanKind.API, False, False),
        (False, "workspace", AccountPlanKind.API, False, False),
        (False, None, AccountPlanKind.MISTRAL_CODE, False, False),
        # is_vibe_api_key=False with include_payg=True allows only PAYG workspace keys.
        (False, None, AccountPlanKind.API, True, True),
        (False, "workspace", AccountPlanKind.API, True, True),
        (False, "workspace", AccountPlanKind.CHAT, True, True),
        (False, None, AccountPlanKind.CHAT, True, False),
        (False, "vibe", AccountPlanKind.CHAT, True, False),
        (False, "vibe", AccountPlanKind.API, True, False),
        (False, None, AccountPlanKind.MISTRAL_CODE, True, False),
        (False, "codestral", AccountPlanKind.API, True, False),
        (False, "admin", AccountPlanKind.API, True, False),
        (False, UNKNOWN_API_KEY_SCOPE, AccountPlanKind.API, True, False),
        # is_vibe_api_key=None preserves api_key_scope and plan_type fallbacks.
        (None, "vibe", AccountPlanKind.CHAT, False, True),
        (None, "workspace", AccountPlanKind.API, False, False),
        (None, "workspace", AccountPlanKind.API, True, True),
        (None, None, AccountPlanKind.CHAT, False, True),
        (None, None, AccountPlanKind.API, False, False),
        (None, None, AccountPlanKind.API, True, True),
        (None, None, AccountPlanKind.MISTRAL_CODE, True, False),
    ],
)
async def test_is_vibe_api_key_gating_precedence_and_fallback(
    clean_migration_env: dict[str, str],
    is_vibe_api_key: bool | None,
    api_key_scope: str | None,
    plan_type: AccountPlanKind,
    include_payg: bool,
    expected: bool,
) -> None:
    plan_names = {
        AccountPlanKind.CHAT: "INDIVIDUAL",
        AccountPlanKind.API: "PAY_AS_YOU_GO",
        AccountPlanKind.MISTRAL_CODE: "E",
    }
    whoami = WhoAmIResult(
        plan_type=plan_type,
        plan_name=plan_names[plan_type],
        organization_kind="I",
        api_key_scope=api_key_scope,
        is_vibe_api_key=is_vibe_api_key,
    )
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=build_test_vibe_config(),
            provider=_default_mistral(),
            whoami=whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants={
                ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value: include_payg
            },
            environ=clean_migration_env,
        )
        is expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_value", "plan_type", "include_payg", "expected_mode"),
    [
        # Absent / None fall back to plan_type (soft only, never forced).
        (_OMIT, "CHAT", False, "soft"),
        (None, "CHAT", False, "soft"),
        (_OMIT, "API", True, "soft"),
        (None, "API", True, "soft"),
        # Present-but-malformed non-bool wire values fail closed across CHAT & API,
        # both include_payg=False and include_payg=True, and never force migration.
        ("true", "CHAT", False, None),
        ("true", "CHAT", True, None),
        ("true", "API", False, None),
        ("true", "API", True, None),
        ("true", "MISTRAL_CODE", False, None),
        ("true", "MISTRAL_CODE", True, None),
        ("false", "CHAT", False, None),
        ("false", "CHAT", True, None),
        (1, "CHAT", False, None),
        (1, "API", True, None),
        (0, "CHAT", False, None),
        (0, "API", True, None),
        ([], "CHAT", False, None),
        ([], "API", True, None),
        ({}, "CHAT", False, None),
        ({}, "API", True, None),
    ],
)
async def test_malformed_non_bool_is_vibe_api_key_fails_closed(
    clean_migration_env: dict[str, str],
    raw_value: object,
    plan_type: str,
    include_payg: bool,
    expected_mode: str | None,
) -> None:
    del clean_migration_env
    payload: dict[str, object] = {
        "plan_type": plan_type,
        "plan_name": "INDIVIDUAL" if plan_type == "CHAT" else "PAY_AS_YOU_GO",
        "organization_kind": "I",
    }
    if raw_value is not _OMIT:
        payload["is_vibe_api_key"] = raw_value
    whoami = WhoAmIResult.from_whoami(payload)
    if raw_value is _OMIT or raw_value is None:
        assert whoami.is_vibe_api_key is None
        assert whoami.is_vibe_api_key_malformed is False
    else:
        assert whoami.is_vibe_api_key is False
        assert whoami.is_vibe_api_key_malformed is True
    mode = await evaluate_oidc_migration_mode(
        client_entrypoint="cli",
        config=build_test_vibe_config(),
        provider=_default_mistral(),
        whoami=whoami,
        auth_mechanism=AuthMechanism.API_KEY,
        credential_source=ProviderCredentialSourceKind.OS_KEYRING,
        growthbook_variants={
            ExperimentName.OIDC_MIGRATION_MODE.value: "forced",
            ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value: include_payg,
        },
        environ={},
    )
    assert mode == expected_mode


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "raw_is_vibe",
        "raw_scope",
        "plan_type",
        "include_payg",
        "expected_source",
        "expected_is_vibe",
        "expected_scope",
        "expected_eligible",
    ),
    [
        (True, None, "CHAT", False, "is_vibe_api_key", "True", "None", True),
        (False, None, "CHAT", False, "is_vibe_api_key", "False", "None", False),
        (False, None, "API", True, "is_vibe_api_key", "False", "None", True),
        (
            "true",
            "vibe",
            "CHAT",
            True,
            "is_vibe_api_key_malformed",
            "False",
            "vibe",
            False,
        ),
        (1, None, "API", True, "is_vibe_api_key_malformed", "False", "None", False),
        (None, "vibe", "CHAT", False, "scope", "None", "vibe", True),
        (None, "workspace", "API", True, "scope", "None", "workspace", True),
        (None, "codestral", "CHAT", True, "scope", "None", "codestral", False),
        (None, 123, "CHAT", True, "scope", "None", UNKNOWN_API_KEY_SCOPE, False),
        (None, None, "CHAT", False, "plan_type_fallback", "None", "None", True),
        (None, None, "API", False, "plan_type_fallback", "None", "None", False),
    ],
)
async def test_api_key_eligibility_logs_decision_branch_without_leaking_secrets(
    clean_migration_env: dict[str, str],
    caplog: pytest.LogCaptureFixture,
    raw_is_vibe: object,
    raw_scope: object,
    plan_type: str,
    include_payg: bool,
    expected_source: str,
    expected_is_vibe: str,
    expected_scope: str,
    expected_eligible: bool,
) -> None:
    secret_key = "sk-vibe-super-secret-key-do-not-log-123456"
    env = {**clean_migration_env, "MISTRAL_API_KEY": secret_key}
    whoami = WhoAmIResult.from_whoami({
        "plan_type": plan_type,
        "plan_name": "INDIVIDUAL" if plan_type == "CHAT" else "PAY_AS_YOU_GO",
        "organization_kind": "I",
        "is_vibe_api_key": raw_is_vibe,
        "api_key_scope": raw_scope,
    })

    with caplog.at_level(logging.DEBUG, logger="vibe"):
        result = await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=build_test_vibe_config(),
            provider=_default_mistral(),
            whoami=whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants={
                ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value: include_payg
            },
            environ=env,
        )

    assert result is expected_eligible
    expected_msg = (
        "OIDC migration API key eligibility: "
        f"source={expected_source} "
        f"is_vibe_api_key={expected_is_vibe} "
        f"scope={expected_scope} "
        f"plan_type={plan_type.lower()} "
        f"include_payg={include_payg} "
        f"eligible={expected_eligible}"
    )
    assert expected_msg in caplog.messages
    assert secret_key not in caplog.text


@pytest.mark.asyncio
async def test_excludes_non_public_saas_providers(
    clean_migration_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    default_provider = _default_mistral()
    default_config = build_test_vibe_config()

    # Third-party backend
    generic = ProviderConfig(
        name="openai",
        api_base="https://api.openai.com/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.GENERIC,
    )
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=default_config,
            provider=generic,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )

    # credential_command (uses_mistral_connection is False)
    cred_cmd = default_provider.model_copy(
        update={"credential_command": ["echo", "secret"]}
    )
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=default_config,
            provider=cred_cmd,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )

    # Custom api_key_env_var
    custom_env = default_provider.model_copy(
        update={"api_key_env_var": "CUSTOM_MISTRAL_KEY"}
    )
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=default_config,
            provider=custom_env,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )

    # preserve_api_base
    preserved = default_provider.model_copy(update={"preserve_api_base": True})
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=default_config,
            provider=preserved,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )

    # Custom browser_auth_base_url
    custom_auth = default_provider.model_copy(
        update={"browser_auth_base_url": "https://console.corp.example"}
    )
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=default_config,
            provider=custom_auth,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )

    # Custom console_base_url
    custom_console_cfg = build_test_vibe_config(
        console_base_url="https://console.globalaegis.net"
    )
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=custom_console_cfg,
            provider=default_provider,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )

    # Custom/regional/proxy api_base (OIDC destination_allowed rejects non-audience hosts)
    for custom_api_base in (
        "https://api.eu.mistral.ai/v1",
        "https://proxy.corp.example/v1",
        "http://localhost:8000/v1",
    ):
        custom_api_provider = default_provider.model_copy(
            update={"api_base": custom_api_base}
        )
        assert (
            await evaluate_oidc_migration_eligibility(
                client_entrypoint="cli",
                config=default_config,
                provider=custom_api_provider,
                whoami=_chat_whoami(),
                auth_mechanism=AuthMechanism.API_KEY,
                credential_source=ProviderCredentialSourceKind.OS_KEYRING,
                environ=clean_migration_env,
            )
            is False
        )

    # Custom vibe_base_url
    custom_vibe_cfg = build_test_vibe_config(
        vibe_base_url="https://chat.tenant.example"
    )
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=custom_vibe_cfg,
            provider=default_provider,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )

    # Dedicated tenant domains returned by /whoami
    for tenant_whoami in (
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="TEAM",
            api_base="https://api.tenant.mistral.ai",
        ),
        WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="TEAM",
            vibe_base="https://chat.tenant.mistral.ai",
        ),
    ):
        assert (
            await evaluate_oidc_migration_eligibility(
                client_entrypoint="cli",
                config=default_config,
                provider=default_provider,
                whoami=tenant_whoami,
                auth_mechanism=AuthMechanism.API_KEY,
                credential_source=ProviderCredentialSourceKind.OS_KEYRING,
                environ=clean_migration_env,
            )
            is False
        )

    # Invalid or non-public OIDC configuration fails closed
    with monkeypatch.context() as mp:
        mp.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.globalaegis.net")
        assert (
            await evaluate_oidc_migration_eligibility(
                client_entrypoint="cli",
                config=default_config,
                provider=default_provider,
                whoami=_chat_whoami(),
                auth_mechanism=AuthMechanism.API_KEY,
                credential_source=ProviderCredentialSourceKind.OS_KEYRING,
                environ=clean_migration_env,
            )
            is False
        )
    with monkeypatch.context() as mp:
        mp.setenv("VIBE_CLI_OIDC_FLOW", "invalid-flow")
        assert (
            await evaluate_oidc_migration_eligibility(
                client_entrypoint="cli",
                config=default_config,
                provider=default_provider,
                whoami=_chat_whoami(),
                auth_mechanism=AuthMechanism.API_KEY,
                credential_source=ProviderCredentialSourceKind.OS_KEYRING,
                environ=clean_migration_env,
            )
            is False
        )

    # Pinned console URL from env
    monkeypatch.setenv("VIBE_CUSTOM_CONSOLE_URL", "https://console.mistral.ai")
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=default_config,
            provider=default_provider,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )


@pytest.mark.asyncio
async def test_process_env_chat_key_is_eligible_while_oidc_and_override_are_excluded(
    clean_migration_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = build_test_vibe_config()
    provider = _default_mistral()
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key-value")

    # process_env Vibe chat-plan key is eligible in interactive CLI.
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.PROCESS_ENV,
            environ=clean_migration_env,
        )
        is True
    )

    # process_env PAYG key remains excluded by default (include_payg flag off).
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=WhoAmIResult(plan_type=AccountPlanKind.API, plan_name="PAYG"),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.PROCESS_ENV,
            environ=clean_migration_env,
        )
        is False
    )

    # Non-API-key source (CLI_OIDC) is excluded.
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.CLI_OIDC,
            environ=clean_migration_env,
        )
        is False
    )

    # Explicit VIBE_AUTH_MECHANISM=api_key opt-out excludes migration prompt.
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.PROCESS_ENV,
            environ={**clean_migration_env, AUTH_MECHANISM_ENV_VAR: "api_key"},
        )
        is False
    )

    # CI env stays excluded even for process_env chat key.
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.PROCESS_ENV,
            environ={**clean_migration_env, "CI": "1"},
        )
        is False
    )


@pytest.mark.asyncio
async def test_include_payg_flag_gates_api_plan_strictly_on_both_flags(
    clean_migration_env: dict[str, str],
) -> None:
    del clean_migration_env
    config = build_test_vibe_config()
    provider = _default_mistral()
    payg_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.API, plan_name="PAYG", organization_kind="I"
    )
    main_key = ExperimentName.OIDC_MIGRATION.value
    payg_key = ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value

    # Default include_payg is False.
    assert oidc_migration_include_payg_enabled(variants={}, environ={}) is False

    # Main flag ON + include_payg OFF -> PAYG excluded.
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=payg_whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.PROCESS_ENV,
            growthbook_variants={main_key: True, payg_key: False},
            environ={},
        )
        is False
    )

    # Main flag OFF + include_payg ON -> PAYG still excluded!
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=payg_whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.PROCESS_ENV,
            growthbook_variants={main_key: False, payg_key: True},
            environ={},
        )
        is False
    )
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=payg_whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants={main_key: False},
            environ={OIDC_MIGRATION_INCLUDE_PAYG_ENV_VAR: "1"},
        )
        is False
    )

    # Both main flag ON + include_payg ON -> PAYG eligible (stored and process_env).
    for source in (
        ProviderCredentialSourceKind.OS_KEYRING,
        ProviderCredentialSourceKind.VIBE_HOME_ENV_FILE,
        ProviderCredentialSourceKind.PROCESS_ENV,
    ):
        assert (
            await evaluate_oidc_migration_eligibility(
                client_entrypoint="cli",
                config=config,
                provider=provider,
                whoami=payg_whoami,
                auth_mechanism=AuthMechanism.API_KEY,
                credential_source=source,
                growthbook_variants={main_key: True, payg_key: True},
                environ={},
            )
            is True
        )

    # Env override VIBE_CLI_OIDC_MIGRATION_INCLUDE_PAYG=0 overrides GrowthBook True.
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=payg_whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.PROCESS_ENV,
            growthbook_variants={main_key: True, payg_key: True},
            environ={OIDC_MIGRATION_INCLUDE_PAYG_ENV_VAR: "0"},
        )
        is False
    )

    # Env override VIBE_CLI_OIDC_MIGRATION_INCLUDE_PAYG=1 overrides GrowthBook False
    # when main flag is also enabled.
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=payg_whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.PROCESS_ENV,
            growthbook_variants={main_key: True, payg_key: False},
            environ={OIDC_MIGRATION_INCLUDE_PAYG_ENV_VAR: "1"},
        )
        is True
    )

    # Private org (P) and CI remain excluded even when both flags are ON.
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=WhoAmIResult(
                plan_type=AccountPlanKind.API, plan_name="PAYG", organization_kind="P"
            ),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.PROCESS_ENV,
            growthbook_variants={main_key: True, payg_key: True},
            environ={},
        )
        is False
    )
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=payg_whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.PROCESS_ENV,
            growthbook_variants={main_key: True, payg_key: True},
            environ={"CI": "1"},
        )
        is False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("token_store", ["memory", "bogus"])
async def test_excludes_memory_or_invalid_token_store(
    clean_migration_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    token_store: str,
) -> None:
    monkeypatch.setenv("VIBE_TOKEN_STORE", token_store)
    assert (
        await evaluate_oidc_migration_eligibility(
            client_entrypoint="cli",
            config=build_test_vibe_config(),
            provider=_default_mistral(),
            whoami=_chat_whoami(),
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            environ=clean_migration_env,
        )
        is False
    )


@pytest.mark.parametrize(
    ("variants", "environ", "expected_mode"),
    [
        # Defaults -> off.
        ({}, {}, "off"),
        # Existing prod GrowthBook rule (vibe_cli_oidc_migration=True, mode unset or "off") -> soft.
        ({ExperimentName.OIDC_MIGRATION.value: True}, {}, "soft"),
        (
            {
                ExperimentName.OIDC_MIGRATION.value: True,
                ExperimentName.OIDC_MIGRATION_MODE.value: "off",
            },
            {},
            "soft",
        ),
        # GrowthBook mode flag alone works for soft and forced.
        ({ExperimentName.OIDC_MIGRATION_MODE.value: "soft"}, {}, "soft"),
        ({ExperimentName.OIDC_MIGRATION_MODE.value: "forced"}, {}, "forced"),
        ({ExperimentName.OIDC_MIGRATION_MODE.value: " FORCED "}, {}, "forced"),
        (
            {
                ExperimentName.OIDC_MIGRATION.value: True,
                ExperimentName.OIDC_MIGRATION_MODE.value: "forced",
            },
            {},
            "forced",
        ),
        # Unrecognized GrowthBook mode fails closed (falls back to legacy boolean).
        ({ExperimentName.OIDC_MIGRATION_MODE.value: "bogus"}, {}, "off"),
        (
            {
                ExperimentName.OIDC_MIGRATION.value: True,
                ExperimentName.OIDC_MIGRATION_MODE.value: "bogus",
            },
            {},
            "soft",
        ),
        # Explicit VIBE_CLI_OIDC_MIGRATION_MODE env var has highest precedence.
        (
            {ExperimentName.OIDC_MIGRATION_MODE.value: "off"},
            {OIDC_MIGRATION_MODE_ENV_VAR: "forced"},
            "forced",
        ),
        (
            {ExperimentName.OIDC_MIGRATION_MODE.value: "forced"},
            {OIDC_MIGRATION_MODE_ENV_VAR: "soft"},
            "soft",
        ),
        (
            {
                ExperimentName.OIDC_MIGRATION.value: True,
                ExperimentName.OIDC_MIGRATION_MODE.value: "forced",
            },
            {OIDC_MIGRATION_MODE_ENV_VAR: "off", OIDC_MIGRATION_ENV_VAR: "1"},
            "off",
        ),
        (
            {ExperimentName.OIDC_MIGRATION_MODE.value: "forced"},
            {OIDC_MIGRATION_MODE_ENV_VAR: "invalid"},
            "off",
        ),
        # Legacy VIBE_CLI_OIDC_MIGRATION_ENABLED=0 kill-switch disables GB forced mode.
        (
            {ExperimentName.OIDC_MIGRATION_MODE.value: "forced"},
            {OIDC_MIGRATION_ENV_VAR: "0"},
            "off",
        ),
        # Legacy VIBE_CLI_OIDC_MIGRATION_ENABLED=1 enables soft when mode is unset/off,
        # and does not downgrade an explicit GB forced mode.
        ({}, {OIDC_MIGRATION_ENV_VAR: "1"}, "soft"),
        (
            {ExperimentName.OIDC_MIGRATION_MODE.value: "forced"},
            {OIDC_MIGRATION_ENV_VAR: "1"},
            "forced",
        ),
    ],
)
def test_oidc_migration_rollout_mode_precedence(
    variants: dict[str, object], environ: dict[str, str], expected_mode: str
) -> None:
    assert (
        oidc_migration_rollout_mode(variants=variants, environ=environ) == expected_mode
    )
    assert oidc_migration_rollout_enabled(variants=variants, environ=environ) is (
        expected_mode != "off"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_key_scope", "plan_type", "include_payg", "expected_mode"),
    [
        # Explicit api_key_scope == "vibe" activates forced mode.
        ("vibe", AccountPlanKind.CHAT, False, "forced"),
        (" VIBE ", AccountPlanKind.CHAT, False, "forced"),
        ("vibe", AccountPlanKind.CHAT, True, "forced"),
        ("vibe", AccountPlanKind.API, False, "forced"),
        # PAYG workspace keys are NEVER forced, even when include_payg is enabled.
        ("workspace", AccountPlanKind.API, False, None),
        ("workspace", AccountPlanKind.API, True, "soft"),
        ("workspace", AccountPlanKind.CHAT, True, "soft"),
        # Older/MAIS backends omitting api_key_scope are NEVER forced (soft at most).
        (None, AccountPlanKind.CHAT, False, "soft"),
        (None, AccountPlanKind.CHAT, True, "soft"),
        (None, AccountPlanKind.API, False, None),
        (None, AccountPlanKind.API, True, "soft"),
        # Non-migratable or unknown scopes always fail closed.
        ("codestral", AccountPlanKind.MISTRAL_CODE, True, None),
        ("codestral", AccountPlanKind.CHAT, True, None),
        ("admin", AccountPlanKind.CHAT, True, None),
        ("future_unknown", AccountPlanKind.CHAT, True, None),
    ],
)
async def test_forced_mode_requires_explicit_vibe_api_key_scope(
    clean_migration_env: dict[str, str],
    api_key_scope: str | None,
    plan_type: AccountPlanKind,
    include_payg: bool,
    expected_mode: str | None,
) -> None:
    del clean_migration_env
    plan_names = {
        AccountPlanKind.CHAT: "INDIVIDUAL",
        AccountPlanKind.API: "PAY_AS_YOU_GO",
        AccountPlanKind.MISTRAL_CODE: "E",
    }
    whoami = WhoAmIResult(
        plan_type=plan_type,
        plan_name=plan_names[plan_type],
        organization_kind="I",
        api_key_scope=api_key_scope,
    )
    mode = await evaluate_oidc_migration_mode(
        client_entrypoint="cli",
        config=build_test_vibe_config(),
        provider=_default_mistral(),
        whoami=whoami,
        auth_mechanism=AuthMechanism.API_KEY,
        credential_source=ProviderCredentialSourceKind.OS_KEYRING,
        growthbook_variants={
            ExperimentName.OIDC_MIGRATION_MODE.value: "forced",
            ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value: include_payg,
        },
        environ={},
    )
    assert mode == expected_mode


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_vibe_api_key", "api_key_scope", "plan_type", "include_payg", "expected_mode"),
    [
        # Explicit is_vibe_api_key=True activates forced mode (PR #100731).
        (True, None, AccountPlanKind.CHAT, False, "forced"),
        (True, None, AccountPlanKind.CHAT, True, "forced"),
        (True, None, AccountPlanKind.API, False, "forced"),
        (True, "workspace", AccountPlanKind.API, False, "forced"),
        # Explicit is_vibe_api_key=False NEVER forces (even if stale api_key_scope="vibe").
        (False, "vibe", AccountPlanKind.CHAT, False, None),
        (False, "vibe", AccountPlanKind.CHAT, True, None),
        (False, None, AccountPlanKind.CHAT, False, None),
        (False, None, AccountPlanKind.CHAT, True, None),
        (False, None, AccountPlanKind.API, False, None),
        (False, None, AccountPlanKind.API, True, "soft"),
        (False, None, AccountPlanKind.MISTRAL_CODE, True, None),
        # Absent is_vibe_api_key falls back to api_key_scope / soft plan_type.
        (None, "vibe", AccountPlanKind.CHAT, False, "forced"),
        (None, None, AccountPlanKind.CHAT, False, "soft"),
    ],
)
async def test_forced_mode_honors_is_vibe_api_key_precedence(
    clean_migration_env: dict[str, str],
    is_vibe_api_key: bool | None,
    api_key_scope: str | None,
    plan_type: AccountPlanKind,
    include_payg: bool,
    expected_mode: str | None,
) -> None:
    del clean_migration_env
    plan_names = {
        AccountPlanKind.CHAT: "INDIVIDUAL",
        AccountPlanKind.API: "PAY_AS_YOU_GO",
        AccountPlanKind.MISTRAL_CODE: "E",
    }
    whoami = WhoAmIResult(
        plan_type=plan_type,
        plan_name=plan_names[plan_type],
        organization_kind="I",
        api_key_scope=api_key_scope,
        is_vibe_api_key=is_vibe_api_key,
    )
    mode = await evaluate_oidc_migration_mode(
        client_entrypoint="cli",
        config=build_test_vibe_config(),
        provider=_default_mistral(),
        whoami=whoami,
        auth_mechanism=AuthMechanism.API_KEY,
        credential_source=ProviderCredentialSourceKind.OS_KEYRING,
        growthbook_variants={
            ExperimentName.OIDC_MIGRATION_MODE.value: "forced",
            ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value: include_payg,
        },
        environ={},
    )
    assert mode == expected_mode


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "ci_env",
        "oidc_disabled",
        "auth_mechanism_api_key_override",
        "non_cli_entrypoint",
        "private_org",
        "custom_console",
        "memory_token_store",
        "third_party_reusing_mistral_key",
        "custom_mistral_proxy_reusing_mistral_key",
    ],
)
async def test_forced_mode_never_activates_when_safety_invariants_fail(
    clean_migration_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    del clean_migration_env
    config = build_test_vibe_config()
    provider = _default_mistral()
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        organization_kind="P" if case == "private_org" else "I",
        api_key_scope="vibe",
    )
    environ: dict[str, str] = {OIDC_MIGRATION_MODE_ENV_VAR: "forced"}
    entrypoint = "programmatic" if case == "non_cli_entrypoint" else "cli"

    if case == "ci_env":
        environ["CI"] = "1"
    elif case == "oidc_disabled":
        monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
        monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    elif case == "auth_mechanism_api_key_override":
        environ[AUTH_MECHANISM_ENV_VAR] = "api_key"
    elif case == "custom_console":
        config = build_test_vibe_config(
            console_base_url="https://console.private.example"
        )
    elif case == "memory_token_store":
        monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    elif case == "third_party_reusing_mistral_key":
        proxy = ProviderConfig(
            name="my-proxy",
            api_base="https://proxy.example.com/v1",
            api_key_env_var="MISTRAL_API_KEY",
            backend=Backend.GENERIC,
        )
        config = build_test_vibe_config(providers=[provider, proxy])
    elif case == "custom_mistral_proxy_reusing_mistral_key":
        mistral_proxy = ProviderConfig(
            name="mistral-proxy",
            api_base="https://proxy.corp.example/v1",
            api_key_env_var="MISTRAL_API_KEY",
            backend=Backend.MISTRAL,
        )
        config = build_test_vibe_config(providers=[provider, mistral_proxy])

    mode = await evaluate_oidc_migration_mode(
        client_entrypoint=entrypoint,
        config=config,
        provider=provider,
        whoami=whoami,
        auth_mechanism=AuthMechanism.API_KEY,
        credential_source=ProviderCredentialSourceKind.OS_KEYRING,
        environ=environ,
    )
    assert mode is None


@pytest.mark.asyncio
async def test_disk_cached_growthbook_forced_downgrades_to_soft_until_live_eval(
    clean_migration_env: dict[str, str],
) -> None:
    del clean_migration_env
    from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
    from vibe.core.config.layers.growthbook import GrowthbookLayer

    config = build_test_vibe_config()
    provider = _default_mistral()
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        organization_kind="I",
        api_key_scope="vibe",
    )
    orchestrator = FakeConfigOrchestrator(config)
    layer = GrowthbookLayer()
    layer.set_variants(
        {ExperimentName.OIDC_MIGRATION_MODE.value: "forced"}, from_cache=True
    )
    orchestrator.insert_layer(layer, 0)

    # Disk-cached "forced" downgrades to "soft" so a kill-switch never lags behind a stale cache.
    assert oidc_migration_rollout_mode(orchestrator, environ={}) == "soft"
    assert (
        await evaluate_oidc_migration_mode(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            orchestrator=orchestrator,
            environ={},
        )
        == "soft"
    )

    # Explicit local VIBE_CLI_OIDC_MIGRATION_MODE=forced still returns "forced" for QA/testing.
    assert (
        oidc_migration_rollout_mode(
            orchestrator, environ={OIDC_MIGRATION_MODE_ENV_VAR: "forced"}
        )
        == "forced"
    )
    assert (
        await evaluate_oidc_migration_mode(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            orchestrator=orchestrator,
            environ={OIDC_MIGRATION_MODE_ENV_VAR: "forced"},
        )
        == "forced"
    )

    # Once confirmed by a live eval, "forced" activates.
    layer.mark_live()
    assert oidc_migration_rollout_mode(orchestrator, environ={}) == "forced"
    assert (
        await evaluate_oidc_migration_mode(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            whoami=whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            orchestrator=orchestrator,
            environ={},
        )
        == "forced"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "other_api_base",
    [
        "https://api.mistral.ai",
        "https://api.mistral.ai/",
        "https://api.mistral.ai/v1",
        "https://api.mistral.ai/v1/",
    ],
)
@pytest.mark.parametrize("rollout_mode", ["soft", "forced"])
async def test_second_mistral_provider_with_equivalent_public_base_stays_eligible(
    clean_migration_env: dict[str, str], other_api_base: str, rollout_mode: str
) -> None:
    del clean_migration_env
    provider = _default_mistral()
    other = ProviderConfig(
        name="mistral-alias",
        api_base=other_api_base,
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.MISTRAL,
    )
    config = build_test_vibe_config(providers=[provider, other])
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        organization_kind="I",
        api_key_scope="vibe",
    )
    mode = await evaluate_oidc_migration_mode(
        client_entrypoint="cli",
        config=config,
        provider=provider,
        whoami=whoami,
        auth_mechanism=AuthMechanism.API_KEY,
        credential_source=ProviderCredentialSourceKind.OS_KEYRING,
        growthbook_variants={ExperimentName.OIDC_MIGRATION_MODE.value: rollout_mode},
        environ={},
    )
    assert mode == rollout_mode


@pytest.mark.asyncio
@pytest.mark.parametrize("rollout_mode", ["soft", "forced"])
async def test_corporate_mistral_proxy_reusing_mistral_key_fails_closed_in_soft_and_forced(
    clean_migration_env: dict[str, str], rollout_mode: str
) -> None:
    del clean_migration_env
    provider = _default_mistral()
    proxy = ProviderConfig(
        name="mistral-corp-proxy",
        api_base="https://proxy.corp.example/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.MISTRAL,
    )
    config = build_test_vibe_config(providers=[provider, proxy])
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        organization_kind="I",
        api_key_scope="vibe",
    )
    mode = await evaluate_oidc_migration_mode(
        client_entrypoint="cli",
        config=config,
        provider=provider,
        whoami=whoami,
        auth_mechanism=AuthMechanism.API_KEY,
        credential_source=ProviderCredentialSourceKind.OS_KEYRING,
        growthbook_variants={ExperimentName.OIDC_MIGRATION_MODE.value: rollout_mode},
        environ={},
    )
    assert mode is None


def test_should_confirm_live_forced_migration_scopes_to_unmigrated_cli_forced_variant(
    clean_migration_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    del clean_migration_env
    from vibe.setup.auth._oidc_migration import should_confirm_live_forced_migration

    forced = {ExperimentName.OIDC_MIGRATION_MODE.value: "forced"}
    soft = {ExperimentName.OIDC_MIGRATION_MODE.value: "soft"}
    vibe_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL", api_key_scope="vibe"
    )

    assert should_confirm_live_forced_migration(
        client_entrypoint="cli", variants=forced, whoami=vibe_whoami, environ={}
    )
    assert should_confirm_live_forced_migration(
        client_entrypoint="cli",
        variants=forced,
        whoami=WhoAmIResult(
            plan_type=AccountPlanKind.CHAT, plan_name="INDIVIDUAL", is_vibe_api_key=True
        ),
        environ={},
    )
    assert not should_confirm_live_forced_migration(
        client_entrypoint="cli",
        variants=forced,
        whoami=WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="INDIVIDUAL",
            api_key_scope="vibe",
            is_vibe_api_key=False,
        ),
        environ={},
    )
    assert not should_confirm_live_forced_migration(
        client_entrypoint="cli",
        variants=forced,
        whoami=WhoAmIResult.from_whoami({
            "plan_type": "CHAT",
            "plan_name": "INDIVIDUAL",
            "api_key_scope": "vibe",
            "is_vibe_api_key": "true",
        }),
        environ={},
    )
    assert not should_confirm_live_forced_migration(
        client_entrypoint="cli", variants=forced, whoami=None, environ={}
    )
    for non_vibe_scope in (None, "workspace", "codestral", "admin", "unknown"):
        assert not should_confirm_live_forced_migration(
            client_entrypoint="cli",
            variants=forced,
            whoami=WhoAmIResult(
                plan_type=AccountPlanKind.CHAT,
                plan_name="INDIVIDUAL",
                api_key_scope=non_vibe_scope,
            ),
            environ={},
        )
    assert not should_confirm_live_forced_migration(
        client_entrypoint="desktop", variants=forced, whoami=vibe_whoami, environ={}
    )
    assert not should_confirm_live_forced_migration(
        client_entrypoint="cli", variants=soft, whoami=vibe_whoami, environ={}
    )
    assert not should_confirm_live_forced_migration(
        client_entrypoint="cli",
        variants=forced,
        whoami=vibe_whoami,
        environ={OIDC_MIGRATION_MODE_ENV_VAR: "forced"},
    )
    assert not should_confirm_live_forced_migration(
        client_entrypoint="cli",
        variants=forced,
        whoami=vibe_whoami,
        environ={OIDC_MIGRATION_ENV_VAR: "0"},
    )
    assert not should_confirm_live_forced_migration(
        client_entrypoint="cli",
        variants=forced,
        whoami=vibe_whoami,
        environ={"CI": "1"},
    )
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_migration.read_persisted_auth_mechanism",
        lambda: AuthMechanism.OIDC,
    )
    assert not should_confirm_live_forced_migration(
        client_entrypoint="cli", variants=forced, whoami=vibe_whoami, environ={}
    )


@pytest.mark.parametrize(
    ("variants", "from_cache", "environ", "expected"),
    [
        ({}, False, {}, "off"),
        ({ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "off"}, False, {}, "off"),
        ({ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "soft"}, False, {}, "off"),
        ({ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "bogus"}, False, {}, "off"),
        ({ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: True}, False, {}, "off"),
        (
            {ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "forced"},
            False,
            {},
            "forced",
        ),
        (
            {ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: " FORCED "},
            False,
            {},
            "forced",
        ),
        # Cached "forced" is NEVER honored for VS Code (live-eval only).
        ({ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "forced"}, True, {}, "off"),
        # CLI flags never affect VS Code.
        (
            {
                ExperimentName.OIDC_MIGRATION_MODE.value: "forced",
                ExperimentName.OIDC_MIGRATION.value: True,
            },
            False,
            {OIDC_MIGRATION_MODE_ENV_VAR: "forced", OIDC_MIGRATION_ENV_VAR: "1"},
            "off",
        ),
        # Explicit VIBE_VSCODE_OIDC_MIGRATION_MODE env override wins.
        (
            {ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "off"},
            False,
            {VSCODE_OIDC_MIGRATION_MODE_ENV_VAR: "forced"},
            "forced",
        ),
        (
            {ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "forced"},
            True,
            {VSCODE_OIDC_MIGRATION_MODE_ENV_VAR: "forced"},
            "forced",
        ),
        (
            {ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "forced"},
            False,
            {VSCODE_OIDC_MIGRATION_MODE_ENV_VAR: "off"},
            "off",
        ),
        (
            {ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "forced"},
            False,
            {VSCODE_OIDC_MIGRATION_MODE_ENV_VAR: "soft"},
            "off",
        ),
        (
            {ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "forced"},
            False,
            {VSCODE_OIDC_MIGRATION_MODE_ENV_VAR: "invalid"},
            "off",
        ),
    ],
)
def test_vscode_oidc_migration_rollout_mode_precedence_and_live_eval_only(
    clean_migration_env: dict[str, str],
    variants: dict[str, object],
    from_cache: bool,
    environ: dict[str, str],
    expected: str,
) -> None:
    del clean_migration_env
    assert (
        vscode_oidc_migration_rollout_mode(
            variants=variants, variants_from_cache=from_cache, environ=environ
        )
        == expected
    )
    # VS Code flags must never leak into CLI rollout resolution.
    assert (
        oidc_migration_rollout_mode(
            variants={ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "forced"},
            environ={VSCODE_OIDC_MIGRATION_MODE_ENV_VAR: "forced"},
        )
        == "off"
    )


def test_is_vscode_migration_entrypoint_recognizes_vscode_and_transitional_desktop(
    clean_migration_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    del clean_migration_env
    assert is_vscode_migration_entrypoint("vscode", environ={})
    assert is_vscode_migration_entrypoint(
        "desktop", environ={VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR: "true"}
    )
    assert is_vscode_migration_entrypoint(
        "desktop", environ={VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR: "1"}
    )
    assert not is_vscode_migration_entrypoint("desktop", environ={})
    assert not is_vscode_migration_entrypoint(
        "desktop", environ={VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR: "false"}
    )
    # Explicit environ={} must never leak ambient VIBE_EXTENSION_KEY_FALLBACK.
    monkeypatch.setenv(VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR, "true")
    assert not is_vscode_migration_entrypoint("desktop", environ={})
    assert is_vscode_migration_entrypoint("desktop")
    assert not is_vscode_migration_entrypoint("cli", environ={})
    assert not is_vscode_migration_entrypoint("acp", environ={})
    assert not is_vscode_migration_entrypoint("programmatic", environ={})
    assert not is_vscode_migration_entrypoint(None, environ={})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entrypoint", "extra_env"),
    [("vscode", {}), ("desktop", {VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR: "true"})],
)
async def test_vscode_forced_migration_eligible_only_on_live_forced_and_explicit_vibe_key(
    clean_migration_env: dict[str, str], entrypoint: str, extra_env: dict[str, str]
) -> None:
    del clean_migration_env
    config = build_test_vibe_config()
    provider = _default_mistral()
    vibe_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        organization_kind="I",
        is_vibe_api_key=True,
        api_key_scope="vibe",
    )
    live_variants = {ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "forced"}

    assert (
        await evaluate_oidc_migration_mode(
            client_entrypoint=entrypoint,
            config=config,
            provider=provider,
            whoami=vibe_whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants=live_variants,
            growthbook_variants_from_cache=False,
            environ=extra_env,
        )
        == "forced"
    )
    # Cached "forced" is NEVER honored for VS Code.
    assert (
        await evaluate_oidc_migration_mode(
            client_entrypoint=entrypoint,
            config=config,
            provider=provider,
            whoami=vibe_whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants=live_variants,
            growthbook_variants_from_cache=True,
            environ=extra_env,
        )
        is None
    )
    # CLI flag alone never triggers VS Code migration.
    assert (
        await evaluate_oidc_migration_mode(
            client_entrypoint=entrypoint,
            config=config,
            provider=provider,
            whoami=vibe_whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants={ExperimentName.OIDC_MIGRATION_MODE.value: "forced"},
            environ={**extra_env, OIDC_MIGRATION_MODE_ENV_VAR: "forced"},
        )
        is None
    )
    # Electron Desktop (no VIBE_EXTENSION_KEY_FALLBACK) never triggers migration.
    assert (
        await evaluate_oidc_migration_mode(
            client_entrypoint="desktop",
            config=config,
            provider=provider,
            whoami=vibe_whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants=live_variants,
            environ={},
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exclusion",
    [
        "payg_workspace_key",
        "payg_even_with_cli_include_payg",
        "legacy_backend_without_scope",
        "codestral_key",
        "malformed_is_vibe_api_key",
        "private_org",
        "custom_console",
        "pinned_console",
        "non_mistral_provider",
        "ci_env",
        "auth_mechanism_api_key_override",
        "memory_token_store",
        "already_on_oidc",
        "persisted_oidc",
    ],
)
async def test_vscode_forced_migration_enforces_all_safety_exclusions(
    clean_migration_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, exclusion: str
) -> None:
    del clean_migration_env
    config = build_test_vibe_config()
    provider = _default_mistral()
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        organization_kind="I",
        is_vibe_api_key=True,
        api_key_scope="vibe",
    )
    auth_mechanism = AuthMechanism.API_KEY
    variants: dict[str, object] = {
        ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "forced"
    }
    environ: dict[str, str] = {}

    if exclusion == "payg_workspace_key":
        whoami = WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAYG",
            organization_kind="I",
            is_vibe_api_key=False,
            api_key_scope="workspace",
        )
    elif exclusion == "payg_even_with_cli_include_payg":
        whoami = WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAYG",
            organization_kind="I",
            is_vibe_api_key=False,
            api_key_scope="workspace",
        )
        variants[ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG.value] = True
        environ[OIDC_MIGRATION_INCLUDE_PAYG_ENV_VAR] = "true"
    elif exclusion == "legacy_backend_without_scope":
        whoami = WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="INDIVIDUAL",
            organization_kind="I",
        )
    elif exclusion == "codestral_key":
        whoami = WhoAmIResult(
            plan_type=AccountPlanKind.MISTRAL_CODE,
            plan_name="E",
            organization_kind="I",
            is_vibe_api_key=False,
            api_key_scope="codestral",
        )
    elif exclusion == "malformed_is_vibe_api_key":
        whoami = WhoAmIResult.from_whoami({
            "plan_type": "CHAT",
            "plan_name": "INDIVIDUAL",
            "api_key_scope": "vibe",
            "is_vibe_api_key": "true",
        })
    elif exclusion == "private_org":
        whoami = WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="INDIVIDUAL",
            organization_kind="P",
            is_vibe_api_key=True,
        )
    elif exclusion == "custom_console":
        config = build_test_vibe_config(
            console_base_url="https://console.corp.internal"
        )
    elif exclusion == "pinned_console":
        monkeypatch.setenv("VIBE_CUSTOM_CONSOLE_URL", "https://console.corp.internal")
    elif exclusion == "non_mistral_provider":
        provider = ProviderConfig(
            name="openai",
            api_base="https://api.openai.com/v1",
            api_key_env_var="OPENAI_API_KEY",
            backend=Backend.GENERIC,
        )
    elif exclusion == "ci_env":
        environ["CI"] = "true"
    elif exclusion == "auth_mechanism_api_key_override":
        environ[AUTH_MECHANISM_ENV_VAR] = "api_key"
    elif exclusion == "memory_token_store":
        monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    elif exclusion == "already_on_oidc":
        auth_mechanism = AuthMechanism.OIDC
    elif exclusion == "persisted_oidc":
        write_persisted_auth_mechanism(AuthMechanism.OIDC)

    assert (
        await evaluate_oidc_migration_mode(
            client_entrypoint="vscode",
            config=config,
            provider=provider,
            whoami=whoami,
            auth_mechanism=auth_mechanism,
            credential_source=ProviderCredentialSourceKind.OS_KEYRING,
            growthbook_variants=variants,
            environ=environ,
        )
        is None
    )


def test_should_confirm_live_forced_migration_supports_vscode_and_excludes_desktop(
    clean_migration_env: dict[str, str],
) -> None:
    del clean_migration_env
    from vibe.setup.auth._oidc_migration import should_confirm_live_forced_migration

    vscode_forced = {ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value: "forced"}
    cli_forced = {ExperimentName.OIDC_MIGRATION_MODE.value: "forced"}
    vibe_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        is_vibe_api_key=True,
        api_key_scope="vibe",
    )
    payg_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="PAYG",
        is_vibe_api_key=False,
        api_key_scope="workspace",
    )

    assert should_confirm_live_forced_migration(
        client_entrypoint="vscode",
        variants=vscode_forced,
        whoami=vibe_whoami,
        environ={},
    )
    assert should_confirm_live_forced_migration(
        client_entrypoint="desktop",
        variants=vscode_forced,
        whoami=vibe_whoami,
        environ={VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR: "true"},
    )
    # Electron Desktop, PAYG keys, CLI-only flag, and env override do not confirm.
    assert not should_confirm_live_forced_migration(
        client_entrypoint="desktop",
        variants=vscode_forced,
        whoami=vibe_whoami,
        environ={},
    )
    assert not should_confirm_live_forced_migration(
        client_entrypoint="vscode",
        variants=vscode_forced,
        whoami=payg_whoami,
        environ={},
    )
    assert not should_confirm_live_forced_migration(
        client_entrypoint="vscode", variants=cli_forced, whoami=vibe_whoami, environ={}
    )
    assert not should_confirm_live_forced_migration(
        client_entrypoint="vscode",
        variants=vscode_forced,
        whoami=vibe_whoami,
        environ={VSCODE_OIDC_MIGRATION_MODE_ENV_VAR: "forced"},
    )
