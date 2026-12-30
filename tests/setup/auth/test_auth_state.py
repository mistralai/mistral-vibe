from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import threading

import keyring
import pytest

from vibe.core.config import DEFAULT_MISTRAL_API_ENV_KEY, ProviderConfig
from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.core.types import Backend
from vibe.setup.auth import AuthState, AuthStateKind, assess_auth_state
from vibe.setup.auth.auth_state import supports_cli_oidc_provider
from vibe.utils.api_keys import hold_process_api_key, release_process_api_key


@pytest.fixture(autouse=True)
def disable_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)


def _mistral_provider(
    *, api_key_env_var: str = DEFAULT_MISTRAL_API_ENV_KEY
) -> ProviderConfig:
    return ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var=api_key_env_var,
        browser_auth_base_url="https://console.mistral.ai",
        browser_auth_api_base_url="https://console.mistral.ai/api",
        backend=Backend.MISTRAL,
    )


def _generic_provider(
    *, name: str = "custom", api_key_env_var: str = "CUSTOM_API_KEY"
) -> ProviderConfig:
    return ProviderConfig(
        name=name,
        api_base="https://custom.example/v1",
        api_key_env_var=api_key_env_var,
        backend=Backend.GENERIC,
    )


def _write_env_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_assess_signed_out_when_provider_requires_key_without_any_source(
    tmp_path: Path,
) -> None:
    state = assess_auth_state(_mistral_provider(), environ={})

    assert state == AuthState(
        kind=AuthStateKind.SIGNED_OUT,
        can_use_active_provider=False,
        sign_out_available=False,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


def test_assess_auth_not_required_when_provider_has_no_api_key_env_var(
    tmp_path: Path,
) -> None:
    state = assess_auth_state(
        _generic_provider(name="llamacpp", api_key_env_var=""), environ={}
    )

    assert state == AuthState(
        kind=AuthStateKind.AUTH_NOT_REQUIRED,
        can_use_active_provider=True,
        sign_out_available=False,
        env_key=None,
    )


def test_assess_vibe_home_env_file_when_default_key_is_in_dotenv(
    tmp_path: Path,
) -> None:
    env_path = GLOBAL_ENV_FILE.path
    _write_env_file(env_path, f"{DEFAULT_MISTRAL_API_ENV_KEY}=file-key\n")

    state = assess_auth_state(_mistral_provider(), environ={})

    assert state == AuthState(
        kind=AuthStateKind.VIBE_HOME_ENV_FILE,
        can_use_active_provider=True,
        sign_out_available=True,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


def test_assess_process_env_when_default_key_is_only_in_process_env(
    tmp_path: Path,
) -> None:
    state = assess_auth_state(
        _mistral_provider(), environ={DEFAULT_MISTRAL_API_ENV_KEY: "process-key"}
    )

    assert state == AuthState(
        kind=AuthStateKind.PROCESS_ENV,
        can_use_active_provider=True,
        sign_out_available=False,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


def test_assess_process_env_when_process_env_and_dotenv_both_exist(
    tmp_path: Path,
) -> None:
    env_path = GLOBAL_ENV_FILE.path
    _write_env_file(env_path, f"{DEFAULT_MISTRAL_API_ENV_KEY}=file-key\n")

    state = assess_auth_state(
        _mistral_provider(),
        environ={DEFAULT_MISTRAL_API_ENV_KEY: "file-key"},
        process_env_had_value_before_dotenv_load=True,
    )

    assert state == AuthState(
        kind=AuthStateKind.PROCESS_ENV,
        can_use_active_provider=True,
        sign_out_available=False,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


def test_assess_vibe_home_env_file_when_dotenv_did_not_override_process_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The value ``.env`` loaded into the environment at start is the file's,
    not the process's: the file answers for it.
    """
    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin

    _write_env_file(GLOBAL_ENV_FILE.path, f"{DEFAULT_MISTRAL_API_ENV_KEY}=file-key\n")
    monkeypatch.setenv(DEFAULT_MISTRAL_API_ENV_KEY, "file-key")
    record_env_value_origin(
        DEFAULT_MISTRAL_API_ENV_KEY, "file-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
    )
    try:
        state = assess_auth_state(
            _mistral_provider(), process_env_had_value_before_dotenv_load=False
        )
    finally:
        forget_env_value_origin(DEFAULT_MISTRAL_API_ENV_KEY)

    assert state == AuthState(
        kind=AuthStateKind.VIBE_HOME_ENV_FILE,
        can_use_active_provider=True,
        sign_out_available=True,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


def test_assess_vibe_home_env_file_is_sign_out_eligible_even_without_browser_sign_in(
    tmp_path: Path,
) -> None:
    env_path = GLOBAL_ENV_FILE.path
    _write_env_file(env_path, f"{DEFAULT_MISTRAL_API_ENV_KEY}=file-key\n")
    provider = ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
        backend=Backend.GENERIC,
    )
    assert not provider.supports_browser_sign_in

    state = assess_auth_state(provider, environ={})

    assert state == AuthState(
        kind=AuthStateKind.VIBE_HOME_ENV_FILE,
        can_use_active_provider=True,
        sign_out_available=True,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


def test_assess_unsupported_provider_when_custom_env_key_is_set_in_dotenv(
    tmp_path: Path,
) -> None:
    env_path = GLOBAL_ENV_FILE.path
    _write_env_file(env_path, "CUSTOM_API_KEY=file-key\n")

    state = assess_auth_state(
        _mistral_provider(api_key_env_var="CUSTOM_API_KEY"), environ={}
    )

    assert state == AuthState(
        kind=AuthStateKind.UNSUPPORTED_PROVIDER,
        can_use_active_provider=True,
        sign_out_available=False,
        env_key="CUSTOM_API_KEY",
    )


def test_assess_unsupported_provider_when_custom_provider_uses_process_env(
    tmp_path: Path,
) -> None:
    state = assess_auth_state(
        _generic_provider(), environ={"CUSTOM_API_KEY": "process-key"}
    )

    assert state == AuthState(
        kind=AuthStateKind.UNSUPPORTED_PROVIDER,
        can_use_active_provider=True,
        sign_out_available=False,
        env_key="CUSTOM_API_KEY",
    )


def test_assess_empty_dotenv_value_as_signed_out(tmp_path: Path) -> None:
    env_path = GLOBAL_ENV_FILE.path
    _write_env_file(env_path, f"{DEFAULT_MISTRAL_API_ENV_KEY}=\n")

    state = assess_auth_state(_mistral_provider(), environ={})

    assert state == AuthState(
        kind=AuthStateKind.SIGNED_OUT,
        can_use_active_provider=False,
        sign_out_available=False,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
def test_assess_never_opens_a_fifo_dotenv_loaded_at_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A FIFO ``$VIBE_HOME/.env`` (a 1Password environment file) is not
    opened again, which would block: the value loaded from it at start
    answers.
    """
    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin

    env_file = GLOBAL_ENV_FILE.path
    os.mkfifo(env_file)
    monkeypatch.setenv(DEFAULT_MISTRAL_API_ENV_KEY, "fifo-key")
    record_env_value_origin(
        DEFAULT_MISTRAL_API_ENV_KEY, "fifo-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
    )
    states: list[AuthState] = []
    check = threading.Thread(
        target=lambda: states.append(assess_auth_state(_mistral_provider())),
        daemon=True,
    )
    try:
        check.start()
        check.join(timeout=5)
        blocked = check.is_alive()
    finally:
        forget_env_value_origin(DEFAULT_MISTRAL_API_ENV_KEY)
        if check.is_alive():
            with env_file.open("w"):
                pass
            check.join(timeout=5)

    assert not blocked
    assert [state.kind for state in states] == [AuthStateKind.VIBE_HOME_ENV_FILE]


def test_assess_os_keyring_when_default_key_is_in_keyring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: "keyring-key"
    )

    state = assess_auth_state(_mistral_provider(), environ={})

    assert state == AuthState(
        kind=AuthStateKind.OS_KEYRING,
        can_use_active_provider=True,
        sign_out_available=True,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


def test_assess_os_keyring_reuses_cached_keyring_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str]] = []

    def _get_password(service: str, username: str) -> str:
        calls.append((service, username))
        return "keyring-key"

    monkeypatch.setattr(keyring, "get_password", _get_password)
    provider = _mistral_provider()

    assert assess_auth_state(provider, environ={}).kind == AuthStateKind.OS_KEYRING
    assert assess_auth_state(provider, environ={}).kind == AuthStateKind.OS_KEYRING
    assert calls == [("ai.mistral.vibe", DEFAULT_MISTRAL_API_ENV_KEY)]


def test_assess_vibe_home_env_file_when_dotenv_and_keyring_both_have_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # resolve_api_key reads the .env-injected os.environ value before the keyring,
    # so an overlap must be reported as the .env file, not OS keyring.
    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: "keyring-key"
    )
    env_path = GLOBAL_ENV_FILE.path
    _write_env_file(env_path, f"{DEFAULT_MISTRAL_API_ENV_KEY}=file-key\n")

    state = assess_auth_state(_mistral_provider(), environ={})

    assert state == AuthState(
        kind=AuthStateKind.VIBE_HOME_ENV_FILE,
        can_use_active_provider=True,
        sign_out_available=True,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


def test_assess_unsupported_provider_when_custom_key_is_in_keyring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: "keyring-key"
    )

    state = assess_auth_state(_generic_provider(), environ={})

    assert state == AuthState(
        kind=AuthStateKind.UNSUPPORTED_PROVIDER,
        can_use_active_provider=True,
        sign_out_available=False,
        env_key="CUSTOM_API_KEY",
    )


def test_assess_oidc_session_true_recognized_as_cli_oidc(tmp_path: Path) -> None:
    state = assess_auth_state(_mistral_provider(), environ={}, oidc_session=True)

    assert state == AuthState(
        kind=AuthStateKind.CLI_OIDC,
        can_use_active_provider=True,
        sign_out_available=True,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


def test_assess_oidc_session_false_signed_out_ignores_stale_dotenv_key(
    tmp_path: Path,
) -> None:
    env_path = GLOBAL_ENV_FILE.path
    _write_env_file(env_path, f"{DEFAULT_MISTRAL_API_ENV_KEY}=stale-file-key\n")

    state = assess_auth_state(_mistral_provider(), environ={}, oidc_session=False)

    assert state == AuthState(
        kind=AuthStateKind.SIGNED_OUT,
        can_use_active_provider=False,
        sign_out_available=False,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


def test_assess_auth_not_required_takes_precedence_over_oidc_session(
    tmp_path: Path,
) -> None:
    state = assess_auth_state(
        _generic_provider(name="llamacpp", api_key_env_var=""),
        environ={},
        oidc_session=False,
    )

    assert state == AuthState(
        kind=AuthStateKind.AUTH_NOT_REQUIRED,
        can_use_active_provider=True,
        sign_out_available=False,
        env_key=None,
    )


def test_supports_cli_oidc_provider_only_for_default_mistral_platform() -> None:
    assert supports_cli_oidc_provider(_mistral_provider())
    assert not supports_cli_oidc_provider(_generic_provider())
    assert not supports_cli_oidc_provider(
        _mistral_provider(api_key_env_var="CUSTOM_API_KEY")
    )
    assert not supports_cli_oidc_provider(
        ProviderConfig(
            name="mistral",
            api_base="https://api.acme.internal/v1",
            api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
            browser_auth_base_url="https://console.acme.internal",
            browser_auth_api_base_url="https://console.acme.internal/api",
            backend=Backend.MISTRAL,
        )
    )
    assert not supports_cli_oidc_provider(
        ProviderConfig(
            name="mistral",
            api_base="https://api.mistral.ai/v1",
            api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
            browser_auth_base_url="https://console.mistral.ai",
            browser_auth_api_base_url="https://console.mistral.ai/api",
            browser_auth_allow_origin_rewrite=True,
            backend=Backend.MISTRAL,
        )
    )
    assert not supports_cli_oidc_provider(
        ProviderConfig(
            name="mistral",
            api_base="https://api.acme.internal:badport/v1",
            api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
            browser_auth_base_url="https://console.mistral.ai",
            browser_auth_api_base_url="https://console.mistral.ai/api",
            backend=Backend.MISTRAL,
        )
    )
    assert not supports_cli_oidc_provider(
        ProviderConfig(
            name="mistral",
            api_base="https://[::1/v1",
            api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
            browser_auth_base_url="https://console.mistral.ai",
            browser_auth_api_base_url="https://console.mistral.ai/api",
            backend=Backend.MISTRAL,
        )
    )


@pytest.mark.parametrize(
    "api_base", ["https://api.eu.mistral.ai/v1", "https://api.us.mistral.ai/v1"]
)
def test_supports_cli_oidc_provider_allows_regional_mistral_hosts(
    monkeypatch: pytest.MonkeyPatch, api_base: str
) -> None:
    regional_provider = ProviderConfig(
        name="mistral",
        api_base=api_base,
        api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
        browser_auth_base_url="https://console.mistral.ai",
        browser_auth_api_base_url="https://console.mistral.ai/api",
        backend=Backend.MISTRAL,
    )
    assert supports_cli_oidc_provider(regional_provider)

    # An explicit custom audience override must not silently inherit prod regional hosts.
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.custom.example")
    assert not supports_cli_oidc_provider(regional_provider)


@pytest.mark.parametrize(
    "api_base",
    [
        "https://api.ap.mistral.ai/v1",
        "https://api.acme.mistral.ai/v1",
        "https://api.custom.example/v1",
    ],
)
def test_supports_cli_oidc_provider_rejects_unsupported_regional_and_tenant_hosts(
    api_base: str,
) -> None:
    """Unsupported regional and private-cloud Mistral hosts are not accepted by
    OIDC ``destination_allowed()``, so ``supports_cli_oidc_provider`` must
    return ``False`` and keep API-key setup unlocked for them.
    """
    assert not supports_cli_oidc_provider(
        ProviderConfig(
            name="mistral",
            api_base=api_base,
            api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
            browser_auth_base_url="https://console.mistral.ai",
            browser_auth_api_base_url="https://console.mistral.ai/api",
            backend=Backend.MISTRAL,
        )
    )


def test_supports_cli_oidc_provider_matches_configured_audience_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acme_provider = ProviderConfig(
        name="mistral",
        api_base="https://api.acme.example/v1",
        api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
        browser_auth_base_url="https://console.mistral.ai",
        browser_auth_api_base_url="https://console.mistral.ai/api",
        backend=Backend.MISTRAL,
    )
    acme_eu_provider = acme_provider.model_copy(
        update={"api_base": "https://api.eu.acme.example/v1"}
    )
    acme_us_provider = acme_provider.model_copy(
        update={"api_base": "https://api.us.acme.example/v1"}
    )
    prod_eu_provider = _mistral_provider().model_copy(
        update={"api_base": "https://api.eu.mistral.ai/v1"}
    )
    prod_us_provider = _mistral_provider().model_copy(
        update={"api_base": "https://api.us.mistral.ai/v1"}
    )
    # Under the default prod issuer, other hosts are not allowed.
    assert not supports_cli_oidc_provider(acme_provider)
    assert not supports_cli_oidc_provider(acme_eu_provider)
    assert not supports_cli_oidc_provider(acme_us_provider)

    # Under a configured issuer, its audience and configured regional origin
    # match, while other regional and prod hosts do not.
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://auth.acme.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "acme-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.acme.example")
    monkeypatch.setenv(
        "VIBE_CLI_OIDC_REGIONAL_API_ORIGINS", "https://api.eu.acme.example"
    )
    assert supports_cli_oidc_provider(acme_provider)
    assert supports_cli_oidc_provider(acme_eu_provider)
    assert not supports_cli_oidc_provider(acme_us_provider)
    assert not supports_cli_oidc_provider(_mistral_provider())
    assert not supports_cli_oidc_provider(prod_eu_provider)
    assert not supports_cli_oidc_provider(prod_us_provider)
    monkeypatch.delenv("VIBE_CLI_OIDC_AUDIENCE")
    monkeypatch.delenv("VIBE_CLI_OIDC_REGIONAL_API_ORIGINS")

    # Invalid OIDC config fails closed rather than raising.
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    assert not supports_cli_oidc_provider(_mistral_provider())

    # Malformed OIDC env URL fails closed rather than raising ValueError.
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://[::1")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "custom-client")
    assert not supports_cli_oidc_provider(_mistral_provider())


@pytest.fixture
def held_default_key() -> Iterator[None]:
    hold_process_api_key(DEFAULT_MISTRAL_API_ENV_KEY, "held-key")
    try:
        yield
    finally:
        release_process_api_key(DEFAULT_MISTRAL_API_ENV_KEY)


@pytest.mark.usefixtures("held_default_key")
def test_assess_held_key_wins_over_an_older_dotenv_copy(tmp_path: Path) -> None:
    env_path = GLOBAL_ENV_FILE.path
    _write_env_file(env_path, f"{DEFAULT_MISTRAL_API_ENV_KEY}=stale-file-key\n")

    state = assess_auth_state(_mistral_provider(), environ={})

    assert state == AuthState(
        kind=AuthStateKind.PROCESS_ENV,
        can_use_active_provider=True,
        sign_out_available=True,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


@pytest.mark.usefixtures("held_default_key")
def test_assess_held_key_wins_over_an_older_keyring_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: "old-keyring-key"
    )

    state = assess_auth_state(_mistral_provider(), environ={})

    assert state == AuthState(
        kind=AuthStateKind.PROCESS_ENV,
        can_use_active_provider=True,
        sign_out_available=True,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


@pytest.mark.usefixtures("held_default_key")
def test_assess_parent_export_still_beats_a_held_key(tmp_path: Path) -> None:
    state = assess_auth_state(
        _mistral_provider(), environ={DEFAULT_MISTRAL_API_ENV_KEY: "exported-key"}
    )

    assert state == AuthState(
        kind=AuthStateKind.PROCESS_ENV,
        can_use_active_provider=True,
        sign_out_available=False,
        env_key=DEFAULT_MISTRAL_API_ENV_KEY,
    )


def test_is_persisted_cli_oidc_provider_enforces_mechanism_flag_and_provider_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth.auth_state import is_persisted_cli_oidc_provider

    # Unpersisted -> False.
    assert not is_persisted_cli_oidc_provider(_mistral_provider())

    # Persisted api_key -> False.
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    assert not is_persisted_cli_oidc_provider(_mistral_provider())

    # Persisted oidc -> True for default and supported regional Mistral
    # platform providers without credential_command or custom console/host.
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    assert is_persisted_cli_oidc_provider(_mistral_provider())
    assert is_persisted_cli_oidc_provider(
        ProviderConfig(
            name="mistral",
            api_base="https://api.eu.mistral.ai/v1",
            api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
            backend=Backend.MISTRAL,
        )
    )
    assert is_persisted_cli_oidc_provider(
        ProviderConfig(
            name="mistral",
            api_base="https://api.us.mistral.ai/v1",
            api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
            backend=Backend.MISTRAL,
        )
    )
    assert not is_persisted_cli_oidc_provider(
        ProviderConfig(
            name="mistral",
            api_base="https://api.mistral.ai/v1",
            api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
            backend=Backend.MISTRAL,
            credential_command=["print-token"],
        )
    )
    assert not is_persisted_cli_oidc_provider(
        ProviderConfig(
            name="mistral",
            api_base="https://api.ap.mistral.ai/v1",
            api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
            backend=Backend.MISTRAL,
        )
    )
    assert not is_persisted_cli_oidc_provider(
        ProviderConfig(
            name="mistral",
            api_base="https://api.mistral.ai/v1",
            api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
            browser_auth_base_url="https://console.onprem.example",
            backend=Backend.MISTRAL,
        )
    )
    assert not is_persisted_cli_oidc_provider(_generic_provider())

    # Unregistered custom issuer -> False even with persisted oidc.
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    assert not is_persisted_cli_oidc_provider(_mistral_provider())


def test_supports_cli_oidc_provider_rejects_credential_command() -> None:
    from vibe.setup.auth.auth_state import supports_cli_oidc_provider

    provider = ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
        backend=Backend.MISTRAL,
        credential_command=["print-token"],
    )
    assert supports_cli_oidc_provider(provider) is False


def test_assess_auth_state_skips_api_key_lookup_for_credential_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail_keyring(_env_key: str) -> str | None:
        raise AssertionError("keyring should not be consulted for credential_command")

    monkeypatch.setattr(
        "vibe.setup.auth.auth_state.get_api_key_from_keyring", _fail_keyring
    )
    provider = ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
        backend=Backend.MISTRAL,
        credential_command=["print-token"],
    )

    state = assess_auth_state(
        provider, environ={DEFAULT_MISTRAL_API_ENV_KEY: "sk-leftover"}
    )

    assert state == AuthState(
        kind=AuthStateKind.AUTH_NOT_REQUIRED,
        can_use_active_provider=True,
        sign_out_available=False,
        env_key=None,
    )
