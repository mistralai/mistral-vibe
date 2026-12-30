"""Process-owned MCP authorization and interactive OAuth composition."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import time
from typing import TYPE_CHECKING
import weakref

from vibe.app_server._session_backend_port import (
    MCPAuthorizationProvider,
    MCPAuthorizationRef,
    MCPAuthorizationRequired,
    MCPAuthorizationResult,
    MCPAuthorizationSnapshot,
    MCPCatalogOwner,
)
from vibe.core.auth.mcp_oauth import (
    Fingerprint,
    KeyringTokenStorage,
    MCPOAuthError,
    MCPOAuthInvalidGrant,
    MCPOAuthTransientRefreshError,
    build_oauth_provider,
    delete_oauth_credentials,
    perform_oauth_login,
    restore_oauth_credentials,
    snapshot_oauth_credentials,
    unwrap_oauth_refresh_error,
)
from vibe.core.config import (
    MCPHttp,
    MCPOAuth,
    MCPServer,
    MCPStaticAuth,
    MCPStreamableHttp,
)
from vibe.utils.http import VibeAsyncHTTPClient, build_ssl_context

# The MCP SDK is imported where used: its package import loads ~230 modules.
if TYPE_CHECKING:
    from mcp.shared.auth import AuthorizationCodeResult

    from mistralai_vibe_local_harness.vibe import MCPClientInfo


type RemoteMCPServer = MCPHttp | MCPStreamableHttp
type AuthURLSink = Callable[[str], Awaitable[None]]


class _AnonymousCatalog:
    __slots__ = ("__weakref__",)


_ANONYMOUS_CONFIG_CATALOG = _AnonymousCatalog()
_ANONYMOUS_PLUGIN_CATALOG = _AnonymousCatalog()

type _Catalogs = weakref.WeakKeyDictionary[object, dict[str, MCPServer]]
type _ScopeKey = tuple[str, str]
type _StateKey = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class _AuthorizationState:
    descriptor_generation: tuple[bool, int]
    connection_generation: tuple[bool, int]
    authorization_material: tuple[bool, str]
    rejected_material: tuple[bool, str]


class MCPAuthenticationService(MCPAuthorizationProvider):
    """Resolve transient headers while keeping credentials isolated per principal."""

    def __init__(self) -> None:
        self._config_catalogs: dict[str, _Catalogs] = {}
        self._plugin_catalogs: dict[str, _Catalogs] = {}
        self._owner_scopes: weakref.WeakKeyDictionary[object, str] = (
            weakref.WeakKeyDictionary()
        )
        self._owner_finalizers: weakref.WeakKeyDictionary[
            object, weakref.finalize[[str], object]
        ] = weakref.WeakKeyDictionary()
        self._dirty_scopes: deque[str] = deque()
        self._pending_sweep_scopes: set[str] = set()
        self._principal_epochs: dict[str, int] = {}
        self._fingerprints: dict[_ScopeKey, str] = {}
        self._locks: dict[_StateKey, asyncio.Lock] = {}
        self._lock_users: dict[_StateKey, int] = {}
        self._refresh_failures: dict[_StateKey, int] = {}
        self._login_locks: dict[str, asyncio.Lock] = {}
        self._logins_in_flight: dict[str, int] = {}
        self._login_generations: dict[str, int] = {}
        self._descriptor_generations: dict[_StateKey, int] = {}
        self._connection_generations: dict[_StateKey, int] = {}
        self._authorization_material: dict[_StateKey, str] = {}
        self._rejected_material: dict[_StateKey, str] = {}

    def invalidate_principal(self, principal_scope: str | None) -> None:
        """Drop all cached catalogs, auth material, and rejections for one principal, or all when ``None``."""
        if principal_scope is None:
            scopes = (
                set(self._config_catalogs)
                | set(self._plugin_catalogs)
                | set(self._owner_scopes.values())
                | {key[0] for key in self._fingerprints}
                | {key[0] for key in self._locks}
                | {key[0] for key in self._descriptor_generations}
                | {key[0] for key in self._connection_generations}
                | {key[0] for key in self._authorization_material}
                | {key[0] for key in self._rejected_material}
                | set(self._pending_sweep_scopes)
                | set(self._principal_epochs)
            )
            for scope in scopes:
                self.invalidate_principal(scope)
            return
        self._pending_sweep_scopes.discard(principal_scope)
        self._principal_epochs[principal_scope] = (
            self._principal_epochs.get(principal_scope, 0) + 1
        )
        self._config_catalogs.pop(principal_scope, None)
        self._plugin_catalogs.pop(principal_scope, None)
        for owner in [
            owner
            for owner, scope in list(self._owner_scopes.items())
            if scope == principal_scope
        ]:
            self._owner_scopes.pop(owner, None)
            finalizer = self._owner_finalizers.pop(owner, None)
            if finalizer is not None:
                finalizer.detach()
        for scope_key in [
            key for key in self._fingerprints if key[0] == principal_scope
        ]:
            self._fingerprints.pop(scope_key, None)
        for mapping in (
            self._descriptor_generations,
            self._connection_generations,
            self._authorization_material,
            self._rejected_material,
        ):
            for state_key in [key for key in mapping if key[0] == principal_scope]:
                mapping.pop(state_key, None)
        has_busy_lock = False
        for state_key in [key for key in self._locks if key[0] == principal_scope]:
            if self._is_key_busy(state_key):
                has_busy_lock = True
            else:
                self._locks.pop(state_key, None)
        if has_busy_lock:
            self._pending_sweep_scopes.add(principal_scope)

    async def bind_catalog(
        self,
        servers: Sequence[MCPServer],
        *,
        owner: object | None = None,
        principal_scope: str | None = None,
    ) -> None:
        """Install a session's app-owned definitions and invalidate changed identities."""
        self._drain_dirty_scopes()
        scope = self._resolve_scope(principal_scope, owner=owner)
        if owner is not None:
            self._migrate_owner_scope(self._config_catalogs, owner, scope)
        key = _ANONYMOUS_CONFIG_CATALOG if owner is None else owner
        catalogs = self._config_catalogs.setdefault(scope, weakref.WeakKeyDictionary())
        await self._bind_owned(scope, self._config_catalogs, catalogs, key, servers)

    async def bind_plugin_catalog(
        self,
        servers: Sequence[MCPServer],
        *,
        owner: object | None = None,
        principal_scope: str | None = None,
    ) -> None:
        self._drain_dirty_scopes()
        scope = self._resolve_scope(principal_scope, owner=owner)
        if owner is not None:
            self._migrate_owner_scope(self._plugin_catalogs, owner, scope)
        key = _ANONYMOUS_PLUGIN_CATALOG if owner is None else owner
        catalogs = self._plugin_catalogs.setdefault(scope, weakref.WeakKeyDictionary())
        await self._bind_owned(scope, self._plugin_catalogs, catalogs, key, servers)

    def _migrate_owner_scope(
        self, catalogs_by_scope: dict[str, _Catalogs], owner: object, new_scope: str
    ) -> None:
        previous_scope = self._owner_scopes.get(owner)
        if previous_scope is not None and previous_scope != new_scope:
            previous_catalogs = catalogs_by_scope.get(previous_scope)
            if previous_catalogs is not None:
                departed = previous_catalogs.pop(owner, None)
                if departed:
                    for name, server in departed.items():
                        self._evict_unreferenced_state(
                            previous_scope, name, _server_fingerprint(server)
                        )
                        survivor = self._survivors(previous_scope, excluding=owner).get(
                            name
                        )
                        if survivor is not None:
                            self._fingerprints[(previous_scope, name)] = (
                                _server_fingerprint(survivor)
                            )
                        else:
                            self._fingerprints.pop((previous_scope, name), None)
                self._prune_empty_scope(catalogs_by_scope, previous_scope)
        self._owner_scopes[owner] = new_scope
        self._register_owner_finalizer(owner, new_scope)

    def _register_owner_finalizer(self, owner: object, scope: str) -> None:
        previous = self._owner_finalizers.pop(owner, None)
        if previous is not None:
            previous.detach()
        service_ref = weakref.ref(self)
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        def _on_owner_gc(target_scope: str) -> None:
            service = service_ref()
            if service is None:
                return
            service._dirty_scopes.append(target_scope)
            if loop is not None and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(service._drain_dirty_scopes)
                except RuntimeError:
                    pass

        self._owner_finalizers[owner] = weakref.finalize(owner, _on_owner_gc, scope)

    def _schedule_drain(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if not loop.is_closed():
            loop.call_soon(self._drain_dirty_scopes)

    def _drain_dirty_scopes(self) -> None:
        scopes: set[str] = set()
        while True:
            try:
                scopes.add(self._dirty_scopes.popleft())
            except IndexError:
                break
        for scope in scopes:
            self._sweep_scope(scope)

    def _is_key_busy(self, state_key: _StateKey) -> bool:
        if self._lock_users.get(state_key, 0) > 0:
            return True
        lock = self._locks.get(state_key)
        return lock is not None and lock.locked()

    @asynccontextmanager
    async def _acquire_state_lock(self, state_key: _StateKey) -> AsyncIterator[None]:
        lock = self._lock(state_key)
        self._lock_users[state_key] = self._lock_users.get(state_key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            remaining = self._lock_users.get(state_key, 1) - 1
            if remaining <= 0:
                self._lock_users.pop(state_key, None)
                self._refresh_failures.pop(state_key, None)
                scope = state_key[0]
                if scope in self._pending_sweep_scopes:
                    self._pending_sweep_scopes.discard(scope)
                    self._dirty_scopes.append(scope)
                    self._schedule_drain()
            else:
                self._lock_users[state_key] = remaining

    def _sweep_scope(self, scope: str) -> None:
        self._prune_empty_scope(self._config_catalogs, scope)
        self._prune_empty_scope(self._plugin_catalogs, scope)
        live: set[tuple[str, str]] = set()
        survivors_by_name: dict[str, str] = {}
        for catalogs_by_scope in (self._plugin_catalogs, self._config_catalogs):
            catalogs = catalogs_by_scope.get(scope)
            if catalogs is None:
                continue
            for servers in list(catalogs.values()):
                for name, server in servers.items():
                    fp = _server_fingerprint(server)
                    live.add((name, fp))
                    survivors_by_name[name] = fp
        busy_keys = {
            key
            for key in set(self._locks) | set(self._lock_users)
            if key[0] == scope and self._is_key_busy(key)
        }
        for scope_key in [key for key in self._fingerprints if key[0] == scope]:
            _, name = scope_key
            current_fp = self._fingerprints[scope_key]
            if (scope, name, current_fp) in busy_keys:
                continue
            survivor_fp = survivors_by_name.get(name)
            if survivor_fp is None:
                self._fingerprints.pop(scope_key, None)
            elif (name, current_fp) not in live:
                self._fingerprints[scope_key] = survivor_fp
        for mapping in (
            self._authorization_material,
            self._rejected_material,
            self._descriptor_generations,
            self._connection_generations,
        ):
            for state_key in [
                key
                for key in mapping
                if key[0] == scope
                and (key[1], key[2]) not in live
                and key not in busy_keys
            ]:
                mapping.pop(state_key, None)
        for state_key in [
            key
            for key in self._locks
            if key[0] == scope and (key[1], key[2]) not in live and key not in busy_keys
        ]:
            self._locks.pop(state_key, None)
        if any((key[1], key[2]) not in live for key in busy_keys):
            self._pending_sweep_scopes.add(scope)

    def _prune_empty_scope(
        self, catalogs_by_scope: dict[str, _Catalogs], scope: str
    ) -> None:
        catalogs = catalogs_by_scope.get(scope)
        if catalogs is None:
            return
        empty_owners = [
            owner for owner, servers in list(catalogs.items()) if not servers
        ]
        for owner in empty_owners:
            catalogs.pop(owner, None)
        if not catalogs:
            catalogs_by_scope.pop(scope, None)

    def _evict_unreferenced_state(
        self, scope: str, name: str, fingerprint: str
    ) -> None:
        if self._has_bound_fingerprint(scope, name, fingerprint):
            return
        state_key = (scope, name, fingerprint)
        if self._is_key_busy(state_key):
            self._pending_sweep_scopes.add(scope)
            return
        self._authorization_material.pop(state_key, None)
        self._rejected_material.pop(state_key, None)
        self._descriptor_generations.pop(state_key, None)
        self._connection_generations.pop(state_key, None)
        self._locks.pop(state_key, None)

    async def _bind_owned(
        self,
        scope: str,
        catalogs_by_scope: dict[str, _Catalogs],
        catalogs: _Catalogs,
        key: object,
        servers: Sequence[MCPServer],
    ) -> None:
        owned = catalogs.pop(key, {})
        catalogs[key] = owned
        await self._bind(scope, owned, self._survivors(scope, excluding=key), servers)
        self._prune_empty_scope(catalogs_by_scope, scope)

    def _survivors(self, scope: str, *, excluding: object) -> dict[str, MCPServer]:
        return self._plugin_view(scope, excluding=excluding) | self._config_view(
            scope, excluding=excluding
        )

    def _config_view(
        self, scope: str, *, excluding: object | None = None
    ) -> dict[str, MCPServer]:
        catalogs = self._config_catalogs.get(scope)
        return {} if catalogs is None else _merged(catalogs, excluding)

    def _plugin_view(
        self, scope: str, *, excluding: object | None = None
    ) -> dict[str, MCPServer]:
        catalogs = self._plugin_catalogs.get(scope)
        return {} if catalogs is None else _merged(catalogs, excluding)

    def _has_bound_fingerprint(self, scope: str, name: str, fingerprint: str) -> bool:
        for catalogs_by_scope in (self._config_catalogs, self._plugin_catalogs):
            catalogs = catalogs_by_scope.get(scope)
            if catalogs is None:
                continue
            for servers in catalogs.values():
                server = servers.get(name)
                if server is not None and _server_fingerprint(server) == fingerprint:
                    return True
        return False

    async def _bind(
        self,
        scope: str,
        owned: dict[str, MCPServer],
        other: Mapping[str, MCPServer],
        servers: Sequence[MCPServer],
    ) -> None:
        active = {server.name: server for server in servers}
        for name, server in active.items():
            previous_owned = owned.get(name)
            owned[name] = server
            await self._install_fingerprint(scope, name, server, previous_owned)
        removed = set(owned) - set(active)
        for name in removed:
            departing = owned.pop(name, None)
            if departing is not None:
                self._evict_unreferenced_state(
                    scope, name, _server_fingerprint(departing)
                )
            survivor = other.get(name)
            if survivor is not None:
                await self._install_fingerprint(scope, name, survivor, None)
                continue
            self._fingerprints.pop((scope, name), None)

    async def _install_fingerprint(
        self, scope: str, name: str, server: MCPServer, previous_owned: MCPServer | None
    ) -> None:
        fingerprint = _server_fingerprint(server)
        scope_key = (scope, name)
        previous_active = self._fingerprints.get(scope_key)
        self._fingerprints[scope_key] = fingerprint
        replaced_fp = (
            _server_fingerprint(previous_owned)
            if previous_owned is not None
            else previous_active
        )
        if replaced_fp is None or replaced_fp == fingerprint:
            return
        if self._has_bound_fingerprint(scope, name, replaced_fp):
            return
        old_key = (scope, name, replaced_fp)
        async with self._acquire_state_lock(old_key):
            self._advance_descriptor(old_key)
            self._advance_connection(old_key)
            self._authorization_material.pop(old_key, None)
            self._rejected_material.pop(old_key, None)
        self._evict_unreferenced_state(scope, name, replaced_fp)

    def reference_for(
        self,
        server: MCPServer,
        *,
        owner: MCPCatalogOwner = "config",
        principal_scope: str | None = None,
    ) -> MCPAuthorizationRef:
        self._drain_dirty_scopes()
        scope = self._resolve_scope(principal_scope)
        fingerprint = _server_fingerprint(server)
        kind = "none"
        if isinstance(server, MCPHttp | MCPStreamableHttp):
            kind = "oauth" if isinstance(server.auth, MCPOAuth) else "static"
        return MCPAuthorizationRef(
            server_name=server.name,
            server_fingerprint=fingerprint,
            kind=kind,
            descriptor_revision=self.descriptor_revision(
                server.name, principal_scope=scope, server_fingerprint=fingerprint
            ),
            owner=owner,
            principal_scope=scope,
        )

    async def resolve(self, reference: MCPAuthorizationRef) -> MCPAuthorizationResult:
        self._drain_dirty_scopes()
        state_key = self._reference_state_key(reference)
        failures = self._refresh_failures.get(state_key, 0)
        async with self._acquire_state_lock(state_key):
            # A refresh that failed while this call queued behind it is not
            # retried: every waiter retrying in turn multiplies the outage.
            return await self._resolve_locked(
                reference,
                state_key,
                refresh=self._refresh_failures.get(state_key, 0) == failures,
            )

    async def reject(
        self,
        reference: MCPAuthorizationRef,
        *,
        observed_connection_revision: str,
        reason: str,
    ) -> MCPAuthorizationResult:
        if reason not in {"http_unauthorized", "mcp_unauthorized"}:
            raise ValueError("Unsupported MCP authorization rejection reason")
        self._drain_dirty_scopes()
        state_key = self._reference_state_key(reference)
        async with self._acquire_state_lock(state_key):
            epoch = self._principal_epochs.get(reference.principal_scope, 0)
            login_gen = self._login_generation(reference.server_name)
            login_active = self._has_login_in_flight(reference.server_name)
            current = await self._resolve_locked(reference, state_key)
            if (
                isinstance(current, MCPAuthorizationSnapshot)
                and current.connection_revision != observed_connection_revision
            ):
                return current
            if self._principal_epochs.get(reference.principal_scope, 0) != epoch:
                return self._required(
                    state_key, "invalid", observed_connection_revision
                )
            server = self._require_server(reference)
            if server is None:
                return self._required(
                    state_key, "invalid", observed_connection_revision
                )
            material = self._authorization_material.get(state_key, "")
            self._rejected_material[state_key] = material
            if (
                not self._alias_is_shared(server.name)
                and not login_active
                and not self._login_interfered(server.name, login_gen)
            ):
                await self._discard_rejected_credential(server, reference)
            if self._principal_epochs.get(reference.principal_scope, 0) != epoch:
                return self._required(
                    state_key, "invalid", observed_connection_revision
                )
            self._advance_descriptor(state_key)
            self._advance_connection(state_key)
            return self._required(state_key, "rejected", observed_connection_revision)

    async def _discard_rejected_credential(
        self, server: MCPServer, reference: MCPAuthorizationRef
    ) -> None:
        if _is_oauth_server(server):
            await _discard_tokens(server.name)
            return
        late_bound = self._late_bound_oauth(
            server, plugin_owned=reference.owner == "plugin"
        )
        if late_bound is None:
            return
        await _discard_tokens(server.name)

    @asynccontextmanager
    async def _lock_bound_oauth_server(
        self, name: str, owner: object | None, scope: str
    ) -> AsyncIterator[tuple[RemoteMCPServer, str, _StateKey]]:
        self._drain_dirty_scopes()
        while True:
            server = self._require_oauth_server(name, owner, scope)
            bound_server, _ = self._bound(name, owner, scope)
            fingerprint = _server_fingerprint(
                bound_server if bound_server is not None else server
            )
            state_key = (scope, name, fingerprint)
            async with self._acquire_state_lock(state_key):
                current_server = self._require_oauth_server(name, owner, scope)
                current_bound, _ = self._bound(name, owner, scope)
                current_fp = _server_fingerprint(
                    current_bound if current_bound is not None else current_server
                )
                if current_fp == fingerprint:
                    yield current_server, fingerprint, state_key
                    return

    def _has_login_in_flight(self, alias: str) -> bool:
        return self._logins_in_flight.get(alias, 0) > 0

    def _login_generation(self, alias: str) -> int:
        return self._login_generations.get(alias, 0)

    def _login_interfered(self, alias: str, observed_generation: int) -> bool:
        return (
            self._has_login_in_flight(alias)
            or self._login_generation(alias) != observed_generation
        )

    def _login_binding_is_current(
        self, name: str, owner: object | None, scope: str, fingerprint: str, epoch: int
    ) -> bool:
        if self._principal_epochs.get(scope, 0) != epoch:
            return False
        current_bound, _ = self._bound(name, owner, scope)
        return (
            current_bound is not None
            and _server_fingerprint(current_bound) == fingerprint
        )

    @asynccontextmanager
    async def _track_login_in_flight(self, alias: str) -> AsyncIterator[asyncio.Lock]:
        lock = self._login_locks.get(alias)
        if lock is None:
            lock = asyncio.Lock()
            self._login_locks[alias] = lock
        self._logins_in_flight[alias] = self._logins_in_flight.get(alias, 0) + 1
        self._login_generations[alias] = self._login_generations.get(alias, 0) + 1
        try:
            yield lock
        finally:
            self._login_generations[alias] = self._login_generations.get(alias, 0) + 1
            remaining = self._logins_in_flight.get(alias, 1) - 1
            if remaining <= 0:
                self._logins_in_flight.pop(alias, None)
                self._login_locks.pop(alias, None)
            else:
                self._logins_in_flight[alias] = remaining

    async def login(
        self,
        name: str,
        *,
        on_url: AuthURLSink,
        owner: object | None = None,
        principal_scope: str | None = None,
        desktop_client_info: MCPClientInfo | None = None,
    ) -> str:
        self._drain_dirty_scopes()
        scope = self._resolve_scope(principal_scope, owner=owner)
        server = self._require_oauth_server(name, owner, scope)
        bound_server, _ = self._bound(name, owner, scope)
        fingerprint = _server_fingerprint(
            bound_server if bound_server is not None else server
        )
        epoch = self._principal_epochs.get(scope, 0)
        # Keep the state lock released during the browser OAuth flow so other
        # sessions keep resolving, while keeping _logins_in_flight active until
        # state generations commit and serializing concurrent logins per alias.
        async with self._track_login_in_flight(server.name) as login_lock:
            async with login_lock:
                self._drain_dirty_scopes()
                if not self._login_binding_is_current(
                    name, owner, scope, fingerprint, epoch
                ):
                    return self.descriptor_revision(
                        name, principal_scope=scope, server_fingerprint=fingerprint
                    )
                headers = self._declared_headers(name, owner, scope)
                await perform_oauth_login(
                    server,
                    on_url=on_url,
                    headers=headers,
                    desktop_client_info=desktop_client_info,
                )
            self._drain_dirty_scopes()
            if not self._login_binding_is_current(
                name, owner, scope, fingerprint, epoch
            ):
                return self.descriptor_revision(
                    name, principal_scope=scope, server_fingerprint=fingerprint
                )
            state_key = (scope, name, fingerprint)
            stale = False
            async with self._acquire_state_lock(state_key):
                if not self._login_binding_is_current(
                    name, owner, scope, fingerprint, epoch
                ):
                    stale = True
                else:
                    self._fingerprints[(scope, name)] = fingerprint
                    self._advance_descriptor(state_key)
                    self._advance_connection(state_key)
                    self._authorization_material.pop(state_key, None)
                    self._rejected_material.pop(state_key, None)
                    return self.descriptor_revision(
                        name, principal_scope=scope, server_fingerprint=fingerprint
                    )
            if stale:
                self._evict_unreferenced_state(scope, name, fingerprint)
            return self.descriptor_revision(
                name, principal_scope=scope, server_fingerprint=fingerprint
            )

    async def logout(
        self,
        name: str,
        *,
        owner: object | None = None,
        principal_scope: str | None = None,
    ) -> str:
        scope = self._resolve_scope(principal_scope, owner=owner)
        login_gen = self._login_generation(name)
        login_active = self._has_login_in_flight(name)
        async with self._lock_bound_oauth_server(name, owner, scope) as (
            _server,
            fingerprint,
            state_key,
        ):
            epoch = self._principal_epochs.get(scope, 0)
            delete_stored = not login_active and not self._login_interfered(
                name, login_gen
            )
            await self._delete_credentials_locked(
                name, state_key, epoch=epoch, delete_stored=delete_stored
            )
            if self._principal_epochs.get(scope, 0) == epoch:
                self._fingerprints[(scope, name)] = fingerprint
            return self.descriptor_revision(
                name, principal_scope=scope, server_fingerprint=fingerprint
            )

    @asynccontextmanager
    async def credential_removal(
        self,
        name: str,
        *,
        owner: object | None = None,
        principal_scope: str | None = None,
    ) -> AsyncIterator[str]:
        """Delete credentials before config and restore them if config removal aborts."""
        scope = self._resolve_scope(principal_scope, owner=owner)
        login_gen = self._login_generation(name)
        login_active = self._has_login_in_flight(name)
        async with self._lock_bound_oauth_server(name, owner, scope) as (
            _server,
            fingerprint,
            state_key,
        ):
            epoch = self._principal_epochs.get(scope, 0)
            skip_stored = login_active or self._login_interfered(name, login_gen)
            backup = None if skip_stored else await snapshot_oauth_credentials(name)
            previous = self._authorization_state(state_key)
            try:
                delete_stored = not login_active and not self._login_interfered(
                    name, login_gen
                )
                await self._delete_credentials_locked(
                    name, state_key, epoch=epoch, delete_stored=delete_stored
                )
                yield self.descriptor_revision(
                    name, principal_scope=scope, server_fingerprint=fingerprint
                )
            except BaseException:
                try:
                    if backup is not None and not self._login_interfered(
                        name, login_gen
                    ):
                        await restore_oauth_credentials(name, backup)
                finally:
                    if self._principal_epochs.get(scope, 0) == epoch:
                        self._restore_authorization_state(state_key, previous)
                raise

    def descriptor_revision(
        self,
        name: str,
        *,
        principal_scope: str | None = None,
        server_fingerprint: str | None = None,
    ) -> str:
        self._drain_dirty_scopes()
        scope = self._resolve_scope(principal_scope)
        fingerprint = (
            server_fingerprint
            if server_fingerprint is not None
            else self._fingerprints.get((scope, name), "missing")
        )
        state_key = (scope, name, fingerprint)
        generation = self._descriptor_generations.get(state_key, 0)
        return f"mcp-auth-descriptor:{fingerprint[:16]}:{generation}"

    async def _resolve_locked(
        self,
        reference: MCPAuthorizationRef,
        state_key: _StateKey,
        *,
        refresh: bool = True,
    ) -> MCPAuthorizationResult:
        epoch = self._principal_epochs.get(reference.principal_scope, 0)
        server = self._require_server(reference)
        if server is None:
            return self._required(state_key, "invalid")
        expected_revision = self.descriptor_revision(
            server.name,
            principal_scope=reference.principal_scope,
            server_fingerprint=reference.server_fingerprint,
        )
        if reference.descriptor_revision != expected_revision:
            return self._required(state_key, "invalid")
        if reference.server_fingerprint != _server_fingerprint(server):
            return self._required(state_key, "invalid")
        if not isinstance(server, MCPHttp | MCPStreamableHttp):
            return self._snapshot(state_key, {}, None)
        if isinstance(server.auth, MCPStaticAuth):
            return await self._resolve_declared_static(
                server,
                state_key,
                epoch=epoch,
                plugin_owned=reference.owner == "plugin",
                refresh=refresh,
            )
        return await self._resolve_oauth(
            server, state_key, server.http_headers(), epoch=epoch, refresh=refresh
        )

    async def _resolve_declared_static(
        self,
        server: RemoteMCPServer,
        state_key: _StateKey,
        *,
        epoch: int,
        plugin_owned: bool,
        refresh: bool,
    ) -> MCPAuthorizationResult:
        late_bound = self._late_bound_oauth(server, plugin_owned=plugin_owned)
        if late_bound is None:
            return self._resolve_static(server, state_key)
        result = await self._resolve_oauth(
            late_bound, state_key, server.http_headers(), epoch=epoch, refresh=refresh
        )
        if self._principal_epochs.get(state_key[0], 0) != epoch:
            return self._required(state_key, "invalid")
        if isinstance(result, MCPAuthorizationRequired) and result.reason in {
            "missing",
            "invalid",
        }:
            return self._resolve_static(server, state_key)
        return result

    def _resolve_static(
        self, server: RemoteMCPServer, state_key: _StateKey
    ) -> MCPAuthorizationResult:
        headers = server.http_headers()
        material = _authorization_material(headers)
        if self._rejected_material.get(state_key) == material:
            return self._required(state_key, "rejected")
        self._accept_material(state_key, material)
        return self._snapshot(state_key, headers, None)

    async def _resolve_oauth(  # noqa: PLR0911 - closed authorization outcomes
        self,
        server: RemoteMCPServer,
        state_key: _StateKey,
        declared_headers: Mapping[str, str],
        *,
        epoch: int,
        refresh: bool,
    ) -> MCPAuthorizationResult:
        from mcp.client.auth import OAuthFlowError

        scope = state_key[0]
        login_gen = self._login_generation(server.name)
        login_active = self._has_login_in_flight(server.name)
        try:
            current_fingerprint = Fingerprint.compute(server)
            storage = KeyringTokenStorage(alias=server.name)
            saved_fingerprint, tokens = await asyncio.gather(
                Fingerprint.load(server.name), storage.get_tokens()
            )
        except MCPOAuthError:
            return self._required(state_key, "missing")
        if self._principal_epochs.get(scope, 0) != epoch:
            return self._required(state_key, "invalid")
        if saved_fingerprint != current_fingerprint:
            if tokens is not None or saved_fingerprint is not None:
                await self._delete_stale_oauth_if_unshared(
                    server.name,
                    state_key,
                    epoch=epoch,
                    login_active=login_active,
                    login_gen=login_gen,
                )
            return self._required(state_key, "invalid")
        if tokens is None:
            return self._required(state_key, "missing")
        if (
            storage.token_expiry_time is not None
            and storage.token_expiry_time <= time.time()
        ):
            if (
                not refresh
                or login_active
                or self._login_interfered(server.name, login_gen)
            ):
                return self._required(state_key, "expired")
            try:
                await self._refresh_oauth(server)
            except MCPOAuthInvalidGrant:
                self._count_refresh_failure(state_key)
                if self._principal_epochs.get(scope, 0) == epoch:
                    self._advance_descriptor(state_key)
                    self._advance_connection(state_key)
                return self._required(state_key, "expired")
            except (MCPOAuthTransientRefreshError, OAuthFlowError, MCPOAuthError):
                self._count_refresh_failure(state_key)
                return self._required(state_key, "expired")
            if self._principal_epochs.get(scope, 0) != epoch:
                return self._required(state_key, "invalid")
            tokens = await storage.get_tokens()
            if self._principal_epochs.get(scope, 0) != epoch:
                return self._required(state_key, "invalid")
            if tokens is None:
                return self._required(state_key, "expired")
        if self._principal_epochs.get(scope, 0) != epoch:
            return self._required(state_key, "invalid")
        headers = {
            **declared_headers,
            "Authorization": f"{tokens.token_type} {tokens.access_token}",
        }
        material = _authorization_material(headers)
        if self._rejected_material.get(state_key) == material:
            return self._required(state_key, "rejected")
        self._accept_material(state_key, material)
        expires_at = (
            datetime.fromtimestamp(storage.token_expiry_time, tz=UTC)
            if storage.token_expiry_time is not None
            else None
        )
        return self._snapshot(state_key, headers, expires_at)

    async def _delete_stale_oauth_if_unshared(
        self,
        name: str,
        state_key: _StateKey,
        *,
        epoch: int,
        login_active: bool,
        login_gen: int,
    ) -> None:
        if (
            self._alias_is_shared(name)
            or login_active
            or self._login_interfered(name, login_gen)
        ):
            return
        await delete_oauth_credentials(name)
        if self._principal_epochs.get(state_key[0], 0) == epoch:
            self._advance_descriptor(state_key)
            self._advance_connection(state_key)

    async def _refresh_oauth(self, server: RemoteMCPServer) -> None:
        from mcp.client.auth import OAuthFlowError

        async def reject_redirect(_url: str) -> None:
            raise OAuthFlowError("Interactive MCP OAuth login is required")

        async def reject_callback() -> AuthorizationCodeResult:
            raise OAuthFlowError("Interactive MCP OAuth login is required")

        provider = build_oauth_provider(
            server,
            redirect_handler=reject_redirect,
            callback_handler=reject_callback,
            interactive=False,
        )
        try:
            async with VibeAsyncHTTPClient(
                auth=provider,
                timeout=server.startup_timeout_sec,
                verify=build_ssl_context(),
            ) as client:
                await provider.discover_authorization_server(client)
                await provider.refresh_stored_tokens(client)
        except Exception as exc:
            classified = unwrap_oauth_refresh_error(exc)
            if classified is not None:
                raise classified
            raise

    def _snapshot(
        self,
        state_key: _StateKey,
        headers: Mapping[str, str],
        expires_at: datetime | None,
    ) -> MCPAuthorizationSnapshot:
        scope, name, fingerprint = state_key
        return MCPAuthorizationSnapshot(
            headers=headers,
            connection_revision=self.connection_revision(
                name, principal_scope=scope, server_fingerprint=fingerprint
            ),
            descriptor_revision=self.descriptor_revision(
                name, principal_scope=scope, server_fingerprint=fingerprint
            ),
            expires_at=expires_at,
        )

    def _required(
        self,
        state_key: _StateKey,
        reason: str,
        observed_connection_revision: str | None = None,
    ) -> MCPAuthorizationRequired:
        if reason not in {"missing", "expired", "rejected", "invalid"}:
            raise ValueError("Unsupported MCP authorization requirement")
        scope, name, fingerprint = state_key
        return MCPAuthorizationRequired(
            reason=reason,  # pyright: ignore[reportArgumentType]
            descriptor_revision=self.descriptor_revision(
                name, principal_scope=scope, server_fingerprint=fingerprint
            ),
            observed_connection_revision=observed_connection_revision,
        )

    def connection_revision(
        self,
        name: str,
        *,
        principal_scope: str | None = None,
        server_fingerprint: str | None = None,
    ) -> str:
        self._drain_dirty_scopes()
        scope = self._resolve_scope(principal_scope)
        fingerprint = (
            server_fingerprint
            if server_fingerprint is not None
            else self._fingerprints.get((scope, name), "missing")
        )
        state_key = (scope, name, fingerprint)
        generation = self._connection_generations.get(state_key, 0)
        return f"mcp-auth-connection:{name}:{generation}"

    def _accept_material(self, state_key: _StateKey, material: str) -> None:
        if self._authorization_material.get(state_key) == material:
            return
        self._authorization_material[state_key] = material
        self._rejected_material.pop(state_key, None)
        self._advance_connection(state_key)

    def _advance_descriptor(self, state_key: _StateKey) -> None:
        self._descriptor_generations[state_key] = (
            self._descriptor_generations.get(state_key, 0) + 1
        )

    def _advance_connection(self, state_key: _StateKey) -> None:
        self._connection_generations[state_key] = (
            self._connection_generations.get(state_key, 0) + 1
        )

    async def _delete_credentials_locked(
        self, name: str, state_key: _StateKey, *, epoch: int, delete_stored: bool = True
    ) -> None:
        if delete_stored:
            await delete_oauth_credentials(name)
        if self._principal_epochs.get(state_key[0], 0) != epoch:
            return
        self._advance_descriptor(state_key)
        self._advance_connection(state_key)
        self._authorization_material.pop(state_key, None)
        self._rejected_material.pop(state_key, None)

    def _authorization_state(self, state_key: _StateKey) -> _AuthorizationState:
        return _AuthorizationState(
            descriptor_generation=(
                state_key in self._descriptor_generations,
                self._descriptor_generations.get(state_key, 0),
            ),
            connection_generation=(
                state_key in self._connection_generations,
                self._connection_generations.get(state_key, 0),
            ),
            authorization_material=(
                state_key in self._authorization_material,
                self._authorization_material.get(state_key, ""),
            ),
            rejected_material=(
                state_key in self._rejected_material,
                self._rejected_material.get(state_key, ""),
            ),
        )

    def _restore_authorization_state(
        self, state_key: _StateKey, state: _AuthorizationState
    ) -> None:
        _restore_entry(
            self._descriptor_generations, state_key, state.descriptor_generation
        )
        _restore_entry(
            self._connection_generations, state_key, state.connection_generation
        )
        _restore_entry(
            self._authorization_material, state_key, state.authorization_material
        )
        _restore_entry(self._rejected_material, state_key, state.rejected_material)

    def _count_refresh_failure(self, state_key: _StateKey) -> None:
        self._refresh_failures[state_key] = self._refresh_failures.get(state_key, 0) + 1

    def _lock(self, state_key: _StateKey) -> asyncio.Lock:
        return self._locks.setdefault(state_key, asyncio.Lock())

    def _resolve_scope(
        self, principal_scope: str | None, *, owner: object | None = None
    ) -> str:
        if principal_scope is not None:
            return principal_scope
        if owner is not None:
            return self._owner_scopes.get(owner, "")
        return ""

    def _reference_state_key(self, reference: MCPAuthorizationRef) -> _StateKey:
        return (
            reference.principal_scope,
            reference.server_name,
            reference.server_fingerprint,
        )

    def _bound(
        self, name: str, owner: object | None, scope: str
    ) -> tuple[MCPServer | None, bool]:
        if owner is not None:
            plugins_by_owner = self._plugin_catalogs.get(scope)
            if plugins_by_owner is not None:
                plugins = plugins_by_owner.get(owner)
                if plugins is not None:
                    return plugins.get(name), True
            config_by_owner = self._config_catalogs.get(scope)
            if config_by_owner is not None:
                configured = config_by_owner.get(owner)
                if configured is not None:
                    return configured.get(name), False
        merged = self._config_view(scope).get(name)
        if merged is not None:
            return merged, False
        return self._plugin_view(scope).get(name), True

    def _owned_server(
        self, reference: MCPAuthorizationRef
    ) -> tuple[MCPServer | None, bool]:
        catalogs_by_scope = (
            self._plugin_catalogs
            if reference.owner == "plugin"
            else self._config_catalogs
        )
        catalogs = catalogs_by_scope.get(reference.principal_scope)
        if catalogs is None:
            return None, False
        name_exists = False
        for servers in catalogs.values():
            server = servers.get(reference.server_name)
            if server is None:
                continue
            name_exists = True
            if _server_fingerprint(server) == reference.server_fingerprint:
                return server, True
        return None, name_exists

    def _require_server(self, reference: MCPAuthorizationRef) -> MCPServer | None:
        server, name_exists = self._owned_server(reference)
        if server is not None:
            return server
        if name_exists or self._principal_epochs.get(reference.principal_scope, 0) > 0:
            return None
        raise ValueError(f"Unknown MCP server: {reference.server_name}")

    def _require_oauth_server(
        self, name: str, owner: object | None, scope: str
    ) -> RemoteMCPServer:
        server, plugin_owned = self._bound(name, owner, scope)
        if isinstance(server, MCPHttp | MCPStreamableHttp):
            if isinstance(server.auth, MCPOAuth):
                return server
            late_bound = self._late_bound_oauth(server, plugin_owned=plugin_owned)
            if late_bound is not None:
                return late_bound
        raise ValueError(f"MCP server {name!r} is not configured for OAuth")

    def _declared_headers(
        self, name: str, owner: object | None, scope: str
    ) -> Mapping[str, str]:
        server, _ = self._bound(name, owner, scope)
        if not isinstance(server, MCPHttp | MCPStreamableHttp):
            return {}
        return server.http_headers()

    def _late_bound_oauth(
        self, server: MCPServer, *, plugin_owned: bool
    ) -> RemoteMCPServer | None:
        if not plugin_owned:
            return None
        if not isinstance(server, MCPHttp | MCPStreamableHttp):
            return None
        if not isinstance(server.auth, MCPStaticAuth):
            return None
        return server.model_copy(update={"auth": MCPOAuth(type="oauth", scopes=[])})

    def _alias_is_shared(self, name: str) -> bool:
        holders = 0
        for catalogs_by_scope in (self._config_catalogs, self._plugin_catalogs):
            for catalogs in catalogs_by_scope.values():
                for servers in catalogs.values():
                    holders += name in servers
                    if holders > 1:
                        return True
        return False


def _merged(catalogs: _Catalogs, excluding: object | None) -> dict[str, MCPServer]:
    merged: dict[str, MCPServer] = {}
    for key, servers in catalogs.items():
        if key is excluding:
            continue
        merged.update(servers)
    return merged


async def _discard_tokens(name: str) -> None:
    try:
        await KeyringTokenStorage(alias=name).delete_tokens()
    except MCPOAuthError:
        return


def _is_oauth_server(server: object) -> bool:
    return isinstance(server, MCPHttp | MCPStreamableHttp) and isinstance(
        server.auth, MCPOAuth
    )


def _server_fingerprint(server: MCPServer) -> str:
    if isinstance(server, MCPHttp | MCPStreamableHttp):
        auth = server.auth
        auth_identity: object
        if isinstance(auth, MCPOAuth):
            auth_identity = Fingerprint.compute(server).model_dump(mode="json")
        else:
            auth_identity = {
                "type": "static",
                "header_names": sorted(auth.headers),
                "api_key_env": auth.api_key_env,
                "api_key_header": auth.api_key_header,
                "api_key_format": auth.api_key_format,
            }
        value = {
            "name": server.name,
            "transport": server.transport,
            "url": server.url,
            "auth": auth_identity,
            "prompt": server.prompt,
            "startup_timeout_sec": server.startup_timeout_sec,
            "tool_timeout_sec": server.tool_timeout_sec,
            "sampling_enabled": server.sampling_enabled,
        }
    else:
        value = server.model_dump(mode="json", exclude={"env"})
        value["env_names"] = sorted(server.env)
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _authorization_material(headers: Mapping[str, str]) -> str:
    encoded = json.dumps(dict(headers), sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _restore_entry[K, T](values: dict[K, T], key: K, previous: tuple[bool, T]) -> None:
    present, value = previous
    if present:
        values[key] = value
    else:
        values.pop(key, None)


__all__ = ["MCPAuthenticationService"]
