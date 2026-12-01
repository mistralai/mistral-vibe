from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import tempfile
from threading import RLock
from typing import Literal, cast

import keyring
from keyring.errors import KeyringError, PasswordDeleteError
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError, field_serializer

from vibe.utils.file_lock import exclusive_file_lock

_KEYRING_SERVICE = "ai.mistral.vibe.oidc"
_KEYRING_ENTRY = "cli-oidc:v1:tokens"
_DISABLE_KEYRING_ENV_VAR = "VIBE_TEST_DISABLE_KEYRING"
# One credential slot is shared by service instances and worker event loops.
_slot_lock = RLock()
# Lightweight lock guarding only the in-memory generation counters. Kept
# separate from ``_slot_lock`` so event-loop callers reading or bumping the
# generation never block behind worker threads waiting on the cross-process
# file lock or a slow OS keyring prompt.
_generation_lock = RLock()
_UNLOADED = object()
# Process-wide copy of the slot, so hot paths do not read the keyring each time.
_cached: OidcTokens | None | object = _UNLOADED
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


@contextmanager
def _slot_mutex(*, cross_process: bool = False) -> Iterator[None]:
    """Serialize slot mutations in this process and, when ``cross_process`` is
    set, across processes sharing the OS user and keyring slot.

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

    async def take(self) -> OidcTokens | None:
        """Delete the stored session and return it, or ``None`` if the slot was
        empty or unreadable. The read and the delete share one slot lock (and
        the cross-process lock when available), so a concurrent refresh cannot
        rotate or restore the tokens in between.
        """
        return await self._wait_for_worker(
            asyncio.create_task(asyncio.to_thread(self._take_locked))
        )

    def _uses_keyring(self) -> bool:
        # Subclasses that override storage hooks (test fakes) stay in-process
        # and do not create lock files on disk.
        return type(self) is OidcCredentialStore

    def _save_locked(self, tokens: OidcTokens) -> None:
        if os.environ.get(_DISABLE_KEYRING_ENV_VAR) == "1" and self._uses_keyring():
            raise OidcStorageError("OIDC credential storage is disabled")
        with _slot_mutex(cross_process=self._uses_keyring()):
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
        if os.environ.get(_DISABLE_KEYRING_ENV_VAR) == "1" and self._uses_keyring():
            raise OidcStorageError("OIDC credential storage is disabled")
        with _slot_mutex(cross_process=self._uses_keyring()):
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
            self._save(current.model_copy(update={"tenant": tenant}))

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
        if os.environ.get(_DISABLE_KEYRING_ENV_VAR) == "1" and self._uses_keyring():
            raise OidcStorageError("OIDC credential storage is disabled")
        with _slot_mutex(cross_process=self._uses_keyring()):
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
            # Re-check after ``_reload()`` (a keyring read) and snapshot the
            # pre-save session generation so an event-loop
            # ``bump_oidc_slot_generation()`` during either the read or the
            # keyring write fences the refresh rather than stamping the
            # refreshed tokens with the post-logout generation.
            with _generation_lock:
                if (
                    expected_generation is not None
                    and _slot_generation != expected_generation
                ):
                    return None
                pre_save_session_gen = _session_generation
            self._save(tokens.model_copy(update={"tenant": current.tenant}))
            with _generation_lock:
                _bump_slot_generation_locked()
                if _session_generation != pre_save_session_gen:
                    return None
                return pre_save_session_gen

    def _clear_locked(self) -> None:
        if os.environ.get(_DISABLE_KEYRING_ENV_VAR) == "1" and self._uses_keyring():
            raise OidcStorageError("OIDC credential storage is disabled")
        with _slot_mutex(cross_process=self._uses_keyring()):
            self._clear()
            _bump_session_generation_locked()

    def _take_locked(self) -> OidcTokens | None:
        if os.environ.get(_DISABLE_KEYRING_ENV_VAR) == "1" and self._uses_keyring():
            raise OidcStorageError("OIDC credential storage is disabled")
        with _slot_mutex(cross_process=self._uses_keyring()):
            try:
                tokens = self._reload()
            except OidcStorageError:
                tokens = None
            self._clear()
            _bump_session_generation_locked()
            return tokens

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
        if os.environ.get(_DISABLE_KEYRING_ENV_VAR) == "1":
            return None
        with _slot_lock:
            if _cached is not _UNLOADED:
                return cast(OidcTokens | None, _cached)
            tokens = self._read()
            _set_cached(tokens)
            return tokens

    def _reload(self) -> OidcTokens | None:
        with _slot_lock:
            _set_cached(_UNLOADED)
            return self._load()

    def _read(self) -> OidcTokens | None:
        try:
            raw = keyring.get_password(_KEYRING_SERVICE, _KEYRING_ENTRY)
        except (KeyringError, ImportError):
            raise OidcStorageError(
                "Could not read OIDC credentials from keyring"
            ) from None
        if raw is None:
            return None
        try:
            return OidcTokens.model_validate_json(raw)
        except ValidationError:
            # Validation errors can embed the entire stored token bundle.
            raise OidcStorageError("Stored OIDC credentials are invalid") from None

    def _save(self, tokens: OidcTokens) -> None:
        if os.environ.get(_DISABLE_KEYRING_ENV_VAR) == "1":
            raise OidcStorageError("OIDC credential storage is disabled")
        _set_cached(_UNLOADED)
        try:
            keyring.set_password(
                _KEYRING_SERVICE, _KEYRING_ENTRY, tokens.model_dump_json()
            )
        except (KeyringError, ImportError):
            raise OidcStorageError(
                "Could not save OIDC credentials to keyring"
            ) from None
        _set_cached(tokens)

    def _clear(self) -> None:
        if os.environ.get(_DISABLE_KEYRING_ENV_VAR) == "1":
            raise OidcStorageError("OIDC credential storage is disabled")
        _set_cached(_UNLOADED)
        try:
            keyring.delete_password(_KEYRING_SERVICE, _KEYRING_ENTRY)
        except PasswordDeleteError:
            # macOS wraps access-denied errors too; only a confirmed miss is safe.
            try:
                remaining = keyring.get_password(_KEYRING_SERVICE, _KEYRING_ENTRY)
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
        _set_cached(None)


def _bump_slot_generation_locked() -> None:
    global _slot_generation
    with _generation_lock:
        _slot_generation += 1


def _bump_session_generation_locked() -> None:
    global _slot_generation, _session_generation
    with _generation_lock:
        _slot_generation += 1
        _session_generation += 1


def _set_cached(value: OidcTokens | None | object) -> None:
    global _cached
    _cached = value


def clear_oidc_token_cache() -> None:
    """Forget the in-memory copy; the next read goes to the keyring."""
    with _slot_lock:
        _set_cached(_UNLOADED)


__all__ = [
    "OidcCredentialStore",
    "OidcStorageError",
    "OidcTenant",
    "OidcTokens",
    "bump_oidc_slot_generation",
    "clear_oidc_token_cache",
    "oidc_session_generation",
    "oidc_slot_generation",
]
