from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile
from threading import RLock
from typing import Literal, cast

from keyring.errors import KeyringError, PasswordDeleteError
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError, field_serializer

from vibe.core.paths import OIDC_TOKENS_FILE
from vibe.observability.logging import logger
from vibe.setup.auth._oidc_config import OidcConfig
from vibe.utils.file_lock import exclusive_file_lock
from vibe.utils.io import ensure_private_dir
from vibe.utils.keyring import (
    KeyringSecretTooLargeError,
    delete_keyring_secret,
    read_keyring_secret,
    write_keyring_secret,
)
from vibe.utils.token_store import (
    InvalidTokenStoreFileError,
    LocalTokenStore,
    TokenStoreError,
    TokenStoreKind,
    UnsupportedTokenStoreVersionError,
    configured_token_store,
    has_keyring_backend,
    resolve_token_store,
)

_KEYRING_SERVICE = "ai.mistral.vibe.oidc"
_KEYRING_ENTRY = "cli-oidc:v1:tokens"
# Windows Credential Manager caps a secret at 2560 bytes, less than a bundle
# with a 4096-bit RSA id_token, so auto mode stores those in the file store.
_OVERFLOW_ENTRY = f"{_KEYRING_ENTRY}:overflow"
_DISABLE_KEYRING_ENV_VAR = "VIBE_TEST_DISABLE_KEYRING"
_CROSS_PROCESS_REFRESH_LOCK_TIMEOUT_SECONDS = 30.0
_OIDC_LOCAL_STORE = LocalTokenStore(
    "oidc", lambda: OIDC_TOKENS_FILE.path, single_entry=True
)
# One credential slot is shared by service instances and worker event loops.
_slot_lock = RLock()
# Lightweight lock guarding only the in-memory generation counters. Kept
# separate from ``_slot_lock`` so event-loop callers reading or bumping the
# generation never block behind worker threads waiting on the cross-process
# file lock or a slow OS keyring prompt.
_generation_lock = RLock()
_UNLOADED = object()
type _CacheKey = tuple[TokenStoreKind, Path | None]
# Process-wide copy of the slot, so hot paths do not read storage each time.
_cached: OidcTokens | None | object = _UNLOADED
_cached_key: _CacheKey | None = None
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
    ``TokenStoreKind.FILE`` is active, and beside ``_cross_process_lock_path()``
    when ``TokenStoreKind.KEYRING`` is active.
    """
    if kind is None:
        kind, _is_fallback = _active_store_backend()
    slot_path = (
        _OIDC_LOCAL_STORE.file.path
        if kind is TokenStoreKind.FILE
        else _cross_process_lock_path()
    )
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


def _overflow_is_live(kind: TokenStoreKind) -> bool:
    try:
        return kind is TokenStoreKind.KEYRING and configured_token_store() is None
    except TokenStoreError as exc:
        raise OidcStorageError(str(exc)) from None


def _cache_key(kind: TokenStoreKind) -> _CacheKey:
    if kind is TokenStoreKind.FILE:
        return (kind, _OIDC_LOCAL_STORE.file.path)
    return (kind, None)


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
            lock_cm = (
                _OIDC_LOCAL_STORE.file.lock()
                if kind is TokenStoreKind.FILE
                else exclusive_file_lock(_cross_process_lock_path())
            )
            lock_cm.__enter__()
        except OSError:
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


class OidcCredentialStore:
    """Persist OIDC tokens in their own keyring slot, without API-key fallbacks."""

    def peek_cached(self) -> OidcTokens | None:
        if _is_storage_disabled():
            return None
        with _slot_lock:
            if _cached is _UNLOADED:
                return None
            kind, _ = _active_store_backend()
            if _cached_key == _cache_key(kind):
                return cast(OidcTokens | None, _cached)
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
            tokens = self._reload()
            if tokens is not None:
                return True
            if not self._uses_backing_store():
                return False
            kind, _is_fallback = _active_store_backend()
            return self._has_leftover_stored_session(kind)

    def _has_leftover_stored_session(self, primary_kind: TokenStoreKind) -> bool:
        """Fail-closed check for any leftover OIDC entry in non-active stores."""
        if primary_kind is not TokenStoreKind.FILE:
            try:
                raw_file = _OIDC_LOCAL_STORE.file.get(_KEYRING_ENTRY)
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
        if not _overflow_is_live(primary_kind):
            try:
                raw_overflow = _OIDC_LOCAL_STORE.file.get(_OVERFLOW_ENTRY)
            except TokenStoreError:
                raise OidcStorageError(
                    "Could not read leftover OIDC credentials from file store"
                ) from None
            if raw_overflow is not None:
                return True
        if (
            primary_kind is not TokenStoreKind.KEYRING
            and os.environ.get(_DISABLE_KEYRING_ENV_VAR) != "1"
            and has_keyring_backend()
        ):
            try:
                raw_keyring = read_keyring_secret(_KEYRING_SERVICE, _KEYRING_ENTRY)
            except (KeyringError, ImportError):
                raise OidcStorageError(
                    "Could not read leftover OIDC credentials from keyring"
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
    ) -> None:
        await self._wait_for_worker(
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
        if kind is TokenStoreKind.FILE:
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

    def _save_locked(self, tokens: OidcTokens) -> None:
        if _is_storage_disabled() and self._uses_backing_store():
            raise OidcStorageError("OIDC credential storage is disabled")
        with _slot_mutex(cross_process=self._uses_backing_store()):
            self._save(tokens)
            _bump_session_generation_locked()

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
        tenant: OidcTenant,
        *,
        expected_generation: int | None = None,
    ) -> None:
        """Record ``tenant`` on the stored session, if it is still ``tokens``'s
        session (and no in-process logout/login superseded
        ``expected_generation`` — a session generation): a sign-out or another
        sign-in is not overwritten, while a benign same-session token refresh
        still allows recording the discovered tenant.
        """
        if _is_storage_disabled() and self._uses_backing_store():
            raise OidcStorageError("OIDC credential storage is disabled")
        with _slot_mutex(cross_process=self._uses_backing_store()):
            if (
                expected_generation is not None
                and oidc_session_generation() != expected_generation
            ):
                return
            current = self._reload()
            if current is None or not current.same_session(tokens):
                return
            if (
                expected_generation is not None
                and oidc_session_generation() != expected_generation
            ):
                return
            if current.tenant == tenant:
                return
            self._save_or_restore(
                current.model_copy(update={"tenant": tenant}), previous=current
            )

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
            self._clear()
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
            self._clear()
            _bump_session_generation_locked()
            return True

    def _read_leftover_stores(self, primary_kind: TokenStoreKind) -> list[OidcTokens]:
        """Read any leftover OIDC bundles in non-active persistent stores so
        sign-out can revoke refresh tokens left behind from another mode.
        """
        if not self._uses_backing_store():
            return []
        leftovers: list[OidcTokens] = []
        file_entries = [] if primary_kind is TokenStoreKind.FILE else [_KEYRING_ENTRY]
        if not _overflow_is_live(primary_kind):
            file_entries.append(_OVERFLOW_ENTRY)
        for entry in file_entries:
            try:
                raw_file = _OIDC_LOCAL_STORE.file.get(entry)
            except TokenStoreError:
                raw_file = None
            if raw_file is not None:
                try:
                    leftovers.append(OidcTokens.model_validate_json(raw_file))
                except ValidationError:
                    pass
        if (
            primary_kind is not TokenStoreKind.KEYRING
            and os.environ.get(_DISABLE_KEYRING_ENV_VAR) != "1"
            and has_keyring_backend()
        ):
            try:
                raw_keyring = read_keyring_secret(_KEYRING_SERVICE, _KEYRING_ENTRY)
            except (KeyringError, ImportError):
                raw_keyring = None
            if raw_keyring is not None:
                try:
                    leftovers.append(
                        OidcTokens.model_validate_json(_decode_stored_json(raw_keyring))
                    )
                except ValidationError:
                    pass
        return leftovers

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
            try:
                primary = self._reload()
            except OidcStorageError:
                primary = None
            if primary is not None:
                taken.append(primary)
            for leftover in self._read_leftover_stores(kind):
                if not any(
                    existing.refresh_token == leftover.refresh_token
                    and (existing.issuer, existing.client_id)
                    == (leftover.issuer, leftover.client_id)
                    for existing in taken
                ):
                    taken.append(leftover)
            self._clear()
            _bump_session_generation_locked()
            return taken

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
        if _is_storage_disabled():
            return None
        with _slot_lock:
            kind, is_fallback = _active_store_backend()
            key = _cache_key(kind)
            if _cached is not _UNLOADED and _cached_key == key:
                return cast(OidcTokens | None, _cached)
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
        if kind is TokenStoreKind.KEYRING:
            try:
                raw = read_keyring_secret(_KEYRING_SERVICE, _KEYRING_ENTRY)
            except (KeyringError, ImportError):
                raise OidcStorageError(
                    "Could not read OIDC credentials from keyring"
                ) from None
            if raw is not None:
                raw = _decode_stored_json(raw)
            elif _overflow_is_live(kind):
                raw = self._read_overflow_entry()
        else:
            try:
                raw = _OIDC_LOCAL_STORE.get(
                    kind, _KEYRING_ENTRY, warn_fallback=warn_fallback
                )
            except InvalidTokenStoreFileError:
                raise OidcStorageError("Stored OIDC credentials are invalid") from None
            except TokenStoreError:
                raise OidcStorageError(
                    "Could not read OIDC credentials from file store"
                ) from None
        if raw is None:
            return None
        try:
            return OidcTokens.model_validate_json(raw)
        except ValidationError:
            # Validation errors can embed the entire stored token bundle.
            raise OidcStorageError("Stored OIDC credentials are invalid") from None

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

    def _save(self, tokens: OidcTokens) -> None:
        if _is_storage_disabled():
            raise OidcStorageError("OIDC credential storage is disabled")
        kind, is_fallback = _active_store_backend()
        _set_cached(_UNLOADED)
        if kind is TokenStoreKind.KEYRING:
            try:
                write_keyring_secret(
                    _KEYRING_SERVICE, _KEYRING_ENTRY, _encode_stored_json(tokens)
                )
            except KeyringSecretTooLargeError:
                if not _overflow_is_live(kind):
                    raise OidcStorageError(
                        "OIDC credentials are too large for the OS keyring"
                    ) from None
                self._write_overflow_entry(tokens)
            except (KeyringError, ImportError):
                raise OidcStorageError(
                    "Could not save OIDC credentials to keyring"
                ) from None
            else:
                if _overflow_is_live(kind):
                    self._delete_overflow_entry()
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

    def _read_overflow_entry(self) -> str | None:
        try:
            return _OIDC_LOCAL_STORE.file.get(_OVERFLOW_ENTRY)
        except InvalidTokenStoreFileError:
            logger.warning(
                "Ignoring invalid OIDC token store file %s", _OIDC_LOCAL_STORE.file.path
            )
            return None
        except TokenStoreError:
            raise OidcStorageError(
                "Could not read OIDC credentials from file store"
            ) from None

    def _write_overflow_entry(self, tokens: OidcTokens) -> None:
        file = _OIDC_LOCAL_STORE.file
        logger.warning(
            "OIDC credentials are too large for the OS keyring; storing them in %s",
            file.path,
        )
        try:
            file.set(_OVERFLOW_ENTRY, tokens.model_dump_json())
        except TokenStoreError:
            raise OidcStorageError(
                "Could not save OIDC credentials to file store"
            ) from None
        try:
            # An older keyring entry would shadow the overflow entry on read.
            self._delete_keyring_entry()
        except OidcStorageError:
            try:
                file.delete(_OVERFLOW_ENTRY)
            except TokenStoreError:
                logger.warning(
                    "Could not roll back OIDC token store file %s", file.path
                )
            raise

    def _delete_overflow_entry(self) -> None:
        # The file holds one entry: delete only ours, never a leftover file session.
        file = _OIDC_LOCAL_STORE.file
        try:
            if file.get(_OVERFLOW_ENTRY) is not None:
                file.delete(_OVERFLOW_ENTRY)
        except InvalidTokenStoreFileError:
            return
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
                    "Could not verify removal of OIDC credentials from keyring"
                ) from None
            if remaining is not None:
                raise OidcStorageError(
                    "Could not remove OIDC credentials from keyring"
                ) from None
        except (KeyringError, ImportError):
            raise OidcStorageError(
                "Could not remove OIDC credentials from keyring"
            ) from None

    def _clear_leftover_file(self) -> None:
        try:
            _OIDC_LOCAL_STORE.file.delete(_KEYRING_ENTRY)
        except UnsupportedTokenStoreVersionError:
            logger.warning(
                "Leaving newer-version OIDC token store file %s untouched during sign-out",
                _OIDC_LOCAL_STORE.file.path,
            )
        except TokenStoreError:
            logger.warning(
                "Could not clear leftover OIDC token store file %s during sign-out",
                _OIDC_LOCAL_STORE.file.path,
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

    def _clear(self) -> None:
        if _is_storage_disabled():
            raise OidcStorageError("OIDC credential storage is disabled")
        kind, _is_fallback = _active_store_backend()
        _set_cached(_UNLOADED)
        if kind is TokenStoreKind.KEYRING:
            self._delete_keyring_entry()
            if _overflow_is_live(kind):
                self._delete_overflow_entry()
            # Clear any leftover file store written by a prior headless/SSH or
            # forced-file session so stale refresh tokens cannot resurface.
            self._clear_leftover_file()
        else:
            try:
                _OIDC_LOCAL_STORE.delete(kind, _KEYRING_ENTRY)
            except TokenStoreError:
                raise OidcStorageError(
                    "Could not remove OIDC credentials from file store"
                ) from None
            if kind is TokenStoreKind.MEMORY:
                self._clear_leftover_file()
            # Clear any leftover OS keyring entry from an earlier auto-mode
            # sign-in when signing out with forced file/memory storage.
            self._clear_leftover_keyring()
        _set_cached(None, _cache_key(kind))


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
    global _cached, _cached_key
    _cached = value
    _cached_key = None if value is _UNLOADED else key


def clear_oidc_token_cache() -> None:
    """Forget the in-memory copy; the next read goes to the active store."""
    with _slot_lock:
        _set_cached(_UNLOADED)


__all__ = [
    "OidcCredentialStore",
    "OidcStorageError",
    "OidcTenant",
    "OidcTokens",
    "bump_oidc_slot_generation",
    "clear_oidc_token_cache",
    "is_oidc_storage_disabled",
    "oidc_session_generation",
    "oidc_slot_generation",
]
