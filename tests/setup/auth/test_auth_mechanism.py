"""Unit tests for persisted CLI auth mechanism selection."""

from __future__ import annotations

from pathlib import Path
import time

import keyring
from pydantic import SecretStr
import pytest

from tests.stubs.fake_keyring import FakeKeyring
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    AuthMechanismSource,
    ResolvedAuthMechanism,
    clear_persisted_auth_mechanism,
    effective_cli_auth_mechanism,
    read_persisted_auth_mechanism,
    read_persisted_auth_mechanism_with_source,
    resolve_cli_auth_mechanism,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth._oidc_config import OidcConfig
from vibe.setup.auth._oidc_credentials import OidcTokens

_OIDC_SLOT = ("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")
_API_KEY_SLOT = ("ai.mistral.vibe", "MISTRAL_API_KEY")


def _oidc_tokens_json() -> str:
    config = OidcConfig.from_env(require_flag=False)
    return OidcTokens(
        issuer=config.issuer,
        client_id=config.client_id,
        audience=config.audience,
        subject="user",
        access_token=SecretStr("access"),
        refresh_token=SecretStr("refresh"),
        id_token=SecretStr("id-token"),
        expires_at=time.time() + 3600,
    ).model_dump_json()


def test_persisted_mechanism_round_trips_and_clears(tmp_path: Path) -> None:
    path = tmp_path / "auth_mechanism.json"
    assert read_persisted_auth_mechanism(path) is None

    write_persisted_auth_mechanism(AuthMechanism.API_KEY, path=path)
    assert read_persisted_auth_mechanism(path) is AuthMechanism.API_KEY

    write_persisted_auth_mechanism(AuthMechanism.OIDC, path=path)
    assert read_persisted_auth_mechanism(path) is AuthMechanism.OIDC

    clear_persisted_auth_mechanism(path=path)
    assert read_persisted_auth_mechanism(path) is None
    # Clearing a missing file is a no-op.
    clear_persisted_auth_mechanism(path=path)


def test_clear_persisted_mechanism_handles_os_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "auth_mechanism.json"
    write_persisted_auth_mechanism(AuthMechanism.OIDC, path=path)

    def _fail_unlink(self: Path, *args: object, **kwargs: object) -> None:
        raise PermissionError("read-only filesystem")

    monkeypatch.setattr(Path, "unlink", _fail_unlink)
    # Must not raise.
    clear_persisted_auth_mechanism(path=path)


def test_persisted_mechanism_wins_over_rollout_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "auth_mechanism.json"
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    assert effective_cli_auth_mechanism(path) is AuthMechanism.API_KEY

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    assert effective_cli_auth_mechanism(path) is AuthMechanism.OIDC

    # Persisted API-key selection stays API-key even when the rollout flag is on.
    write_persisted_auth_mechanism(AuthMechanism.API_KEY, path=path)
    assert effective_cli_auth_mechanism(path) is AuthMechanism.API_KEY

    # Persisted OIDC selection stays OIDC even when the rollout flag turns off.
    write_persisted_auth_mechanism(AuthMechanism.OIDC, path=path)
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    assert effective_cli_auth_mechanism(path) is AuthMechanism.OIDC


def test_malformed_or_unknown_mechanism_file_is_ignored(tmp_path: Path) -> None:
    path = tmp_path / "auth_mechanism.json"
    path.write_text("{not valid json", encoding="utf-8")
    assert read_persisted_auth_mechanism(path) is None

    path.write_text('{"version": 1, "mechanism": "unknown"}\n', encoding="utf-8")
    assert read_persisted_auth_mechanism(path) is None

    path.write_text("[]", encoding="utf-8")
    assert read_persisted_auth_mechanism(path) is None


def test_read_persisted_auth_mechanism_uses_file_signature_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "auth_mechanism.json"
    write_persisted_auth_mechanism(AuthMechanism.OIDC, path=path)
    reads = [0]
    original_read_text = Path.read_text

    def _counting_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self == path:
            reads[0] += 1
        return original_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", _counting_read_text)
    assert read_persisted_auth_mechanism(path) is AuthMechanism.OIDC
    assert read_persisted_auth_mechanism(path) is AuthMechanism.OIDC
    assert reads[0] == 0

    # Replacing the file updates the signature and invalidates the cache.
    write_persisted_auth_mechanism(AuthMechanism.API_KEY, path=path)
    assert read_persisted_auth_mechanism(path) is AuthMechanism.API_KEY


def test_legacy_upgrade_preserves_dotenv_api_key_when_oidc_flag_turns_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Legacy API-key user with ~/.vibe/.env (and no auth_mechanism.json) is
    not silently switched to OIDC when the rollout flag turns on.
    """
    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = tmp_path / ".env"
    env_file.write_text("MISTRAL_API_KEY=legacy-dotenv-key\n", encoding="utf-8")
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.API_KEY
    )


def test_legacy_upgrade_preserves_keyring_api_key_when_oidc_flag_turns_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Legacy API-key user with a keyring key (and no auth_mechanism.json or
    OIDC tokens) is not silently switched to OIDC when the rollout flag turns on.
    """
    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = tmp_path / ".env"
    backend = FakeKeyring()
    backend.store[_API_KEY_SLOT] = "legacy-keyring-key"
    keyring.set_keyring(backend)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.API_KEY
    )


def test_legacy_keyring_api_key_preserved_when_oidc_slot_is_mismatched_or_corrupt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A mismatched-issuer or corrupt OIDC keyring entry must not flip a legacy
    keyring API-key user to OIDC when the rollout flag turns on.
    """
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache

    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = tmp_path / ".env"
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    # 1. Mismatched issuer in OIDC slot.
    config = OidcConfig.from_env(require_flag=False)
    mismatched = OidcTokens(
        issuer="https://other-issuer.example",
        client_id=config.client_id,
        audience=config.audience,
        subject="user",
        access_token=SecretStr("access"),
        refresh_token=SecretStr("refresh"),
        id_token=SecretStr("id-token"),
        expires_at=time.time() + 3600,
    ).model_dump_json()
    backend = FakeKeyring()
    backend.store[_API_KEY_SLOT] = "legacy-keyring-key"
    backend.store[_OIDC_SLOT] = mismatched
    keyring.set_keyring(backend)
    clear_oidc_token_cache()

    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.API_KEY
    )
    # Mismatched OIDC settings are indeterminate: infer API_KEY for this run
    # without locking it into auth_mechanism.json.
    assert not mechanism_path.exists()

    # 2. Corrupt OIDC slot (raises OidcStorageError).
    backend.store[_OIDC_SLOT] = "not-valid-json"
    clear_oidc_token_cache()

    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.API_KEY
    )
    assert not mechanism_path.exists()


def test_legacy_upgrade_preserves_stored_oidc_session_when_flag_turns_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Existing OIDC user without auth_mechanism.json keeps OIDC when the
    rollout flag is rolled back, and migrates the inferred choice once to disk.
    """
    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = tmp_path / ".env"
    backend = FakeKeyring()
    backend.store[_OIDC_SLOT] = _oidc_tokens_json()
    keyring.set_keyring(backend)
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.OIDC
    )
    assert read_persisted_auth_mechanism(mechanism_path) is AuthMechanism.OIDC


def test_legacy_shell_exported_api_key_stays_api_key_without_persisting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A user with only an exported shell ``MISTRAL_API_KEY`` and no
    ``auth_mechanism.json`` or OIDC session stays in API-key mode when the
    rollout flag turns on, instead of switching to OIDC and hitting
    ``ConflictingAuthMechanismError``. Because shell exports are ephemeral,
    the inferred choice is NOT written to ``auth_mechanism.json``.
    """
    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = tmp_path / ".env"
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-only-key")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.API_KEY
    )
    assert not mechanism_path.exists()
    assert read_persisted_auth_mechanism(mechanism_path) is None

    # Once the shell export is removed, the user gets the rollout-flag default.
    monkeypatch.delenv("MISTRAL_API_KEY")
    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.OIDC
    )


def test_legacy_shell_key_does_not_override_stored_oidc_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """If an OIDC session is already stored in keyring and no
    ``auth_mechanism.json`` exists yet, a shell-exported key does not switch
    the user back to API-key mode.
    """
    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = tmp_path / ".env"
    backend = FakeKeyring()
    backend.store[_OIDC_SLOT] = _oidc_tokens_json()
    keyring.set_keyring(backend)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.OIDC
    )


def test_durable_legacy_inference_migrates_once_and_skips_repeat_keyring_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Inferring a mechanism from durable state (keyring / ``.env``) writes
    ``auth_mechanism.json`` once so subsequent calls do not re-probe keyring
    and cannot silently flip to OIDC if keyring is later locked.
    """
    from keyring.errors import KeyringError

    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = tmp_path / ".env"
    backend = FakeKeyring()
    backend.store[_API_KEY_SLOT] = "legacy-keyring-key"
    keyring.set_keyring(backend)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.API_KEY
    )
    assert read_persisted_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY

    # Even if keyring later fails/locks, the persisted file keeps API_KEY
    # without touching keyring again.
    def _fail_probe(_env_key: str) -> str | None:
        raise KeyringError("keyring locked")

    monkeypatch.setattr("vibe.utils.keyring.probe_api_key_from_keyring", _fail_probe)
    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.API_KEY
    )


def test_durable_legacy_inference_survives_read_only_filesystem(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A read-only ``$VIBE_HOME`` must not break legacy inference when the
    one-time migration write fails with ``OSError``.
    """
    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = tmp_path / ".env"
    env_file.write_text("MISTRAL_API_KEY=legacy-dotenv-key\n", encoding="utf-8")
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    def _fail_write(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("read-only filesystem")

    monkeypatch.setattr(
        "vibe.setup.auth._auth_mechanism.write_persisted_auth_mechanism", _fail_write
    )
    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.API_KEY
    )


def test_locked_keyring_with_dotenv_key_does_not_persist_api_key_mechanism(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When the keyring is locked (``OidcStorageError``), a user with both a
    ``.env`` API key and a stored OIDC session gets ``API_KEY`` for this run
    without locking ``api_key`` into ``auth_mechanism.json``; once the keyring
    unlocks, the stored OIDC session is detected and persisted.
    """
    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcStorageError,
        clear_oidc_token_cache,
    )

    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = tmp_path / ".env"
    env_file.write_text("MISTRAL_API_KEY=legacy-dotenv-key\n", encoding="utf-8")
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    def _locked_load(self: OidcCredentialStore) -> OidcTokens | None:
        raise OidcStorageError("Could not read OIDC credentials from keyring")

    monkeypatch.setattr(OidcCredentialStore, "_load", _locked_load)
    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.API_KEY
    )
    assert not mechanism_path.exists()
    assert read_persisted_auth_mechanism(mechanism_path) is None

    # Keyring unlocks and reveals a matching OIDC session: now OIDC wins and persists.
    monkeypatch.undo()
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    backend = FakeKeyring()
    backend.store[_OIDC_SLOT] = _oidc_tokens_json()
    keyring.set_keyring(backend)
    clear_oidc_token_cache()

    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.OIDC
    )
    assert read_persisted_auth_mechanism(mechanism_path) is AuthMechanism.OIDC


def test_clear_empty_oidc_slot_with_dotenv_key_persists_api_key_mechanism(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When ``OidcCredentialStore._load()`` cleanly returns ``None`` (keyring
    readable and empty), a ``.env`` ``MISTRAL_API_KEY`` infers and persists
    ``api_key`` into ``auth_mechanism.json``.
    """
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache

    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = tmp_path / ".env"
    env_file.write_text("MISTRAL_API_KEY=legacy-dotenv-key\n", encoding="utf-8")
    backend = FakeKeyring()
    keyring.set_keyring(backend)
    clear_oidc_token_cache()
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    assert (
        effective_cli_auth_mechanism(mechanism_path, env_path=env_file)
        is AuthMechanism.API_KEY
    )
    assert mechanism_path.exists()
    assert read_persisted_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY
    assert read_persisted_auth_mechanism_with_source(
        mechanism_path
    ) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.INFERRED
    )


def test_auth_mechanism_source_distinguishes_explicit_inferred_default_and_legacy_v1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Persisted files carry their provenance (explicit vs inferred), pre-source
    v1 files decode as ``unknown``, and unpersisted fallbacks decode as ``default``.
    """
    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = tmp_path / ".env"
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)

    assert resolve_cli_auth_mechanism(
        mechanism_path, env_path=env_file
    ) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.DEFAULT
    )

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    assert resolve_cli_auth_mechanism(
        mechanism_path, env_path=env_file
    ) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.OIDC, source=AuthMechanismSource.DEFAULT
    )

    # Pre-existing v1 file written before ``source`` was added stays readable.
    mechanism_path.write_text(
        '{"version": 1, "mechanism": "api_key"}\n', encoding="utf-8"
    )
    assert resolve_cli_auth_mechanism(
        mechanism_path, env_path=env_file
    ) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.UNKNOWN
    )

    # Explicit write records ``source="explicit"``.
    write_persisted_auth_mechanism(AuthMechanism.OIDC, path=mechanism_path)
    assert resolve_cli_auth_mechanism(
        mechanism_path, env_path=env_file
    ) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.OIDC, source=AuthMechanismSource.EXPLICIT
    )

    # Shell-exported key with OIDC flag on infers ``api_key`` without persisting.
    clear_persisted_auth_mechanism(path=mechanism_path)
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")
    assert resolve_cli_auth_mechanism(
        mechanism_path, env_path=env_file
    ) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.INFERRED
    )
    assert not mechanism_path.exists()
