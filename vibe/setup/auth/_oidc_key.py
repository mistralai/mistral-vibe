from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import secrets
from threading import Lock

from filelock import FileLock

from vibe.utils.file_lock import sibling_lock_path
from vibe.utils.keyring import read_keyring_secret, write_keyring_secret

KEYRING_SERVICE = "ai.mistral.vibe.oidc"
_KEY_ENTRY = "cli-oidc:v1:key"
_KEY_BYTES = 32
_NONCE_BYTES = 12
_TAG_BYTES = 16
_ASSOCIATED_DATA = b"cli-oidc:v1:sealed-tokens"

_key_cache_lock = Lock()
_cached_encryption_key: bytes | None = None


def seal(plaintext: str, *, key_lock_path: Path) -> str:
    """Encrypt ``plaintext`` with the keyring key, creating the key on first use
    under ``key_lock_path``.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = secrets.token_bytes(_NONCE_BYTES)
    ciphertext = AESGCM(_load_or_create_key(key_lock_path)).encrypt(
        nonce, plaintext.encode("utf-8"), _ASSOCIATED_DATA
    )
    return base64.b64encode(nonce + ciphertext).decode("ascii")


def unseal(sealed: str) -> str | None:
    """Decrypt ``sealed``, or ``None`` when the keyring key is missing or does not
    match. Raises ``ValueError`` when ``sealed`` is not sealed data at all.
    """
    blob = base64.b64decode(sealed, validate=True)
    if len(blob) < _NONCE_BYTES + _TAG_BYTES:
        raise ValueError("Sealed data is too short")
    cached = _cached_encryption_key
    key = cached or _read_key()
    if key is None:
        return None
    if (plaintext := _decrypt(key, blob)) is not None or cached is None:
        return plaintext
    # Another process may have replaced a lost key since this one cached it.
    fresh = _read_key()
    if fresh is None or fresh == cached:
        return None
    return _decrypt(fresh, blob)


def forget_cached_encryption_key() -> None:
    _remember(None)


def _decrypt(key: bytes, blob: bytes) -> str | None:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce, ciphertext = blob[:_NONCE_BYTES], blob[_NONCE_BYTES:]
    try:
        return AESGCM(key).decrypt(nonce, ciphertext, _ASSOCIATED_DATA).decode("utf-8")
    except (InvalidTag, ValueError):
        return None


def _load_or_create_key(lock_path: Path) -> bytes:
    # Not the cached key: another process may have replaced a lost one.
    if (key := _read_key()) is not None:
        return key
    # Vibe homes share one key: two first sign-ins must not each write their
    # own, even when the caller's user-wide lock fell through unlocked.
    with _key_creation_lock(lock_path):
        if (key := _read_key()) is not None:
            return key
        key = secrets.token_bytes(_KEY_BYTES)
        write_keyring_secret(
            KEYRING_SERVICE, _KEY_ENTRY, base64.urlsafe_b64encode(key).decode("ascii")
        )
        _remember(key)
        return key


def _read_key() -> bytes | None:
    raw = read_keyring_secret(KEYRING_SERVICE, _KEY_ENTRY)
    key = _decode_key(raw) if raw is not None else None
    _remember(key)
    return key


def _decode_key(raw: str) -> bytes | None:
    try:
        key = base64.b64decode(raw, altchars=b"-_", validate=True)
    except ValueError:
        return None
    return key if len(key) == _KEY_BYTES else None


def _remember(key: bytes | None) -> None:
    global _cached_encryption_key
    with _key_cache_lock:
        _cached_encryption_key = key


@contextmanager
def _key_creation_lock(path: Path) -> Iterator[None]:
    lock = FileLock(sibling_lock_path(path), mode=0o600, is_singleton=True)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock.acquire()
    except OSError:
        # An unwritable temp dir must not block sign-in: the re-read still narrows the race.
        yield
        return
    try:
        yield
    finally:
        lock.release()


__all__ = ["KEYRING_SERVICE", "forget_cached_encryption_key", "seal", "unseal"]
