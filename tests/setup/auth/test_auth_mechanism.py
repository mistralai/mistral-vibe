"""Unit tests for persisted CLI auth mechanism selection."""

from __future__ import annotations

import os
from pathlib import Path
import threading
import time

import keyring
from pydantic import SecretStr
import pytest

from tests.stubs.fake_keyring import FakeKeyring
from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    AuthMechanismSource,
    ResolvedAuthMechanism,
    clear_persisted_auth_mechanism,
    effective_cli_auth_mechanism,
    has_configured_cli_oidc,
    has_explicit_shell_api_key,
    read_persisted_auth_mechanism,
    read_persisted_auth_mechanism_with_source,
    resolve_cli_auth_mechanism,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth._oidc_config import OidcConfig
from vibe.setup.auth._oidc_credentials import OidcTokens

_OIDC_SLOT = ("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")
_API_KEY_SLOT = ("ai.mistral.vibe", "MISTRAL_API_KEY")


def _vibe_home_env_file() -> Path:
    """``$VIBE_HOME/.env``, the file resolution reads, with its directory."""
    path = GLOBAL_ENV_FILE.path
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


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
    # Default mode is best-effort and must not raise.
    clear_persisted_auth_mechanism(path=path)
    # Opt-in strict mode surfaces the deletion failure.
    with pytest.raises(PermissionError, match="read-only filesystem"):
        clear_persisted_auth_mechanism(path=path, raise_on_error=True)


def test_persisted_mechanism_wins_over_rollout_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "auth_mechanism.json"
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    assert effective_cli_auth_mechanism(path) is AuthMechanism.OIDC

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    assert effective_cli_auth_mechanism(path) is AuthMechanism.API_KEY

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    assert effective_cli_auth_mechanism(path) is AuthMechanism.OIDC

    # Persisted API-key selection stays API-key even when the rollout flag is on.
    write_persisted_auth_mechanism(AuthMechanism.API_KEY, path=path)
    assert effective_cli_auth_mechanism(path) is AuthMechanism.API_KEY

    # Persisted OIDC selection stays OIDC even when the rollout flag turns off.
    write_persisted_auth_mechanism(AuthMechanism.OIDC, path=path)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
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
    env_file = _vibe_home_env_file()
    env_file.write_text("MISTRAL_API_KEY=legacy-dotenv-key\n", encoding="utf-8")
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY


def test_legacy_upgrade_preserves_keyring_api_key_when_oidc_flag_turns_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Legacy API-key user with a keyring key (and no auth_mechanism.json or
    OIDC tokens) is not silently switched to OIDC when the rollout flag turns on.
    """
    mechanism_path = tmp_path / "auth_mechanism.json"
    backend = FakeKeyring()
    backend.store[_API_KEY_SLOT] = "legacy-keyring-key"
    keyring.set_keyring(backend)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY


def test_legacy_keyring_api_key_preserved_when_oidc_slot_is_mismatched_or_corrupt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A mismatched-issuer or corrupt OIDC keyring entry must not flip a legacy
    keyring API-key user to OIDC when the rollout flag turns on.
    """
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache

    mechanism_path = tmp_path / "auth_mechanism.json"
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

    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY
    # Mismatched OIDC settings are indeterminate: infer API_KEY for this run
    # without locking it into auth_mechanism.json.
    assert not mechanism_path.exists()

    # 2. Corrupt OIDC slot (raises OidcStorageError).
    backend.store[_OIDC_SLOT] = "not-valid-json"
    clear_oidc_token_cache()

    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY
    assert not mechanism_path.exists()


def test_legacy_upgrade_preserves_stored_oidc_session_when_flag_turns_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Existing OIDC user without auth_mechanism.json keeps OIDC when the
    rollout flag is rolled back, and migrates the inferred choice once to disk.
    """
    mechanism_path = tmp_path / "auth_mechanism.json"
    backend = FakeKeyring()
    backend.store[_OIDC_SLOT] = _oidc_tokens_json()
    keyring.set_keyring(backend)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.OIDC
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-only-key")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY
    assert not mechanism_path.exists()
    assert read_persisted_auth_mechanism(mechanism_path) is None

    # Once the shell export is removed, the user gets the rollout-flag default.
    monkeypatch.delenv("MISTRAL_API_KEY")
    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.OIDC


def test_explicit_shell_key_overrides_stored_and_persisted_oidc_without_persisting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An explicit process/editor ``MISTRAL_API_KEY`` overrides both an
    unpersisted legacy OIDC session and persisted ``auth_mechanism.json = oidc``
    for that process without creating or modifying ``auth_mechanism.json``.
    """
    mechanism_path = tmp_path / "auth_mechanism.json"
    backend = FakeKeyring()
    backend.store[_OIDC_SLOT] = _oidc_tokens_json()
    keyring.set_keyring(backend)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-api-key")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    # Unpersisted stored OIDC session: explicit shell key wins without persisting.
    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY
    assert not mechanism_path.exists()

    # Persisted auth_mechanism.json = oidc: explicit shell key wins ephemerally
    # and leaves auth_mechanism.json untouched.
    write_persisted_auth_mechanism(AuthMechanism.OIDC, path=mechanism_path)
    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY
    assert has_configured_cli_oidc(mechanism_path) is True
    assert read_persisted_auth_mechanism(mechanism_path) is AuthMechanism.OIDC

    # Removing the explicit shell key restores persisted OIDC immediately.
    monkeypatch.delenv("MISTRAL_API_KEY")
    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.OIDC
    assert has_configured_cli_oidc(mechanism_path) is True


def test_persisted_oidc_ignores_dotenv_origin_api_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A leftover ``~/.vibe/.env`` ``MISTRAL_API_KEY`` value (recorded via
    ``env_value_origin``) does not override persisted OIDC.
    """
    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin

    mechanism_path = tmp_path / "auth_mechanism.json"
    write_persisted_auth_mechanism(AuthMechanism.OIDC, path=mechanism_path)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "leftover-stored-key")
    record_env_value_origin(
        "MISTRAL_API_KEY", "leftover-stored-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
    )
    try:
        assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.OIDC
    finally:
        forget_env_value_origin("MISTRAL_API_KEY")


def test_legacy_oidc_session_ignores_a_signed_out_dotenv_key_left_in_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A ``MISTRAL_API_KEY`` loaded from ``$VIBE_HOME/.env`` at start stays in
    the process environment after a sign-out removed it from the file; it does
    not hide the stored OIDC session when the rollout flag is off.
    """
    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin

    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = _vibe_home_env_file()
    env_file.write_text("", encoding="utf-8")
    backend = FakeKeyring()
    backend.store[_OIDC_SLOT] = _oidc_tokens_json()
    keyring.set_keyring(backend)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("MISTRAL_API_KEY", "signed-out-key")
    record_env_value_origin(
        "MISTRAL_API_KEY", "signed-out-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
    )
    try:
        assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.OIDC
    finally:
        forget_env_value_origin("MISTRAL_API_KEY")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
def test_legacy_inference_never_opens_a_fifo_dotenv_loaded_at_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A FIFO ``$VIBE_HOME/.env`` (a 1Password environment file) loaded at
    start is not opened again, which would block: the value loaded from it
    answers, and keeps the API key.
    """
    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin

    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = _vibe_home_env_file()
    os.mkfifo(env_file)
    backend = FakeKeyring()
    backend.store[_OIDC_SLOT] = _oidc_tokens_json()
    keyring.set_keyring(backend)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("MISTRAL_API_KEY", "fifo-key")
    record_env_value_origin(
        "MISTRAL_API_KEY", "fifo-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
    )
    resolved: list[AuthMechanism] = []
    check = threading.Thread(
        target=lambda: resolved.append(effective_cli_auth_mechanism(mechanism_path)),
        daemon=True,
    )
    try:
        check.start()
        check.join(timeout=5)
        blocked = check.is_alive()
    finally:
        forget_env_value_origin("MISTRAL_API_KEY")
        if check.is_alive():
            with env_file.open("w"):
                pass
            check.join(timeout=5)

    assert not blocked
    assert resolved == [AuthMechanism.API_KEY]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
def test_legacy_inference_with_the_oidc_flag_never_opens_a_fifo_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With the rollout flag on, a FIFO ``$VIBE_HOME/.env`` loaded at start is
    not opened again either: its start value keeps the legacy API key.
    """
    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin

    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = _vibe_home_env_file()
    os.mkfifo(env_file)
    keyring.set_keyring(FakeKeyring())
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("MISTRAL_API_KEY", "fifo-key")
    record_env_value_origin(
        "MISTRAL_API_KEY", "fifo-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
    )
    resolved: list[AuthMechanism] = []
    check = threading.Thread(
        target=lambda: resolved.append(effective_cli_auth_mechanism(mechanism_path)),
        daemon=True,
    )
    try:
        check.start()
        check.join(timeout=5)
        blocked = check.is_alive()
    finally:
        forget_env_value_origin("MISTRAL_API_KEY")
        if check.is_alive():
            with env_file.open("w"):
                pass
            check.join(timeout=5)

    assert not blocked
    assert resolved == [AuthMechanism.API_KEY]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
def test_legacy_inference_reads_an_unreadable_dotenv_as_resolution_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A blank value loaded at start from a ``.env`` that cannot be read again
    is still a key to resolution, which sends it: legacy inference counts it
    the same way, through ``env_file_value``, instead of stripping it.
    """
    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin
    from vibe.utils.api_keys import ApiKeySource, resolve_api_key_with_origin

    mechanism_path = tmp_path / "auth_mechanism.json"
    os.mkfifo(_vibe_home_env_file())
    keyring.set_keyring(FakeKeyring())
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("MISTRAL_API_KEY", "   ")
    record_env_value_origin("MISTRAL_API_KEY", "   ", EnvValueOrigin.VIBE_HOME_ENV_FILE)
    try:
        resolved = resolve_api_key_with_origin("MISTRAL_API_KEY", allow_oidc=False)
        mechanism = effective_cli_auth_mechanism(mechanism_path)
    finally:
        forget_env_value_origin("MISTRAL_API_KEY")

    assert resolved is not None
    assert resolved[1].source is ApiKeySource.ENV_FILE
    assert mechanism is AuthMechanism.API_KEY


def test_durable_legacy_inference_migrates_once_and_skips_repeat_keyring_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Inferring a mechanism from durable state (keyring / ``.env``) writes
    ``auth_mechanism.json`` once so subsequent calls do not re-probe keyring
    and cannot silently flip to OIDC if keyring is later locked.
    """
    from keyring.errors import KeyringError

    mechanism_path = tmp_path / "auth_mechanism.json"
    backend = FakeKeyring()
    backend.store[_API_KEY_SLOT] = "legacy-keyring-key"
    keyring.set_keyring(backend)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY
    assert read_persisted_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY

    # Even if keyring later fails/locks, the persisted file keeps API_KEY
    # without touching keyring again.
    def _fail_probe(_env_key: str) -> bool:
        raise KeyringError("keyring locked")

    monkeypatch.setattr("vibe.utils.keyring.keyring_has_api_key", _fail_probe)
    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY


def test_legacy_inference_tells_a_legacy_keychain_key_without_reading_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """macOS asks the user to let ``security`` read the legacy ``vibe`` item,
    which Python keyring wrote, and asks again on every start once denied
    (DSK-3257). Telling that the item exists needs no read of its secret.
    """
    import subprocess

    import vibe.utils.keyring as keyring_utils

    real_run = subprocess.run
    secret_reads: list[str] = []

    def _security(args: list[str], **kwargs: object) -> object:
        if args[0] != "/usr/bin/security":
            return real_run(args, **kwargs)  # type: ignore[call-overload]
        service = args[args.index("-s") + 1]
        account = args[args.index("-a") + 1]
        if (service, account) == ("vibe", "MISTRAL_API_KEY"):
            if "-w" not in args:
                return subprocess.CompletedProcess(args, 0, stdout="attributes\n")
            secret_reads.append(service)
            # The user denied the dialog.
            raise subprocess.CalledProcessError(128, args)
        raise subprocess.CalledProcessError(
            44, args, stderr="The specified item could not be found in the keychain."
        )

    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)
    monkeypatch.setattr(keyring_utils.subprocess, "run", _security)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    mechanism_path = tmp_path / "auth_mechanism.json"

    mechanism = effective_cli_auth_mechanism(mechanism_path)

    assert secret_reads == []
    assert mechanism is AuthMechanism.API_KEY
    assert read_persisted_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY


def test_durable_legacy_inference_survives_read_only_filesystem(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A read-only ``$VIBE_HOME`` must not break legacy inference when the
    one-time migration write fails with ``OSError``.
    """
    mechanism_path = tmp_path / "auth_mechanism.json"
    env_file = _vibe_home_env_file()
    env_file.write_text("MISTRAL_API_KEY=legacy-dotenv-key\n", encoding="utf-8")
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    def _fail_write(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("read-only filesystem")

    monkeypatch.setattr(
        "vibe.setup.auth._auth_mechanism.write_persisted_auth_mechanism", _fail_write
    )
    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY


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
    env_file = _vibe_home_env_file()
    env_file.write_text("MISTRAL_API_KEY=legacy-dotenv-key\n", encoding="utf-8")
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    def _locked_load(self: OidcCredentialStore) -> OidcTokens | None:
        raise OidcStorageError("Could not read OIDC credentials from keyring")

    with monkeypatch.context() as locked:
        locked.setattr(OidcCredentialStore, "_load", _locked_load)
        assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY
        assert not mechanism_path.exists()
        assert read_persisted_auth_mechanism(mechanism_path) is None

    # Keyring unlocks and reveals a matching OIDC session: now OIDC wins and persists.
    backend = FakeKeyring()
    backend.store[_OIDC_SLOT] = _oidc_tokens_json()
    keyring.set_keyring(backend)
    clear_oidc_token_cache()

    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.OIDC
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
    env_file = _vibe_home_env_file()
    env_file.write_text("MISTRAL_API_KEY=legacy-dotenv-key\n", encoding="utf-8")
    backend = FakeKeyring()
    keyring.set_keyring(backend)
    clear_oidc_token_cache()
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY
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
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)

    assert resolve_cli_auth_mechanism(mechanism_path) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.OIDC, source=AuthMechanismSource.DEFAULT
    )

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    assert resolve_cli_auth_mechanism(mechanism_path) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.DEFAULT
    )

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    assert resolve_cli_auth_mechanism(mechanism_path) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.OIDC, source=AuthMechanismSource.DEFAULT
    )

    # Pre-existing v1 file written before ``source`` was added stays readable.
    mechanism_path.write_text(
        '{"version": 1, "mechanism": "api_key"}\n', encoding="utf-8"
    )
    assert resolve_cli_auth_mechanism(mechanism_path) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.UNKNOWN
    )

    # Explicit write records ``source="explicit"``.
    write_persisted_auth_mechanism(AuthMechanism.OIDC, path=mechanism_path)
    assert resolve_cli_auth_mechanism(mechanism_path) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.OIDC, source=AuthMechanismSource.EXPLICIT
    )

    # Shell-exported key with OIDC flag on infers ``api_key`` without persisting.
    clear_persisted_auth_mechanism(path=mechanism_path)
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")
    assert resolve_cli_auth_mechanism(mechanism_path) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.INFERRED
    )
    assert not mechanism_path.exists()


@pytest.mark.parametrize("raw_value", ["", "   ", "\t\n"])
def test_blank_or_whitespace_shell_api_key_does_not_override_persisted_oidc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_value: str
) -> None:
    """Empty or whitespace-only ``MISTRAL_API_KEY`` values are ignored and do
    not override a persisted OIDC session into API-key mode.
    """
    mechanism_path = tmp_path / "auth_mechanism.json"
    write_persisted_auth_mechanism(AuthMechanism.OIDC, path=mechanism_path)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", raw_value)

    assert has_explicit_shell_api_key("MISTRAL_API_KEY") is False
    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.OIDC


def test_has_configured_cli_oidc_fresh_flag_on_and_legacy_unpersisted_under_shell_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``has_configured_cli_oidc()`` reflects the configured (non-ephemeral)
    mechanism without writing ``auth_mechanism.json``, even when an explicit
    shell ``MISTRAL_API_KEY`` overrides ``effective_cli_auth_mechanism()``:
    - Fresh install with ``VIBE_CLI_OIDC_ENABLED=true`` -> ``True``.
    - Legacy unpersisted OIDC session in keyring (no ``auth_mechanism.json``)
      -> ``True`` both with flag on and with flag off.
    """
    mechanism_path = tmp_path / "auth_mechanism.json"
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-key")

    # 1. Fresh install, flag on + exported shell key.
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY
    assert has_configured_cli_oidc(mechanism_path) is True
    assert not mechanism_path.exists()

    # 2. Legacy unpersisted OIDC session in keyring, flag on and flag off.
    backend = FakeKeyring()
    backend.store[_OIDC_SLOT] = _oidc_tokens_json()
    keyring.set_keyring(backend)

    assert has_configured_cli_oidc(mechanism_path) is True
    assert not mechanism_path.exists()

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    assert effective_cli_auth_mechanism(mechanism_path) is AuthMechanism.API_KEY
    assert has_configured_cli_oidc(mechanism_path) is True
    assert not mechanism_path.exists()


def test_per_run_session_key_keeps_stored_oidc_without_mechanism_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With OIDC enabled and no ``auth_mechanism.json``, a per-run
    ``MISTRAL_API_KEY`` in ``session_credentials`` infers ``api_key`` on a clean
    host, but preserves ``oidc`` when a matching OIDC session is stored.
    """
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
    from vibe.utils.api_keys import session_credentials

    mechanism_path = tmp_path / "auth_mechanism.json"
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)

    backend = FakeKeyring()
    keyring.set_keyring(backend)
    clear_oidc_token_cache()

    with session_credentials({"MISTRAL_API_KEY": "per-run-key"}):
        assert resolve_cli_auth_mechanism(mechanism_path) == ResolvedAuthMechanism(
            mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.INFERRED
        )

        backend.store[_OIDC_SLOT] = _oidc_tokens_json()
        clear_oidc_token_cache()
        assert resolve_cli_auth_mechanism(mechanism_path) == ResolvedAuthMechanism(
            mechanism=AuthMechanism.OIDC, source=AuthMechanismSource.DEFAULT
        )
    assert has_configured_cli_oidc(mechanism_path) is True
    assert not mechanism_path.exists()

    # With the rollout flag explicitly disabled, a per-run session key does
    # not mutate the default API_KEY source or re-probe OIDC storage.
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    backend.store.clear()
    clear_oidc_token_cache()
    with session_credentials({"MISTRAL_API_KEY": "per-run-key"}):
        assert resolve_cli_auth_mechanism(mechanism_path) == ResolvedAuthMechanism(
            mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.DEFAULT
        )
    assert not mechanism_path.exists()


def test_ignore_shell_api_key_round_trip_omission_and_reset(tmp_path: Path) -> None:
    import json

    path = tmp_path / "auth_mechanism.json"

    # Default write omits ignore_shell_api_key to keep files minimal.
    write_persisted_auth_mechanism(AuthMechanism.OIDC, path=path)
    raw_default = json.loads(path.read_text(encoding="utf-8"))
    assert raw_default == {"version": 1, "mechanism": "oidc", "source": "explicit"}
    assert read_persisted_auth_mechanism_with_source(path) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.OIDC,
        source=AuthMechanismSource.EXPLICIT,
        ignore_shell_api_key=False,
    )

    # Explicit OIDC with ignore_shell_api_key=True persists the field.
    write_persisted_auth_mechanism(
        AuthMechanism.OIDC, ignore_shell_api_key=True, path=path
    )
    raw_ignore = json.loads(path.read_text(encoding="utf-8"))
    assert raw_ignore == {
        "version": 1,
        "mechanism": "oidc",
        "source": "explicit",
        "ignore_shell_api_key": True,
    }
    assert read_persisted_auth_mechanism_with_source(path) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.OIDC,
        source=AuthMechanismSource.EXPLICIT,
        ignore_shell_api_key=True,
    )

    # Writing API_KEY resets/omits ignore_shell_api_key even if True is passed.
    write_persisted_auth_mechanism(
        AuthMechanism.API_KEY, ignore_shell_api_key=True, path=path
    )
    raw_api_key = json.loads(path.read_text(encoding="utf-8"))
    assert "ignore_shell_api_key" not in raw_api_key
    assert read_persisted_auth_mechanism_with_source(path) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.API_KEY,
        source=AuthMechanismSource.EXPLICIT,
        ignore_shell_api_key=False,
    )

    # Non-boolean or legacy v1 files default ignore_shell_api_key to False.
    path.write_text(
        '{"version": 1, "mechanism": "oidc", "source": "explicit", "ignore_shell_api_key": "true"}\n',
        encoding="utf-8",
    )
    assert read_persisted_auth_mechanism_with_source(path) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.OIDC,
        source=AuthMechanismSource.EXPLICIT,
        ignore_shell_api_key=False,
    )


def test_explicit_oidc_with_ignore_shell_api_key_precedence_rules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from vibe.setup.auth._auth_mechanism import AUTH_MECHANISM_ENV_VAR

    path = tmp_path / "auth_mechanism.json"
    for var in (
        "CI",
        "GITHUB_ACTIONS",
        "BUILDKITE",
        "GITLAB_CI",
        "JENKINS_URL",
        "CIRCLECI",
        "TF_BUILD",
        AUTH_MECHANISM_ENV_VAR,
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")

    write_persisted_auth_mechanism(
        AuthMechanism.OIDC, ignore_shell_api_key=True, path=path
    )

    # Interactive CLI / ACP / default entrypoint: OIDC wins over shell key.
    for ep in (None, "cli", "acp"):
        assert resolve_cli_auth_mechanism(path, entrypoint=ep) == ResolvedAuthMechanism(
            mechanism=AuthMechanism.OIDC,
            source=AuthMechanismSource.EXPLICIT,
            ignore_shell_api_key=True,
        )

    # Non-interactive programmatic (`vibe -p`): shell MISTRAL_API_KEY still wins.
    assert resolve_cli_auth_mechanism(
        path, entrypoint="programmatic"
    ) == ResolvedAuthMechanism(
        mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.INFERRED
    )

    # CI environments: shell MISTRAL_API_KEY still wins.
    with monkeypatch.context() as mp:
        mp.setenv("CI", "1")
        assert resolve_cli_auth_mechanism(
            path, entrypoint="cli"
        ) == ResolvedAuthMechanism(
            mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.INFERRED
        )

    # Explicit VIBE_AUTH_MECHANISM=api_key override: API_KEY wins without mutating disk.
    with monkeypatch.context() as mp:
        mp.setenv(AUTH_MECHANISM_ENV_VAR, "api_key")
        assert resolve_cli_auth_mechanism(
            path, entrypoint="cli"
        ) == ResolvedAuthMechanism(
            mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.EXPLICIT
        )
        assert read_persisted_auth_mechanism_with_source(path) == ResolvedAuthMechanism(
            mechanism=AuthMechanism.OIDC,
            source=AuthMechanismSource.EXPLICIT,
            ignore_shell_api_key=True,
        )

    # When VIBE_CLI_OIDC_ENABLED=0, shell MISTRAL_API_KEY wins.
    with monkeypatch.context() as mp:
        mp.setenv("VIBE_CLI_OIDC_ENABLED", "0")
        assert resolve_cli_auth_mechanism(
            path, entrypoint="cli"
        ) == ResolvedAuthMechanism(
            mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.INFERRED
        )

    # Non-explicit source with ignore_shell_api_key=True does NOT override shell key.
    write_persisted_auth_mechanism(
        AuthMechanism.OIDC,
        source=AuthMechanismSource.INFERRED,
        ignore_shell_api_key=True,
        path=path,
    )
    assert resolve_cli_auth_mechanism(path, entrypoint="cli") == ResolvedAuthMechanism(
        mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.INFERRED
    )

    # Clearing auth_mechanism.json restores shell MISTRAL_API_KEY immediately.
    write_persisted_auth_mechanism(
        AuthMechanism.OIDC, ignore_shell_api_key=True, path=path
    )
    assert effective_cli_auth_mechanism(path, entrypoint="cli") is AuthMechanism.OIDC
    clear_persisted_auth_mechanism(path=path)
    assert effective_cli_auth_mechanism(path, entrypoint="cli") is AuthMechanism.API_KEY


def test_is_shell_api_key_ignored_reflects_persisted_flag_and_shell_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from vibe.setup.auth._auth_mechanism import is_shell_api_key_ignored

    path = tmp_path / "auth_mechanism.json"
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    write_persisted_auth_mechanism(
        AuthMechanism.OIDC, ignore_shell_api_key=True, path=path
    )

    # No shell key -> False.
    assert is_shell_api_key_ignored("MISTRAL_API_KEY", path=path) is False
    # Explicit shell key in client environ -> True for MISTRAL_API_KEY only.
    assert (
        is_shell_api_key_ignored(
            "MISTRAL_API_KEY", path=path, environ={"MISTRAL_API_KEY": "shell-key"}
        )
        is True
    )
    assert (
        is_shell_api_key_ignored(
            "OPENAI_API_KEY", path=path, environ={"OPENAI_API_KEY": "other-key"}
        )
        is False
    )
    # Without ignore_shell_api_key=True -> False.
    write_persisted_auth_mechanism(
        AuthMechanism.OIDC, ignore_shell_api_key=False, path=path
    )
    assert (
        is_shell_api_key_ignored(
            "MISTRAL_API_KEY", path=path, environ={"MISTRAL_API_KEY": "shell-key"}
        )
        is False
    )
    # API_KEY mechanism -> False.
    write_persisted_auth_mechanism(AuthMechanism.API_KEY, path=path)
    assert (
        is_shell_api_key_ignored(
            "MISTRAL_API_KEY", path=path, environ={"MISTRAL_API_KEY": "shell-key"}
        )
        is False
    )
