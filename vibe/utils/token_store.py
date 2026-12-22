"""Shared token-store selection and keyring-less file/memory backends.

Used by both CLI OIDC credentials and MCP OAuth tokens so headless machines,
containers, and SSH sessions without an OS keyring backend share one atomic
``0600`` JSON file store under ``$VIBE_HOME`` (``0700``), one process-local
memory store, and one ``VIBE_TOKEN_STORE`` override.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import StrEnum
import errno
import json
import os
from pathlib import Path
import stat
from threading import Lock, RLock

from filelock import FileLock
import keyring.backends.fail
import keyring.backends.null
from keyring.errors import KeyringError

from vibe.observability.logging import logger
from vibe.utils.file_lock import sibling_lock_path
from vibe.utils.io import atomic_write_bytes, ensure_private_dir
from vibe.utils.keyring import KEYRING_CONFIG_ERRORS, get_keyring_backend
from vibe.utils.platform import is_windows
from vibe.utils.session_environment import session_variables

TOKEN_STORE_ENV_VAR = "VIBE_TOKEN_STORE"
_FILE_FORMAT_VERSION = 1
_PRIVATE_FILE_MODE = 0o600
_GROUP_OTHER_MASK = 0o077


class TokenStoreKind(StrEnum):
    KEYRING = "keyring"
    FILE = "file"
    MEMORY = "memory"


class TokenStoreError(Exception):
    """Sanitized token-storage error that never exposes secret values."""


class InvalidTokenStoreFileError(TokenStoreError):
    """Token store file exists on disk but is malformed or invalid."""


class UnsupportedTokenStoreVersionError(TokenStoreError):
    """Token store file uses an unsupported format version (e.g. from a newer Vibe)."""


_fallback_warn_lock = Lock()
_fallback_warned = False

_memory_guard = Lock()
_memory_stores: dict[str, tuple[RLock, dict[str, str]]] = {}


def configured_token_store() -> TokenStoreKind | None:
    """Explicit store requested by ``VIBE_TOKEN_STORE``, or ``None`` for auto."""
    raw = session_variables().get(TOKEN_STORE_ENV_VAR, "").strip().lower()
    if not raw:
        return None
    try:
        return TokenStoreKind(raw)
    except ValueError:
        raise TokenStoreError(
            f"Invalid {TOKEN_STORE_ENV_VAR} value; expected keyring, file, or memory"
        ) from None


def has_keyring_backend() -> bool:
    """Whether ``keyring`` resolves a usable OS keyring backend."""
    try:
        backend = get_keyring_backend()
    except (ImportError, KeyringError, *KEYRING_CONFIG_ERRORS):
        return False
    return not isinstance(
        backend, (keyring.backends.fail.Keyring, keyring.backends.null.Keyring)
    )


def resolve_token_store() -> tuple[TokenStoreKind, bool]:
    """Return ``(kind, is_fallback)`` for the active token store.

    In auto mode (env unset), uses the OS keyring whenever a backend exists and
    falls back to the file store only when no keyring backend exists.
    """
    configured = configured_token_store()
    if configured is not None:
        return configured, False
    if has_keyring_backend():
        return TokenStoreKind.KEYRING, False
    return TokenStoreKind.FILE, True


def warn_file_fallback_once(path: Path) -> None:
    """Log once per process when automatically falling back to the file store."""
    global _fallback_warned
    with _fallback_warn_lock:
        if _fallback_warned:
            return
        _fallback_warned = True
    logger.warning(
        "No OS keyring backend available; storing authentication tokens in %s "
        "(mode 0600). Set %s=memory to keep tokens in memory only.",
        path,
        TOKEN_STORE_ENV_VAR,
    )


def reset_token_store_state() -> None:
    """Clear in-memory token stores and the fallback warning flag (for tests)."""
    global _fallback_warned
    with _fallback_warn_lock:
        _fallback_warned = False
    with _memory_guard:
        _memory_stores.clear()


class FileTokenStore:
    """Atomic ``0600`` JSON key-value store inside a ``0700`` parent directory."""

    def __init__(
        self,
        path_getter: Callable[[], Path],
        *,
        single_entry: bool = False,
        recover_on_corrupt: bool = False,
        recover_corrupt_on_write: bool = False,
    ) -> None:
        self._path_getter = path_getter
        self._single_entry = single_entry
        self._recover_on_corrupt = recover_on_corrupt
        self._recover_corrupt_on_write = recover_corrupt_on_write

    @property
    def path(self) -> Path:
        return self._path_getter()

    @contextmanager
    def _lock_for(self, path: Path) -> Iterator[None]:
        ensure_private_dir(path.parent)
        with FileLock(
            sibling_lock_path(path), mode=_PRIVATE_FILE_MODE, is_singleton=True
        ):
            yield

    @contextmanager
    def lock(self) -> Iterator[None]:
        with self._lock_for(self.path):
            yield

    def _read_raw_text(self, path: Path) -> str | None:
        if is_windows():
            return self._read_raw_text_windows(path)
        return self._read_raw_text_posix(path)

    def _read_raw_text_windows(self, path: Path) -> str | None:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except UnicodeDecodeError:
            raise InvalidTokenStoreFileError("Token store file is invalid") from None
        except OSError:
            raise TokenStoreError("Could not read token store file") from None

    def _validate_and_tighten_posix_fd(self, fd: int, path: Path) -> None:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise TokenStoreError("Token store path is not a regular file")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise TokenStoreError("Token store file is not owned by the current user")
        if not (stat.S_IMODE(st.st_mode) & _GROUP_OTHER_MASK):
            return
        try:
            os.fchmod(fd, _PRIVATE_FILE_MODE)
        except OSError:
            logger.warning(
                "Token store file %s has overly permissive permissions and "
                "could not be tightened to mode 0600",
                path,
            )
        else:
            logger.warning(
                "Tightened overly permissive token store file %s to mode 0600", path
            )

    def _read_raw_text_posix(self, path: Path) -> str | None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise TokenStoreError(
                    "Token store file must not be a symlink"
                ) from None
            raise TokenStoreError("Could not read token store file") from None

        try:
            self._validate_and_tighten_posix_fd(fd, path)
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                fd = -1
                return handle.read()
        except UnicodeDecodeError:
            raise InvalidTokenStoreFileError("Token store file is invalid") from None
        except TokenStoreError:
            raise
        except OSError:
            raise TokenStoreError("Could not read token store file") from None
        finally:
            if fd >= 0:
                os.close(fd)

    def _read_entries(self, path: Path) -> dict[str, str]:
        raw = self._read_raw_text(path)
        if raw is None:
            return {}
        try:
            payload = json.loads(raw)
        except ValueError:
            raise InvalidTokenStoreFileError("Token store file is invalid") from None
        if not isinstance(payload, dict):
            raise InvalidTokenStoreFileError("Token store file is invalid")
        version = payload.get("version")
        if type(version) is int and version != _FILE_FORMAT_VERSION:
            raise UnsupportedTokenStoreVersionError(
                f"Unsupported token store file format version {version} "
                f"(expected {_FILE_FORMAT_VERSION})"
            )
        if (
            version != _FILE_FORMAT_VERSION
            or not isinstance(payload.get("entries"), dict)
            or not all(
                isinstance(k, str) and isinstance(v, str)
                for k, v in payload["entries"].items()
            )
        ):
            raise InvalidTokenStoreFileError("Token store file is invalid")
        return dict(payload["entries"])

    def _write_entries(self, path: Path, entries: dict[str, str]) -> None:
        encoded = json.dumps(
            {"version": _FILE_FORMAT_VERSION, "entries": entries}, sort_keys=True
        ).encode("utf-8")
        try:
            atomic_write_bytes(path, encoded, mode=_PRIVATE_FILE_MODE)
        except OSError:
            raise TokenStoreError("Could not save token store file") from None

    def get(self, key: str, *, warn_fallback: bool = False) -> str | None:
        path = self.path
        if not path.exists() and not path.is_symlink():
            return None
        try:
            try:
                with self._lock_for(path):
                    entries = self._read_entries(path)
            except OSError as exc:
                if exc.errno in {errno.EROFS, errno.EACCES}:
                    # Atomic os.replace writes guarantee an unlocked read sees a
                    # complete file on read-only $VIBE_HOME container mounts.
                    entries = self._read_entries(path)
                else:
                    raise
        except UnsupportedTokenStoreVersionError:
            logger.warning(
                "Ignoring token store file %s with unsupported format version", path
            )
            return None
        except InvalidTokenStoreFileError:
            if self._recover_on_corrupt:
                logger.warning("Ignoring corrupt token store file %s", path)
                return None
            raise
        except OSError:
            raise TokenStoreError("Could not read token store file") from None
        value = entries.get(key)
        if value is not None and warn_fallback:
            warn_file_fallback_once(path)
        return value

    def set(self, key: str, value: str, *, warn_fallback: bool = False) -> None:
        path = self.path
        try:
            with self._lock_for(path):
                try:
                    existing = self._read_entries(path)
                except UnsupportedTokenStoreVersionError:
                    raise
                except InvalidTokenStoreFileError:
                    if (
                        not self._single_entry
                        and not self._recover_on_corrupt
                        and not self._recover_corrupt_on_write
                    ):
                        raise
                    if not self._single_entry:
                        logger.warning("Resetting corrupt token store file %s", path)
                    existing = {}
                entries: dict[str, str] = {} if self._single_entry else existing
                entries[key] = value
                self._write_entries(path, entries)
        except OSError:
            raise TokenStoreError("Could not save token store file") from None
        if warn_fallback:
            warn_file_fallback_once(path)

    def _delete_locked(self, path: Path, key: str) -> None:
        if not path.exists() and not path.is_symlink():
            return
        try:
            entries = self._read_entries(path)
        except UnsupportedTokenStoreVersionError:
            raise
        except InvalidTokenStoreFileError:
            if (
                not self._single_entry
                and not self._recover_on_corrupt
                and not self._recover_corrupt_on_write
            ):
                raise
            if not self._single_entry:
                logger.warning("Removing corrupt token store file %s", path)
            path.unlink(missing_ok=True)
            return
        if self._single_entry:
            path.unlink(missing_ok=True)
            return
        if key not in entries:
            return
        del entries[key]
        if not entries:
            path.unlink(missing_ok=True)
            return
        self._write_entries(path, entries)

    def delete(self, key: str) -> None:
        path = self.path
        if (
            not path.exists()
            and not path.is_symlink()
            and not sibling_lock_path(path).exists()
        ):
            return
        try:
            with self._lock_for(path):
                self._delete_locked(path, key)
        except OSError:
            raise TokenStoreError("Could not remove token store file") from None


class MemoryTokenStore:
    """Process-local in-memory token store (tokens vanish on process exit)."""

    def __init__(self, namespace: str) -> None:
        self._namespace = namespace

    def _slot(self) -> tuple[RLock, dict[str, str]]:
        with _memory_guard:
            slot = _memory_stores.get(self._namespace)
            if slot is None:
                slot = (RLock(), {})
                _memory_stores[self._namespace] = slot
            return slot

    def get(self, key: str) -> str | None:
        lock, entries = self._slot()
        with lock:
            return entries.get(key)

    def set(self, key: str, value: str) -> None:
        lock, entries = self._slot()
        with lock:
            entries[key] = value

    def delete(self, key: str) -> None:
        lock, entries = self._slot()
        with lock:
            entries.pop(key, None)


class LocalTokenStore:
    """Pairs a ``FileTokenStore`` and ``MemoryTokenStore`` for non-keyring dispatch."""

    def __init__(
        self,
        namespace: str,
        path_getter: Callable[[], Path],
        *,
        single_entry: bool = False,
        recover_on_corrupt: bool = False,
        recover_corrupt_on_write: bool = False,
    ) -> None:
        self.file = FileTokenStore(
            path_getter,
            single_entry=single_entry,
            recover_on_corrupt=recover_on_corrupt,
            recover_corrupt_on_write=recover_corrupt_on_write,
        )
        self.memory = MemoryTokenStore(namespace)

    def get(self, kind: TokenStoreKind, key: str, *, warn_fallback: bool) -> str | None:
        if kind is TokenStoreKind.FILE:
            return self.file.get(key, warn_fallback=warn_fallback)
        return self.memory.get(key)

    def set(
        self, kind: TokenStoreKind, key: str, value: str, *, warn_fallback: bool
    ) -> None:
        if kind is TokenStoreKind.FILE:
            self.file.set(key, value, warn_fallback=warn_fallback)
            return
        self.memory.set(key, value)

    def delete(self, kind: TokenStoreKind, key: str) -> None:
        if kind is TokenStoreKind.FILE:
            self.file.delete(key)
            return
        self.memory.delete(key)


__all__ = [
    "TOKEN_STORE_ENV_VAR",
    "FileTokenStore",
    "InvalidTokenStoreFileError",
    "LocalTokenStore",
    "MemoryTokenStore",
    "TokenStoreError",
    "TokenStoreKind",
    "UnsupportedTokenStoreVersionError",
    "configured_token_store",
    "has_keyring_backend",
    "reset_token_store_state",
    "resolve_token_store",
    "warn_file_fallback_once",
]
