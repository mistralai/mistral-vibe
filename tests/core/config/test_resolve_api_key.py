from __future__ import annotations

import keyring
from keyring.errors import KeyringError
import pytest

from tests.conftest import ConfigBuilder, build_test_vibe_config
from vibe.core.config import MissingAPIKeyError, ModelConfig, ProviderConfig
from vibe.core.types import Backend
from vibe.utils.api_keys import (
    ApiKeySource,
    api_key_sources,
    hold_process_api_key,
    release_process_api_key,
    resolve_api_key,
)
import vibe.utils.keyring as keyring_utils
from vibe.utils.keyring import clear_api_key_keyring_cache


def test_resolve_returns_env_value_without_consulting_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CUSTOM_API_KEY", "env-key")

    def _fail(service: str, username: str) -> str | None:
        raise AssertionError("keyring must not be consulted when env is set")

    monkeypatch.setattr(keyring, "get_password", _fail)

    assert resolve_api_key("CUSTOM_API_KEY") == "env-key"


def test_resolve_falls_back_to_keyring_when_env_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: "keyring-key"
    )

    assert resolve_api_key("CUSTOM_API_KEY") == "keyring-key"


def test_resolve_caches_keyring_lookup_for_env_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)

    def _get_password(service: str, username: str) -> str:
        calls.append((service, username))
        return "keyring-key"

    monkeypatch.setattr(keyring, "get_password", _get_password)

    assert resolve_api_key("CUSTOM_API_KEY") == "keyring-key"
    assert resolve_api_key("CUSTOM_API_KEY") == "keyring-key"
    assert calls == [("ai.mistral.vibe", "CUSTOM_API_KEY")]


def test_resolve_caches_empty_keyring_lookup_for_env_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)

    def _get_password(service: str, username: str) -> None:
        calls.append((service, username))
        return None

    monkeypatch.setattr(keyring, "get_password", _get_password)

    assert resolve_api_key("CUSTOM_API_KEY") is None
    assert resolve_api_key("CUSTOM_API_KEY") is None
    assert calls == [("ai.mistral.vibe", "CUSTOM_API_KEY"), ("vibe", "CUSTOM_API_KEY")]


def test_resolve_returns_none_when_env_unset_and_keyring_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)

    assert resolve_api_key("CUSTOM_API_KEY") is None


def test_resolve_returns_none_when_keyring_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)

    def _unavailable(service: str, username: str) -> str | None:
        raise KeyringError("no keyring")

    monkeypatch.setattr(keyring, "get_password", _unavailable)

    assert resolve_api_key("CUSTOM_API_KEY") is None


def test_resolve_shares_a_keyring_error_briefly_then_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    elapsed = [0.0]
    real_monotonic = keyring_utils.time.monotonic
    monkeypatch.setattr(
        keyring_utils.time, "monotonic", lambda: real_monotonic() + elapsed[0]
    )
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)

    def _sometimes_unavailable(service: str, username: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise KeyringError("temporary failure")
        return "keyring-key"

    monkeypatch.setattr(keyring, "get_password", _sometimes_unavailable)

    assert resolve_api_key("CUSTOM_API_KEY") is None
    assert resolve_api_key("CUSTOM_API_KEY") is None
    assert calls == 1
    elapsed[0] = keyring_utils.READ_FAILURE_TTL_SECONDS
    assert resolve_api_key("CUSTOM_API_KEY") == "keyring-key"
    assert calls == 2


def test_resolve_returns_none_for_empty_env_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail(service: str, username: str) -> str | None:
        raise AssertionError("keyring must not be consulted for an empty env key")

    monkeypatch.setattr(keyring, "get_password", _fail)

    assert resolve_api_key("") is None


def test_check_api_key_accepts_keyring_only_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: "keyring-key"
    )

    # Should not raise MissingAPIKeyError despite the env var being unset.
    config = build_test_vibe_config()

    assert config.get_active_provider().api_key_env_var == "MISTRAL_API_KEY"


def test_check_api_key_raises_when_neither_env_nor_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)

    config = build_test_vibe_config()

    with pytest.raises(MissingAPIKeyError):
        config.require_active_provider_api_key()


def test_mistral_api_key_resolves_from_keyring(
    monkeypatch: pytest.MonkeyPatch, build_config: ConfigBuilder
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: "keyring-key"
    )

    config = build_config()

    assert config.resolve_mistral_api_key() == "keyring-key"


def test_mistral_api_key_uses_configured_mistral_provider_env_var(
    monkeypatch: pytest.MonkeyPatch, build_config: ConfigBuilder
) -> None:
    monkeypatch.setenv("CUSTOM_API_KEY", "custom-key")
    config = build_config(
        providers=[
            ProviderConfig(
                name="custom-mistral",
                api_base="https://api.example.com/v1",
                api_key_env_var="CUSTOM_API_KEY",
                backend=Backend.MISTRAL,
            )
        ]
    )

    assert config.resolve_mistral_api_key() == "custom-key"


def test_mistral_api_key_reuses_cached_keyring_value(
    monkeypatch: pytest.MonkeyPatch, build_config: ConfigBuilder
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: "keyring-key"
    )
    config = build_config()
    config.require_active_provider_api_key()

    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)

    assert config.resolve_mistral_api_key() == "keyring-key"


def test_mistral_api_key_empty_when_cache_cleared_and_unresolved(
    monkeypatch: pytest.MonkeyPatch, build_config: ConfigBuilder
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: "keyring-key"
    )
    config = build_config()

    clear_api_key_keyring_cache()
    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)

    assert config.resolve_mistral_api_key() == ""


def test_require_active_provider_api_key_ignores_cli_oidc_for_non_mistral_provider(
    monkeypatch: pytest.MonkeyPatch, build_config: ConfigBuilder
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)
    config = build_config(
        providers=[
            ProviderConfig(
                name="generic-proxy",
                api_base="https://proxy.acme.internal/v1",
                api_key_env_var="MISTRAL_API_KEY",
                backend=Backend.GENERIC,
            )
        ],
        models=[
            ModelConfig(
                name="proxy-model", provider="generic-proxy", alias="proxy-model"
            )
        ],
        active_model="proxy-model",
    )

    with pytest.raises(MissingAPIKeyError):
        config.require_active_provider_api_key()


def test_has_provider_credential_shared_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    from vibe.utils.api_keys import has_provider_credential

    no_env_provider = ProviderConfig(
        name="local",
        api_base="http://127.0.0.1:8080/v1",
        api_key_env_var="",
        backend=Backend.GENERIC,
    )
    assert has_provider_credential(no_env_provider) is True

    mistral_provider = ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.MISTRAL,
    )
    generic_proxy = ProviderConfig(
        name="generic-proxy",
        api_base="https://proxy.acme.internal/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.GENERIC,
    )

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)
    clear_api_key_keyring_cache()
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.has_stored_oidc_session", lambda: True
    )

    # Mistral-connection provider consults OIDC; generic proxy reusing
    # MISTRAL_API_KEY ignores OIDC and requires an actual API key.
    assert has_provider_credential(mistral_provider) is True
    assert has_provider_credential(generic_proxy) is False

    monkeypatch.setenv("MISTRAL_API_KEY", "proxy-key")
    assert has_provider_credential(generic_proxy) is True


class TestApiKeySources:
    """The one statement of precedence, directly."""

    @staticmethod
    def _sources(
        *,
        environ: dict[str, str],
        env_file: str | None = None,
        keyring: str | None = None,
    ) -> list[tuple[ApiKeySource, str]]:
        return list(
            api_key_sources(
                "TEST_KEY",
                environ=environ,
                env_file=lambda: env_file,
                keyring=lambda: keyring,
            )
        )

    def test_every_source_in_precedence_order(self) -> None:
        hold_process_api_key("TEST_KEY", "held-key")
        try:
            sources = self._sources(
                environ={"TEST_KEY": "env-key"}, env_file="file-key", keyring="ring-key"
            )
        finally:
            release_process_api_key("TEST_KEY")

        assert sources == [
            (ApiKeySource.ENVIRONMENT, "env-key"),
            (ApiKeySource.HELD, "held-key"),
            (ApiKeySource.ENV_FILE, "file-key"),
            (ApiKeySource.KEYRING, "ring-key"),
        ]

    def test_empty_sources_are_skipped(self) -> None:
        assert self._sources(environ={"TEST_KEY": ""}, keyring="ring-key") == [
            (ApiKeySource.KEYRING, "ring-key")
        ]
        assert self._sources(environ={}, env_file="", keyring=None) == []

    def test_a_later_source_is_read_only_when_asked_for(self) -> None:
        reads: list[str] = []

        def read(name: str) -> str:
            reads.append(name)
            return name

        sources = api_key_sources(
            "TEST_KEY",
            environ={"TEST_KEY": "env-key"},
            env_file=lambda: read("file-key"),
            keyring=lambda: read("ring-key"),
        )

        assert next(sources) == (ApiKeySource.ENVIRONMENT, "env-key")
        assert reads == []
