from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import tomllib

from dotenv import dotenv_values, set_key
import keyring
from keyring.errors import KeyringError, NoKeyringError, PasswordDeleteError
import pytest

from vibe.core.config import (
    EnvValueOrigin,
    ProviderConfig,
    env_value_origin,
    record_env_value_origin,
)
import vibe.core.config.vibe_schema as vibe_schema
from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.core.types import Backend
from vibe.setup.auth import api_key_persistence
from vibe.setup.auth.api_key_persistence import (
    ProviderCredentialsPersistRequest,
    persist_api_key,
    persist_provider_credentials,
    persist_provider_to_config,
    remove_api_key,
)
from vibe.utils.api_keys import resolve_api_key


@pytest.fixture(autouse=True)
def _restore_env_value_origins() -> Iterator[None]:
    """The origin record is process-global; a test that records a key must
    not leave it behind for whichever test reads the record next.
    """
    snapshot = dict(vibe_schema._ENV_VALUE_ORIGINS)
    yield
    vibe_schema._ENV_VALUE_ORIGINS.clear()
    vibe_schema._ENV_VALUE_ORIGINS.update(snapshot)


def _provider(*, api_key_env_var: str = "CUSTOM_API_KEY") -> ProviderConfig:
    # Backend.GENERIC keeps onboarding telemetry out of these unit tests.
    return ProviderConfig(
        name="custom",
        api_base="https://custom.example/v1",
        api_key_env_var=api_key_env_var,
        backend=Backend.GENERIC,
    )


def _mistral_provider() -> ProviderConfig:
    return ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.MISTRAL,
    )


def _write_minimal_provider(config_file: Path, name: str, api_base: str) -> None:
    config_file.write_text(
        f'[[providers]]\nname = "{name}"\napi_base = "{api_base}"\n', encoding="utf-8"
    )


def _write_providers(config_file: Path, providers: list[ProviderConfig]) -> None:
    lines: list[str] = []
    for provider in providers:
        lines.append("[[providers]]")
        lines.append(f'name = "{provider.name}"')
        lines.append(f'api_base = "{provider.api_base}"')
        lines.append(f'api_key_env_var = "{provider.api_key_env_var}"')
        if provider.backend is not Backend.GENERIC:
            lines.append(f'backend = "{provider.backend.value}"')
        lines.append("")
    config_file.write_text("\n".join(lines), encoding="utf-8")


def _read_provider_names(config_file: Path) -> list[str]:
    persisted = tomllib.loads(config_file.read_text(encoding="utf-8"))
    return [provider["name"] for provider in persisted.get("providers", [])]


def test_persist_provider_to_config_appends_without_injecting_defaults(
    config_dir: Path,
) -> None:
    config_file = config_dir / "config.toml"
    # Seed only a user-defined provider; mistral is absent so it must be appended.
    _write_providers(config_file, [_provider()])

    _ = persist_provider_to_config(_mistral_provider())

    persisted_names = _read_provider_names(config_file)
    # Only the user's existing provider plus the one we persisted land on disk;
    # defaults like llamacpp must never leak into the persistence layer.
    assert persisted_names == ["custom", "mistral"]


def test_persist_provider_to_config_updates_in_place_without_growing_list(
    config_dir: Path,
) -> None:
    config_file = config_dir / "config.toml"
    # Seed a custom provider plus mistral; persisting mistral must update in
    # place and not append a duplicate or inject any default providers.
    _write_providers(config_file, [_provider(), _mistral_provider()])
    original_count = len(_read_provider_names(config_file))

    updated_mistral = _mistral_provider().model_copy(
        update={"api_base": "https://updated.mistral/v1"}
    )
    _ = persist_provider_to_config(updated_mistral)

    persisted = tomllib.loads(config_file.read_text(encoding="utf-8"))
    written_names = [p["name"] for p in persisted["providers"]]
    assert written_names == ["custom", "mistral"]
    assert len(written_names) == original_count
    # The updated api_base is the one persisted for mistral, not the old one.
    mistral_entry = next(p for p in persisted["providers"] if p["name"] == "mistral")
    assert mistral_entry["api_base"] == "https://updated.mistral/v1"


def test_persist_provider_to_config_upserts_custom_provider(config_dir: Path) -> None:
    config_file = config_dir / "config.toml"
    _write_providers(config_file, [_mistral_provider()])

    result = persist_provider_to_config(_provider())

    assert result is True
    # custom is appended after the existing mistral; no defaults injected.
    assert _read_provider_names(config_file) == ["mistral", "custom"]


def test_persist_provider_to_config_returns_true_on_success(config_dir: Path) -> None:
    config_file = config_dir / "config.toml"
    config_file.write_text("", encoding="utf-8")

    result = persist_provider_to_config(_mistral_provider())

    assert result is True
    assert _read_provider_names(config_file) == ["mistral"]


def test_persist_provider_leaves_untouched_provider_byte_for_byte_intact(
    config_dir: Path,
) -> None:
    config_file = config_dir / "config.toml"
    # Seed a minimal entry with only the required fields; persisting an
    # unrelated provider must not re-validate it through ProviderConfig and
    # inject defaulted fields (api_style, backend, extra_headers, etc.).
    _write_minimal_provider(config_file, "custom", "http://localhost:8080/v1")

    _ = persist_provider_to_config(_mistral_provider())

    persisted = tomllib.loads(config_file.read_text(encoding="utf-8"))
    custom_entry = next(p for p in persisted["providers"] if p["name"] == "custom")
    assert set(custom_entry.keys()) == {"name", "api_base"}


def test_persist_provider_does_not_pin_field_defaults_into_mistral_entry(
    config_dir: Path,
) -> None:
    config_file = config_dir / "config.toml"
    config_file.write_text("", encoding="utf-8")

    _ = persist_provider_to_config(_mistral_provider())

    persisted = tomllib.loads(config_file.read_text(encoding="utf-8"))
    mistral_entry = next(p for p in persisted["providers"] if p["name"] == "mistral")
    # Field-level defaults must never be written into the user's config; only
    # meaningfully set values (name, api_base, api_key_env_var, backend) land on disk.
    assert "api_style" not in mistral_entry
    assert "reasoning_field_name" not in mistral_entry
    assert "project_id" not in mistral_entry
    assert "region" not in mistral_entry
    assert "extra_headers" not in mistral_entry
    assert "preserve_api_base" not in mistral_entry


@pytest.mark.parametrize(("setting", "expected"), [(None, None), (False, False)])
def test_persist_provider_does_not_pin_the_gateway_tool_result_images(
    config_dir: Path, setting: bool | None, expected: bool | None
) -> None:
    """A gateway provider's tool_result_images comes from its api_base when
    unset: persisting it writes the setting only when it was set, an explicit
    false included.
    """
    config_file = config_dir / "config.toml"
    config_file.write_text("", encoding="utf-8")
    gateway = ProviderConfig(
        name="internal-ai-gateway",
        api_base="https://internal-ai-gateway.mistralai.com",
        api_key_env_var="LITELLM_API_KEY",
        tool_result_images=setting,
    )

    _ = persist_provider_to_config(gateway)

    persisted = tomllib.loads(config_file.read_text(encoding="utf-8"))
    entry = next(
        p for p in persisted["providers"] if p["name"] == "internal-ai-gateway"
    )
    assert entry.get("tool_result_images") is expected


def test_persist_provider_round_trips_preserve_api_base(config_dir: Path) -> None:
    """exclude_defaults=True would drop a False flag, so only True proves the
    field survives the TOML round trip.
    """
    config_file = config_dir / "config.toml"
    config_file.write_text("", encoding="utf-8")

    preserved = _mistral_provider().model_copy(
        update={"api_base": "https://connector.acme:443/v1", "preserve_api_base": True}
    )
    _ = persist_provider_to_config(preserved)

    persisted = tomllib.loads(config_file.read_text(encoding="utf-8"))
    mistral_entry = next(p for p in persisted["providers"] if p["name"] == "mistral")
    assert mistral_entry["preserve_api_base"] is True


def test_persist_provider_keeps_custom_browser_auth_urls(config_dir: Path) -> None:
    config_file = config_dir / "config.toml"
    config_file.write_text("", encoding="utf-8")

    custom_domain = _mistral_provider().model_copy(
        update={
            "browser_auth_base_url": "https://custom.example.com",
            "browser_auth_api_base_url": "https://custom.example.com/api",
        }
    )
    _ = persist_provider_to_config(custom_domain)

    persisted = tomllib.loads(config_file.read_text(encoding="utf-8"))
    mistral_entry = next(p for p in persisted["providers"] if p["name"] == "mistral")
    assert mistral_entry["browser_auth_base_url"] == "https://custom.example.com"
    assert (
        mistral_entry["browser_auth_api_base_url"] == "https://custom.example.com/api"
    )


def _acme_signed_in(api_base: str) -> ProviderConfig:
    return _mistral_provider().model_copy(
        update={
            "api_base": api_base,
            "browser_auth_base_url": "https://console.acme.internal",
            "browser_auth_api_base_url": "https://console.acme.internal/api",
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "console_base_url",
    ["https://console.acme.internal", "https://console.acme.internal/"],
)
async def test_persist_credentials_keeps_urls_derived_from_the_console(
    config_dir: Path, console_base_url: str
) -> None:
    config_file = config_dir / "config.toml"
    config_file.write_text(
        f'console_base_url = "{console_base_url}"\n', encoding="utf-8"
    )

    result = await persist_provider_credentials(
        ProviderCredentialsPersistRequest(
            provider=_acme_signed_in("https://api.acme.internal/v1")
        )
    )

    assert result.provider is True
    persisted = tomllib.loads(config_file.read_text(encoding="utf-8"))
    mistral_entry = next(p for p in persisted["providers"] if p["name"] == "mistral")
    assert mistral_entry["api_base"] == "https://api.acme.internal/v1"
    assert "browser_auth_base_url" not in mistral_entry
    assert "browser_auth_api_base_url" not in mistral_entry


@pytest.mark.asyncio
async def test_persist_credentials_keeps_saved_urls_equal_to_the_derived_ones(
    config_dir: Path,
) -> None:
    config_file = config_dir / "config.toml"
    config_file.write_text(
        'console_base_url = "https://console.acme.internal"\n'
        "[[providers]]\n"
        'name = "mistral"\n'
        'api_base = "https://api.mistral.ai/v1"\n'
        'api_key_env_var = "MISTRAL_API_KEY"\n'
        'backend = "mistral"\n'
        'browser_auth_base_url = "https://console.acme.internal"\n'
        'browser_auth_api_base_url = "https://console.acme.internal/api"\n',
        encoding="utf-8",
    )

    await persist_provider_credentials(
        ProviderCredentialsPersistRequest(
            provider=_acme_signed_in("https://api.acme.internal/v1")
        )
    )

    persisted = tomllib.loads(config_file.read_text(encoding="utf-8"))
    mistral_entry = next(p for p in persisted["providers"] if p["name"] == "mistral")
    assert mistral_entry["api_base"] == "https://api.acme.internal/v1"
    assert mistral_entry["browser_auth_base_url"] == "https://console.acme.internal"
    assert mistral_entry["browser_auth_api_base_url"] == (
        "https://console.acme.internal/api"
    )


@pytest.mark.asyncio
async def test_persist_credentials_writes_a_newly_chosen_domain(
    config_dir: Path,
) -> None:
    config_file = config_dir / "config.toml"
    config_file.write_text("", encoding="utf-8")

    await persist_provider_credentials(
        ProviderCredentialsPersistRequest(
            provider=_acme_signed_in("https://api.mistral.ai/v1"),
            console_base_url="https://console.acme.internal",
        )
    )

    persisted = tomllib.loads(config_file.read_text(encoding="utf-8"))
    mistral_entry = next(p for p in persisted["providers"] if p["name"] == "mistral")
    assert mistral_entry["browser_auth_base_url"] == "https://console.acme.internal"
    assert persisted["console_base_url"] == "https://console.acme.internal"


def test_persist_stores_in_keyring_and_clears_stale_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: dict[str, str] = {}
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda service, username, password: stored.__setitem__(username, password),
    )
    # A stale plaintext copy that should be dropped after the keyring write.
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "CUSTOM_API_KEY", "old-key")

    result = persist_api_key(_provider(), "new-key")

    assert result == "completed"
    assert stored == {"CUSTOM_API_KEY": "new-key"}
    assert os.environ["CUSTOM_API_KEY"] == "new-key"
    assert "CUSTOM_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)


def test_persist_updates_cached_keyring_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
    monkeypatch.setattr(keyring, "get_password", lambda service, username: "old-key")
    monkeypatch.setattr(
        keyring, "set_password", lambda service, username, password: None
    )

    assert resolve_api_key("CUSTOM_API_KEY") == "old-key"

    result = persist_api_key(_provider(), "new-key")
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)

    assert result == "completed"
    assert resolve_api_key("CUSTOM_API_KEY") == "new-key"


def test_persist_falls_back_to_env_when_keyring_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)

    def _unavailable(service: str, username: str, password: str) -> None:
        raise KeyringError("no keyring")

    monkeypatch.setattr(keyring, "set_password", _unavailable)

    result = persist_api_key(_provider(), "new-key")

    assert result == "completed"
    assert os.environ["CUSTOM_API_KEY"] == "new-key"
    assert dotenv_values(GLOBAL_ENV_FILE.path)["CUSTOM_API_KEY"] == "new-key"


def test_persist_fallback_clears_stale_cached_keyring_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
    monkeypatch.setattr(keyring, "get_password", lambda service, username: "old-key")

    def _unavailable(service: str, username: str, password: str) -> None:
        raise KeyringError("no keyring")

    assert resolve_api_key("CUSTOM_API_KEY") == "old-key"

    monkeypatch.setattr(keyring, "set_password", _unavailable)
    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)

    result = persist_api_key(_provider(), "new-key")
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)

    assert result == "completed"
    assert resolve_api_key("CUSTOM_API_KEY") is None


def test_persist_returns_env_var_error_for_empty_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail(service: str, username: str, password: str) -> None:
        raise AssertionError("keyring should not be used for an empty env var")

    monkeypatch.setattr(keyring, "set_password", _fail)

    result = persist_api_key(_provider(api_key_env_var=""), "new-key")

    assert result == "env_var_error:<empty>"


class _FakeTelemetry:
    def __init__(self, *, config_getter, launch_context=None, credentials=None) -> None:
        self.config_getter = config_getter
        self.launch_context = launch_context
        self.credentials = credentials
        self.sent = False
        self.custom_domain: bool | None = None

    def send_onboarding_api_key_added(self, *, custom_domain: bool = False) -> None:
        self.sent = True
        self.custom_domain = custom_domain


def _capture_telemetry(monkeypatch: pytest.MonkeyPatch) -> list[_FakeTelemetry]:
    captured: list[_FakeTelemetry] = []

    def _factory(**kwargs) -> _FakeTelemetry:
        client = _FakeTelemetry(**kwargs)
        captured.append(client)
        return client

    monkeypatch.setattr(api_key_persistence, "TelemetryClient", _factory)
    monkeypatch.setattr(keyring, "set_password", lambda *a, **k: None)
    return captured


def test_persist_telemetry_config_getter_honors_env_disable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture_telemetry(monkeypatch)
    monkeypatch.setenv("VIBE_ENABLE_TELEMETRY", "false")

    result = persist_api_key(_mistral_provider(), "new-key")

    assert result == "completed"
    assert len(captured) == 1
    assert captured[0].sent is True
    assert captured[0].config_getter().enable_telemetry is False


def test_persist_telemetry_config_getter_honors_env_enable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture_telemetry(monkeypatch)
    monkeypatch.setenv("VIBE_ENABLE_TELEMETRY", "true")

    persist_api_key(_mistral_provider(), "new-key")

    assert len(captured) == 1
    assert captured[0].config_getter().enable_telemetry is True
    assert captured[0].credentials is not None
    provider = captured[0].credentials("MISTRAL_API_KEY")
    auth = provider.auth_telemetry()
    assert auth is not None
    assert auth.auth_mechanism == "api_key"
    assert auth.auth_mechanism_source == "explicit"
    assert auth.credential_source == "os_keyring"


def test_remove_deletes_keyring_env_and_process_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted: list[tuple[str, str]] = []
    monkeypatch.setenv("CUSTOM_API_KEY", "live-key")
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda service, username: deleted.append((service, username)),
    )
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "CUSTOM_API_KEY", "file-key")

    remove_api_key(_provider())

    assert deleted == [
        ("ai.mistral.vibe", "CUSTOM_API_KEY"),
        ("vibe", "CUSTOM_API_KEY"),
    ]
    assert "CUSTOM_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)
    assert "CUSTOM_API_KEY" not in os.environ


def test_remove_clears_cached_keyring_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
    monkeypatch.setattr(keyring, "get_password", lambda service, username: "live-key")
    monkeypatch.setattr(keyring, "delete_password", lambda service, username: None)

    assert resolve_api_key("CUSTOM_API_KEY") == "live-key"

    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)
    remove_api_key(_provider())

    assert resolve_api_key("CUSTOM_API_KEY") is None


def test_remove_ignores_keyring_unavailable_and_still_clears_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CUSTOM_API_KEY", "live-key")

    def _unavailable(service: str, username: str) -> None:
        raise NoKeyringError("no keyring")

    monkeypatch.setattr(keyring, "delete_password", _unavailable)
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "CUSTOM_API_KEY", "file-key")

    remove_api_key(_provider())

    assert "CUSTOM_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)
    assert "CUSTOM_API_KEY" not in os.environ


def test_remove_ignores_missing_keyring_entry_and_still_clears_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CUSTOM_API_KEY", "live-key")

    def _missing(service: str, username: str) -> None:
        raise PasswordDeleteError()

    monkeypatch.setattr(keyring, "delete_password", _missing)
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "CUSTOM_API_KEY", "file-key")

    remove_api_key(_provider())

    assert "CUSTOM_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)
    assert "CUSTOM_API_KEY" not in os.environ


def test_remove_surfaces_keyring_operation_error_but_still_clears_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CUSTOM_API_KEY", "live-key")

    def _failed(service: str, username: str) -> None:
        raise KeyringError("delete failed")

    monkeypatch.setattr(keyring, "delete_password", _failed)
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "CUSTOM_API_KEY", "file-key")

    with pytest.raises(KeyringError, match="delete failed"):
        remove_api_key(_provider())

    assert "CUSTOM_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)
    assert "CUSTOM_API_KEY" not in os.environ


class TestEnvValueOriginRecord:
    """``/status`` attributes an environment value to its real source, so
    persistence must record where the value it mirrored came from.
    """

    def test_keyring_persist_records_keyring_origin(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CUSTOM_API_KEY", "old-key")
        monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
        monkeypatch.setattr(keyring, "delete_password", lambda s, u: None)
        assert persist_api_key(_provider(), "new-key") == "completed"
        assert env_value_origin("CUSTOM_API_KEY") is EnvValueOrigin.OS_KEYRING

    def test_env_file_fallback_records_env_file_origin(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        monkeypatch.setenv("CUSTOM_API_KEY", "old-key")
        monkeypatch.setattr(
            api_key_persistence, "GLOBAL_ENV_FILE", type("G", (), {"path": env_file})()
        )
        monkeypatch.setattr(keyring, "set_password", _keyring_unavailable)
        assert persist_api_key(_provider(), "new-key") == "completed"
        assert env_value_origin("CUSTOM_API_KEY") is EnvValueOrigin.VIBE_HOME_ENV_FILE

    def test_remove_forgets_the_origin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(keyring, "delete_password", lambda s, u: None)
        monkeypatch.setenv("CUSTOM_API_KEY", "old-key")
        record_env_value_origin("CUSTOM_API_KEY", "old-key", EnvValueOrigin.OS_KEYRING)

        remove_api_key(_provider())

        assert env_value_origin("CUSTOM_API_KEY") is None


def _keyring_unavailable(service: str, username: str, password: str) -> None:
    raise KeyringError("no backend")
