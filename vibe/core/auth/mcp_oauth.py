from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
import errno
import time
from typing import TYPE_CHECKING, Final
import urllib.parse

import anyio.to_thread
import httpx2
import keyring.errors
from pydantic import AnyUrl, BaseModel, ConfigDict, ValidationError

from vibe import __version__
from vibe.core.config import MCPHttp, MCPOAuth, MCPStreamableHttp
from vibe.core.paths import MCP_OAUTH_TOKENS_FILE
from vibe.core.utils.exceptions import first_of_type
from vibe.observability.logging import logger
from vibe.utils.http import (
    MCP_CLIENT_NAME,
    VibeAsyncHTTPClient,
    build_ssl_context,
    mcp_user_agent,
)
from vibe.utils.keyring import (
    KeyringSecretTooLargeError,
    delete_api_key_from_keyring,
    forget_api_key_in_keyring_cache,
    get_api_key_from_keyring,
    set_api_key_in_keyring,
)
from vibe.utils.token_store import (
    LocalTokenStore,
    TokenStoreError,
    TokenStoreKind,
    UnsupportedTokenStoreVersionError,
    configured_token_store,
    has_keyring_backend,
    resolve_token_store,
)

# The MCP SDK is imported where used: its package import loads ~230 modules.
if TYPE_CHECKING:
    from mcp.client.auth import OAuthClientProvider, OAuthFlowError
    from mcp.shared.auth import (
        AuthorizationCodeResult,
        OAuthClientInformationFull,
        OAuthToken,
    )

    from mistralai_vibe_local_harness.vibe import MCPClientInfo
    from vibe.core.auth._mcp_oauth_provider import RefreshAwareOAuthClientProvider

_USERNAME_PREFIX: Final = "mcp-oauth"
_CLIENT_NAME: Final = "Mistral Vibe"
_LOGIN_TIMEOUT_SECONDS: Final = 300.0
# A login whose browser callback never arrives must not pin the loopback port
# until the process exits, so the callback wait is bounded: an abandoned login
# fails loudly after this long and releases the port for later attempts.
_CALLBACK_TIMEOUT_SECONDS: Final = 600.0
# What a streamable HTTP endpoint accepts: a POST that says both, per the spec.
_MCP_ACCEPT: Final = "application/json, text/event-stream"
_MCP_SESSION_ID_HEADER: Final = "mcp-session-id"
_MIN_REQUEST_LINE_PARTS: Final = 2
_HEADER_TERMINATORS: Final = frozenset({b"\r\n", b"\n", b""})
_EXPIRED_TOKEN_TIME: Final = -1.0


class MCPOAuthError(Exception):
    def _fmt(self) -> str:
        return self.__class__.__name__


class MCPOAuthPortInUse(MCPOAuthError):
    def __init__(self, *, port: int, server_alias: str) -> None:
        self.port = port
        self.server_alias = server_alias
        super().__init__(self._fmt())

    def _fmt(self) -> str:
        return (
            f"Loopback callback port {self.port} is already in use; cannot complete "
            f"OAuth login for MCP server {self.server_alias!r}. "
            "Set `auth.redirect_port` to a free port in this server's config and retry."
        )


class MCPOAuthCallbackTimeout(MCPOAuthError):
    def __init__(self, *, port: int, server_alias: str, timeout_seconds: float) -> None:
        self.port = port
        self.server_alias = server_alias
        self.timeout_seconds = timeout_seconds
        super().__init__(self._fmt())

    def _fmt(self) -> str:
        minutes = self.timeout_seconds / 60
        return (
            f"Timed out after {minutes:g} minutes waiting for the OAuth browser "
            f"callback for MCP server {self.server_alias!r}. The loopback port "
            f"{self.port} has been released; retry the login and complete the "
            "browser authorization this time."
        )


class MCPOAuthHeadlessError(MCPOAuthError):
    def __init__(self, *, server_alias: str) -> None:
        self.server_alias = server_alias
        super().__init__(self._fmt())

    def _fmt(self) -> str:
        return (
            f"No OS keyring backend is available; cannot store OAuth tokens for "
            f"MCP server {self.server_alias!r}. "
            'Switch this server to `auth.type = "static"` with `api_key_env` for '
            "headless or CI environments."
        )


class MCPOAuthInvalidGrant(MCPOAuthError):
    def __init__(self, *, server_alias: str, reason: str) -> None:
        self.server_alias = server_alias
        self.reason = reason
        super().__init__(self._fmt())

    def _fmt(self) -> str:
        return (
            f"OAuth refresh failed for MCP server {self.server_alias!r}: {self.reason}. "
            f"Run `/mcp login {self.server_alias}` to re-authenticate."
        )


class MCPOAuthTransientRefreshError(MCPOAuthError):
    def __init__(self, *, server_alias: str, reason: str) -> None:
        self.server_alias = server_alias
        self.reason = reason
        super().__init__(self._fmt())

    def _fmt(self) -> str:
        return (
            f"OAuth token refresh for MCP server {self.server_alias!r} hit a "
            f"transient error ({self.reason}); keeping stored credentials and will "
            "retry."
        )


class MCPOAuthLoginFailed(MCPOAuthError):
    def __init__(self, *, server_alias: str, reason: str) -> None:
        self.server_alias = server_alias
        self.reason = reason
        super().__init__(self._fmt())

    def _fmt(self) -> str:
        return (
            f"OAuth login failed for MCP server {self.server_alias!r}: {self.reason}. "
            f"Run `/mcp login {self.server_alias}` to retry."
        )


class MCPOAuthCredentialCleanupFailed(MCPOAuthError):
    def __init__(self, *, server_alias: str, reason: str) -> None:
        self.server_alias = server_alias
        self.reason = reason
        super().__init__(self._fmt())

    def _fmt(self) -> str:
        return (
            f"Failed to remove OAuth credentials for MCP server "
            f"{self.server_alias!r}: {self.reason}."
        )


class MCPOAuthCredentialRestoreFailed(MCPOAuthError):
    def __init__(self, *, server_alias: str, reason: str) -> None:
        self.server_alias = server_alias
        self.reason = reason
        super().__init__(self._fmt())

    def _fmt(self) -> str:
        return (
            f"Failed to restore OAuth credentials for MCP server "
            f"{self.server_alias!r} after an aborted removal: {self.reason}."
        )


class _MCPOAuthStorageError(MCPOAuthError):
    """Internal storage failure mapped at public MCP OAuth boundaries."""


_MCP_LOCAL_STORE = LocalTokenStore(
    "mcp_oauth", lambda: MCP_OAUTH_TOKENS_FILE.path, recover_on_corrupt=True
)


def _ensure_mcp_store_available(alias: str) -> None:
    try:
        configured = configured_token_store()
    except TokenStoreError as exc:
        raise _MCPOAuthStorageError(str(exc)) from exc
    if configured is TokenStoreKind.KEYRING and not has_keyring_backend():
        raise MCPOAuthHeadlessError(server_alias=alias)


def _kr_username(alias: str, kind: str) -> str:
    return f"{_USERNAME_PREFIX}:{alias}:{kind}"


def _overflow_key(username: str) -> str:
    return f"{username}:overflow"


def _keyring_get(username: str, *, allow_overflow: bool) -> str | None:
    # OAuth material has only ever been filed under the current service name, so
    # the legacy fallback can only ever miss -- and on macOS each service tried
    # is its own `security` subprocess, ~17ms, on the session startup path.
    value = get_api_key_from_keyring(username, search_legacy_services=False)
    if value is not None or not allow_overflow:
        return value
    return _store_get_overflow_file(username)


def _store_get_overflow_file(username: str) -> str | None:
    try:
        return _MCP_LOCAL_STORE.file.get(_overflow_key(username))
    except TokenStoreError:
        logger.warning(
            "Could not read MCP OAuth token store file %s", _MCP_LOCAL_STORE.file.path
        )
        return None


def _store_set_overflow_file(username: str, value: str) -> None:
    try:
        _MCP_LOCAL_STORE.file.set(_overflow_key(username), value)
    except TokenStoreError as exc:
        raise _MCPOAuthStorageError(str(exc)) from exc


def _store_get_leftover_overflow(username: str) -> str | None:
    try:
        kind, _is_fallback = resolve_token_store()
        configured = configured_token_store()
    except TokenStoreError as exc:
        raise _MCPOAuthStorageError(str(exc)) from exc
    # In auto keyring mode the overflow entry is live, so _kr_get backs it up.
    if kind is TokenStoreKind.KEYRING and configured is None:
        return None
    return _store_get_overflow_file(username)


def _write_overflow_entry(username: str, value: str) -> None:
    key = _overflow_key(username)
    file = _MCP_LOCAL_STORE.file
    with ExitStack() as stack:
        try:
            stack.enter_context(file.lock())
        except OSError:
            raise TokenStoreError("Could not lock token store file") from None
        previous = file.get(key)
        file.set(key, value)
        # An older keyring entry would shadow the overflow entry on read.
        try:
            delete_api_key_from_keyring(username, search_legacy_services=False)
        except keyring.errors.PasswordDeleteError:
            pass
        except Exception:
            # Roll back so the older entry stays the one that is read.
            try:
                if previous is None:
                    file.delete(key)
                else:
                    file.set(key, previous)
            except TokenStoreError:
                logger.warning(
                    "Could not roll back MCP OAuth token store file %s", file.path
                )
            raise


def _keyring_set(username: str, value: str, *, allow_overflow: bool) -> None:
    try:
        set_api_key_in_keyring(username, value)
    except KeyringSecretTooLargeError:
        if not allow_overflow:
            raise
        logger.warning(
            "%s is too large for the OS keyring; storing it in %s",
            username,
            _MCP_LOCAL_STORE.file.path,
        )
        _write_overflow_entry(username, value)
        return
    _delete_leftover_file(_overflow_key(username))


def _delete_overflow_entry(username: str) -> None:
    key = _overflow_key(username)
    try:
        _MCP_LOCAL_STORE.file.delete(key)
    except TokenStoreError:
        # Fail unless a successful read shows the entry is gone.
        try:
            still_stored = _MCP_LOCAL_STORE.file.get(key) is not None
        except TokenStoreError:
            still_stored = True
        if still_stored:
            raise
        logger.warning(
            "Could not clear MCP OAuth token store file %s", _MCP_LOCAL_STORE.file.path
        )


def _keyring_delete(username: str, *, allow_overflow: bool) -> None:
    try:
        delete_api_key_from_keyring(username, search_legacy_services=False)
    except keyring.errors.PasswordDeleteError:
        pass
    if allow_overflow:
        _delete_overflow_entry(username)
    else:
        _delete_leftover_file(_overflow_key(username))


def _store_get(username: str) -> str | None:
    try:
        kind, is_fallback = resolve_token_store()
        if kind is TokenStoreKind.KEYRING:
            return _keyring_get(
                username, allow_overflow=configured_token_store() is None
            )
        return _MCP_LOCAL_STORE.get(kind, username, warn_fallback=is_fallback)
    except TokenStoreError as exc:
        raise _MCPOAuthStorageError(str(exc)) from exc


def _store_set(username: str, value: str) -> None:
    try:
        kind, is_fallback = resolve_token_store()
        if kind is TokenStoreKind.KEYRING:
            # A forced keyring store must fail rather than write the file.
            _keyring_set(
                username, value, allow_overflow=configured_token_store() is None
            )
            return
        _MCP_LOCAL_STORE.set(kind, username, value, warn_fallback=is_fallback)
    except TokenStoreError as exc:
        raise _MCPOAuthStorageError(str(exc)) from exc


def _delete_leftover_file(username: str) -> None:
    try:
        _MCP_LOCAL_STORE.file.delete(username)
    except UnsupportedTokenStoreVersionError:
        logger.warning(
            "Leaving newer-version MCP OAuth token store file %s untouched during cleanup",
            _MCP_LOCAL_STORE.file.path,
        )
    except TokenStoreError:
        logger.warning(
            "Could not clear leftover MCP OAuth token store file %s during cleanup",
            _MCP_LOCAL_STORE.file.path,
        )


def _delete_leftover_keyring(username: str) -> None:
    _delete_leftover_file(_overflow_key(username))
    if not has_keyring_backend():
        return
    try:
        if get_api_key_from_keyring(username, search_legacy_services=False) is None:
            return
        delete_api_key_from_keyring(username)
    except keyring.errors.PasswordDeleteError:
        pass
    except keyring.errors.KeyringError:
        logger.warning(
            "Could not clear leftover MCP OAuth keyring entry %s during cleanup",
            username,
        )


def _store_delete(username: str) -> None:
    try:
        kind, _is_fallback = resolve_token_store()
        if kind is TokenStoreKind.KEYRING:
            _keyring_delete(username, allow_overflow=configured_token_store() is None)
            # Clear any leftover file entry written by a prior headless/SSH or
            # forced-file session so stale tokens cannot resurface.
            _delete_leftover_file(username)
            return
        _MCP_LOCAL_STORE.delete(kind, username)
        if kind is TokenStoreKind.MEMORY:
            _delete_leftover_file(username)
        # Clear any leftover OS keyring entry from an earlier auto-mode session
        # when cleaning up under forced file/memory storage.
        _delete_leftover_keyring(username)
    except TokenStoreError as exc:
        raise _MCPOAuthStorageError(str(exc)) from exc


def _store_get_fallback_file(username: str) -> str | None:
    try:
        kind, _is_fallback = resolve_token_store()
    except TokenStoreError as exc:
        raise _MCPOAuthStorageError(str(exc)) from exc
    if kind is TokenStoreKind.FILE:
        return None
    try:
        return _MCP_LOCAL_STORE.file.get(username)
    except TokenStoreError:
        logger.warning(
            "Could not read leftover MCP OAuth token store file %s during snapshot",
            _MCP_LOCAL_STORE.file.path,
        )
        return None


def _store_set_fallback_file(username: str, value: str) -> None:
    try:
        _MCP_LOCAL_STORE.file.set(username, value)
    except TokenStoreError as exc:
        raise _MCPOAuthStorageError(str(exc)) from exc


def _store_get_leftover_keyring(username: str) -> str | None:
    try:
        kind, _is_fallback = resolve_token_store()
    except TokenStoreError as exc:
        raise _MCPOAuthStorageError(str(exc)) from exc
    if kind is TokenStoreKind.KEYRING or not has_keyring_backend():
        return None
    try:
        return _keyring_get(username, allow_overflow=False)
    except keyring.errors.KeyringError:
        logger.warning(
            "Could not read leftover MCP OAuth keyring entry %s during snapshot",
            username,
        )
        return None


def _store_set_leftover_keyring(username: str, value: str) -> None:
    set_api_key_in_keyring(username, value)


async def _kr_get(username: str) -> str | None:
    return await anyio.to_thread.run_sync(_store_get, username)


async def _kr_set(username: str, value: str) -> None:
    await anyio.to_thread.run_sync(_store_set, username, value)


async def _kr_delete(username: str) -> None:
    await anyio.to_thread.run_sync(_store_delete, username)


async def _kr_load[M: BaseModel](username: str, model: type[M]) -> M | None:
    raw = await _kr_get(username)
    if raw is None:
        return None
    try:
        return model.model_validate_json(raw)
    except ValidationError:
        # Never log the exception: its message embeds the stored secret.
        logger.warning("Ignoring unreadable keyring entry %s", username)
        return None


class Fingerprint(BaseModel):
    """Config-drift detection marker for OAuth MCP servers.

    Captures the server URL, normalized scopes, and client identity marker
    (client_id, client_metadata_url, or "<dcr>" for DCR flow).
    Two fingerprints are equal if all fields match; changes indicate the config
    has changed and re-authentication is needed.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    scopes_sorted: tuple[str, ...]
    client_marker: str

    @classmethod
    def compute(cls, server: MCPHttp | MCPStreamableHttp) -> Fingerprint:
        auth = server.auth
        if not isinstance(auth, MCPOAuth):
            raise TypeError(
                "Fingerprint.compute requires an OAuth-configured MCP server; "
                f"server {server.name!r} uses auth.type={type(auth).__name__}"
            )
        scopes = tuple(sorted({s.strip() for s in auth.scopes if s.strip()}))
        if auth.client_id:
            marker = auth.client_id
        elif auth.client_metadata_url:
            marker = str(auth.client_metadata_url)
        else:
            marker = "<dcr>"
        return cls(url=server.url, scopes_sorted=scopes, client_marker=marker)

    @classmethod
    async def load(cls, alias: str) -> Fingerprint | None:
        return await _kr_load(_kr_username(alias, "fingerprint"), cls)

    async def save(self, alias: str) -> None:
        await _kr_set(_kr_username(alias, "fingerprint"), self.model_dump_json())

    @classmethod
    async def delete(cls, alias: str) -> None:
        await _kr_delete(_kr_username(alias, "fingerprint"))


class StoredOAuthTokens(BaseModel):
    model_config = ConfigDict(extra="ignore")

    access_token: str
    token_type: str = "Bearer"
    expires_in: int | None = None
    scope: str | None = None
    refresh_token: str | None = None
    expires_at: float | None = None

    @classmethod
    def from_token(cls, token: OAuthToken) -> StoredOAuthTokens:
        expires_at = (
            time.time() + token.expires_in if token.expires_in is not None else None
        )
        return cls(**token.model_dump(), expires_at=expires_at)

    def to_token(self) -> OAuthToken:
        from mcp.shared.auth import OAuthToken

        return OAuthToken.model_validate(self.model_dump(exclude={"expires_at"}))


class KeyringTokenStorage:
    def __init__(
        self,
        alias: str,
        *,
        fallback_client_info: OAuthClientInformationFull | None = None,
        fresh_reads: bool = False,
        can_register: bool = True,
    ) -> None:
        _ensure_mcp_store_available(alias)
        self._alias = alias
        self._fallback_client_info = fallback_client_info
        # Another Vibe process may have rotated what this process's keyring cache holds.
        self._fresh_reads = fresh_reads
        self._can_register = can_register
        self.token_expiry_time: float | None = None

    async def _load[M: BaseModel](self, kind: str, model: type[M]) -> M | None:
        username = _kr_username(self._alias, kind)
        if not self._fresh_reads:
            return await _kr_load(username, model)
        forget_api_key_in_keyring_cache(username)
        loaded = await _kr_load(username, model)
        if loaded is None:
            # A miss may be another process mid-write: keep it out of the cache.
            forget_api_key_in_keyring_cache(username)
        return loaded

    async def get_tokens(self) -> OAuthToken | None:
        stored = await self._load("tokens", StoredOAuthTokens)
        if stored is None:
            self.token_expiry_time = None
            return None
        self.token_expiry_time = stored.expires_at
        if stored.expires_at is None and stored.expires_in is not None:
            self.token_expiry_time = _EXPIRED_TOKEN_TIME
        return stored.to_token()

    async def set_tokens(self, tokens: OAuthToken) -> None:
        stored = StoredOAuthTokens.from_token(tokens)
        self.token_expiry_time = stored.expires_at
        await _kr_set(_kr_username(self._alias, "tokens"), stored.model_dump_json())

    async def delete_tokens(self) -> None:
        await _kr_delete(_kr_username(self._alias, "tokens"))
        self.token_expiry_time = None

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        from mcp.shared.auth import OAuthClientInformationFull

        info = await self._load("client_info", OAuthClientInformationFull)
        return self._fallback_client_info if info is None else info

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        if not self._can_register:
            from mcp.client.auth import OAuthFlowError

            # Would overwrite the client registration other Vibe processes share.
            raise OAuthFlowError("Interactive MCP OAuth login is required")
        await _kr_set(
            _kr_username(self._alias, "client_info"), client_info.model_dump_json()
        )

    async def delete_client_info(self) -> None:
        await _kr_delete(_kr_username(self._alias, "client_info"))


@dataclass(frozen=True, slots=True)
class OAuthCredentialBackup:
    """Opaque process-local backup used only to roll back catalog removal."""

    keyring_available: bool
    tokens: str | None = field(repr=False)
    client_info: str | None = field(repr=False)
    fingerprint: str | None = field(repr=False)
    fallback_tokens: str | None = field(default=None, repr=False)
    fallback_client_info: str | None = field(default=None, repr=False)
    fallback_fingerprint: str | None = field(default=None, repr=False)
    keyring_tokens: str | None = field(default=None, repr=False)
    keyring_client_info: str | None = field(default=None, repr=False)
    keyring_fingerprint: str | None = field(default=None, repr=False)
    overflow_tokens: str | None = field(default=None, repr=False)
    overflow_client_info: str | None = field(default=None, repr=False)
    overflow_fingerprint: str | None = field(default=None, repr=False)


async def snapshot_oauth_credentials(alias: str) -> OAuthCredentialBackup:
    try:
        KeyringTokenStorage(alias=alias)
    except MCPOAuthHeadlessError:
        return OAuthCredentialBackup(
            keyring_available=False, tokens=None, client_info=None, fingerprint=None
        )
    try:
        return OAuthCredentialBackup(
            keyring_available=True,
            tokens=await _kr_get(_kr_username(alias, "tokens")),
            client_info=await _kr_get(_kr_username(alias, "client_info")),
            fingerprint=await _kr_get(_kr_username(alias, "fingerprint")),
            fallback_tokens=await anyio.to_thread.run_sync(
                _store_get_fallback_file, _kr_username(alias, "tokens")
            ),
            fallback_client_info=await anyio.to_thread.run_sync(
                _store_get_fallback_file, _kr_username(alias, "client_info")
            ),
            fallback_fingerprint=await anyio.to_thread.run_sync(
                _store_get_fallback_file, _kr_username(alias, "fingerprint")
            ),
            keyring_tokens=await anyio.to_thread.run_sync(
                _store_get_leftover_keyring, _kr_username(alias, "tokens")
            ),
            keyring_client_info=await anyio.to_thread.run_sync(
                _store_get_leftover_keyring, _kr_username(alias, "client_info")
            ),
            keyring_fingerprint=await anyio.to_thread.run_sync(
                _store_get_leftover_keyring, _kr_username(alias, "fingerprint")
            ),
            overflow_tokens=await anyio.to_thread.run_sync(
                _store_get_leftover_overflow, _kr_username(alias, "tokens")
            ),
            overflow_client_info=await anyio.to_thread.run_sync(
                _store_get_leftover_overflow, _kr_username(alias, "client_info")
            ),
            overflow_fingerprint=await anyio.to_thread.run_sync(
                _store_get_leftover_overflow, _kr_username(alias, "fingerprint")
            ),
        )
    except (keyring.errors.KeyringError, _MCPOAuthStorageError) as exc:
        raise MCPOAuthCredentialCleanupFailed(
            server_alias=alias, reason=f"could not snapshot credentials: {exc}"
        ) from exc


async def restore_oauth_credentials(alias: str, backup: OAuthCredentialBackup) -> None:
    if not backup.keyring_available:
        return
    try:
        for kind, value in (
            ("tokens", backup.tokens),
            ("client_info", backup.client_info),
            ("fingerprint", backup.fingerprint),
        ):
            username = _kr_username(alias, kind)
            if value is None:
                await _kr_delete(username)
            else:
                await _kr_set(username, value)
        for kind, value in (
            ("tokens", backup.fallback_tokens),
            ("client_info", backup.fallback_client_info),
            ("fingerprint", backup.fallback_fingerprint),
        ):
            if value is not None:
                await anyio.to_thread.run_sync(
                    _store_set_fallback_file, _kr_username(alias, kind), value
                )
        for kind, value in (
            ("tokens", backup.keyring_tokens),
            ("client_info", backup.keyring_client_info),
            ("fingerprint", backup.keyring_fingerprint),
        ):
            if value is not None:
                await anyio.to_thread.run_sync(
                    _store_set_leftover_keyring, _kr_username(alias, kind), value
                )
        # Last, since the keyring writes above may clear the overflow entry.
        for kind, value in (
            ("tokens", backup.overflow_tokens),
            ("client_info", backup.overflow_client_info),
            ("fingerprint", backup.overflow_fingerprint),
        ):
            if value is not None:
                await anyio.to_thread.run_sync(
                    _store_set_overflow_file, _kr_username(alias, kind), value
                )
    except (keyring.errors.KeyringError, _MCPOAuthStorageError) as exc:
        raise MCPOAuthCredentialRestoreFailed(
            server_alias=alias, reason=str(exc)
        ) from exc


async def delete_oauth_credentials(alias: str) -> None:
    try:
        storage = KeyringTokenStorage(alias=alias)
        await storage.delete_tokens()
        await storage.delete_client_info()
        await Fingerprint.delete(alias)
    except MCPOAuthHeadlessError:
        # No usable keyring backend means nothing was ever stored, so there is
        # nothing to delete. Deleting is a no-op rather than a failure.
        return
    except (keyring.errors.KeyringError, _MCPOAuthStorageError) as exc:
        raise MCPOAuthCredentialCleanupFailed(
            server_alias=alias, reason=str(exc)
        ) from exc
    except MCPOAuthError:
        raise


_LOGO_SVG: Final = (
    '<svg class="mark" viewBox="0 0 162 162" xmlns="http://www.w3.org/2000/svg" '
    'aria-hidden="true">'
    '<path d="M50.9987 32.0001H30.9987V50.0001H50.9987V32.0001Z"/>'
    '<path d="M130.999 32.0001H110.999V50.0001H130.999V32.0001Z"/>'
    '<path d="M90.9988 92.0002H70.9988V110H90.9988V92.0002Z"/>'
    '<path d="M50.9987 92.0002H30.9987V110H50.9987V92.0002Z"/>'
    '<path d="M130.999 92.0002H110.999V110H130.999V92.0002Z"/>'
    '<path d="M70.9987 52.0004H30.9987V70.0004H70.9987V52.0004Z"/>'
    '<path d="M71.0002 112H11V130.001H71.0002V112Z"/>'
    '<path d="M151 112H90.9998V130.001H151V112Z"/>'
    '<path d="M130.999 72.0002H30.9987V90.0003H130.999V72.0002Z"/>'
    '<path d="M131 52.0004H90.9998V70.0004H131V52.0004Z"/>'
    "</svg>"
)

_FAVICON_DATA_URL: Final = (
    "data:image/svg+xml;utf8,"
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 162 162' fill='%23FA500F'>"
    "<path d='M50.9987 32.0001H30.9987V50.0001H50.9987V32.0001Z'/>"
    "<path d='M130.999 32.0001H110.999V50.0001H130.999V32.0001Z'/>"
    "<path d='M90.9988 92.0002H70.9988V110H90.9988V92.0002Z'/>"
    "<path d='M50.9987 92.0002H30.9987V110H50.9987V92.0002Z'/>"
    "<path d='M130.999 92.0002H110.999V110H130.999V92.0002Z'/>"
    "<path d='M70.9987 52.0004H30.9987V70.0004H70.9987V52.0004Z'/>"
    "<path d='M71.0002 112H11V130.001H71.0002V112Z'/>"
    "<path d='M151 112H90.9998V130.001H151V112Z'/>"
    "<path d='M130.999 72.0002H30.9987V90.0003H130.999V72.0002Z'/>"
    "<path d='M131 52.0004H90.9998V70.0004H131V52.0004Z'/>"
    "</svg>"
)

_BASE_STYLE: Final = """
:root { color-scheme: light dark; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
       display: flex; align-items: center; justify-content: center;
       min-height: 100vh; margin: 0;
       background: light-dark(#FBFBF8, #171722);
       color: light-dark(#15202b, #FBFBF8); }
.card { padding: 2.5rem 3rem; border-radius: 12px;
        background: light-dark(#F5F4EF, #242433);
        box-shadow: 0 1px 3px rgba(0,0,0,.06), 0 8px 24px rgba(0,0,0,.12);
        text-align: center; max-width: 28rem; }
.mark { width: 64px; height: 64px; display: block; margin: 0 auto 1.25rem; }
.mark path { fill: #FA500F; }
h1 { font-size: 1.4rem; margin: 0 0 .5rem; font-weight: 600; }
p { margin: 0; opacity: .7; }
"""


def _render_page(*, title: str, heading: str, body: str) -> bytes:
    return (
        f"<!DOCTYPE html>\n"
        f'<html lang="en">\n'
        f"<head>\n"
        f'<meta charset="utf-8">\n'
        f"<title>{title}</title>\n"
        f'<link rel="icon" href="{_FAVICON_DATA_URL}">\n'
        f"<style>{_BASE_STYLE}</style>\n"
        f"</head>\n"
        f"<body>\n"
        f'<div class="card">\n'
        f"{_LOGO_SVG}\n"
        f"<h1>{heading}</h1>\n"
        f"<p>{body}</p>\n"
        f"</div>\n"
        f"</body>\n"
        f"</html>\n"
    ).encode()


_SUCCESS_HTML: Final = _render_page(
    title="Mistral Vibe - Login complete",
    heading="Login complete",
    body="You can close this tab and return to Mistral Vibe.",
)

_ERROR_HTML: Final = _render_page(
    title="Mistral Vibe - Login failed",
    heading="Login failed",
    body="The authorization server did not return an authorization code. Return to Mistral Vibe and try again.",
)


def _http_response(status_line: bytes, body: bytes) -> bytes:
    return (
        status_line
        + b"Content-Type: text/html; charset=utf-8\r\n"
        + b"Connection: close\r\n"
        + b"Cache-Control: no-store\r\n"
        + b"Content-Length: "
        + str(len(body)).encode("ascii")
        + b"\r\n\r\n"
        + body
    )


class LoopbackCallbackHandler:
    def __init__(self, *, port: int, server_alias: str) -> None:
        self._port = port
        self._server_alias = server_alias

    async def _fail(
        self,
        writer: asyncio.StreamWriter,
        msg: str,
        *,
        future: asyncio.Future[AuthorizationCodeResult],
    ) -> None:
        writer.write(_http_response(b"HTTP/1.1 400 Bad Request\r\n", _ERROR_HTML))
        await writer.drain()
        if not future.done():
            future.set_exception(
                MCPOAuthError(f"OAuth callback for {self._server_alias!r} {msg}")
            )

    async def serve_once(self) -> AuthorizationCodeResult:
        from mcp.shared.auth import AuthorizationCodeResult

        loop = asyncio.get_running_loop()
        future: asyncio.Future[AuthorizationCodeResult] = loop.create_future()

        async def handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                request_line = await reader.readline()
                while True:
                    line = await reader.readline()
                    if line in _HEADER_TERMINATORS:
                        break
                parts = request_line.split(b" ", 2)
                if len(parts) < _MIN_REQUEST_LINE_PARTS:
                    await self._fail(
                        writer, "received a malformed HTTP request", future=future
                    )
                    return
                path = parts[1].decode("latin-1", errors="replace")
                query = urllib.parse.urlparse(path).query
                params = urllib.parse.parse_qs(query)
                code_values = params.get("code") or []
                state_values = params.get("state") or []
                iss_values = params.get("iss") or []
                if not code_values:
                    await self._fail(
                        writer, "missing 'code' query parameter", future=future
                    )
                    return
                writer.write(_http_response(b"HTTP/1.1 200 OK\r\n", _SUCCESS_HTML))
                await writer.drain()
                if not future.done():
                    future.set_result(
                        AuthorizationCodeResult(
                            code=code_values[0],
                            state=state_values[0] if state_values else None,
                            iss=iss_values[0] if iss_values else None,
                        )
                    )
            except BaseException as exc:
                if not future.done():
                    future.set_exception(exc)
                raise
            finally:
                writer.close()
                with _suppress_close_errors():
                    await writer.wait_closed()

        try:
            server = await asyncio.start_server(
                handle, host="127.0.0.1", port=self._port
            )
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                raise MCPOAuthPortInUse(
                    port=self._port, server_alias=self._server_alias
                ) from exc
            raise

        try:
            # Bounded so an abandoned login releases the port instead of
            # blocking every later login on this machine.
            return await asyncio.wait_for(future, timeout=_CALLBACK_TIMEOUT_SECONDS)
        except TimeoutError:
            raise MCPOAuthCallbackTimeout(
                port=self._port,
                server_alias=self._server_alias,
                timeout_seconds=_CALLBACK_TIMEOUT_SECONDS,
            ) from None
        finally:
            server.close()
            with _suppress_close_errors():
                await server.wait_closed()


class _suppress_close_errors:
    def __enter__(self) -> None:
        return None

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> bool:
        return exc_type is not None and issubclass(
            exc_type, (ConnectionError, OSError, asyncio.CancelledError)
        )


def unwrap_oauth_refresh_error(
    exc: BaseException,
) -> MCPOAuthInvalidGrant | MCPOAuthTransientRefreshError | OAuthFlowError | None:
    """Find a known OAuth error inside a possibly-grouped exception (streamable_http wraps auth-flow errors in an ExceptionGroup)."""
    if (invalid_grant := first_of_type(exc, MCPOAuthInvalidGrant)) is not None:
        return invalid_grant
    if (transient := first_of_type(exc, MCPOAuthTransientRefreshError)) is not None:
        return transient
    from mcp.client.auth import OAuthFlowError

    return first_of_type(exc, OAuthFlowError)


def build_oauth_provider(
    server: MCPHttp | MCPStreamableHttp,
    *,
    redirect_handler: Callable[[str], Awaitable[None]],
    callback_handler: Callable[[], Awaitable[AuthorizationCodeResult]],
    interactive: bool = True,
) -> RefreshAwareOAuthClientProvider:
    auth = server.auth
    if not isinstance(auth, MCPOAuth):
        raise TypeError(
            "build_oauth_provider requires an OAuth-configured MCP server; "
            f"server {server.name!r} uses auth.type={type(auth).__name__}"
        )
    from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata

    from vibe.core.auth._mcp_oauth_provider import (
        ConfiguredScopeClientMetadata,
        RefreshAwareOAuthClientProvider,
    )

    redirect_uri = AnyUrl(f"http://127.0.0.1:{auth.redirect_port}/callback")
    scope = " ".join(s for s in auth.scopes if s) or None
    # Without configured scopes, the SDK picks them from the server's metadata.
    metadata_type = ConfiguredScopeClientMetadata if scope else OAuthClientMetadata
    metadata = metadata_type(
        redirect_uris=[redirect_uri],
        scope=scope,
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
        client_name=_CLIENT_NAME,
    )
    client_metadata_url = (
        str(auth.client_metadata_url) if auth.client_metadata_url else None
    )
    fallback_client_info = None
    if auth.client_id:
        fallback_client_info = OAuthClientInformationFull(
            client_id=auth.client_id,
            redirect_uris=[redirect_uri],
            scope=scope,
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
            client_name=_CLIENT_NAME,
        )
    return RefreshAwareOAuthClientProvider(
        server_url=server.url,
        client_metadata=metadata,
        storage=KeyringTokenStorage(
            alias=server.name,
            fallback_client_info=fallback_client_info,
            fresh_reads=True,
            can_register=interactive,
        ),
        server_alias=server.name,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
        client_metadata_url=client_metadata_url,
    )


async def perform_oauth_login(
    server: MCPHttp | MCPStreamableHttp,
    *,
    on_url: Callable[[str], Awaitable[None]],
    headers: Mapping[str, str] | None = None,
    desktop_client_info: MCPClientInfo | None = None,
) -> None:
    auth = server.auth
    if not isinstance(auth, MCPOAuth):
        raise TypeError(
            "perform_oauth_login requires an OAuth-configured MCP server; "
            f"server {server.name!r} uses auth.type={type(auth).__name__}"
        )
    from mcp.client.auth import OAuthFlowError, OAuthTokenError

    declared = dict(headers or {})
    try:
        try:
            await _attempt_oauth_login(
                server, auth, on_url, declared, desktop_client_info
            )
        except MCPOAuthInvalidGrant:
            # invalid_grant already cleared the stored tokens; retry reauthorizes.
            await _attempt_oauth_login(
                server, auth, on_url, declared, desktop_client_info
            )
        except MCPOAuthTransientRefreshError:
            # A non-invalid_grant refresh failure (e.g. pruned DCR client -> 5xx)
            # keeps the creds, so a plain retry just re-refreshes and fails the
            # same way. Drop them and retry once as a fresh authorization.
            await delete_oauth_credentials(server.name)
            await _attempt_oauth_login(
                server, auth, on_url, declared, desktop_client_info
            )
    except MCPOAuthTransientRefreshError as exc:
        raise MCPOAuthLoginFailed(
            server_alias=server.name, reason=f"Transient error: {exc.reason}"
        ) from exc
    except (
        OAuthTokenError,
        OAuthFlowError,
        _MCPOAuthStorageError,
        keyring.errors.KeyringError,
        httpx2.HTTPError,
        OSError,
    ) as exc:
        raise MCPOAuthLoginFailed(server_alias=server.name, reason=str(exc)) from exc
    # A probe the server never challenges leaves no token, so fail loudly rather than save a false-success fingerprint.
    try:
        if await KeyringTokenStorage(alias=server.name).get_tokens() is None:
            raise MCPOAuthLoginFailed(
                server_alias=server.name,
                reason="the server never issued an OAuth challenge, so no token was obtained",
            )
        await Fingerprint.compute(server).save(server.name)
    except (_MCPOAuthStorageError, keyring.errors.KeyringError) as exc:
        raise MCPOAuthLoginFailed(server_alias=server.name, reason=str(exc)) from exc


async def _attempt_oauth_login(
    server: MCPHttp | MCPStreamableHttp,
    auth: MCPOAuth,
    on_url: Callable[[str], Awaitable[None]],
    declared_headers: Mapping[str, str],
    desktop_client_info: MCPClientInfo | None,
) -> None:
    # Fresh provider per attempt so a retry reads the current keyring state, not
    # the previous attempt's in-memory tokens.
    handler = LoopbackCallbackHandler(port=auth.redirect_port, server_alias=server.name)
    provider = build_oauth_provider(
        server, redirect_handler=on_url, callback_handler=handler.serve_once
    )
    await _request_oauth_login(server, provider, declared_headers, desktop_client_info)


def _initialize_message(client_info: MCPClientInfo | None) -> dict[str, object]:
    from mcp.types.version import LATEST_HANDSHAKE_VERSION

    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": LATEST_HANDSHAKE_VERSION,
            "capabilities": {},
            "clientInfo": {
                "name": client_info.name if client_info else MCP_CLIENT_NAME,
                "version": client_info.version if client_info else __version__,
            },
        },
    }


def _tools_list_message() -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}


async def _request_oauth_login(
    server: MCPHttp | MCPStreamableHttp,
    provider: OAuthClientProvider,
    declared_headers: Mapping[str, str],
    desktop_client_info: MCPClientInfo | None,
) -> None:
    async with VibeAsyncHTTPClient(
        auth=provider, timeout=_LOGIN_TIMEOUT_SECONDS, verify=build_ssl_context()
    ) as client:
        # A login has nothing to ask; it needs the 401 that starts the flow.
        # Streamable HTTP endpoints route on POST and answer a bare GET with
        # 405 before looking at credentials, so only a real ``initialize``
        # draws the challenge. Streamed because an authorized server answers
        # with an event stream, and the login is done at the headers either way.
        #
        # Declared headers ride along for the same reason: this has to be the
        # request every other one to this url is, or a server that routes on
        # them need not answer with the challenge at all. ``Accept`` stays
        # ours -- the transport depends on it.
        stored = await KeyringTokenStorage(alias=server.name).get_tokens()
        headers = {**declared_headers, "Accept": _MCP_ACCEPT}
        if desktop_client_info is not None and not any(
            name.lower() == "user-agent" for name in headers
        ):
            headers["User-Agent"] = mcp_user_agent(
                "desktop", desktop_version=desktop_client_info.version
            )
        async with client.stream(
            "POST",
            server.url,
            json=_initialize_message(desktop_client_info),
            headers=headers,
        ) as response:
            session_id = response.headers.get(_MCP_SESSION_ID_HEADER)
        tokens = provider.context.current_tokens
        if tokens is not None and (
            stored is None or tokens.access_token != stored.access_token
        ):
            return
        # A server may keep ``initialize`` open and challenge only the methods
        # behind it, so a stale stored token is only rejected here.
        if session_id:
            headers[_MCP_SESSION_ID_HEADER] = session_id
        async with client.stream(
            "POST", server.url, json=_tools_list_message(), headers=headers
        ):
            pass
