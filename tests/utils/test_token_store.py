from __future__ import annotations

import configparser
import errno
import json
import logging
import os
from pathlib import Path
import stat
import sys
from typing import NoReturn

import keyring
import keyring.backends.fail
import keyring.backends.null
from pydantic import SecretStr
import pytest

from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcStorageError,
    OidcTokens,
)
from vibe.utils.file_lock import sibling_lock_path
from vibe.utils.token_store import (
    TOKEN_STORE_ENV_VAR,
    FileTokenStore,
    InvalidTokenStoreFileError,
    MemoryTokenStore,
    TokenStoreError,
    TokenStoreKind,
    UnsupportedTokenStoreVersionError,
    configured_token_store,
    has_keyring_backend,
    reset_token_store_state,
    resolve_token_store,
)


def test_configured_token_store_parses_valid_and_rejects_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    assert configured_token_store() is None

    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "  ")
    assert configured_token_store() is None

    for raw, expected in (
        ("keyring", TokenStoreKind.KEYRING),
        ("FILE", TokenStoreKind.FILE),
        (" Memory ", TokenStoreKind.MEMORY),
    ):
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, raw)
        assert configured_token_store() is expected

    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "sqlite")
    with pytest.raises(TokenStoreError, match=TOKEN_STORE_ENV_VAR):
        configured_token_store()


def test_resolve_token_store_auto_uses_keyring_when_present_and_falls_back_when_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # conftest installs _EmptyKeyring (a usable backend).
    assert has_keyring_backend() is True
    assert resolve_token_store() == (TokenStoreKind.KEYRING, False)

    # Explicit overrides take precedence even when a keyring backend exists.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    assert resolve_token_store() == (TokenStoreKind.FILE, False)
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "memory")
    assert resolve_token_store() == (TokenStoreKind.MEMORY, False)

    # Without a keyring backend (fail or null), auto falls back to file; explicit keyring does not.
    for backend in (keyring.backends.fail.Keyring(), keyring.backends.null.Keyring()):
        monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
        keyring.set_keyring(backend)
        assert has_keyring_backend() is False
        assert resolve_token_store() == (TokenStoreKind.FILE, True)

        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
        assert resolve_token_store() == (TokenStoreKind.KEYRING, False)


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(
            13, "Permission denied", "/home/user/.config/python_keyring/keyringrc.cfg"
        ),
        OSError("unreadable keyring config"),
        configparser.ParsingError("keyringrc.cfg"),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    ],
    ids=["permission_error", "os_error", "configparser_error", "unicode_error"],
)
def test_has_keyring_backend_degrades_cleanly_on_unreadable_keyring_config(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def _broken_keyring() -> object:
        raise error

    monkeypatch.setattr(keyring, "get_keyring", _broken_keyring)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)

    assert has_keyring_backend() is False
    assert resolve_token_store() == (TokenStoreKind.FILE, True)

    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    assert resolve_token_store() == (TokenStoreKind.KEYRING, False)


def test_has_keyring_backend_degrades_cleanly_on_secretstorage_and_dbus_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    class _FakeSecretStorageError(Exception):
        pass

    class _FakeDBusError(Exception):
        pass

    fake_ss = types.ModuleType("secretstorage.exceptions")
    fake_ss.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
    fake_jeepney = types.ModuleType("jeepney.wrappers")
    fake_jeepney.DBusErrorResponse = _FakeDBusError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "secretstorage.exceptions", fake_ss)
    monkeypatch.setitem(sys.modules, "jeepney.wrappers", fake_jeepney)

    for error in (
        _FakeSecretStorageError("dbus_init failed"),
        _FakeDBusError("ServiceUnknown"),
    ):
        monkeypatch.setattr(
            keyring, "get_keyring", lambda err=error: (_ for _ in ()).throw(err)
        )
        assert has_keyring_backend() is False


def test_token_store_does_not_eagerly_import_secretstorage_or_jeepney() -> None:
    import subprocess

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, vibe.utils.token_store; "
            "assert 'secretstorage' not in sys.modules; "
            "assert 'jeepney' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_file_token_store_creates_and_tightens_permissions_and_deletes_when_empty(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    home = tmp_path / "vibe-home"
    home.mkdir(mode=0o755)
    if sys.platform != "win32":
        os.chmod(home, 0o755)

    token_file = home / "tokens.json"
    # Pre-create with permissive mode to verify atomic replace tightens to 0600.
    token_file.write_text('{"version": 1, "entries": {}}', encoding="utf-8")
    if sys.platform != "win32":
        os.chmod(token_file, 0o644)

    store = FileTokenStore(lambda: token_file)
    with caplog.at_level(logging.WARNING, logger="vibe"):
        store.set("a", "val-a", warn_fallback=True)
        store.set("b", "val-b", warn_fallback=True)
        assert store.get("a", warn_fallback=True) == "val-a"

    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(home).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600

    # Fallback warning fires only once per process.
    warnings = [r for r in caplog.records if "No OS keyring backend" in r.getMessage()]
    assert len(warnings) == 1

    # No leftover temporary files.
    assert not [p for p in home.iterdir() if p.name.endswith(".tmp")]

    # Deleting one key keeps the other; deleting the last key removes the file.
    store.delete("a")
    assert store.get("a") is None
    assert store.get("b") == "val-b"
    assert token_file.exists()

    store.delete("b")
    assert not token_file.exists()
    assert store.get("b") is None

    # After reset (simulating a fresh process), warning can fire once again.
    reset_token_store_state()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="vibe"):
        store.set("c", "val-c", warn_fallback=True)
    assert (
        len([r for r in caplog.records if "No OS keyring backend" in r.getMessage()])
        == 1
    )
    assert json.loads(token_file.read_text("utf-8")) == {
        "version": 1,
        "entries": {"c": "val-c"},
    }


def test_file_token_store_rejects_corrupt_json_without_leaking_contents(
    tmp_path: Path,
) -> None:
    token_file = tmp_path / "tokens.json"
    token_file.write_text("not-json-super-secret-value", encoding="utf-8")
    store = FileTokenStore(lambda: token_file)

    with pytest.raises(InvalidTokenStoreFileError, match="invalid") as exc_info:
        store.get("k")
    assert "super-secret-value" not in str(exc_info.value)


def test_file_token_store_recover_on_corrupt_resets_and_cleans_up(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    token_file = tmp_path / "tokens.json"
    token_file.write_text("corrupt-secret-payload", encoding="utf-8")
    store = FileTokenStore(lambda: token_file, recover_on_corrupt=True)

    with caplog.at_level(logging.WARNING, logger="vibe"):
        assert store.get("k") is None
    assert "corrupt-secret-payload" not in caplog.text

    store.set("k", "recovered")
    assert store.get("k") == "recovered"

    token_file.write_text("corrupt-again", encoding="utf-8")
    store.delete("k")
    assert not token_file.exists()


@pytest.mark.parametrize("err_no", [errno.EROFS, errno.EACCES])
def test_file_token_store_get_falls_back_to_unlocked_read_on_read_only_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err_no: int
) -> None:
    token_file = tmp_path / "tokens.json"
    store = FileTokenStore(lambda: token_file)
    store.set("k", "v")

    def fail_lock(_path: Path) -> object:
        raise OSError(err_no, "read-only filesystem")

    monkeypatch.setattr(store, "_lock_for", fail_lock)
    assert store.get("k") == "v"


def test_file_token_store_delete_acquires_lock_when_lock_file_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = tmp_path / "tokens.json"
    sibling_lock_path(token_file).write_bytes(b"")
    store = FileTokenStore(lambda: token_file)

    entered = False
    original_lock = store._lock_for

    def spy_lock(path: Path):
        nonlocal entered
        entered = True
        return original_lock(path)

    monkeypatch.setattr(store, "_lock_for", spy_lock)
    store.delete("k")
    assert entered is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode/owner/symlink checks")
def test_file_token_store_get_tightens_permissive_mode_and_warns_without_secrets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    token_file = tmp_path / "tokens.json"
    token_file.write_text(
        json.dumps({"version": 1, "entries": {"k": "top-secret-value"}}),
        encoding="utf-8",
    )
    os.chmod(token_file, 0o644)

    store = FileTokenStore(lambda: token_file)
    with caplog.at_level(logging.WARNING, logger="vibe"):
        assert store.get("k") == "top-secret-value"

    assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
    assert str(token_file) in caplog.text
    assert "top-secret-value" not in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode/owner/symlink checks")
def test_file_token_store_rejects_symlinks_and_foreign_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "real.json"
    target.write_text(
        json.dumps({"version": 1, "entries": {"k": "v"}}), encoding="utf-8"
    )
    os.chmod(target, 0o600)
    link = tmp_path / "tokens.json"
    link.symlink_to(target)

    store = FileTokenStore(lambda: link)
    with pytest.raises(TokenStoreError, match="symlink"):
        store.get("k")

    # Dangling symlink is also rejected rather than treated as an empty miss.
    target.unlink()
    with pytest.raises(TokenStoreError, match="symlink"):
        store.get("k")
    link.unlink()

    # File owned by a different UID is refused.
    owned = tmp_path / "owned.json"
    owned.write_text(
        json.dumps({"version": 1, "entries": {"k": "v"}}), encoding="utf-8"
    )
    os.chmod(owned, 0o600)
    real_fstat = os.fstat

    def _foreign_fstat(fd: int) -> os.stat_result:
        st = real_fstat(fd)
        return os.stat_result((st[0], st[1], st[2], st[3], st[4] + 1, *st[5:]))

    monkeypatch.setattr(os, "fstat", _foreign_fstat)
    with pytest.raises(TokenStoreError, match="owned"):
        FileTokenStore(lambda: owned).get("k")


def test_file_token_store_recover_corrupt_on_write_keeps_fail_closed_reads_and_other_keys(
    tmp_path: Path,
) -> None:
    token_file = tmp_path / "tokens.json"
    store = FileTokenStore(lambda: token_file, recover_corrupt_on_write=True)

    store.set("file_key", "file-val")
    store.set("fallback_key", "fallback-val")
    assert store.get("file_key") == "file-val"
    assert store.get("fallback_key") == "fallback-val"

    store.delete("fallback_key")
    assert store.get("fallback_key") is None
    assert store.get("file_key") == "file-val"

    token_file.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(InvalidTokenStoreFileError):
        store.get("file_key")

    store.set("file_key", "recovered")
    assert store.get("file_key") == "recovered"

    token_file.write_text("{corrupt-again", encoding="utf-8")
    store.delete("file_key")
    assert not token_file.exists()


@pytest.mark.parametrize(
    ("single_entry", "recover_on_corrupt", "recover_corrupt_on_write"),
    [(False, True, False), (True, False, False), (False, False, True)],
    ids=["mcp_recover", "sealed_single_entry", "oidc_multi_entry"],
)
def test_file_token_store_preserves_unsupported_format_version_file(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    single_entry: bool,
    recover_on_corrupt: bool,
    recover_corrupt_on_write: bool,
) -> None:
    token_file = tmp_path / "tokens.json"
    future_payload = json.dumps({"version": 99, "entries": {"k": "future-secret"}})
    token_file.write_text(future_payload, encoding="utf-8")
    if sys.platform != "win32":
        os.chmod(token_file, 0o600)

    store = FileTokenStore(
        lambda: token_file,
        single_entry=single_entry,
        recover_on_corrupt=recover_on_corrupt,
        recover_corrupt_on_write=recover_corrupt_on_write,
    )

    with caplog.at_level(logging.WARNING, logger="vibe"):
        assert store.get("k") is None
    assert "unsupported format version" in caplog.text
    assert "future-secret" not in caplog.text
    assert token_file.read_text(encoding="utf-8") == future_payload

    with pytest.raises(UnsupportedTokenStoreVersionError):
        store.set("k", "older-write")
    assert token_file.read_text(encoding="utf-8") == future_payload

    with pytest.raises(UnsupportedTokenStoreVersionError):
        store.delete("k")
    assert token_file.read_text(encoding="utf-8") == future_payload


def test_memory_token_store_round_trip_and_reset() -> None:
    store = MemoryTokenStore("test-ns")
    assert store.get("k") is None
    store.set("k", "v")
    assert MemoryTokenStore("test-ns").get("k") == "v"
    assert MemoryTokenStore("other-ns").get("k") is None

    store.delete("k")
    assert store.get("k") is None

    store.set("k", "v2")
    reset_token_store_state()
    assert store.get("k") is None


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(
            errno.EACCES,
            "Permission denied",
            "/home/user/.config/python_keyring/keyringrc.cfg",
        ),
        OSError(errno.EIO, "Input/output error"),
        configparser.MissingSectionHeaderError("keyringrc.cfg", 1, "garbage"),
        configparser.ParsingError("keyringrc.cfg"),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    ],
    ids=[
        "permission_error",
        "os_error",
        "missing_section_header",
        "parsing_error",
        "unicode_decode_error",
    ],
)
def test_has_keyring_backend_and_resolve_token_store_handle_keyringrc_errors(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def _fail_get_keyring() -> NoReturn:
        raise error

    monkeypatch.setattr(keyring, "get_keyring", _fail_get_keyring)

    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    assert has_keyring_backend() is False
    assert resolve_token_store() == (TokenStoreKind.FILE, True)

    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    assert resolve_token_store() == (TokenStoreKind.KEYRING, False)


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX non-root directory permission checks",
)
def test_has_keyring_backend_handles_real_unreadable_and_malformed_keyringrc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTHON_KEYRING_BACKEND", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(keyring.core, "_keyring_backend", None)

    cfg_dir = tmp_path / "python_keyring"
    cfg_dir.mkdir()
    cfg_file = cfg_dir / "keyringrc.cfg"
    cfg_file.write_text("[backend]\ndefault-keyring=keyring.backends.null.Keyring\n")

    os.chmod(cfg_dir, 0o000)
    try:
        assert has_keyring_backend() is False
        assert resolve_token_store() == (TokenStoreKind.FILE, True)
    finally:
        os.chmod(cfg_dir, 0o700)

    monkeypatch.setattr(keyring.core, "_keyring_backend", None)
    cfg_file.write_text("not valid ini content\n", encoding="utf-8")
    assert has_keyring_backend() is False
    assert resolve_token_store() == (TokenStoreKind.FILE, True)

    monkeypatch.setattr(keyring.core, "_keyring_backend", None)
    cfg_file.write_bytes(b"\xff\xfe[backend]\n")
    assert has_keyring_backend() is False
    assert resolve_token_store() == (TokenStoreKind.FILE, True)


@pytest.mark.asyncio
async def test_oidc_store_falls_back_in_auto_and_fails_closed_when_forced_on_keyringrc_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))

    def _fail_get_keyring() -> NoReturn:
        raise PermissionError(
            errno.EACCES,
            "Permission denied",
            "/home/user/.config/python_keyring/keyringrc.cfg",
        )

    monkeypatch.setattr(keyring, "get_keyring", _fail_get_keyring)

    tokens = OidcTokens(
        issuer="https://auth.example.com",
        client_id="vibe-cli",
        audience="https://api.example.com",
        subject="user-1",
        access_token=SecretStr("access-token"),
        refresh_token=SecretStr("refresh-token"),
        id_token=SecretStr("id-token"),
        expires_at=4_000_000_000.0,
    )
    store = OidcCredentialStore()

    # Auto mode falls back cleanly to the 0600 file store.
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    await store.save(tokens)
    assert await store.load() == tokens
    await store.clear()
    assert await store.load() is None

    # Explicit VIBE_TOKEN_STORE=keyring fails closed with sanitized OidcStorageError.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    for op in (store.save(tokens), store.load(), store.clear()):
        with pytest.raises(OidcStorageError) as exc_info:
            await op
        message = str(exc_info.value)
        assert "keyringrc.cfg" not in message
        assert "Permission denied" not in message

    with pytest.raises(OidcStorageError) as probe_exc:
        store.has_any_stored_session()
    assert "keyringrc.cfg" not in str(probe_exc.value)
    assert "Permission denied" not in str(probe_exc.value)
