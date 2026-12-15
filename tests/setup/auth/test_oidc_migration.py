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
    evaluate_oidc_migration_eligibility,
    is_ci_env,
    oidc_migration_include_payg_enabled,
    oidc_migration_rollout_enabled,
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv(OIDC_MIGRATION_ENV_VAR, "true")
    monkeypatch.delenv(OIDC_MIGRATION_INCLUDE_PAYG_ENV_VAR, raising=False)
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
async def test_excludes_when_oidc_disabled(
    clean_migration_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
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
    (
        "raw_scope",
        "plan_type",
        "include_payg",
        "expected_source",
        "expected_scope",
        "expected_eligible",
    ),
    [
        ("vibe", "CHAT", False, "scope", "vibe", True),
        ("workspace", "API", True, "scope", "workspace", True),
        ("codestral", "CHAT", True, "scope", "codestral", False),
        (123, "CHAT", True, "scope", UNKNOWN_API_KEY_SCOPE, False),
        (None, "CHAT", False, "plan_type_fallback", "None", True),
        (None, "API", False, "plan_type_fallback", "None", False),
    ],
)
async def test_api_key_eligibility_logs_decision_branch_without_leaking_secrets(
    clean_migration_env: dict[str, str],
    caplog: pytest.LogCaptureFixture,
    raw_scope: object,
    plan_type: str,
    include_payg: bool,
    expected_source: str,
    expected_scope: str,
    expected_eligible: bool,
) -> None:
    secret_key = "sk-vibe-super-secret-key-do-not-log-123456"
    env = {**clean_migration_env, "MISTRAL_API_KEY": secret_key}
    whoami = WhoAmIResult.from_whoami({
        "plan_type": plan_type,
        "plan_name": "INDIVIDUAL" if plan_type == "CHAT" else "PAY_AS_YOU_GO",
        "organization_kind": "I",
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
