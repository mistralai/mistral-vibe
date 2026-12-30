"""Unit coverage for the runtime snapshot's auto-approve (YOLO) policy clamp and
the session-start credential gate.
"""

from __future__ import annotations

import os
from pathlib import Path
import threading
from typing import Any, cast

import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.app_server import _runtime as runtime_module
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import (
    HarnessProcess,
    _effective_bypass_tool_permissions,
    _require_active_provider_credential,
    build_unified_runtime_snapshot,
)
from vibe.app_server.protocol import SessionOptions
from vibe.core.agents.manager import AgentManager
from vibe.core.config import MissingAPIKeyError, ModelConfig, VibeConfigSchema
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.system_prompt import ProjectContextProvider
from vibe.utils.api_keys import session_credentials
from vibe.utils.session_environment import SessionEnvironment, using_session_environment


def _snapshot(config: VibeConfigSchema, *, auto_approve: bool = False):
    orchestrator = FakeConfigOrchestrator(config)
    return build_unified_runtime_snapshot(
        cast(Any, orchestrator),
        AgentManager(cast(Any, orchestrator)),
        auto_approve=auto_approve,
    )


class TestEffectiveBypassToolPermissions:
    def test_default_allows_the_flag(self) -> None:
        config = build_test_vibe_config()
        assert _effective_bypass_tool_permissions(config, True) is True

    def test_disabled_mode_clamps_the_flag(self) -> None:
        config = build_test_vibe_config(enable_auto_approve=False)
        assert _effective_bypass_tool_permissions(config, True) is False

    def test_disabled_mode_clamps_the_config_field(self) -> None:
        config = build_test_vibe_config(
            enable_auto_approve=False, bypass_tool_permissions=True
        )
        assert _effective_bypass_tool_permissions(config, False) is False

    def test_disabled_mode_keeps_normal_prompts(self) -> None:
        config = build_test_vibe_config(enable_auto_approve=False)
        assert _effective_bypass_tool_permissions(config, False) is False


class TestRuntimeSnapshotBypass:
    def test_snapshot_reports_the_flag(self) -> None:
        snapshot = _snapshot(build_test_vibe_config(), auto_approve=True)
        assert snapshot.bypass_tool_permissions is True

    def test_snapshot_reports_the_clamp_and_explains_it(self) -> None:
        config = build_test_vibe_config(enable_auto_approve=False)
        snapshot = _snapshot(config, auto_approve=True)

        assert snapshot.bypass_tool_permissions is False
        assert any("enable_auto_approve" in issue.message for issue in snapshot.issues)
        assert not any("admin-managed" in issue.message for issue in snapshot.issues)

    def test_snapshot_without_the_flag_has_no_clamp_issue(self) -> None:
        config = build_test_vibe_config(enable_auto_approve=False)
        snapshot = _snapshot(config)

        assert snapshot.bypass_tool_permissions is False
        assert not any(
            "enable_auto_approve" in issue.message for issue in snapshot.issues
        )


class _SignIn:
    """A connection credential that knows, offline, whether a user signed in."""

    def __init__(self, *, signed_in: bool) -> None:
        self._signed_in = signed_in
        self.env_vars: list[str] = []

    def __call__(self, env_var: str) -> _SignIn:
        self.env_vars.append(env_var)
        return self

    async def resolve(self, target: Any) -> Any:
        raise AssertionError("the gate must not reach the network")

    async def reject(self, target: Any, **_: Any) -> Any:
        raise AssertionError("the gate must not reach the network")

    def has_credential(self) -> bool:
        return self._signed_in

    def cached_principal(self) -> str | None:
        return None


_OTHER_PROVIDER = {
    "name": "other",
    "api_base": "https://other.example/v1",
    "api_key_env_var": "OTHER_API_KEY",
    "api_style": "openai",
    "backend": "generic",
}


class TestRequireActiveProviderCredential:
    def test_a_signed_in_connection_needs_no_api_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        sign_in = _SignIn(signed_in=True)

        _require_active_provider_credential(build_test_vibe_config(), sign_in, None)

        assert sign_in.env_vars == ["MISTRAL_API_KEY"]

    def test_a_signed_out_connection_without_a_key_is_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

        with pytest.raises(MissingAPIKeyError) as raised:
            _require_active_provider_credential(
                build_test_vibe_config(), _SignIn(signed_in=False), None
            )

        assert raised.value.env_key == "MISTRAL_API_KEY"

    def test_a_third_party_provider_still_needs_its_own_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("OTHER_API_KEY", raising=False)
        config = build_test_vibe_config(
            providers=[_OTHER_PROVIDER],
            models=[ModelConfig(name="other-model", provider="other", alias="o")],
            active_model="o",
        )
        sign_in = _SignIn(signed_in=True)

        with pytest.raises(MissingAPIKeyError) as raised:
            _require_active_provider_credential(config, sign_in, None)

        assert raised.value.env_key == "OTHER_API_KEY"
        assert sign_in.env_vars == []

    def test_a_conflicting_run_key_is_rejected_on_an_oidc_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.core.platform_auth import ConflictingAuthMechanismError

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        sign_in = _SignIn(signed_in=True)
        run_keys = {"MISTRAL_API_KEY": "run-key"}

        with session_credentials(run_keys):
            with pytest.raises(
                ConflictingAuthMechanismError, match="MISTRAL_API_KEY"
            ) as raised:
                _require_active_provider_credential(
                    build_test_vibe_config(), sign_in, run_keys
                )

        assert "run-key" not in str(raised.value)
        assert sign_in.env_vars == ["MISTRAL_API_KEY"]

    def test_a_runs_own_key_is_checked_as_a_key_on_an_api_key_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.core.platform_auth._mistral import api_key_credentials

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        run_keys = {"MISTRAL_API_KEY": "run-key"}

        # As the multiplexed channel serves the run: its keys resolve first.
        with session_credentials(run_keys):
            _require_active_provider_credential(
                build_test_vibe_config(), api_key_credentials, run_keys
            )

    def test_an_api_key_connection_with_missing_key_never_falls_back_to_oidc(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An API-key-bound connection with no API key raises MissingAPIKeyError
        even if another CLI switched the global mechanism to OIDC with stored
        OIDC tokens.
        """
        from vibe.app_server._connection_protocol import ClientInfo
        from vibe.app_server._credential_selection import (
            AuthMechanism,
            ConnectionCredentialSelection,
        )
        from vibe.setup.auth._auth_mechanism import write_persisted_auth_mechanism
        from vibe.setup.auth._oidc_tenant import OidcTenantResolver

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        selection = ConnectionCredentialSelection(
            client=ClientInfo(name="cli", version="1", entrypoint="cli"),
            connection=None,
            tenants=OidcTenantResolver(),
            cli_mechanism=AuthMechanism.API_KEY,
        )
        # Another CLI switches global state to OIDC with stored tokens.
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        monkeypatch.setattr(
            "vibe.setup.auth._oidc_runtime.read_stored_oidc_tokens", lambda: object()
        )

        with pytest.raises(MissingAPIKeyError) as raised:
            _require_active_provider_credential(
                build_test_vibe_config(), selection, None
            )

        assert raised.value.env_key == "MISTRAL_API_KEY"

    @pytest.mark.parametrize("entrypoint", ["cli", "programmatic", "acp"])
    def test_explicit_shell_mistral_key_overrides_persisted_oidc_at_session_start(
        self, monkeypatch: pytest.MonkeyPatch, entrypoint: str
    ) -> None:
        from vibe.app_server._connection_protocol import ClientInfo
        from vibe.app_server._credential_selection import ConnectionCredentialSelection
        from vibe.setup.auth._auth_mechanism import (
            AuthMechanism,
            read_persisted_auth_mechanism,
            write_persisted_auth_mechanism,
        )
        from vibe.setup.auth._oidc_tenant import OidcTenantResolver

        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        monkeypatch.setenv("MISTRAL_API_KEY", "editor-secret-key")
        selection = ConnectionCredentialSelection(
            client=ClientInfo(name="editor", version="1", entrypoint=entrypoint),  # type: ignore[arg-type]
            connection=None,
            tenants=OidcTenantResolver(),
        )

        _require_active_provider_credential(build_test_vibe_config(), selection, None)

        assert selection.cli_mechanism is AuthMechanism.API_KEY
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC

    def test_explicit_shell_mistral_key_is_ignored_on_bound_cli_oidc_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.setup.auth._cli_oidc_platform_credentials import (
            CliOidcPlatformCredentialProvider,
        )
        from vibe.setup.auth._oidc_tenant import OidcTenantResolver

        monkeypatch.setenv("MISTRAL_API_KEY", "shell-secret-key")
        provider = CliOidcPlatformCredentialProvider(
            OidcTenantResolver(),
            stored_tokens=lambda: object(),  # type: ignore[arg-type, return-value]
        )

        _require_active_provider_credential(
            build_test_vibe_config(), lambda _env: provider, None
        )

    def test_dotenv_mistral_key_does_not_conflict_on_cli_oidc_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.conftest import forget_env_value_origin
        from vibe.core.config import EnvValueOrigin, record_env_value_origin
        from vibe.setup.auth._cli_oidc_platform_credentials import (
            CliOidcPlatformCredentialProvider,
        )
        from vibe.setup.auth._oidc_tenant import OidcTenantResolver

        monkeypatch.setenv("MISTRAL_API_KEY", "leftover-dotenv-key")
        record_env_value_origin(
            "MISTRAL_API_KEY", "leftover-dotenv-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
        )
        provider = CliOidcPlatformCredentialProvider(
            OidcTenantResolver(),
            stored_tokens=lambda: object(),  # type: ignore[arg-type, return-value]
        )

        try:
            _require_active_provider_credential(
                build_test_vibe_config(), lambda _env: provider, None
            )
        finally:
            forget_env_value_origin("MISTRAL_API_KEY")

    def test_desktop_connection_ignores_shell_mistral_api_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Desktop OIDC connections never reject ambient shell MISTRAL_API_KEY."""
        monkeypatch.setenv("MISTRAL_API_KEY", "shell-key-from-cli")
        sign_in = _SignIn(signed_in=True)

        _require_active_provider_credential(build_test_vibe_config(), sign_in, None)

    def test_keyless_self_hosted_mistral_backend_starts_without_oidc_credential(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A custom ``backend="mistral"`` provider with empty
        ``api_key_env_var`` on a non-Mistral host stays keyless at session
        start even on an OIDC connection.
        """
        from vibe.core.config import ModelConfig, ProviderConfig
        from vibe.core.types import Backend

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        sign_in = _SignIn(signed_in=False)
        config = build_test_vibe_config(
            providers=[
                ProviderConfig(
                    name="self-hosted",
                    api_base="http://127.0.0.1:8000/v1",
                    api_key_env_var="",
                    backend=Backend.MISTRAL,
                )
            ],
            models=[
                ModelConfig(name="local-model", provider="self-hosted", alias="local")
            ],
            active_model="local",
        )

        _require_active_provider_credential(config, sign_in, None)

    @staticmethod
    def _programmatic_selection() -> Any:
        from vibe.app_server._connection_protocol import ClientInfo
        from vibe.app_server._credential_selection import ConnectionCredentialSelection
        from vibe.setup.auth._oidc_tenant import OidcTenantResolver

        return ConnectionCredentialSelection(
            client=ClientInfo(
                name="vibe_programmatic", version="1", entrypoint="programmatic"
            ),
            connection=None,
            tenants=OidcTenantResolver(),
        )

    def test_headless_expired_oidc_points_to_vibe_setup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``vibe -p`` (programmatic entrypoint) with persisted OIDC and
        cleared/missing stored tokens points to ``vibe --setup`` and mentions
        ``MISTRAL_API_KEY`` for non-interactive use.
        """
        from vibe.setup.auth._auth_mechanism import (
            AuthMechanism,
            write_persisted_auth_mechanism,
        )

        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.setattr(
            "vibe.setup.auth._oidc_runtime.read_stored_oidc_tokens", lambda: None
        )

        with pytest.raises(MissingAPIKeyError) as raised:
            _require_active_provider_credential(
                build_test_vibe_config(), self._programmatic_selection(), None
            )

        assert raised.value.oidc_expired is True
        assert raised.value.oidc_unreadable is None
        assert raised.value.env_key == "MISTRAL_API_KEY"
        assert raised.value.provider_name == "mistral"
        assert str(raised.value) == (
            "Your Mistral sign-in has expired. "
            "Run `vibe --setup` to sign in again, then retry "
            "(or export MISTRAL_API_KEY in the environment for unattended runs)."
        )

    def test_headless_unreadable_oidc_store_does_not_report_expired(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unreadable OIDC credential store (locked Secret Service, denied
        keychain) must not falsely claim the sign-in expired or send the user
        to ``vibe --setup``; it reports the store error and points to unlocking
        the keyring or exporting ``MISTRAL_API_KEY`` in the environment.
        """
        from vibe.setup.auth._auth_mechanism import (
            AuthMechanism,
            write_persisted_auth_mechanism,
        )
        from vibe.setup.auth._oidc_credentials import OidcStorageError

        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        calls = 0

        def _unreadable() -> Any:
            nonlocal calls
            calls += 1
            raise OidcStorageError("Secret Service is locked")

        monkeypatch.setattr(
            "vibe.setup.auth._oidc_runtime.read_stored_oidc_tokens", _unreadable
        )

        with pytest.raises(MissingAPIKeyError) as raised:
            _require_active_provider_credential(
                build_test_vibe_config(), self._programmatic_selection(), None
            )

        assert calls == 1
        assert raised.value.oidc_expired is False
        assert raised.value.oidc_unreadable == "Secret Service is locked"
        assert raised.value.oidc_config_error is None
        assert raised.value.env_key == "MISTRAL_API_KEY"
        assert raised.value.provider_name == "mistral"
        assert str(raised.value) == (
            "Can't read your Mistral sign-in from the credential store "
            "(Secret Service is locked). Unlock the system keyring or approve "
            "its prompt, or export MISTRAL_API_KEY in the environment for "
            "unattended runs."
        )

    def test_headless_invalid_oidc_config_surfaces_config_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A real ``OidcError`` from invalid OIDC env config surfaces the
        config error (not keyring advice) on the default and supported regional
        Mistral hosts, while keeping the legacy missing-key message on
        unsupported regional/custom hosts.
        """
        from vibe.core.config import ProviderConfig
        from vibe.core.types import Backend
        from vibe.setup.auth._auth_mechanism import (
            AuthMechanism,
            write_persisted_auth_mechanism,
        )

        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
        monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

        with pytest.raises(MissingAPIKeyError) as raised:
            _require_active_provider_credential(
                build_test_vibe_config(), self._programmatic_selection(), None
            )

        assert raised.value.oidc_expired is False
        assert raised.value.oidc_unreadable is None
        assert raised.value.oidc_config_error is not None
        assert "Invalid Mistral OIDC configuration (" in str(raised.value)
        assert "Fix your VIBE_CLI_OIDC_* environment variables" in str(raised.value)
        assert "export MISTRAL_API_KEY in the environment" in str(raised.value)
        assert "keyring" not in str(raised.value).lower()

        # Supported regional hosts (EU, US) also surface the OIDC config error.
        for supported_regional in (
            "https://api.eu.mistral.ai/v1",
            "https://api.us.mistral.ai/v1",
        ):
            supported_config = build_test_vibe_config(
                providers=[
                    ProviderConfig(
                        name="mistral",
                        api_base=supported_regional,
                        api_key_env_var="MISTRAL_API_KEY",
                        backend=Backend.MISTRAL,
                    )
                ],
                models=[
                    ModelConfig(name="mistral-large", provider="mistral", alias="large")
                ],
                active_model="large",
            )
            with pytest.raises(MissingAPIKeyError) as supported_err:
                _require_active_provider_credential(
                    supported_config, self._programmatic_selection(), None
                )
            assert supported_err.value.oidc_expired is False
            assert supported_err.value.oidc_unreadable is None
            assert supported_err.value.oidc_config_error is not None

        # Unsupported regional/custom hosts keep the legacy API-key message
        # even when OIDC env config is invalid.
        regional_config = build_test_vibe_config(
            providers=[
                ProviderConfig(
                    name="mistral",
                    api_base="https://api.ap.mistral.ai/v1",
                    api_key_env_var="MISTRAL_API_KEY",
                    backend=Backend.MISTRAL,
                )
            ],
            models=[
                ModelConfig(name="mistral-large", provider="mistral", alias="large")
            ],
            active_model="large",
        )
        with pytest.raises(MissingAPIKeyError) as regional:
            _require_active_provider_credential(
                regional_config, self._programmatic_selection(), None
            )
        assert regional.value.oidc_expired is False
        assert regional.value.oidc_unreadable is None
        assert regional.value.oidc_config_error is None
        assert (
            str(regional.value)
            == "Missing MISTRAL_API_KEY environment variable for mistral provider"
        )

    def test_bound_cli_oidc_connection_with_shell_key_still_reports_oidc_expired(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A connection explicitly bound to CLI OIDC ignores ambient shell
        ``MISTRAL_API_KEY``, so when its OIDC tokens are cleared it still points
        to ``vibe --setup`` rather than falsely claiming ``MISTRAL_API_KEY`` is
        missing.
        """
        from vibe.setup.auth._auth_mechanism import (
            AuthMechanism,
            write_persisted_auth_mechanism,
        )
        from vibe.setup.auth._cli_oidc_platform_credentials import (
            CliOidcPlatformCredentialProvider,
        )
        from vibe.setup.auth._oidc_tenant import OidcTenantResolver

        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        monkeypatch.setenv("MISTRAL_API_KEY", "shell-secret-key")
        provider = CliOidcPlatformCredentialProvider(
            OidcTenantResolver(), stored_tokens=lambda: None
        )

        with pytest.raises(MissingAPIKeyError) as raised:
            _require_active_provider_credential(
                build_test_vibe_config(), lambda _env: provider, None
            )

        assert raised.value.oidc_expired is True
        assert str(raised.value) == (
            "Your Mistral sign-in has expired. "
            "Run `vibe --setup` to sign in again, then retry "
            "(or export MISTRAL_API_KEY in the environment for unattended runs)."
        )

    def test_headless_unpersisted_and_api_key_setups_keep_legacy_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fresh/CI installs without ``auth_mechanism.json`` and persisted
        ``api_key`` installs keep the legacy missing-API-key wording on
        ``vibe -p`` even when ``VIBE_CLI_OIDC_ENABLED=1``.
        """
        from vibe.setup.auth._auth_mechanism import (
            AuthMechanism,
            write_persisted_auth_mechanism,
        )

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.setattr(
            "vibe.setup.auth._oidc_runtime.read_stored_oidc_tokens", lambda: None
        )

        with pytest.raises(MissingAPIKeyError) as unpersisted:
            _require_active_provider_credential(
                build_test_vibe_config(), self._programmatic_selection(), None
            )
        assert unpersisted.value.oidc_expired is False
        assert (
            str(unpersisted.value)
            == "Missing MISTRAL_API_KEY environment variable for mistral provider"
        )

        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        with pytest.raises(MissingAPIKeyError) as api_key_err:
            _require_active_provider_credential(
                build_test_vibe_config(), self._programmatic_selection(), None
            )
        assert api_key_err.value.oidc_expired is False
        assert (
            str(api_key_err.value)
            == "Missing MISTRAL_API_KEY environment variable for mistral provider"
        )

    @pytest.mark.parametrize(
        "api_base", ["https://api.eu.mistral.ai/v1", "https://api.us.mistral.ai/v1"]
    )
    def test_headless_supported_regional_host_reports_oidc_expired(
        self, monkeypatch: pytest.MonkeyPatch, api_base: str
    ) -> None:
        from vibe.core.config import ProviderConfig
        from vibe.core.types import Backend
        from vibe.setup.auth._auth_mechanism import (
            AuthMechanism,
            write_persisted_auth_mechanism,
        )

        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.setattr(
            "vibe.setup.auth._oidc_runtime.read_stored_oidc_tokens", lambda: None
        )
        config = build_test_vibe_config(
            providers=[
                ProviderConfig(
                    name="mistral",
                    api_base=api_base,
                    api_key_env_var="MISTRAL_API_KEY",
                    backend=Backend.MISTRAL,
                )
            ],
            models=[
                ModelConfig(name="mistral-large", provider="mistral", alias="large")
            ],
            active_model="large",
        )

        with pytest.raises(MissingAPIKeyError) as raised:
            _require_active_provider_credential(
                config, self._programmatic_selection(), None
            )

        assert raised.value.oidc_expired is True

    @pytest.mark.parametrize(
        "api_base", ["https://api.ap.mistral.ai/v1", "https://api.acme.internal/v1"]
    )
    def test_headless_unsupported_regional_or_custom_host_keeps_legacy_message(
        self, monkeypatch: pytest.MonkeyPatch, api_base: str
    ) -> None:
        from vibe.core.config import ProviderConfig
        from vibe.core.types import Backend
        from vibe.setup.auth._auth_mechanism import (
            AuthMechanism,
            write_persisted_auth_mechanism,
        )

        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.setattr(
            "vibe.setup.auth._oidc_runtime.read_stored_oidc_tokens", lambda: None
        )
        config = build_test_vibe_config(
            providers=[
                ProviderConfig(
                    name="mistral",
                    api_base=api_base,
                    api_key_env_var="MISTRAL_API_KEY",
                    backend=Backend.MISTRAL,
                )
            ],
            models=[
                ModelConfig(name="mistral-large", provider="mistral", alias="large")
            ],
            active_model="large",
        )

        with pytest.raises(MissingAPIKeyError) as raised:
            _require_active_provider_credential(
                config, self._programmatic_selection(), None
            )

        assert raised.value.oidc_expired is False
        assert (
            str(raised.value)
            == "Missing MISTRAL_API_KEY environment variable for mistral provider"
        )

    def test_headless_oidc_disabled_and_non_cli_connection_keep_legacy_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.setup.auth._auth_mechanism import (
            AuthMechanism,
            write_persisted_auth_mechanism,
        )

        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.setattr(
            "vibe.setup.auth._oidc_runtime.read_stored_oidc_tokens", lambda: None
        )

        # Non-CLI sign-in never gets CLI `vibe --setup` wording even with OIDC enabled.
        with pytest.raises(MissingAPIKeyError) as non_cli_err:
            _require_active_provider_credential(
                build_test_vibe_config(), _SignIn(signed_in=False), None
            )
        assert non_cli_err.value.oidc_expired is False
        assert (
            str(non_cli_err.value)
            == "Missing MISTRAL_API_KEY environment variable for mistral provider"
        )

        # Unregistered custom issuer keeps legacy message for programmatic CLI too.
        monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
        monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
        with pytest.raises(MissingAPIKeyError) as disabled_err:
            _require_active_provider_credential(
                build_test_vibe_config(), self._programmatic_selection(), None
            )
        assert disabled_err.value.oidc_expired is False
        assert (
            str(disabled_err.value)
            == "Missing MISTRAL_API_KEY environment variable for mistral provider"
        )


@pytest.mark.asyncio
async def test_opening_a_session_rebuilds_its_config_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    rebuilt_on: list[int] = []
    rebuild = ConfigOrchestrator.rebuild

    def recording_rebuild(self: ConfigOrchestrator[Any]) -> None:
        rebuilt_on.append(threading.get_ident())
        rebuild(self)

    monkeypatch.setattr(ConfigOrchestrator, "rebuild", recording_rebuild)
    process = HarnessProcess(services=process_services)
    try:
        await process.build_unified_session_context(SessionOptions(cwd=str(tmp_path)))
    finally:
        await process.close()

    assert rebuilt_on
    assert threading.get_ident() not in rebuilt_on


@pytest.mark.asyncio
async def test_opening_a_session_reads_git_and_skills_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    ran_on: dict[str, list[int]] = {"git status": [], "skill discovery": []}
    get_git_status = ProjectContextProvider.get_git_status
    discover_session_skills = runtime_module.discover_session_skills

    def recording_get_git_status(self: ProjectContextProvider) -> str:
        ran_on["git status"].append(threading.get_ident())
        return get_git_status(self)

    def recording_discover_session_skills(*args: Any, **kwargs: Any) -> Any:
        ran_on["skill discovery"].append(threading.get_ident())
        return discover_session_skills(*args, **kwargs)

    monkeypatch.setattr(
        ProjectContextProvider, "get_git_status", recording_get_git_status
    )
    monkeypatch.setattr(
        runtime_module, "discover_session_skills", recording_discover_session_skills
    )
    process = HarnessProcess(services=process_services)
    try:
        await process.build_unified_session_context(SessionOptions(cwd=str(tmp_path)))
    finally:
        await process.close()

    assert all(ran_on.values()), ran_on
    on_loop = [
        call for call, threads in ran_on.items() if threading.get_ident() in threads
    ]
    assert on_loop == []


@pytest.mark.asyncio
async def test_a_session_reads_its_project_context_with_its_client_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    # The git status runs on threads without the session: the runtime hands
    # it the client's environment rather than let it fall back to the process's.
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    environments: list[SessionEnvironment | None] = []
    init = ProjectContextProvider.__init__

    def recording_init(self: ProjectContextProvider, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        environments.append(kwargs.get("environment"))

    monkeypatch.setattr(ProjectContextProvider, "__init__", recording_init)
    client = SessionEnvironment.from_client(
        {**os.environ, "CLIENT_MARK": "terminal-b"}, tmp_path
    )
    process = HarnessProcess(services=process_services)
    try:
        with using_session_environment(client):
            await process.build_unified_session_context(
                SessionOptions(cwd=str(tmp_path))
            )
    finally:
        await process.close()

    assert environments
    assert all(environment is client for environment in environments)
