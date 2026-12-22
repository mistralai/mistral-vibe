from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import stat
import subprocess
import sys
import tomllib

from dotenv import dotenv_values, set_key
import keyring
from keyring.errors import KeyringError, NoKeyringError, PasswordDeleteError
import pytest

from vibe.core.config import EnvValueOrigin, ProviderConfig, record_env_value_origin
import vibe.core.config.vibe_schema as vibe_schema
from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.core.types import Backend
from vibe.setup.auth import api_key_persistence
from vibe.setup.auth.api_key_persistence import (
    ProviderCredentialsPersistRequest,
    load_api_key,
    persist_api_key,
    persist_provider_credentials,
    persist_provider_to_config,
    remove_api_key,
    remove_stored_api_key,
)
from vibe.utils import keyring_reads
from vibe.utils.api_keys import (
    ApiKeySource,
    child_process_environ,
    connection_api_key_policy,
    resolve_api_key,
    resolve_api_key_with_origin,
)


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
    """A provider's tool_result_images keeps its default when unset:
    persisting it writes the setting only when it was set, an explicit false
    included.
    """
    config_file = config_dir / "config.toml"
    config_file.write_text("", encoding="utf-8")
    gateway = ProviderConfig(
        name="internal-ai-gateway",
        api_base="https://internal-ai-gateway.mistralai.com",
        api_key_env_var="CUSTOM_API_KEY",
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
    assert "CUSTOM_API_KEY" not in os.environ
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
    assert "CUSTOM_API_KEY" not in os.environ
    assert dotenv_values(GLOBAL_ENV_FILE.path)["CUSTOM_API_KEY"] == "new-key"
    resolved = resolve_api_key_with_origin("CUSTOM_API_KEY")
    assert resolved is not None
    assert resolved[0] == "new-key"
    assert resolved[1].source is ApiKeySource.ENV_FILE


def test_persist_fallback_replaces_a_stale_cached_keyring_value(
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

    assert result == "completed"
    # The new key comes from the .env fallback, never from the stale cache.
    assert resolve_api_key("CUSTOM_API_KEY") == "new-key"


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
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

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


def test_remove_deletes_keyring_and_env_file_but_never_the_process_env(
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
    # Sign-out is not offered for a key the parent environment holds.
    assert os.environ["CUSTOM_API_KEY"] == "live-key"


@pytest.mark.parametrize("from_shell", [False, True])
def test_removing_the_stored_key_drops_one_env_file_loaded_never_a_shell_export(
    monkeypatch: pytest.MonkeyPatch, from_shell: bool
) -> None:
    """*Prepare*: ``CUSTOM_API_KEY`` is in the process environment, loaded
        from ``.env`` at start or exported by the shell; no keyring entry.
    *Do*: ``remove_stored_api_key``, as the OIDC migration calls it.
    *Assert*: A key ``.env`` loaded neither resolves nor reaches a child,
        as main's ``pop_process_env`` ensured by writing the environment; a
        shell export still does, as ``pop_process_env=False`` kept it. The
        process environment is never written.
    """
    # Prepare
    monkeypatch.setenv("CUSTOM_API_KEY", "live-key")
    if not from_shell:
        record_env_value_origin(
            "CUSTOM_API_KEY", "live-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
        )
        GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
        set_key(GLOBAL_ENV_FILE.path, "CUSTOM_API_KEY", "live-key")
    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)
    monkeypatch.setattr(keyring, "delete_password", lambda service, username: None)

    # Do
    remove_stored_api_key("CUSTOM_API_KEY")

    # Assert
    expected = "live-key" if from_shell else None
    assert resolve_api_key("CUSTOM_API_KEY") == expected
    assert child_process_environ().get("CUSTOM_API_KEY") == expected
    assert os.environ["CUSTOM_API_KEY"] == "live-key"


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
    def _unavailable(service: str, username: str) -> None:
        raise NoKeyringError("no keyring")

    monkeypatch.setattr(keyring, "delete_password", _unavailable)
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "CUSTOM_API_KEY", "file-key")

    remove_api_key(_provider())

    assert "CUSTOM_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)


def test_remove_ignores_missing_keyring_entry_and_still_clears_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _missing(service: str, username: str) -> None:
        raise PasswordDeleteError()

    monkeypatch.setattr(keyring, "delete_password", _missing)
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "CUSTOM_API_KEY", "file-key")

    remove_api_key(_provider())

    assert "CUSTOM_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)


def test_remove_surfaces_keyring_operation_error_but_still_clears_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _failed(service: str, username: str) -> None:
        raise KeyringError("delete failed")

    monkeypatch.setattr(keyring, "delete_password", _failed)
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "CUSTOM_API_KEY", "file-key")

    with pytest.raises(KeyringError, match="delete failed"):
        remove_api_key(_provider())

    assert "CUSTOM_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)


class TestNoProcessEnvironmentWrites:
    """Sign-in and sign-out change the stores, never ``os.environ``: every
    connection of a shared app server and every command it starts would
    inherit it.
    """

    def test_a_stored_key_leaves_a_key_the_parent_environment_holds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CUSTOM_API_KEY", "shell-key")
        monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
        monkeypatch.setattr(keyring, "delete_password", lambda s, u: None)

        assert persist_api_key(_provider(), "new-key") == "completed"

        assert os.environ["CUSTOM_API_KEY"] == "shell-key"
        assert resolve_api_key("CUSTOM_API_KEY") == "shell-key"

    def test_a_stored_key_replaces_one_loaded_from_the_env_file_at_start(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CUSTOM_API_KEY", "loaded-key")
        record_env_value_origin(
            "CUSTOM_API_KEY", "loaded-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
        )
        GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
        set_key(GLOBAL_ENV_FILE.path, "CUSTOM_API_KEY", "loaded-key")
        monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)

        assert persist_api_key(_provider(), "new-key") == "completed"

        assert os.environ["CUSTOM_API_KEY"] == "loaded-key"
        assert resolve_api_key("CUSTOM_API_KEY") == "new-key"

    def test_a_key_nothing_could_save_lasts_until_it_is_removed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        monkeypatch.setattr(keyring, "set_password", _keyring_unavailable)
        monkeypatch.setattr(keyring, "delete_password", lambda s, u: None)
        monkeypatch.setattr(
            api_key_persistence,
            "_save_api_key_to_env_file",
            lambda env_key, api_key: (_ for _ in ()).throw(OSError("read-only")),
        )

        assert persist_api_key(_provider(), "new-key") == "save_error:read-only"
        assert "CUSTOM_API_KEY" not in os.environ
        assert resolve_api_key("CUSTOM_API_KEY") == "new-key"

        remove_api_key(_provider())

        assert resolve_api_key("CUSTOM_API_KEY") is None

    def test_a_key_another_process_stored_is_held_not_exported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)

        assert load_api_key(_provider(), "loaded-key") == "completed"

        assert "CUSTOM_API_KEY" not in os.environ
        assert resolve_api_key("CUSTOM_API_KEY") == "loaded-key"

    def test_a_loaded_key_ranks_after_one_the_parent_environment_holds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CUSTOM_API_KEY", "shell-key")

        assert load_api_key(_provider(), "loaded-key") == "completed"

        assert resolve_api_key("CUSTOM_API_KEY") == "shell-key"

    def test_a_stale_env_file_copy_it_cannot_remove_never_shadows_the_new_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
        set_key(GLOBAL_ENV_FILE.path, "CUSTOM_API_KEY", "stale-key")
        monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
        monkeypatch.setattr(
            api_key_persistence,
            "_remove_api_key_from_env_file",
            lambda env_key: (_ for _ in ()).throw(OSError("read-only")),
        )

        assert persist_api_key(_provider(), "new-key") == "completed"

        assert dotenv_values(GLOBAL_ENV_FILE.path)["CUSTOM_API_KEY"] == "stale-key"
        assert resolve_api_key("CUSTOM_API_KEY") == "new-key"

    def test_a_held_key_ranks_after_a_key_the_parent_environment_exports(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CUSTOM_API_KEY", "shell-key")
        monkeypatch.setattr(keyring, "set_password", _keyring_unavailable)
        monkeypatch.setattr(
            api_key_persistence,
            "_save_api_key_to_env_file",
            lambda env_key, api_key: (_ for _ in ()).throw(OSError("read-only")),
        )

        assert persist_api_key(_provider(), "new-key") == "save_error:read-only"

        assert resolve_api_key("CUSTOM_API_KEY") == "shell-key"

    def test_an_invalid_variable_name_saves_nothing(self) -> None:
        assert (
            persist_api_key(_provider(api_key_env_var="BAD=NAME"), "new-key")
            == "env_var_error:BAD=NAME"
        )


def _child_sees(env_key: str) -> str | None:
    """``env_key`` as a child process started now reads it."""
    child = subprocess.run(
        [sys.executable, "-c", f"import os; print(os.environ.get({env_key!r}, ''))"],
        env=child_process_environ(),
        capture_output=True,
        text=True,
        check=True,
    )
    return child.stdout.strip() or None


def _env_file_unwritable(env_key: str, api_key: str) -> None:
    raise OSError("read-only")


class TestChildrenSeeANewKeyAtOnce:
    """A key setup stores reaches commands, hooks and background processes
    started after it, without a restart and without writing ``os.environ``,
    in resolution's order. A key the shell exports stays.
    """

    def test_a_first_sign_in_saved_to_env_file_reaches_a_child(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Prepare*: No key anywhere; the keyring is unavailable.
        *Do*: Sign in (the key falls back to ``.env``), then start a child.
        *Assert*: The child sees the new key; ``os.environ`` is unchanged.
        """
        # Prepare
        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        monkeypatch.setattr(keyring, "set_password", _keyring_unavailable)
        monkeypatch.setattr(keyring, "delete_password", lambda s, u: None)

        # Do
        stored = persist_api_key(_provider(), "new-key")

        # Assert
        assert stored == "completed"
        assert dotenv_values(GLOBAL_ENV_FILE.path)["CUSTOM_API_KEY"] == "new-key"
        assert _child_sees("CUSTOM_API_KEY") == "new-key"
        assert "CUSTOM_API_KEY" not in os.environ

    def test_a_sign_out_takes_the_key_from_children_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        monkeypatch.setattr(keyring, "set_password", _keyring_unavailable)
        monkeypatch.setattr(keyring, "delete_password", lambda s, u: None)
        assert persist_api_key(_provider(), "new-key") == "completed"

        remove_api_key(_provider())

        assert _child_sees("CUSTOM_API_KEY") is None

    def test_a_shell_export_stays_what_children_see(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Prepare*: The shell exports the variable; the keyring is
            unavailable.
        *Do*: Sign in with another key, saved to ``.env``.
        *Assert*: A child still sees the shell's key, as resolution sends it.
        """
        # Prepare
        monkeypatch.setenv("CUSTOM_API_KEY", "shell-key")
        monkeypatch.setattr(keyring, "set_password", _keyring_unavailable)

        # Do
        stored = persist_api_key(_provider(), "new-key")

        # Assert
        assert stored == "completed"
        assert _child_sees("CUSTOM_API_KEY") == "shell-key"
        assert resolve_api_key("CUSTOM_API_KEY") == "shell-key"

    def test_a_key_nothing_could_save_reaches_a_child(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        monkeypatch.setattr(keyring, "set_password", _keyring_unavailable)
        monkeypatch.setattr(
            api_key_persistence, "_save_api_key_to_env_file", _env_file_unwritable
        )

        assert persist_api_key(_provider(), "new-key") == "save_error:read-only"

        assert _child_sees("CUSTOM_API_KEY") == "new-key"

    def test_a_held_key_wins_over_a_stale_env_file_copy_loaded_at_start(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Prepare*: ``.env`` supplied an old key at start; the keyring saves,
            but the old ``.env`` line cannot be removed.
        *Do*: Sign in with a new key, then start a child.
        *Assert*: The child gets the new key, the one resolution sends, never
            the old one.
        """
        # Prepare
        monkeypatch.setenv("CUSTOM_API_KEY", "old-key")
        record_env_value_origin(
            "CUSTOM_API_KEY", "old-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
        )
        GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
        set_key(GLOBAL_ENV_FILE.path, "CUSTOM_API_KEY", "old-key")
        monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
        monkeypatch.setattr(
            api_key_persistence,
            "_remove_api_key_from_env_file",
            lambda env_key: (_ for _ in ()).throw(OSError("read-only")),
        )

        # Do
        stored = persist_api_key(_provider(), "new-key")

        # Assert
        assert stored == "completed"
        assert _child_sees("CUSTOM_API_KEY") == "new-key"
        assert resolve_api_key("CUSTOM_API_KEY") == "new-key"

    def test_a_first_sign_in_saved_to_the_keyring_reaches_a_child(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Prepare*: No key anywhere; the keyring works.
        *Do*: Sign in (the key goes to the keyring), then start a child.
        *Assert*: The child sees the new key, as when setup wrote
            ``os.environ``; ``os.environ`` is unchanged.
        """
        # Prepare
        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)

        # Do
        stored = persist_api_key(_provider(), "new-key")

        # Assert
        assert stored == "completed"
        assert _child_sees("CUSTOM_API_KEY") == "new-key"
        assert "CUSTOM_API_KEY" not in os.environ

    def test_a_sign_out_takes_a_keyring_key_from_children(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
        monkeypatch.setattr(keyring, "delete_password", lambda s, u: None)
        assert persist_api_key(_provider(), "new-key") == "completed"

        remove_api_key(_provider())

        assert _child_sees("CUSTOM_API_KEY") is None

    def test_a_sign_out_that_cannot_read_env_file_still_takes_a_keyring_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Prepare*: A key saved to the keyring; ``.env`` then cannot be read.
        *Do*: Remove the stored key (sign-out, OIDC migration).
        *Assert*: The removal reports the failure, the keyring copy is gone,
            and children no longer get the copy setup kept for them.
        """
        # Prepare
        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
        assert persist_api_key(_provider(), "new-key") == "completed"
        monkeypatch.setattr(keyring, "delete_password", lambda s, u: None)
        monkeypatch.setattr(
            api_key_persistence,
            "_remove_api_key_from_env_file",
            lambda env_key: (_ for _ in ()).throw(OSError("unreadable")),
        )

        # Do
        with pytest.raises(OSError, match="unreadable"):
            remove_stored_api_key("CUSTOM_API_KEY")

        # Assert
        assert _child_sees("CUSTOM_API_KEY") is None

    def test_a_shell_export_stays_over_a_keyring_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CUSTOM_API_KEY", "shell-key")
        monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)

        assert persist_api_key(_provider(), "new-key") == "completed"

        assert _child_sees("CUSTOM_API_KEY") == "shell-key"

    def test_a_desktop_session_never_gets_the_cli_mistral_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Prepare*: The CLI saved a ``MISTRAL_API_KEY`` to the keyring in this
            (shared) process.
        *Do*: Start a child from a Desktop session's context, then from a CLI
            one.
        *Assert*: Only the CLI session's child gets the key, as resolution
            sends it only there.
        """
        # Prepare
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
        provider = _provider(api_key_env_var="MISTRAL_API_KEY")
        assert persist_api_key(provider, "cli-key") == "completed"

        # Do
        with connection_api_key_policy(
            allow_cli_oidc=False, allow_ambient_mistral_api_key=False
        ):
            desktop_child = _child_sees("MISTRAL_API_KEY")
        cli_child = _child_sees("MISTRAL_API_KEY")

        # Assert
        assert desktop_child is None
        assert cli_child == "cli-key"

    def test_resolution_never_reads_the_copy_kept_for_children(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Prepare*: A key saved to the keyring, which then no longer holds it
            (another process signed out).
        *Do*: Resolve the key.
        *Assert*: Nothing resolves: the copy kept for children is not a
            credential source.
        """
        # Prepare
        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)
        assert persist_api_key(_provider(), "new-key") == "completed"
        monkeypatch.setattr(
            keyring_reads, "get_api_key_from_keyring", lambda env_key, **_: None
        )

        # Do
        resolved = resolve_api_key("CUSTOM_API_KEY")

        # Assert
        assert resolved is None


def _keyring_unavailable(service: str, username: str, password: str) -> None:
    raise KeyringError("no backend")


class TestEnvFileSafetyGuards:
    """``unset_key`` rewrites ``.env`` via temp file + ``shutil.move``, which
    would destroy symlinked dotfiles and hang or replace FIFOs.
    """

    def test_remove_preserves_symlinked_env_file_and_target(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        target = tmp_path / "dotfiles.env"
        original_content = "CUSTOM_API_KEY=dotfiles-key\nOTHER_VAR=keep\n"
        target.write_text(original_content, encoding="utf-8")

        env_path = GLOBAL_ENV_FILE.path
        env_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            env_path.symlink_to(target)
        except OSError as err:
            pytest.skip(f"symlinks not supported in this environment: {err}")

        def _no_keyring(service: str, username: str) -> None:
            raise NoKeyringError("no keyring")

        monkeypatch.setattr(keyring, "delete_password", _no_keyring)

        assert (
            api_key_persistence._remove_api_key_from_env_file("CUSTOM_API_KEY") is False
        )
        assert remove_stored_api_key("CUSTOM_API_KEY") is False
        assert env_path.is_symlink()
        assert env_path.resolve() == target.resolve()
        assert target.read_text(encoding="utf-8") == original_content

    @pytest.mark.skipif(
        not hasattr(os, "mkfifo"), reason="os.mkfifo is not available on this platform"
    )
    def test_remove_skips_fifo_env_file_without_hanging(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_path = GLOBAL_ENV_FILE.path
        env_path.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(env_path)

        def _no_keyring(service: str, username: str) -> None:
            raise NoKeyringError("no keyring")

        monkeypatch.setattr(keyring, "delete_password", _no_keyring)

        assert (
            api_key_persistence._remove_api_key_from_env_file("CUSTOM_API_KEY") is False
        )
        assert remove_stored_api_key("CUSTOM_API_KEY") is False
        assert stat.S_ISFIFO(os.lstat(env_path).st_mode)

    def test_remove_unsets_key_from_regular_env_file(self) -> None:
        env_path = GLOBAL_ENV_FILE.path
        env_path.parent.mkdir(parents=True, exist_ok=True)
        env_path.write_text(
            "CUSTOM_API_KEY=regular-key\nOTHER_VAR=keep\n", encoding="utf-8"
        )

        assert (
            api_key_persistence._remove_api_key_from_env_file("CUSTOM_API_KEY") is True
        )
        assert stat.S_ISREG(os.lstat(env_path).st_mode)
        values = dotenv_values(env_path)
        assert "CUSTOM_API_KEY" not in values
        assert values["OTHER_VAR"] == "keep"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file permissions")
    def test_restrict_env_file_permissions_skips_symlink_and_tightens_regular_file(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "dotfiles.env"
        target.write_text("CUSTOM_API_KEY=dotfiles-key\n", encoding="utf-8")
        os.chmod(target, 0o644)

        env_path = GLOBAL_ENV_FILE.path
        env_path.parent.mkdir(parents=True, exist_ok=True)
        env_path.symlink_to(target)

        api_key_persistence._restrict_env_file_permissions()

        assert env_path.is_symlink()
        assert stat.S_IMODE(os.lstat(target).st_mode) == 0o644

        env_path.unlink()
        env_path.write_text("CUSTOM_API_KEY=regular-key\n", encoding="utf-8")
        os.chmod(env_path, 0o644)

        api_key_persistence._restrict_env_file_permissions()

        assert stat.S_IMODE(os.lstat(env_path).st_mode) == 0o600

    def test_persist_to_keyring_preserves_symlink_and_avoids_stale_shadowing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        target = tmp_path / "dotfiles.env"
        original_content = "CUSTOM_API_KEY=stale-dotfiles-key\nOTHER_VAR=keep\n"
        target.write_text(original_content, encoding="utf-8")

        env_path = GLOBAL_ENV_FILE.path
        env_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            env_path.symlink_to(target)
        except OSError as err:
            pytest.skip(f"symlinks not supported in this environment: {err}")

        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        stored: dict[str, str] = {}
        monkeypatch.setattr(
            keyring,
            "set_password",
            lambda service, username, password: stored.__setitem__(username, password),
        )

        result = persist_api_key(_provider(), "brand-new-key")

        assert result == "completed"
        assert stored == {"CUSTOM_API_KEY": "brand-new-key"}
        assert env_path.is_symlink()
        assert target.read_text(encoding="utf-8") == original_content
        assert resolve_api_key("CUSTOM_API_KEY") == "brand-new-key"
        assert _child_sees("CUSTOM_API_KEY") == "brand-new-key"

    def test_save_fallback_refuses_symlinked_env_file_and_holds_key(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        target = tmp_path / "dotfiles.env"
        original_content = "CUSTOM_API_KEY=stale-dotfiles-key\n"
        target.write_text(original_content, encoding="utf-8")

        env_path = GLOBAL_ENV_FILE.path
        env_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            env_path.symlink_to(target)
        except OSError as err:
            pytest.skip(f"symlinks not supported in this environment: {err}")

        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        monkeypatch.setattr(keyring, "set_password", _keyring_unavailable)

        result = persist_api_key(_provider(), "brand-new-key")

        assert result.startswith("save_error:")
        assert env_path.is_symlink()
        assert target.read_text(encoding="utf-8") == original_content
        assert resolve_api_key("CUSTOM_API_KEY") == "brand-new-key"

    @pytest.mark.skipif(
        not hasattr(os, "mkfifo"), reason="os.mkfifo is not available on this platform"
    )
    def test_save_fallback_refuses_fifo_without_hanging(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_path = GLOBAL_ENV_FILE.path
        env_path.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(env_path)

        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        monkeypatch.setattr(keyring, "set_password", _keyring_unavailable)

        result = persist_api_key(_provider(), "brand-new-key")

        assert result.startswith("save_error:")
        assert stat.S_ISFIFO(os.lstat(env_path).st_mode)
        assert resolve_api_key("CUSTOM_API_KEY") == "brand-new-key"

    def test_has_unremovable_env_file_api_key_fails_closed_on_non_utf8_and_false_on_dangling_symlink(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "binary.env"
        target.write_bytes(b"\xff\xfeCUSTOM_API_KEY=bad-encoding\n")

        env_path = GLOBAL_ENV_FILE.path
        env_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            env_path.symlink_to(target)
        except OSError as err:
            pytest.skip(f"symlinks not supported in this environment: {err}")

        assert (
            api_key_persistence.has_unremovable_env_file_api_key("CUSTOM_API_KEY")
            is True
        )

        target.unlink()
        assert (
            api_key_persistence.has_unremovable_env_file_api_key("CUSTOM_API_KEY")
            is False
        )


def test_remove_stored_api_key_skip_flag_is_sign_out_only_and_skip_on_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """``VIBE_SKIP_KEYRING_SIGN_OUT=1`` must only downgrade failed keyring
    deletes when ``ignore_keyring_errors_on_skip_flag=True`` (sign-out);
    working keyrings are always cleared, and default callers (e.g. OIDC
    migration) still raise on keyring failure.
    """
    import logging

    from vibe.utils.keyring import (
        SKIP_KEYRING_SIGN_OUT_ENV_VAR,
        get_api_key_from_keyring,
        set_api_key_in_keyring,
    )

    stored: dict[tuple[str, str], str] = {}

    def _get(service: str, username: str) -> str | None:
        return stored.get((service, username))

    def _set(service: str, username: str, password: str) -> None:
        stored[(service, username)] = password

    def _delete(service: str, username: str) -> None:
        if (service, username) not in stored:
            raise PasswordDeleteError("missing")
        del stored[(service, username)]

    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)
    monkeypatch.setattr(keyring, "get_password", _get)
    monkeypatch.setattr(keyring, "set_password", _set)
    monkeypatch.setattr(keyring, "delete_password", _delete)
    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")

    # 1. Working keyring + sign-out flag -> STILL deletes from keyring!
    set_api_key_in_keyring("CUSTOM_API_KEY", "sk-working-1")
    assert (
        remove_stored_api_key("CUSTOM_API_KEY", ignore_keyring_errors_on_skip_flag=True)
        is True
    )
    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None
    assert stored == {}

    # 2. Working keyring + default caller -> STILL deletes from keyring!
    set_api_key_in_keyring("CUSTOM_API_KEY", "sk-working-2")
    assert remove_stored_api_key("CUSTOM_API_KEY") is True
    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None

    def _broken_delete(_service: str, _username: str) -> None:
        raise KeyringError("keyring unavailable")

    monkeypatch.setattr(keyring, "delete_password", _broken_delete)

    # 3. Broken keyring + default caller (e.g. OIDC migration) -> MUST raise!
    with pytest.raises(KeyringError):
        remove_stored_api_key("CUSTOM_API_KEY")

    # 4. Broken keyring + sign-out caller -> logs warning and clears .env!
    env_path = GLOBAL_ENV_FILE.path
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("CUSTOM_API_KEY=sk-dotenv\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        removed = remove_stored_api_key(
            "CUSTOM_API_KEY", ignore_keyring_errors_on_skip_flag=True
        )
    assert removed is True
    assert "CUSTOM_API_KEY" not in dotenv_values(env_path)
    assert any(
        SKIP_KEYRING_SIGN_OUT_ENV_VAR in record.getMessage()
        and "was not removed" in record.getMessage()
        and "will sign you back in once the keyring works again" in record.getMessage()
        and "ai.mistral.vibe" in record.getMessage()
        for record in caplog.records
    )


def test_remove_stored_api_key_fails_closed_on_keyringrc_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken ``keyringrc.cfg`` must raise a sanitized ``KeyringError``
    rather than silently returning ``False`` as if no backend were installed,
    while a genuinely absent/null/fail backend still succeeds as a no-op.
    """
    import errno

    import keyring.backends.fail
    import keyring.backends.null

    from vibe.utils.keyring import SKIP_KEYRING_SIGN_OUT_ENV_VAR, classify_keyring_error

    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, raising=False)
    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)

    def _broken_keyringrc() -> object:
        raise PermissionError(
            errno.EACCES,
            "Permission denied",
            "/home/user/.config/python_keyring/keyringrc.cfg",
        )

    env_path = GLOBAL_ENV_FILE.path
    env_path.parent.mkdir(parents=True, exist_ok=True)
    set_key(env_path, "CUSTOM_API_KEY", "sk-dotenv")

    with monkeypatch.context() as broken_mp:
        broken_mp.setattr(keyring, "get_keyring", _broken_keyringrc)
        with pytest.raises(KeyringError) as exc_info:
            remove_stored_api_key(
                "CUSTOM_API_KEY", ignore_keyring_errors_on_skip_flag=True
            )
    assert not isinstance(exc_info.value, NoKeyringError)
    assert exc_info.value.__cause__ is None
    assert "keyringrc.cfg" not in str(exc_info.value)
    assert "Permission denied" not in str(exc_info.value)
    assert classify_keyring_error(exc_info.value) == "os_error"
    # Local .env copy is still cleared before surfacing the keyring error.
    assert "CUSTOM_API_KEY" not in dotenv_values(env_path)

    # Genuine missing/null/fail backends still succeed as a no-op.
    for backend in (keyring.backends.null.Keyring(), keyring.backends.fail.Keyring()):
        keyring.set_keyring(backend)
        assert (
            remove_stored_api_key(
                "CUSTOM_API_KEY", ignore_keyring_errors_on_skip_flag=True
            )
            is False
        )

    def _missing_backend() -> object:
        raise NoKeyringError("no backend")

    monkeypatch.setattr(keyring, "get_keyring", _missing_backend)
    assert (
        remove_stored_api_key("CUSTOM_API_KEY", ignore_keyring_errors_on_skip_flag=True)
        is False
    )
