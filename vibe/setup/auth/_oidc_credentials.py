from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager
from functools import partial
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import threading
from threading import RLock
import time
from typing import Literal, NamedTuple, cast

from keyring.errors import KeyringError, PasswordDeleteError
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError, field_serializer

from vibe.core.paths import OIDC_SEALED_TOKENS_FILE, OIDC_TOKENS_FILE
from vibe.observability.logging import logger
from vibe.setup.auth._oidc_config import OidcConfig, is_ssh_session
from vibe.setup.auth._oidc_key import (
    KEYRING_SERVICE as _KEYRING_SERVICE,
    forget_cached_encryption_key,
    seal,
    unseal,
)
from vibe.utils.api_keys import process_keyring_reads
from vibe.utils.file_lock import exclusive_file_lock
from vibe.utils.io import atomic_write_bytes, ensure_private_dir
from vibe.utils.keyring import (
    READ_FAILURE_TTL_SECONDS,
    delete_keyring_secret,
    read_keyring_secret,
    write_keyring_secret,
)
from vibe.utils.platform import is_windows
from vibe.utils.session_environment import (
    SessionEnvironment,
    current_session_environment,
    using_session_environment,
)
from vibe.utils.token_store import (
    TOKEN_STORE_ENV_VAR,
    FileTokenStore,
    InvalidTokenStoreFileError,
    LocalTokenStore,
    TokenStoreError,
    TokenStoreKind,
    UnsupportedTokenStoreVersionError,
    configured_token_store,
    has_keyring_backend,
    resolve_token_store,
)

_KEYRING_ENTRY = "cli-oidc:v1:tokens"
# Windows Credential Manager caps a secret at 2560 bytes, less than a bundle
# with a 4096-bit RSA id_token: Windows keeps only a key there and the bundle
# encrypted in its own file, apart from file mode's plain one so neither mode
# overwrites a session the other must still revoke. Like Codex, that makes
# Windows sessions per VIBE_HOME while the key is shared.
_SEALED_ENTRY = "cli-oidc:v1:sealed-tokens"
# Vibe 3.2.3 stored a bundle too large for Credential Manager here in plaintext.
_OVERFLOW_ENTRY = f"{_KEYRING_ENTRY}:overflow"
# On macOS over SSH in auto mode, runtime Keychain failures fall back to the
# file store under a dedicated entry key so explicit ``VIBE_TOKEN_STORE=file``
# reads ignore auto-mode fallback bundles and keyring-recovery cleanup never
# deletes an explicit file-mode entry.
_FALLBACK_ENTRY = f"{_KEYRING_ENTRY}:fallback"
_OIDC_FILE_ENTRIES = (_KEYRING_ENTRY, _FALLBACK_ENTRY, _OVERFLOW_ENTRY)
# Present on Windows while a legacy Credential Manager or 3.2.3 overflow
# bundle may remain after sign-out started; blocks migration.
_SIGN_OUT_PENDING_FILE_NAME = "oidc_tokens.sign_out_pending"
_WINDOWS_USER_DIR_NAME = "MistralVibe"
# The session's name among the keyring reads an app server's loop leaves to a
# thread (``KeyringReads``): no environment variable takes it.
_KEYRING_READS_NAME = f"{_KEYRING_SERVICE}:{_KEYRING_ENTRY}"
_DISABLE_KEYRING_ENV_VAR = "VIBE_TEST_DISABLE_KEYRING"
_CROSS_PROCESS_REFRESH_LOCK_TIMEOUT_SECONDS = 30.0
_OIDC_LOCAL_STORE = LocalTokenStore(
    "oidc", lambda: OIDC_TOKENS_FILE.path, recover_corrupt_on_write=True
)
_legacy_keyring_drop_warned = False
_ssh_fallback_warn_lock = RLock()
_ssh_fallback_warned = False
_SEALED_STORE = FileTokenStore(lambda: OIDC_SEALED_TOKENS_FILE.path, single_entry=True)
# One credential slot is shared by service instances and worker event loops.
_slot_lock = RLock()
# Lightweight lock guarding only the in-memory generation counters. Kept
# separate from ``_slot_lock`` so event-loop callers reading or bumping the
# generation never block behind worker threads waiting on the cross-process
# file lock or a slow OS keyring prompt.
_generation_lock = RLock()
_UNLOADED = object()
type _CacheKey = tuple[TokenStoreKind, Path | None, bool]
# Process-wide copy of the slot, so hot paths do not read storage each time:
# the store it was read from, and what it held. One tuple, replaced whole, so
# the app server's loop reads it without ``_slot_lock``, which a thread holds
# while it waits on a locked Keychain.
_slot: tuple[_CacheKey | None, OidcTokens | None | object] = (None, _UNLOADED)
# When a read the loop left to a thread failed, and from which store: the loop
# answers that failure until ``READ_FAILURE_TTL_SECONDS`` have passed, then
# reads again. Worker threads and the CLI read again at once, as before.
_failed_read: tuple[_CacheKey, float] | None = None
# Monotonic generation of in-process slot mutations (save, clear, take,
# conditional refresh). Used by ``save_if_current`` to serialize writes.
_slot_generation = 0
# Monotonic generation of session-invalidating mutations only (logout,
# interactive login, explicit invalidation). Benign same-session refreshes and
# tenant updates do NOT advance this counter, so concurrent workspace discovery
# or token resolution is only fenced on logout or a newer sign-in.
_session_generation = 0


def _cross_process_lock_path() -> Path:
    """Lock path scoped to the active OS user and keyring slot.

    Uses a user-owned runtime directory (``XDG_RUNTIME_DIR`` on Linux when
    available) and falls back to the OS temp directory (keyed by OS user +
    keyring slot, so processes sharing the OS keyring coordinate even when
    ``VIBE_HOME`` differs) without creating files inside ``VIBE_HOME``.
    """
    uid = os.getuid() if hasattr(os, "getuid") else os.environ.get("USERNAME", "")
    scope = f"{uid}:{_KEYRING_SERVICE}:{_KEYRING_ENTRY}"
    digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:16]
    lock_dir = _cross_process_lock_dir()
    return lock_dir / f"vibe-oidc-slot-{digest}"


def _cross_process_refresh_lock_path(kind: TokenStoreKind | None = None) -> Path:
    """Dedicated cross-process lock path for serializing OIDC token refreshes.

    Kept separate from the slot lock so holding it across a network refresh
    never blocks ``clear()``, ``take()``, ``save()``, or ``save_tenant()`` on
    ``_slot_mutex``. Scoped per backing store: beside ``OIDC_TOKENS_FILE`` when
    the bundle lives in that file, and beside ``_cross_process_lock_path()``
    when it lives in the OS keyring.
    """
    if kind is None:
        kind, _is_fallback = _active_store_backend()
    slot_file = _slot_file(kind)
    slot_path = slot_file.path if slot_file else _cross_process_lock_path()
    return slot_path.with_name(f".{slot_path.name}.refresh.lock")


def _cross_process_lock_dir() -> Path:
    """User-private directory for the cross-process lock when available."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        candidate = Path(runtime_dir)
        try:
            st = candidate.stat()
            if (
                candidate.is_dir()
                and (not hasattr(os, "getuid") or st.st_uid == os.getuid())
                and (os.name == "nt" or (st.st_mode & 0o077) == 0)
            ):
                return candidate
        except OSError:
            pass
    return Path(tempfile.gettempdir())


def is_oidc_storage_disabled() -> bool:
    if os.environ.get(_DISABLE_KEYRING_ENV_VAR) != "1":
        return False
    try:
        configured = configured_token_store()
    except TokenStoreError as exc:
        raise OidcStorageError(str(exc)) from None
    return configured in {None, TokenStoreKind.KEYRING}


def _is_storage_disabled() -> bool:
    return is_oidc_storage_disabled()


def _active_store_backend() -> tuple[TokenStoreKind, bool]:
    try:
        return resolve_token_store()
    except TokenStoreError as exc:
        raise OidcStorageError(str(exc)) from None


def _seals_bundle(kind: TokenStoreKind) -> bool:
    return kind is TokenStoreKind.KEYRING and is_windows()


def _slot_file(kind: TokenStoreKind) -> FileTokenStore | None:
    if kind is TokenStoreKind.FILE:
        return _OIDC_LOCAL_STORE.file
    return _SEALED_STORE if _seals_bundle(kind) else None


def _macos_ssh_file_fallback_is_live(kind: TokenStoreKind) -> bool:
    if sys.platform != "darwin" or kind is not TokenStoreKind.KEYRING:
        return False
    try:
        configured = configured_token_store()
    except TokenStoreError as exc:
        raise OidcStorageError(str(exc)) from None
    return configured is None and (is_ssh_session() or is_ssh_session(os.environ))


def _display_path(path: Path) -> str:
    try:
        rel = path.relative_to(Path.home())
    except (ValueError, RuntimeError):
        return str(path)
    return f"~/{rel.as_posix()}"


def _macos_ssh_fallback_notice(path: Path) -> str:
    return (
        "macOS Keychain is not available over SSH: tokens are stored in "
        f"{_display_path(path)} (0600). Set {TOKEN_STORE_ENV_VAR}=keyring "
        "to refuse this, or memory to keep them in memory only."
    )


def _warn_macos_ssh_file_fallback_once(path: Path) -> None:
    global _ssh_fallback_warned
    with _ssh_fallback_warn_lock:
        if _ssh_fallback_warned:
            return
        _ssh_fallback_warned = True
    logger.warning(
        "macOS Keychain is unavailable over SSH; storing OIDC credentials in "
        "%s (mode 0600). Set %s=keyring to require Keychain or %s=memory to "
        "keep tokens in memory only.",
        path,
        TOKEN_STORE_ENV_VAR,
        TOKEN_STORE_ENV_VAR,
    )


def reset_oidc_ssh_fallback_warning() -> None:
    """Reset the once-per-process macOS SSH file-fallback warning flag (for tests)."""
    global _ssh_fallback_warned
    with _ssh_fallback_warn_lock:
        _ssh_fallback_warned = False


_JWT_SEGMENT_COUNT = 3


def _jwt_issued_at(token: str) -> float | None:
    parts = token.split(".")
    if len(parts) != _JWT_SEGMENT_COUNT or not parts[1]:
        return None
    padding = "=" * (-len(parts[1]) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + padding))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    iat = payload.get("iat")
    if (
        isinstance(iat, (int, float))
        and not isinstance(iat, bool)
        and math.isfinite(iat)
    ):
        return float(iat)
    return None


def _fallback_supersedes_keyring(
    file_tokens: OidcTokens, keyring_tokens: OidcTokens
) -> bool:
    file_iat = _jwt_issued_at(file_tokens.id_token.get_secret_value())
    keyring_iat = _jwt_issued_at(keyring_tokens.id_token.get_secret_value())
    if file_iat is not None and keyring_iat is not None and file_iat != keyring_iat:
        return file_iat > keyring_iat
    if file_tokens.expires_at != keyring_tokens.expires_at:
        return file_tokens.expires_at > keyring_tokens.expires_at
    return (
        file_tokens.tenant is not None
        and keyring_tokens.tenant is None
        and keyring_tokens.model_copy(update={"tenant": file_tokens.tenant})
        == file_tokens
    )


def _cache_key(kind: TokenStoreKind) -> _CacheKey:
    slot_file = _slot_file(kind)
    if slot_file is not None:
        return (kind, slot_file.path, False)
    if _macos_ssh_file_fallback_is_live(kind):
        return (kind, _OIDC_LOCAL_STORE.file.path, True)
    return (kind, None, False)


@contextmanager
def _slot_mutex(*, cross_process: bool = False) -> Iterator[None]:
    """Serialize slot mutations in this process and, when ``cross_process`` is
    set, across processes sharing the backing store.

    The in-process RLock is acquired first so threads in this process never
    contend on the OS file lock (and re-entrant calls inside the same thread
    keep working). If the lock file cannot be opened (e.g. unwritable directory
    or protected temp-dir collision), fall back to the in-process lock rather
    than blocking auth outright.
    """
    with _slot_lock:
        if not cross_process:
            yield
            return
        kind, _is_fallback = _active_store_backend()
        if kind is TokenStoreKind.MEMORY:
            yield
            return
        try:
            lock_cm = _slot_file_lock(kind)
            lock_cm.__enter__()
        except OSError:
            yield
            return
        try:
            yield
        finally:
            lock_cm.__exit__(None, None, None)


def _slot_file_lock(kind: TokenStoreKind) -> AbstractContextManager[None]:
    # Lock order, as in released versions: the user-wide keyring lock, then
    # oidc_tokens.json, then oidc_tokens.sealed.json, then the key lock. Each
    # mode reaches into the other's file.
    if _seals_bundle(kind):
        return _sealed_slot_lock()
    slot_file = _slot_file(kind)
    return slot_file.lock() if slot_file else _keyring_slot_lock()


@contextmanager
def _sealed_slot_lock() -> Iterator[None]:
    with _keyring_slot_lock(), _OIDC_LOCAL_STORE.file.lock(), _SEALED_STORE.lock():
        yield


_keyring_slot_holder = threading.local()


@contextmanager
def _keyring_slot_lock() -> Iterator[None]:
    """User-wide lock on the keyring slot, re-entrant within a thread."""
    depth: int = getattr(_keyring_slot_holder, "depth", 0)
    if depth:
        _keyring_slot_holder.depth = depth + 1
        try:
            yield
        finally:
            _keyring_slot_holder.depth = depth
        return
    # Counted as held even when unlocked, so nested calls never take it later.
    _keyring_slot_holder.depth = 1
    try:
        try:
            lock_cm = exclusive_file_lock(_cross_process_lock_path())
            lock_cm.__enter__()
        except OSError:
            yield
            return
        try:
            yield
        finally:
            lock_cm.__exit__(None, None, None)
    finally:
        _keyring_slot_holder.depth = 0


@contextmanager
def _released_refresh_lock() -> Iterator[None]:
    """Wait out a refresh a released version runs on the keyring bundle."""
    if getattr(_keyring_slot_holder, "depth", 0):
        # Taken after the slot locks it would invert the released lock order.
        yield
        return
    from vibe.core.utils.file_lock import file_lock

    slot_path = _cross_process_lock_path()
    lock_path = slot_path.with_name(f".{slot_path.name}.refresh.lock")
    try:
        lock_cm = file_lock(
            lock_path, timeout=_CROSS_PROCESS_REFRESH_LOCK_TIMEOUT_SECONDS
        )
        lock_cm.__enter__()
    except (OSError, TimeoutError):
        yield
        return
    try:
        yield
    finally:
        lock_cm.__exit__(None, None, None)


def oidc_slot_generation() -> int:
    """Current process-local generation of the CLI OIDC credential slot."""
    with _generation_lock:
        return _slot_generation


def oidc_session_generation() -> int:
    """Current process-local generation of CLI OIDC session invalidations."""
    with _generation_lock:
        return _session_generation


def bump_oidc_slot_generation() -> int:
    """Advance both slot and session generations to invalidate any in-flight
    refresh or discovery (e.g. on logout).
    """
    global _slot_generation, _session_generation
    with _generation_lock:
        _slot_generation += 1
        _session_generation += 1
        return _slot_generation


class OidcTenant(BaseModel):
    """The organization and workspace the signed-in identity acts in.

    Not secret. ``selection`` is the workspace override it was discovered for
    (``""`` for the default), so a changed override discovers again.
    """

    model_config = ConfigDict(extra="forbid")

    selection: str
    organization_id: str
    workspace_id: str


class OidcTokens(BaseModel):
    """Versioned OIDC credentials; JSON serialization exposes secrets for storage."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    issuer: str
    client_id: str
    audience: str
    subject: str
    access_token: SecretStr
    refresh_token: SecretStr | None
    id_token: SecretStr
    expires_at: float
    nonce: str | None = None
    id_token_expires_at: float | None = None
    tenant: OidcTenant | None = None
    # Unique per sign-in, carried forward across refreshes of that sign-in.
    # Distinguishes a newer sign-in from an older one even when the same
    # account signs in again or an issuer reuses token strings.
    session_id: str | None = None

    @field_serializer("access_token", "refresh_token", "id_token", when_used="json")
    def _serialize_secret(self, value: SecretStr | None) -> str | None:
        return value.get_secret_value() if value is not None else None

    def matches(self, config: OidcConfig) -> bool:
        """Whether these tokens belong to ``config``'s issuer, client, and audience."""
        return (self.issuer, self.client_id, self.audience) == (
            config.issuer,
            config.client_id,
            config.audience,
        )

    def same_identity(self, other: OidcTokens) -> bool:
        return (self.issuer, self.client_id, self.audience, self.subject) == (
            other.issuer,
            other.client_id,
            other.audience,
            other.subject,
        )

    def same_session(self, other: OidcTokens) -> bool:
        if not self.same_identity(other):
            return False
        if self.session_id is not None or other.session_id is not None:
            return self.session_id == other.session_id
        return True


class OidcStorageError(Exception):
    """OIDC persistence failed without exposing backend details or stored secrets."""


type _KeyringErrorContext = Literal["save", "read", "sign_out"]


def _is_explicit_keyring_store() -> bool:
    try:
        return configured_token_store() is TokenStoreKind.KEYRING
    except TokenStoreError:
        return False


def _keyring_error_message(base: str, *, context: _KeyringErrorContext) -> str:
    """Append actionable macOS Keychain guidance on darwin; keep other OSes unchanged."""
    if sys.platform != "darwin":
        return base
    unlock = "unlock it in Keychain Access or run 'security unlock-keychain' and retry"
    if context == "sign_out":
        return (
            f"{base}: macOS Keychain is locked or unavailable (common over SSH); "
            f"{unlock}"
        )
    if _is_explicit_keyring_store():
        return (
            f"{base}: macOS Keychain is locked or unavailable "
            f"(common over SSH; {TOKEN_STORE_ENV_VAR}=keyring); {unlock}"
        )
    reason = "macOS Keychain is locked or unavailable (common over SSH)"
    if context == "save":
        return (
            f"{base}: {reason}; {unlock} "
            f"(in the CLI, you can also set {TOKEN_STORE_ENV_VAR}=file to store "
            "tokens in a 0600 file under $VIBE_HOME instead, or "
            f"{TOKEN_STORE_ENV_VAR}=memory for the current process)"
        )
    return (
        f"{base}: {reason}; {unlock} "
        f"(or in the CLI, set {TOKEN_STORE_ENV_VAR}=file to store tokens in a "
        "0600 file under $VIBE_HOME and sign in again)"
    )


class OidcSignOutIncompleteError(OidcStorageError):
    """Sign-out took ``taken``, but an unrevoked leftover bundle may remain."""

    def __init__(self, taken: list[OidcTokens], message: str | None = None) -> None:
        super().__init__(
            message
            or "Could not remove old OIDC credentials from keyring; sign out again"
        )
        self.taken = taken


class _KeyringDeleteIncompleteError(OidcStorageError):
    """Internal marker: fallback cleanup ran, but keyring deletion or verification failed."""


class _InvalidOidcFileError(OidcStorageError):
    """File store JSON is corrupt rather than transiently unreadable."""


class _LeftoverReadResult(NamedTuple):
    leftovers: list[OidcTokens]
    sealed_unread: bool = False
    keyring_unread: bool = False
    keyring_present: bool = False
    overflow_unread: bool = False
    overflow_present: bool = False


class _MacosSshSlotState(NamedTuple):
    current: OidcTokens | None
    keyring_tokens: OidcTokens | None
    keyring_error: OidcStorageError | None
    fallback_tokens: OidcTokens | None
    fallback_error: OidcStorageError | None


class OidcKeyUnreadError(OidcStorageError):
    """The keyring did not answer for the key of the sealed OIDC bundle."""

    def __init__(self) -> None:
        super().__init__("Could not read the OIDC credentials key from keyring")


class OidcSessionUnreadError(OidcStorageError):
    """On an app server's loop, the keyring has not answered for the CLI OIDC
    session yet: whether one is stored cannot be told, as when it cannot be read.
    """


class OidcCredentialStore:
    """Persist OIDC tokens in their own keyring slot, without API-key fallbacks."""

    def peek_cached(self) -> OidcTokens | None:
        """The cached session, never reading storage. Takes no lock: the app
        server's loop calls it, and a thread may hold ``_slot_lock`` while it
        waits on a locked Keychain.
        """
        if _is_storage_disabled():
            return None
        cached_key, cached = _slot
        if cached is _UNLOADED:
            return None
        kind, _ = _active_store_backend()
        if cached_key == _cache_key(kind):
            return cast(OidcTokens | None, cached)
        return None

    def has_any_stored_session(self) -> bool:
        """Whether any OIDC token bundle (matching or for other OIDC settings)
        is stored in the active store or a leftover persistent store.

        Raises ``OidcStorageError`` when the active store or a leftover
        persistent store cannot be read (e.g. locked keyring, unavailable
        Secret Service, or unreadable/corrupt file store), so sign-out callers
        cannot mistake a read failure for an empty slot.
        """
        if _is_storage_disabled() and self._uses_backing_store():
            return False
        with _slot_lock:
            if not self._uses_backing_store():
                return self._reload() is not None
            kind, _is_fallback = _active_store_backend()
            # Sign-out paths ask this: never move a bundle into the sealed file,
            # and never suggest VIBE_TOKEN_STORE=file on keyring read failure.
            if _seals_bundle(kind):
                tokens = self._read_sealed(migrate=False)
            elif kind is TokenStoreKind.KEYRING:
                try:
                    tokens = self._reload()
                except OidcSessionUnreadError:
                    raise
                except OidcStorageError as exc:
                    if str(exc).startswith(
                        "Could not read OIDC credentials from keyring"
                    ):
                        raise OidcStorageError(
                            _keyring_error_message(
                                "Could not read OIDC credentials from keyring",
                                context="sign_out",
                            )
                        ) from None
                    raise
            else:
                tokens = self._reload()
            return tokens is not None or self._has_leftover_stored_session(kind)

    def _has_leftover_stored_session(self, primary_kind: TokenStoreKind) -> bool:
        """Fail-closed check for any leftover OIDC entry in non-active stores,
        or a sealed bundle the keyring key no longer opens, so sign-out removes it.
        """
        stores = [
            (_SEALED_STORE, _SEALED_ENTRY),
            (_OIDC_LOCAL_STORE.file, _OVERFLOW_ENTRY),
        ]
        if primary_kind is not TokenStoreKind.FILE:
            stores.append((_OIDC_LOCAL_STORE.file, _KEYRING_ENTRY))
        if not _macos_ssh_file_fallback_is_live(primary_kind):
            stores.append((_OIDC_LOCAL_STORE.file, _FALLBACK_ENTRY))
        for store, entry in stores:
            try:
                raw_file = store.get(entry)
            except InvalidTokenStoreFileError:
                raise OidcStorageError(
                    "Stored OIDC credentials in file store are invalid"
                ) from None
            except TokenStoreError:
                raise OidcStorageError(
                    "Could not read leftover OIDC credentials from file store"
                ) from None
            if raw_file is not None:
                return True
        if _has_leftover_keyring_slot(primary_kind):
            try:
                raw_keyring = read_keyring_secret(_KEYRING_SERVICE, _KEYRING_ENTRY)
            except (KeyringError, ImportError):
                raise OidcStorageError(
                    _keyring_error_message(
                        "Could not read leftover OIDC credentials from keyring",
                        context="sign_out",
                    )
                ) from None
            if raw_keyring is not None:
                return True
        return False

    async def load(self) -> OidcTokens | None:
        return await asyncio.to_thread(self._load)

    async def reload(self) -> OidcTokens | None:
        """Read the keyring itself, e.g. before a refresh another process may have done."""
        return await asyncio.to_thread(self._reload)

    async def save(
        self, tokens: OidcTokens, *, complete_on_cancel: bool = False
    ) -> str | None:
        return await self._wait_for_worker(
            asyncio.create_task(asyncio.to_thread(self._save_locked, tokens)),
            complete_on_cancel=complete_on_cancel,
        )

    async def save_if_current(
        self,
        tokens: OidcTokens,
        *,
        expected: OidcTokens,
        expected_generation: int | None = None,
    ) -> bool:
        return (
            await self.save_if_current_with_generation(
                tokens, expected=expected, expected_generation=expected_generation
            )
            is not None
        )

    async def save_if_current_with_generation(
        self,
        tokens: OidcTokens,
        *,
        expected: OidcTokens,
        expected_generation: int | None = None,
    ) -> int | None:
        """Persist ``tokens`` if ``expected`` (and ``expected_generation`` — a
        slot generation) are still current; return the current session
        generation at commit time, or ``None`` if rejected.
        """
        return await self._wait_for_worker(
            asyncio.create_task(
                asyncio.to_thread(
                    self._save_if_current_with_generation,
                    tokens,
                    expected,
                    expected_generation,
                )
            )
        )

    async def clear(self) -> None:
        await self._wait_for_worker(
            asyncio.create_task(asyncio.to_thread(self._clear_locked))
        )

    async def clear_if_current(
        self, *, expected: OidcTokens, expected_generation: int | None = None
    ) -> bool:
        """Delete the stored session only if ``expected`` (and
        ``expected_generation`` — a slot generation) are still current.

        Returns ``True`` when the matching bundle was deleted, ``False`` when
        the slot was already empty or superseded by a peer rotation or a newer
        sign-in.
        """
        return await self._wait_for_worker(
            asyncio.create_task(
                asyncio.to_thread(self._clear_if_current, expected, expected_generation)
            )
        )

    async def take(self) -> OidcTokens | None:
        """Delete the stored session and return it, or ``None`` if the slot was
        empty or unreadable. The read and the delete share one slot lock (and
        the cross-process lock when available), so a concurrent refresh cannot
        rotate or restore the tokens in between.
        """
        taken = await self.take_all()
        return taken[0] if taken else None

    async def take_all(self) -> list[OidcTokens]:
        """Delete all stored sessions cleared by sign-out (including any
        leftover file or keyring entries from another mode) and return each
        readable bundle so the caller can revoke every distinct refresh token.
        """
        return await self._wait_for_worker(
            asyncio.create_task(asyncio.to_thread(self._take_all_locked))
        )

    def _uses_backing_store(self) -> bool:
        # Subclasses that override storage hooks (test fakes) stay in-process
        # and do not create lock files on disk.
        return type(self) is OidcCredentialStore

    @asynccontextmanager
    async def refresh_lock(self) -> AsyncIterator[None]:
        """Serialize token refreshes across processes sharing the backing
        credential store without holding ``_slot_lock`` / ``_slot_mutex``.

        Skipped for test subclasses, disabled storage, and process-local
        ``TokenStoreKind.MEMORY``. Falls back to proceeding unlocked if the
        lock file cannot be opened (e.g. unwritable directory) or times out;
        compare-and-swap persistence and peer-rotation reload still guard
        correctness in that case.
        """
        if not self._uses_backing_store() or _is_storage_disabled():
            yield
            return
        kind, _is_fallback = await asyncio.to_thread(_active_store_backend)
        if kind is TokenStoreKind.MEMORY:
            yield
            return
        from vibe.core.utils.file_lock import async_file_lock

        lock_path = _cross_process_refresh_lock_path(kind)
        if _slot_file(kind) is not None:
            try:
                await asyncio.to_thread(ensure_private_dir, lock_path.parent)
            except OSError:
                yield
                return
        lock_cm = async_file_lock(
            lock_path, timeout=_CROSS_PROCESS_REFRESH_LOCK_TIMEOUT_SECONDS
        )
        try:
            await lock_cm.__aenter__()
        except (OSError, TimeoutError):
            yield
            return
        try:
            yield
        finally:
            await lock_cm.__aexit__(None, None, None)

    def _save_locked(self, tokens: OidcTokens) -> str | None:
        if _is_storage_disabled() and self._uses_backing_store():
            raise OidcStorageError("OIDC credential storage is disabled")
        with _slot_mutex(cross_process=self._uses_backing_store()):
            notice = self._save(tokens)
            _bump_session_generation_locked()
            return notice

    def _load_with_generation(self) -> tuple[OidcTokens | None, int]:
        with _slot_lock:
            # Capture the generation *before* reading the slot so a concurrent
            # ``bump_oidc_slot_generation()`` during a slow keyring read leaves
            # the caller holding the pre-bump generation and fails its
            # post-check rather than pairing old tokens with the new generation.
            with _generation_lock:
                slot_gen = _slot_generation
            return self._load(), slot_gen

    def _load_with_generations(self) -> tuple[OidcTokens | None, int, int]:
        with _slot_lock:
            with _generation_lock:
                slot_gen, session_gen = _slot_generation, _session_generation
            return self._load(), slot_gen, session_gen

    def _reload_with_generation(self) -> tuple[OidcTokens | None, int]:
        with _slot_lock:
            with _generation_lock:
                slot_gen = _slot_generation
            return self._reload(), slot_gen

    def _reload_with_generations(self) -> tuple[OidcTokens | None, int, int]:
        with _slot_lock:
            with _generation_lock:
                slot_gen, session_gen = _slot_generation, _session_generation
            return self._reload(), slot_gen, session_gen

    async def load_with_generation(self) -> tuple[OidcTokens | None, int]:
        return await asyncio.to_thread(self._load_with_generation)

    async def load_with_generations(self) -> tuple[OidcTokens | None, int, int]:
        return await asyncio.to_thread(self._load_with_generations)

    async def reload_with_generation(self) -> tuple[OidcTokens | None, int]:
        return await asyncio.to_thread(self._reload_with_generation)

    async def reload_with_generations(self) -> tuple[OidcTokens | None, int, int]:
        return await asyncio.to_thread(self._reload_with_generations)

    def save_tenant(
        self,
        tokens: OidcTokens,
        tenant: OidcTenant | None,
        *,
        expected_generation: int | None = None,
        expected_tenant: OidcTenant | None = None,
        bump_session_generation: bool = False,
    ) -> bool:
        """Record ``tenant`` on the stored session, if it is still ``tokens``'s
        session (and no in-process logout/login superseded
        ``expected_generation`` — a session generation, and when
        ``expected_tenant`` is given the stored tenant still matches it): a
        sign-out, another sign-in, or a newer tenant chosen in another process
        is not overwritten, while a benign same-session token refresh still
        allows recording the discovered tenant.

        Set ``bump_session_generation=True`` for an explicit user tenant switch
        so in-process credential providers drop cached tenants and principals.
        Returns ``True`` when the tenant is recorded (or already matched),
        ``False`` when the session vanished or changed.
        """
        if _is_storage_disabled() and self._uses_backing_store():
            raise OidcStorageError("OIDC credential storage is disabled")
        with _slot_mutex(cross_process=self._uses_backing_store()):
            if (
                expected_generation is not None
                and oidc_session_generation() != expected_generation
            ):
                return False
            current = self._reload()
            if current is None or not current.same_session(tokens):
                return False
            if (
                expected_generation is not None
                and oidc_session_generation() != expected_generation
            ):
                return False
            if expected_tenant is not None and current.tenant != expected_tenant:
                return False
            if current.tenant == tenant:
                return True
            self._save_or_restore(
                current.model_copy(update={"tenant": tenant}), previous=current
            )
            if bump_session_generation:
                _bump_session_generation_locked()
            return True

    def _save_if_current(
        self,
        tokens: OidcTokens,
        expected: OidcTokens,
        expected_generation: int | None = None,
    ) -> bool:
        return (
            self._save_if_current_with_generation(tokens, expected, expected_generation)
            is not None
        )

    def _save_if_current_with_generation(
        self,
        tokens: OidcTokens,
        expected: OidcTokens,
        expected_generation: int | None = None,
    ) -> int | None:
        if _is_storage_disabled() and self._uses_backing_store():
            raise OidcStorageError("OIDC credential storage is disabled")
        with _slot_mutex(cross_process=self._uses_backing_store()):
            if (
                expected_generation is not None
                and oidc_slot_generation() != expected_generation
            ):
                return None
            current = self._reload()
            # The tenant is not token material: a tenant recorded during the
            # refresh is kept rather than failing it.
            if (
                current is None
                or not current.same_session(expected)
                or current.model_copy(update={"tenant": expected.tenant}) != expected
            ):
                return None
            # Re-check after ``_reload()`` (a storage read) and snapshot the
            # pre-save session generation so an event-loop
            # ``bump_oidc_slot_generation()`` during either the read or the
            # write fences the refresh rather than stamping the
            # refreshed tokens with the post-logout generation.
            with _generation_lock:
                if (
                    expected_generation is not None
                    and _slot_generation != expected_generation
                ):
                    return None
                pre_save_session_gen = _session_generation
            self._save_or_restore(
                tokens.model_copy(update={"tenant": current.tenant}), previous=current
            )
            with _generation_lock:
                _bump_slot_generation_locked()
                if _session_generation != pre_save_session_gen:
                    return None
                return pre_save_session_gen

    def _clear_locked(self) -> None:
        if _is_storage_disabled() and self._uses_backing_store():
            raise OidcStorageError("OIDC credential storage is disabled")
        with _slot_mutex(cross_process=self._uses_backing_store()):
            kind = (
                _active_store_backend()[0]
                if self._uses_backing_store()
                else TokenStoreKind.MEMORY
            )
            self._mark_sign_out_pending_before_clear(
                released_may_remain=self._uses_backing_store()
                and is_windows()
                and self._released_bundle_may_remain(kind)
            )
            try:
                self._clear()
            except _KeyringDeleteIncompleteError as exc:
                _bump_session_generation_locked()
                raise OidcStorageError(str(exc)) from None
            self._finish_sign_out_pending(kind)
            _bump_session_generation_locked()

    def _clear_if_current(
        self, expected: OidcTokens, expected_generation: int | None = None
    ) -> bool:
        if _is_storage_disabled() and self._uses_backing_store():
            raise OidcStorageError("OIDC credential storage is disabled")
        with _slot_mutex(cross_process=self._uses_backing_store()):
            if (
                expected_generation is not None
                and oidc_slot_generation() != expected_generation
            ):
                return False
            kind = (
                _active_store_backend()[0]
                if self._uses_backing_store()
                else TokenStoreKind.MEMORY
            )
            macos_ssh_slot: _MacosSshSlotState | None = None
            if _macos_ssh_file_fallback_is_live(kind):
                _set_cached(_UNLOADED)
                macos_ssh_slot = self._read_macos_ssh_slots()
                current = macos_ssh_slot.current
                _set_cached(current, _cache_key(kind))
            else:
                current = self._reload()
            if (
                current is None
                or not current.same_session(expected)
                or current.model_copy(update={"tenant": expected.tenant}) != expected
            ):
                return False
            with _generation_lock:
                if (
                    expected_generation is not None
                    and _slot_generation != expected_generation
                ):
                    return False
            # Another session's released copies stay for sign-out to revoke.
            if macos_ssh_slot is not None:
                self._clear_matching_macos_ssh_slots(expected, macos_ssh_slot)
            else:
                self._clear(leftovers=False)
            _bump_session_generation_locked()
            return True

    def _clear_matching_macos_ssh_slots(
        self, expected: OidcTokens, slot_state: _MacosSshSlotState
    ) -> None:
        """Delete only the macOS SSH keyring/fallback slot(s) holding ``expected``'s session."""
        _set_cached(_UNLOADED)
        delete_keyring = (
            slot_state.keyring_tokens is not None
            and slot_state.keyring_tokens.same_session(expected)
        )
        delete_fallback = (
            slot_state.fallback_tokens is not None
            and slot_state.fallback_tokens.same_session(expected)
        )
        if not delete_keyring and not delete_fallback:
            raise OidcStorageError(
                "Could not confirm which OIDC credential slot holds the session"
            )
        delete_error: OidcStorageError | None = None
        if delete_keyring:
            try:
                self._delete_keyring_entry()
            except OidcStorageError as exc:
                delete_error = exc
        if delete_fallback:
            try:
                self._delete_fallback_entry()
            except OidcStorageError as exc:
                if delete_error is None:
                    delete_error = exc
        error = delete_error or slot_state.fallback_error
        if error is not None:
            _bump_session_generation_locked()
            raise OidcStorageError(str(error)) from None

    def _read_overflow_leftover(self) -> tuple[OidcTokens | None, bool, bool]:
        try:
            raw = self._read_overflow_entry()
        except _InvalidOidcFileError:
            return None, False, False
        except OidcStorageError:
            return None, is_windows(), False
        if raw is None:
            return None, False, False
        return _parse_leftover_tokens(raw), False, True

    def _read_keyring_leftover(
        self, primary_kind: TokenStoreKind
    ) -> tuple[OidcTokens | None, bool, bool]:
        has_macos_ssh_fallback_keyring = (
            _macos_ssh_file_fallback_is_live(primary_kind)
            and _OIDC_LOCAL_STORE.file.path.exists()
            and os.environ.get(_DISABLE_KEYRING_ENV_VAR) != "1"
            and has_keyring_backend()
        )
        if not (
            _has_leftover_keyring_slot(primary_kind) or has_macos_ssh_fallback_keyring
        ):
            return None, False, False
        try:
            raw = self._read_keyring_slot()
        except OidcStorageError:
            return None, True, False
        if raw is None:
            return None, False, False
        return _parse_leftover_tokens(raw), False, True

    def _read_leftover_stores(
        self, primary_kind: TokenStoreKind
    ) -> _LeftoverReadResult:
        """Read any leftover OIDC bundles in non-active persistent stores so
        sign-out can revoke refresh tokens left behind from another mode, along
        with unread/presence flags for sealed, keyring, and 3.2.3 overflow slots.
        """
        if not self._uses_backing_store():
            return _LeftoverReadResult([])
        reads: list[Callable[[], str | None]] = [self._read_fallback_entry]
        if primary_kind is not TokenStoreKind.FILE:
            reads.append(partial(self._read_file_entry, _OIDC_LOCAL_STORE.file))
        if not _seals_bundle(primary_kind):
            reads.append(self._read_sealed_entry)
        leftovers: list[OidcTokens] = []
        overflow_tokens, overflow_unread, overflow_present = (
            self._read_overflow_leftover()
        )
        if overflow_tokens is not None:
            leftovers.append(overflow_tokens)
        sealed_unread = False
        for read in reads:
            try:
                raw = read()
            except OidcKeyUnreadError:
                sealed_unread = True
                continue
            except OidcStorageError:
                continue
            if raw is not None and (parsed := _parse_leftover_tokens(raw)) is not None:
                leftovers.append(parsed)
        keyring_tokens, keyring_unread, keyring_present = self._read_keyring_leftover(
            primary_kind
        )
        if keyring_tokens is not None:
            leftovers.append(keyring_tokens)
        return _LeftoverReadResult(
            leftovers=leftovers,
            sealed_unread=sealed_unread,
            keyring_unread=keyring_unread,
            keyring_present=keyring_present,
            overflow_unread=overflow_unread,
            overflow_present=overflow_present,
        )

    def _take_all_locked(self) -> list[OidcTokens]:
        if _is_storage_disabled() and self._uses_backing_store():
            raise OidcStorageError("OIDC credential storage is disabled")
        with _slot_mutex(cross_process=self._uses_backing_store()):
            kind = (
                _active_store_backend()[0]
                if self._uses_backing_store()
                else TokenStoreKind.MEMORY
            )
            taken: list[OidcTokens] = []
            primary_file_unread = False
            try:
                # Sign-out never moves a keyring bundle: it is revoked as a leftover.
                primary = (
                    self._read_sealed(migrate=False)
                    if _seals_bundle(kind)
                    else self._reload()
                )
            except OidcKeyUnreadError:
                # Keep a bundle sign-out could not read: a retry revokes it.
                raise
            except _InvalidOidcFileError:
                primary = None
            except OidcStorageError:
                primary = None
                primary_file_unread = kind is TokenStoreKind.FILE
            if primary is not None:
                taken.append(primary)
            leftover_state = self._read_leftover_stores(kind)
            for leftover in leftover_state.leftovers:
                if not any(
                    existing.refresh_token == leftover.refresh_token
                    and (existing.issuer, existing.client_id)
                    == (leftover.issuer, leftover.client_id)
                    for existing in taken
                ):
                    taken.append(leftover)
            # Record incomplete sign-out before deleting the sealed/file store so
            # a crash or marker write failure cannot reopen legacy auto-migration.
            self._mark_sign_out_pending_before_clear(
                released_may_remain=(
                    leftover_state.keyring_unread
                    or leftover_state.keyring_present
                    or leftover_state.overflow_unread
                    or leftover_state.overflow_present
                )
            )
            # Keep any sealed, keyring, or overflow leftover sign-out could not
            # read: a retry revokes it.
            delete_incomplete = False
            try:
                self._clear(
                    keep_sealed=leftover_state.sealed_unread,
                    keep_keyring=leftover_state.keyring_unread,
                    keep_overflow=leftover_state.overflow_unread,
                    keep_file_primary=(
                        primary_file_unread and leftover_state.overflow_unread
                    ),
                )
            except _KeyringDeleteIncompleteError:
                delete_incomplete = True
            _bump_session_generation_locked()
            released_incomplete = self._finish_sign_out_pending(
                kind,
                keyring_unread=leftover_state.keyring_unread,
                overflow_unread=leftover_state.overflow_unread,
            )
            if (
                delete_incomplete
                or leftover_state.sealed_unread
                or leftover_state.keyring_unread
                or released_incomplete
            ):
                message = (
                    "Signed out locally, but leftover OIDC credentials in the OS "
                    "keyring could not be verified; sign out again"
                    if leftover_state.keyring_unread
                    and not delete_incomplete
                    and not is_windows()
                    else None
                )
                raise OidcSignOutIncompleteError(taken, message=message)
            return taken

    def _mark_sign_out_pending_before_clear(self, *, released_may_remain: bool) -> None:
        if self._uses_backing_store() and is_windows() and released_may_remain:
            _mark_sign_out_pending(raise_on_error=True)

    def _finish_sign_out_pending(
        self,
        kind: TokenStoreKind,
        *,
        keyring_unread: bool = False,
        overflow_unread: bool = False,
    ) -> bool:
        """Finalize the Windows incomplete-sign-out marker after clearing storage.

        Returns whether a released Windows bundle (Credential Manager or 3.2.3
        overflow) may still hold an unrevoked session.
        """
        if not self._uses_backing_store() or not is_windows():
            return False
        if self._released_bundle_may_remain(
            kind, keyring_unread=keyring_unread, overflow_unread=overflow_unread
        ):
            if not _is_sign_out_pending():
                _mark_sign_out_pending(raise_on_error=False)
            return True
        _clear_sign_out_pending()
        return False

    async def _wait_for_worker[T](
        self, task: asyncio.Task[T], *, complete_on_cancel: bool = False
    ) -> T:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Keep the caller's lock held until the worker can no longer mutate storage.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if complete_on_cancel and not task.cancelled():
                # Persistence is the commit point: report the finished write outcome.
                return task.result()
            if not task.cancelled():
                task.exception()
            raise

    def _load(self) -> OidcTokens | None:
        """The stored session, cached. On an app server's loop, the keyring is
        never read there (``KeyringReads``): a session not read yet raises
        ``OidcSessionUnreadError``, and a read that failed ``OidcStorageError``,
        while a thread reads it.
        """
        if _is_storage_disabled():
            return None
        kind, _is_fallback = _active_store_backend()
        if kind is not TokenStoreKind.KEYRING:
            return self._load_now()
        env = current_session_environment()
        key = _cache_key(kind)
        read_name = (
            f"{_KEYRING_READS_NAME}:ssh-fallback" if key[2] else _KEYRING_READS_NAME
        )
        answer = process_keyring_reads().read_entry(
            read_name,
            cached=partial(_cached_answer, key),
            read=partial(self._load_now_in_env, env),
            remember_failure=lambda _error: _remember_failed_read(key),
        )
        if isinstance(answer, OidcStorageError):
            raise answer
        return answer

    def _load_now_in_env(self, env: SessionEnvironment | None) -> OidcTokens | None:
        with using_session_environment(env):
            return self._load_now()

    def _load_now(self) -> OidcTokens | None:
        """``_load``, reading the store whenever the cache cannot answer."""
        if _is_storage_disabled():
            return None
        with _slot_lock:
            kind, is_fallback = _active_store_backend()
            key = _cache_key(kind)
            cached_key, cached = _slot
            if cached is not _UNLOADED and cached_key == key:
                return cast(OidcTokens | None, cached)
            tokens = self._read(kind=kind, warn_fallback=is_fallback)
            _set_cached(tokens, key)
            return tokens

    def _reload(self) -> OidcTokens | None:
        with _slot_lock:
            _set_cached(_UNLOADED)
            return self._load()

    def _read(
        self, *, kind: TokenStoreKind | None = None, warn_fallback: bool | None = None
    ) -> OidcTokens | None:
        if kind is None or warn_fallback is None:
            kind, warn_fallback = _active_store_backend()
        if _seals_bundle(kind):
            return self._read_sealed()
        if kind is TokenStoreKind.KEYRING:
            if _macos_ssh_file_fallback_is_live(kind):
                return self._read_keyring_with_macos_ssh_fallback()
            raw = self._read_keyring_slot()
        else:
            try:
                raw = _OIDC_LOCAL_STORE.get(
                    kind, _KEYRING_ENTRY, warn_fallback=warn_fallback
                )
            except InvalidTokenStoreFileError:
                raise _InvalidOidcFileError(
                    "Stored OIDC credentials are invalid"
                ) from None
            except TokenStoreError:
                raise OidcStorageError(
                    "Could not read OIDC credentials from file store"
                ) from None
        return None if raw is None else _parse_tokens(raw)

    def _read_macos_ssh_slots(self) -> _MacosSshSlotState:
        keyring_tokens: OidcTokens | None = None
        keyring_error: OidcStorageError | None = None
        try:
            raw = self._read_keyring_slot()
        except OidcStorageError as exc:
            keyring_error = exc
        else:
            if raw is not None:
                keyring_tokens = _parse_tokens(raw)

        fallback_tokens: OidcTokens | None = None
        fallback_error: OidcStorageError | None = None
        try:
            fallback_raw = self._read_fallback_entry()
        except OidcStorageError as exc:
            fallback_error = exc
        else:
            if fallback_raw is not None:
                try:
                    fallback_tokens = _parse_tokens(fallback_raw)
                except OidcStorageError as exc:
                    fallback_error = exc

        if keyring_tokens is not None:
            current = (
                fallback_tokens
                if fallback_tokens is not None
                and _fallback_supersedes_keyring(fallback_tokens, keyring_tokens)
                else keyring_tokens
            )
            return _MacosSshSlotState(
                current=current,
                keyring_tokens=keyring_tokens,
                keyring_error=None,
                fallback_tokens=fallback_tokens,
                fallback_error=fallback_error,
            )

        if fallback_error is not None:
            raise fallback_error
        if fallback_tokens is not None:
            return _MacosSshSlotState(
                current=fallback_tokens,
                keyring_tokens=None,
                keyring_error=keyring_error,
                fallback_tokens=fallback_tokens,
                fallback_error=None,
            )
        if keyring_error is not None:
            raise keyring_error
        return _MacosSshSlotState(
            current=None,
            keyring_tokens=None,
            keyring_error=None,
            fallback_tokens=None,
            fallback_error=None,
        )

    def _read_keyring_with_macos_ssh_fallback(self) -> OidcTokens | None:
        slot_state = self._read_macos_ssh_slots()
        if (
            slot_state.keyring_tokens is not None
            and slot_state.fallback_error is not None
        ):
            logger.warning(
                "Ignoring unreadable or invalid OIDC token store file %s "
                "while keyring is available",
                _OIDC_LOCAL_STORE.file.path,
            )
        return slot_state.current

    def _read_fallback_entry(self) -> str | None:
        try:
            return _OIDC_LOCAL_STORE.file.get(_FALLBACK_ENTRY)
        except InvalidTokenStoreFileError:
            raise OidcStorageError(
                "Stored OIDC credentials in file store are invalid"
            ) from None
        except TokenStoreError:
            raise OidcStorageError(
                "Could not read OIDC credentials from file store"
            ) from None

    def _read_keyring_slot(self) -> str | None:
        try:
            raw = read_keyring_secret(_KEYRING_SERVICE, _KEYRING_ENTRY)
        except (KeyringError, ImportError):
            raise OidcStorageError(
                _keyring_error_message(
                    "Could not read OIDC credentials from keyring", context="read"
                )
            ) from None
        return None if raw is None else _decode_stored_json(raw)

    def _keyring_slot_may_hold_bundle(self, primary_kind: TokenStoreKind) -> bool:
        if not _has_leftover_keyring_slot(primary_kind):
            return False
        try:
            return read_keyring_secret(_KEYRING_SERVICE, _KEYRING_ENTRY) is not None
        except (KeyringError, ImportError):
            return True

    def _overflow_slot_may_hold_bundle(self) -> bool:
        try:
            return self._read_overflow_entry() is not None
        except _InvalidOidcFileError:
            return False
        except OidcStorageError:
            return True

    def _released_bundle_may_remain(
        self,
        primary_kind: TokenStoreKind,
        *,
        keyring_unread: bool = False,
        overflow_unread: bool = False,
    ) -> bool:
        if keyring_unread or self._keyring_slot_may_hold_bundle(primary_kind):
            return True
        return overflow_unread or self._overflow_slot_may_hold_bundle()

    def _read_file_entry(self, store: FileTokenStore) -> str | None:
        entry = _SEALED_ENTRY if store is _SEALED_STORE else _KEYRING_ENTRY
        try:
            return store.get(entry)
        except InvalidTokenStoreFileError:
            raise OidcStorageError("Stored OIDC credentials are invalid") from None
        except TokenStoreError:
            raise OidcStorageError(
                "Could not read OIDC credentials from file store"
            ) from None

    def _read_overflow_entry(self) -> str | None:
        try:
            return _OIDC_LOCAL_STORE.file.get(_OVERFLOW_ENTRY)
        except InvalidTokenStoreFileError:
            raise _InvalidOidcFileError("Stored OIDC credentials are invalid") from None
        except TokenStoreError:
            raise OidcStorageError(
                "Could not read OIDC credentials from file store"
            ) from None

    def _read_sealed_entry(self) -> str | None:
        sealed = self._read_file_entry(_SEALED_STORE)
        return None if sealed is None else _unseal(sealed)

    def _read_sealed(self, *, migrate: bool = True) -> OidcTokens | None:
        if (sealed := self._read_file_entry(_SEALED_STORE)) is not None:
            tokens = _open_sealed(sealed)
            if not migrate or tokens is None:
                return tokens
            return self._drop_released_copies(tokens)
        # Released versions kept the bundle in Credential Manager, or in
        # plaintext beside it when too large (3.2.3). Never auto-migrate while
        # a prior sign-out left an unrevoked legacy bundle behind.
        if (
            not migrate
            or _is_sign_out_pending()
            or (
                self._read_keyring_slot() is None
                and self._read_overflow_entry() is None
            )
        ):
            return None
        return self._move_released_bundle()

    def _move_released_bundle(self) -> OidcTokens | None:
        # Every VIBE_HOME shares the keyring entry: only one may move it, and
        # not while a released version refreshes it.
        with _released_refresh_lock(), _slot_mutex(cross_process=True):
            if (sealed := self._read_file_entry(_SEALED_STORE)) is not None:
                return _open_sealed(sealed)
            if _is_sign_out_pending():
                return None
            in_keyring = self._read_keyring_slot()
            if in_keyring is None:
                if (raw := self._read_overflow_entry()) is None:
                    return None
                tokens = _parse_tokens(raw)
            else:
                tokens = _parse_tokens(in_keyring)
                # 3.2.3 can stop between saving a refresh here and deleting the keyring copy.
                overflow = self._released_copy(self._read_overflow_entry, tokens)
                if overflow is not None and overflow.expires_at > tokens.expires_at:
                    tokens = overflow
            try:
                self._write_sealed(tokens)
            except OidcStorageError:
                logger.warning("Could not move OIDC credentials into the sealed file")
                return tokens
            if in_keyring is not None:
                self._drop_legacy_keyring_bundle()
            self._drop_overflow_entry(tokens)
            return tokens

    def _drop_overflow_entry(self, tokens: OidcTokens) -> None:
        """Delete 3.2.3's plaintext bundle once ``tokens``'s session is sealed;
        another session stays for sign-out to revoke.
        """
        try:
            raw = self._read_overflow_entry()
            if raw is None or not _parse_tokens(raw).same_session(tokens):
                return
            _OIDC_LOCAL_STORE.file.delete(_OVERFLOW_ENTRY)
        except (OidcStorageError, TokenStoreError):
            logger.warning(
                "Could not remove plaintext OIDC credentials from %s",
                _OIDC_LOCAL_STORE.file.path,
            )

    def _drop_released_copies(self, tokens: OidcTokens) -> OidcTokens | None:
        """Seal the freshest released copy of ``tokens``'s session, then delete those copies."""
        if (
            self._released_copy(self._read_keyring_slot, tokens) is None
            and self._released_copy(self._read_overflow_entry, tokens) is None
        ):
            return tokens
        with _released_refresh_lock(), _slot_mutex(cross_process=True):
            try:
                # Another process may have saved a refresh while this one waited.
                sealed = self._read_file_entry(_SEALED_STORE)
                fresh = _open_sealed(sealed) if sealed else None
            except OidcStorageError:
                return tokens
            if fresh is None:
                return None
            in_keyring = self._released_copy(self._read_keyring_slot, fresh)
            in_overflow = self._released_copy(self._read_overflow_entry, fresh)
            copies = [copy for copy in (in_keyring, in_overflow) if copy is not None]
            # A released version refreshed a copy: it holds the live refresh token.
            live = max([fresh, *copies], key=lambda copy: copy.expires_at)
            if live is not fresh:
                live = live.model_copy(update={"tenant": live.tenant or fresh.tenant})
                try:
                    self._write_sealed(live)
                except OidcStorageError:
                    return live
            if in_keyring is not None:
                self._drop_legacy_keyring_bundle()
            if in_overflow is not None:
                self._drop_overflow_entry(live)
            return live

    def _released_copy(
        self, read: Callable[[], str | None], tokens: OidcTokens
    ) -> OidcTokens | None:
        try:
            raw = read()
            copy = None if raw is None else _parse_tokens(raw)
        except OidcStorageError:
            return None
        return copy if copy is not None and copy.same_session(tokens) else None

    def _drop_legacy_keyring_bundle(self) -> None:
        global _legacy_keyring_drop_warned
        try:
            self._delete_keyring_entry()
        except OidcStorageError:
            if not _legacy_keyring_drop_warned:
                logger.warning(
                    "Could not remove old OIDC credentials from the OS keyring"
                )
            _legacy_keyring_drop_warned = True

    def _write_sealed(self, tokens: OidcTokens) -> None:
        try:
            sealed = seal(tokens.model_dump_json(), key_lock_path=_key_lock_path())
        except (KeyringError, ImportError):
            raise OidcStorageError(
                "Could not save the OIDC credentials key to keyring"
            ) from None
        try:
            _SEALED_STORE.set(_SEALED_ENTRY, sealed)
        except TokenStoreError:
            raise OidcStorageError(
                "Could not save OIDC credentials to file store"
            ) from None

    def _save_or_restore(self, updated: OidcTokens, *, previous: OidcTokens) -> None:
        try:
            self._save(updated)
        except OidcStorageError:
            # On macOS, writing recreates the Keychain item (delete then add).
            # Best-effort restore ``previous`` if the add failed so a transient
            # write error does not drop the refresh token.
            try:
                self._save(previous)
            except OidcStorageError:
                pass
            raise

    def _save(self, tokens: OidcTokens) -> str | None:
        if _is_storage_disabled():
            raise OidcStorageError("OIDC credential storage is disabled")
        kind, is_fallback = _active_store_backend()
        _set_cached(_UNLOADED)
        storage_notice: str | None = None
        if _seals_bundle(kind):
            self._write_sealed(tokens)
            # Keep the pending marker while an unrevoked legacy keyring or
            # 3.2.3 overflow entry may still exist so a later
            # clear_if_current() cannot resurrect it.
            if _is_sign_out_pending() and not self._released_bundle_may_remain(kind):
                _clear_sign_out_pending()
        elif kind is TokenStoreKind.KEYRING:
            try:
                write_keyring_secret(
                    _KEYRING_SERVICE, _KEYRING_ENTRY, _encode_stored_json(tokens)
                )
            except (KeyringError, ImportError):
                if _macos_ssh_file_fallback_is_live(kind):
                    storage_notice = self._write_macos_ssh_fallback_entry(tokens)
                else:
                    raise OidcStorageError(
                        _keyring_error_message(
                            "Could not save OIDC credentials to keyring", context="save"
                        )
                    ) from None
            else:
                if _macos_ssh_file_fallback_is_live(kind):
                    try:
                        self._delete_fallback_entry()
                    except OidcStorageError:
                        logger.warning(
                            "Could not remove stale OIDC fallback file %s after "
                            "Keychain save",
                            _OIDC_LOCAL_STORE.file.path,
                        )
        else:
            try:
                _OIDC_LOCAL_STORE.set(
                    kind,
                    _KEYRING_ENTRY,
                    tokens.model_dump_json(),
                    warn_fallback=is_fallback,
                )
            except TokenStoreError:
                raise OidcStorageError(
                    "Could not save OIDC credentials to file store"
                ) from None
        _set_cached(tokens, _cache_key(kind))
        return storage_notice

    def _write_macos_ssh_fallback_entry(self, tokens: OidcTokens) -> str:
        file = _OIDC_LOCAL_STORE.file
        try:
            file.set(_FALLBACK_ENTRY, tokens.model_dump_json())
        except TokenStoreError:
            raise OidcStorageError(
                "Could not save OIDC credentials to file store"
            ) from None
        _warn_macos_ssh_file_fallback_once(file.path)
        return _macos_ssh_fallback_notice(file.path)

    def _delete_fallback_entry(self) -> None:
        # Delete only our fallback entry under the file lock, never an explicit file session.
        try:
            _OIDC_LOCAL_STORE.file.delete(_FALLBACK_ENTRY)
        except TokenStoreError:
            raise OidcStorageError(
                "Could not remove OIDC credentials from file store"
            ) from None

    def _delete_keyring_entry(self) -> None:
        try:
            delete_keyring_secret(_KEYRING_SERVICE, _KEYRING_ENTRY)
        except PasswordDeleteError:
            # macOS wraps access-denied errors too; only a confirmed miss is safe.
            try:
                remaining = read_keyring_secret(_KEYRING_SERVICE, _KEYRING_ENTRY)
            except (KeyringError, ImportError):
                raise OidcStorageError(
                    _keyring_error_message(
                        "Could not verify removal of OIDC credentials from keyring",
                        context="sign_out",
                    )
                ) from None
            if remaining is not None:
                raise OidcStorageError(
                    _keyring_error_message(
                        "Could not remove OIDC credentials from keyring",
                        context="sign_out",
                    )
                ) from None
        except (KeyringError, ImportError):
            raise OidcStorageError(
                _keyring_error_message(
                    "Could not remove OIDC credentials from keyring", context="sign_out"
                )
            ) from None

    def _clear_leftover_file(
        self,
        *,
        entries: tuple[str, ...] = _OIDC_FILE_ENTRIES,
        keep_overflow: bool = False,
    ) -> None:
        if keep_overflow:
            entries = tuple(entry for entry in entries if entry != _OVERFLOW_ENTRY)
        for entry in entries:
            try:
                _OIDC_LOCAL_STORE.file.delete(entry)
            except UnsupportedTokenStoreVersionError:
                logger.warning(
                    "Leaving newer-version OIDC token store file %s untouched during sign-out",
                    _OIDC_LOCAL_STORE.file.path,
                )
                return
            except TokenStoreError:
                logger.warning(
                    "Could not clear leftover OIDC token store file %s during sign-out",
                    _OIDC_LOCAL_STORE.file.path,
                )
                return

    def _clear_leftover_sealed_file(self) -> None:
        try:
            _SEALED_STORE.delete(_SEALED_ENTRY)
        except TokenStoreError:
            logger.warning(
                "Could not clear leftover OIDC token store file %s during sign-out",
                _SEALED_STORE.path,
            )

    def _clear_leftover_keyring(self) -> None:
        if os.environ.get(_DISABLE_KEYRING_ENV_VAR) == "1" or not has_keyring_backend():
            return
        try:
            if read_keyring_secret(_KEYRING_SERVICE, _KEYRING_ENTRY) is None:
                return
            self._delete_keyring_entry()
        except (KeyringError, ImportError, OidcStorageError):
            logger.warning(
                "Could not clear leftover OIDC credentials from OS keyring during sign-out"
            )

    def _clear_keyring_store(
        self,
        kind: TokenStoreKind,
        *,
        leftovers: bool,
        keep_sealed: bool,
        keep_keyring: bool,
        keep_overflow: bool,
    ) -> None:
        if not _macos_ssh_file_fallback_is_live(kind):
            self._delete_keyring_entry()
            if leftovers:
                # Clear any leftover file store written by a prior headless/SSH or
                # forced-file session so stale refresh tokens cannot resurface.
                self._clear_leftover_file(keep_overflow=keep_overflow)
                if not keep_sealed:
                    self._clear_leftover_sealed_file()
            return
        delete_error: OidcStorageError | None = None
        if not keep_keyring:
            try:
                self._delete_keyring_entry()
            except OidcStorageError as exc:
                delete_error = exc
        try:
            self._delete_fallback_entry()
        except OidcStorageError as exc:
            if delete_error is None:
                delete_error = exc
        if leftovers:
            self._clear_leftover_file(
                entries=(_KEYRING_ENTRY, _OVERFLOW_ENTRY), keep_overflow=keep_overflow
            )
            if not keep_sealed:
                self._clear_leftover_sealed_file()
        if delete_error is not None:
            raise _KeyringDeleteIncompleteError(str(delete_error)) from None

    def _clear_local_store(
        self,
        kind: TokenStoreKind,
        *,
        leftovers: bool,
        keep_sealed: bool,
        keep_keyring: bool,
        keep_overflow: bool,
        keep_file_primary: bool,
    ) -> bool:
        file_primary_kept = kind is TokenStoreKind.FILE and keep_file_primary
        if not file_primary_kept:
            try:
                _OIDC_LOCAL_STORE.delete(kind, _KEYRING_ENTRY)
            except TokenStoreError:
                if not (kind is TokenStoreKind.FILE and keep_overflow):
                    raise OidcStorageError(
                        "Could not remove OIDC credentials from file store"
                    ) from None
                file_primary_kept = True
                logger.warning(
                    "Could not remove OIDC credentials from %s during incomplete sign-out",
                    _OIDC_LOCAL_STORE.file.path,
                )
        if not leftovers:
            return file_primary_kept
        entries = (
            _OIDC_FILE_ENTRIES
            if kind is TokenStoreKind.MEMORY
            else (_FALLBACK_ENTRY, _OVERFLOW_ENTRY)
        )
        self._clear_leftover_file(entries=entries, keep_overflow=keep_overflow)
        if not keep_sealed:
            self._clear_leftover_sealed_file()
        # Clear any leftover OS keyring entry from an earlier auto-mode
        # sign-in when signing out with forced file/memory storage.
        if not keep_keyring:
            self._clear_leftover_keyring()
        return file_primary_kept

    def _clear(
        self,
        *,
        leftovers: bool = True,
        keep_sealed: bool = False,
        keep_keyring: bool = False,
        keep_overflow: bool = False,
        keep_file_primary: bool = False,
    ) -> None:
        if _is_storage_disabled():
            raise OidcStorageError("OIDC credential storage is disabled")
        kind, _is_fallback = _active_store_backend()
        _set_cached(_UNLOADED)
        file_primary_kept = False
        if _seals_bundle(kind):
            try:
                _SEALED_STORE.delete(_SEALED_ENTRY)
            except TokenStoreError:
                raise OidcStorageError(
                    "Could not remove OIDC credentials from file store"
                ) from None
            if leftovers:
                self._clear_leftover_file(keep_overflow=keep_overflow)
                # Only a leftover here: sign-out fails when it stays.
                if not keep_keyring:
                    self._clear_leftover_keyring()
        elif kind is TokenStoreKind.KEYRING:
            self._clear_keyring_store(
                kind,
                leftovers=leftovers,
                keep_sealed=keep_sealed,
                keep_keyring=keep_keyring,
                keep_overflow=keep_overflow,
            )
        else:
            file_primary_kept = self._clear_local_store(
                kind,
                leftovers=leftovers,
                keep_sealed=keep_sealed,
                keep_keyring=keep_keyring,
                keep_overflow=keep_overflow,
                keep_file_primary=keep_file_primary,
            )
        if not file_primary_kept:
            _set_cached(None, _cache_key(kind))


def _sign_out_pending_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return (
            Path(local_app_data) / _WINDOWS_USER_DIR_NAME / _SIGN_OUT_PENDING_FILE_NAME
        )
    return OIDC_SEALED_TOKENS_FILE.path.with_name(_SIGN_OUT_PENDING_FILE_NAME)


def _is_sign_out_pending() -> bool:
    try:
        os.lstat(_sign_out_pending_path())
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _mark_sign_out_pending(*, raise_on_error: bool) -> None:
    path = _sign_out_pending_path()
    try:
        ensure_private_dir(path.parent)
        atomic_write_bytes(path, b"1\n", mode=0o600)
    except OSError:
        if raise_on_error:
            raise OidcStorageError(
                "Could not record incomplete OIDC sign-out state"
            ) from None
        logger.warning("Could not record incomplete OIDC sign-out state at %s", path)


def _clear_sign_out_pending() -> None:
    path = _sign_out_pending_path()
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not clear incomplete OIDC sign-out state at %s", path)


def _key_lock_path() -> Path:
    slot_path = _cross_process_lock_path()
    return slot_path.with_name(f"{slot_path.name}-key")


def _has_leftover_keyring_slot(primary_kind: TokenStoreKind) -> bool:
    if primary_kind is TokenStoreKind.KEYRING and not _seals_bundle(primary_kind):
        return False
    return os.environ.get(_DISABLE_KEYRING_ENV_VAR) != "1" and has_keyring_backend()


def _unseal(sealed: str) -> str | None:
    try:
        return unseal(sealed)
    except ValueError:
        raise OidcStorageError("Stored OIDC credentials are invalid") from None
    except (KeyringError, ImportError):
        raise OidcKeyUnreadError from None


def _open_sealed(sealed: str) -> OidcTokens | None:
    if (raw := _unseal(sealed)) is not None:
        return _parse_tokens(raw)
    logger.warning(
        "Stored OIDC credentials do not match the keyring key; sign in again"
    )
    return None


def _parse_tokens(raw: str) -> OidcTokens:
    try:
        return OidcTokens.model_validate_json(raw)
    except ValidationError:
        # Validation errors can embed the entire stored token bundle.
        raise OidcStorageError("Stored OIDC credentials are invalid") from None


def _parse_leftover_tokens(raw: str) -> OidcTokens | None:
    try:
        return OidcTokens.model_validate_json(raw)
    except ValidationError:
        return None


def _encode_stored_json(tokens: OidcTokens) -> str:
    """Serialize ``tokens`` as strict printable ASCII JSON.

    On macOS, ``/usr/bin/security find-generic-password -w`` prints raw hex
    bytes whenever a stored secret contains any non-ASCII or non-printable byte.
    Escaping non-ASCII characters (``ensure_ascii=True``) keeps stored token
    bundles plain UTF-8/ASCII JSON across reads and writes.
    """
    return json.dumps(
        tokens.model_dump(mode="json"), ensure_ascii=True, separators=(",", ":")
    )


def _decode_stored_json(raw: str) -> str:
    """Decode macOS ``security -w`` hex-encoded output for legacy UTF-8 entries."""
    if raw.startswith("{"):
        return raw
    try:
        decoded = bytes.fromhex(raw).decode("utf-8")
    except ValueError:
        return raw
    return decoded if decoded.startswith("{") else raw


def _bump_slot_generation_locked() -> None:
    global _slot_generation
    with _generation_lock:
        _slot_generation += 1


def _bump_session_generation_locked() -> None:
    global _slot_generation, _session_generation
    with _generation_lock:
        _slot_generation += 1
        _session_generation += 1


def _set_cached(
    value: OidcTokens | None | object, key: _CacheKey | None = None
) -> None:
    global _slot, _failed_read
    _slot = (None if value is _UNLOADED else key, value)
    _failed_read = None


def _cached_answer(key: _CacheKey) -> tuple[OidcTokens | None | OidcStorageError, bool]:
    """What ``_load`` answers on an app server's loop for the store ``key``,
    and whether the store must be read first. Takes no lock.
    """
    cached_key, cached = _slot
    if cached is not _UNLOADED and cached_key == key:
        return cast(OidcTokens | None, cached), False
    failed = _failed_read
    if (
        failed is not None
        and failed[0] == key
        and time.monotonic() - failed[1] < READ_FAILURE_TTL_SECONDS
    ):
        return (
            OidcStorageError(
                _keyring_error_message(
                    "Could not read OIDC credentials from keyring", context="read"
                )
            ),
            False,
        )
    return (
        OidcSessionUnreadError("The OS keyring has not answered for OIDC credentials"),
        True,
    )


def _remember_failed_read(key: _CacheKey) -> None:
    global _failed_read
    _failed_read = (key, time.monotonic())


def clear_oidc_token_cache() -> None:
    """Forget the in-memory copy; the next read goes to the active store."""
    with _slot_lock:
        _set_cached(_UNLOADED)
        forget_cached_encryption_key()


__all__ = [
    "OidcCredentialStore",
    "OidcSessionUnreadError",
    "OidcSignOutIncompleteError",
    "OidcStorageError",
    "OidcTenant",
    "OidcTokens",
    "bump_oidc_slot_generation",
    "clear_oidc_token_cache",
    "is_oidc_storage_disabled",
    "oidc_session_generation",
    "oidc_slot_generation",
    "reset_oidc_ssh_fallback_warning",
]
