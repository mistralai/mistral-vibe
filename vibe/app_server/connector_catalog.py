"""Host-owned connector discovery, cache, and resolved selection."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Final, Literal, Protocol, runtime_checkable
from urllib.parse import quote
from uuid import uuid4

import httpx2
from opentelemetry import trace
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from vibe.app_server._connector_observability import (
    ConnectorCatalogOutcome,
    add_connector_cache_read,
    record_connector_catalog_operation,
)
from vibe.app_server._dispatch import (
    DispatchResult,
    RequestFailure,
    method_not_found,
    validate_params,
)
from vibe.app_server._mcp_apps import connector_tool_ui
from vibe.app_server._model import ProtocolModel
from vibe.app_server._session_backend_port import (
    ConnectorAuthAction,
    ConnectorAuthRequest,
    ResolvedConnector,
    ResolvedConnectorCatalog,
    ResolvedConnectorSelection,
    ResolvedConnectorSetting,
    ResolvedConnectorTool,
    SessionBackend,
    SessionBackendError,
    SessionBackendRuntimeView,
    SessionConnectorControl,
    SessionConnectorState,
)
from vibe.app_server.models import ConnectorCounts
from vibe.app_server.protocol import (
    ConnectorAuthFailedParams,
    ConnectorAuthReadParams,
    ConnectorAuthReadResponse,
    ConnectorAuthRequiredParams,
    ConnectorAuthUrlParams,
    ConnectorCatalogAuthRequestParams,
    ConnectorCatalogAuthRequestResponse,
    ConnectorCatalogConnectParams,
    ConnectorCatalogEntryView,
    ConnectorCatalogMutationResponse,
    ConnectorCatalogReadParams,
    ConnectorCatalogReadResponse,
    ConnectorCatalogRefreshParams,
    ConnectorCatalogToggleParams,
    ConnectorCatalogToolView,
    ConnectorCatalogView,
    ConnectorRefreshParams,
    ConnectorRefreshResponse,
    ConnectorSelectionView,
    ConnectorsReadParams,
    ConnectorsReadResponse,
    ProtocolErrorCode,
    RuntimeUpdatedParams,
    SessionConnectorSourceView,
    SessionConnectorStateView,
    SessionConnectorToolView,
)
from vibe.core.config import VibeConfigSchema
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.types import ConcurrencyConflictError
from vibe.core.identity_cache import IdentityCache
from vibe.core.paths import CONNECTOR_BOOTSTRAP_CACHE_FILE
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    CachedPrincipal,
    PlatformCredentialFactory,
    PlatformCredentialProvider,
    PlatformCredentialRequired,
    PlatformCredentialSnapshot,
)
from vibe.core.platform_auth._mistral import (
    credential_request,
    is_cli_oidc_sign_in_expired,
    mistral_credentials,
    resolve_snapshot,
)
from vibe.core.tools.connectors.connector_registry import builtin_connectors
from vibe.core.tools.mcp_settings import persist_mcp_toggle
from vibe.core.utils.matching import name_matches
from vibe.core.utils.remote_cache import (
    Cached,
    Followed,
    RefreshPolicy,
    RemoteCache,
    RemoteFetchFailedError,
)
from vibe.observability.logging import logger
from vibe.setup.auth.whoami import (
    SharedAccountGateway,
    resolve_tenant_ids,
    trusts_identity_tenant,
)
from vibe.utils.file_lock import exclusive_file_lock
from vibe.utils.http import (
    VibeAsyncHTTPClient,
    build_ssl_context,
    get_server_url_from_api_base,
)

type BootstrapFetcher = Callable[
    [str, PlatformCredentialProvider, tuple[str, ...]], Awaitable[object]
]
type CacheDisposition = Literal["memory", "fresh_cache", "not_loaded"]
type Notify = Callable[[str, ProtocolModel], Awaitable[None]]
type SessionlessCatalogFactory = Callable[
    [], Awaitable[ConfigOrchestrator[VibeConfigSchema]]
]

_DEFAULT_BASE_URL = "https://api.mistral.ai"
# Sent as a repeated query param; a comma-joined string is read as one bogus name.
# Off-by-default safe set: document_library stays gated off unless a caller opts
# in via ``builtin_connectors``, so any default-valued parameter below never
# silently re-exposes it.
_DEFAULT_BUILTIN_CONNECTORS = builtin_connectors(
    enable_document_library_connector=False, enable_mistral_mcp_connector=False
)
_WEB_SEARCH_CONNECTOR_NAME = "web_search"
# Canonical Mistral builtin connector identifiers (wire id, template_ref, or
# exact unnormalized wire name when template_ref is absent).
_BUILTIN_CONNECTOR_NAMES = frozenset({
    "web_search",
    "document_library",
    "mistral_mcp",
    "code_interpreter",
    "image_generation",
    "unified_search",
    "weather",
    "finance",
})
# Search tools on the builtin `web_search` connector are superseded by native
# `vibe.web_search` (Conversations API) and must never be re-exposed even when
# native `web_search` is disabled. `open_url` stays available until native
# `vibe.web_fetch` replaces it. `weather_search` and `finance_search` move to the
# builtin `weather` and `finance` connectors (COE-1268), which Vibe does not
# request from bootstrap: the Conversations API's `web_search` tool reaches them,
# so native `vibe.web_search` supersedes them too. They stay listed here while
# the `web_search` server still serves them.
_WEB_SEARCH_CONNECTOR_EXCLUDED_TOOLS = frozenset({
    "web_search",
    "news_search",
    "finance_search",
    "weather_search",
    "image_search",
})

_WHOAMI_RETRY_SECONDS = 5 * 60
# Caps how long a cache miss can delay /mcp for the shared-only warning.
_WHOAMI_TIMEOUT_SECONDS = 2.0
# Format 3 adds `is_builtin` per connector so legacy v2 entries invalidate cleanly.
_BOOTSTRAP_CACHE_FORMAT = 3
# Also bounds how long a connector call waits for a catalog still loading.
CONNECTOR_CATALOG_FETCH_TIMEOUT_S = 30.0
CONNECTOR_CATALOG_POLICY: Final = RefreshPolicy(
    refresh_after_s=10 * 60,
    max_age_s=7 * 24 * 60 * 60,
    retry_after_s=60,
    max_retry_after_s=10 * 60,
    fetch_timeout_s=CONNECTOR_CATALOG_FETCH_TIMEOUT_S,
)
_MAX_CONNECTORS = 256
_MAX_INPUT_SCHEMA_BYTES = 64 * 1024
_MAX_DIAGNOSTICS_PER_CONNECTOR = 3
_MAX_DIAGNOSTIC_CHARACTERS = 512
# Bounds the disk cache only: a larger catalog still loads, it is just not cached.
_MAX_CACHE_ENTRY_BYTES = 16 * 1024 * 1024
_MAX_PUBLIC_NAME_CHARACTERS = 256
# The dashboard names a no-auth connection this way; reusing it keeps one row.
_DEFAULT_CONNECTION_NAME = "default"
_ALIASES = {
    "connectors/read": "connector_catalog/read",
    "connectors/refresh": "connector_catalog/refresh",
}
_tracer = trace.get_tracer(__name__)


class ConnectorCatalogError(RuntimeError):
    """Base error for host-owned connector catalog operations."""


class ConnectorCatalogUnavailableError(ConnectorCatalogError):
    """The account-wide connector bootstrap could not be loaded."""


class ConnectorCatalogValidationError(ConnectorCatalogError):
    """The connector bootstrap payload violates the bounded catalog contract."""

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        # Low-cardinality drop code; keeps ids/tool names (the message) out of logs.
        super().__init__(message)
        self.reason = reason


@runtime_checkable
class SessionConnectorCatalogBinding(Protocol):
    @property
    def connector_config_orchestrator(self) -> ConfigOrchestrator[VibeConfigSchema]: ...


class _BootstrapStatus(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    is_ready: bool = False


class _BootstrapAuthAction(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    type: str = "none"


class _BootstrapTool(BaseModel):
    model_config = ConfigDict(
        extra="ignore", frozen=True, validate_by_alias=True, validate_by_name=True
    )

    name: str
    description: str | None = None
    input_schema: dict[str, JsonValue] = Field(
        default_factory=dict, alias="inputSchema"
    )
    meta: JsonValue = Field(default=None, alias="_meta")


class _BootstrapConnector(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    id: str | None = None
    name: str | None = None
    # display_name was added later on the wire; absent on older backends, so it
    # stays optional per ADR 0014.
    display_name: str | None = None
    protocol: str | None = None
    is_builtin: bool | None = None
    template_ref: str | None = None
    status: _BootstrapStatus = Field(default_factory=_BootstrapStatus)
    # Tools stay raw so a single malformed tool never fails the whole connector;
    # each one is parsed (and isolated) individually in _resolve_connector_tools.
    tools: list[JsonValue] = Field(default_factory=list)
    auth_action: _BootstrapAuthAction | None = None
    bootstrap_errors: JsonValue = None


@dataclass(frozen=True, slots=True)
class ConnectorCatalogReadResult:
    catalog: ResolvedConnectorCatalog | None
    disposition: CacheDisposition


@dataclass(frozen=True, slots=True)
class _ConnectorProvider:
    """One account's catalog: the key it is cached under. The fingerprint
    folds in the credential's principal (the API key's hash, or the signed-in
    account and tenant), endpoint and builtins; the credential rides along for
    the fetch, never compared. ``None`` while a user token's tenant is
    unresolved: fetched, never cached.
    """

    fingerprint: str | None
    base_url: str = field(compare=False)
    credentials: PlatformCredentialProvider = field(compare=False, repr=False)
    builtins: tuple[str, ...] = field(
        default=_DEFAULT_BUILTIN_CONNECTORS, compare=False
    )
    principal: str | None = field(default=None, compare=False)

    def current_fingerprint(self) -> str | None:
        """The cache identity now, without network: a sign-in during a fetch
        changes it.
        """
        principal = (
            self.credentials.cached_principal()
            if isinstance(self.credentials, CachedPrincipal)
            else None
        )
        return connector_cache_fingerprint(principal, self.base_url, self.builtins)


@dataclass(frozen=True, slots=True)
class _CacheHit:
    catalog: ResolvedConnectorCatalog
    stored_at: int


@dataclass(frozen=True, slots=True)
class _CatalogContext:
    orchestrator: ConfigOrchestrator[VibeConfigSchema]
    control: SessionConnectorControl | None
    root: SessionBackend | None

    def require_control(self) -> SessionConnectorControl:
        if self.control is None:
            raise RuntimeError("A targeted connector operation has no control port")
        return self.control


@dataclass(frozen=True, slots=True)
class _ConnectorCandidate:
    catalog: ResolvedConnectorCatalog
    selection: ResolvedConnectorSelection
    force: bool
    kept_over: ResolvedConnectorCatalog | None = None

    @property
    def key(self) -> tuple[str, str]:
        return self.catalog.revision, self.selection.selection_revision


@dataclass(frozen=True, slots=True)
class _TerminalConvergence:
    key: tuple[str, str]
    code: ProtocolErrorCode
    message: str


@dataclass(frozen=True, slots=True)
class ConnectorRuntimeAuthorization:
    runtime_updated: RuntimeUpdatedParams
    start_broker: Callable[[], None]
    release_reservation: Callable[[], None]


def normalize_connector_alias(name: str) -> str:
    normalized = re.sub(r"[^a-zA-Z0-9_-]", "_", name)
    result = normalized.strip("_-")[:_MAX_PUBLIC_NAME_CHARACTERS]
    return result or "unnamed"


def connector_cache_fingerprint(
    principal: str | None,
    base_url: str | None,
    builtins: tuple[str, ...] = _DEFAULT_BUILTIN_CONNECTORS,
) -> str | None:
    """The catalog cache identity, or ``None`` without a known principal.

    The credential's principal names the account and tenant, never a token.
    """
    if principal is None:
        return None
    normalized_base_url = (base_url or _DEFAULT_BASE_URL).rstrip("/")
    builtins_key = ",".join(builtins)
    return hashlib.sha256(
        f"{normalized_base_url}\0{principal}\0{builtins_key}".encode()
    ).hexdigest()


def resolve_connector_selection(
    config: VibeConfigSchema,
    catalog: ResolvedConnectorCatalog | None,
    *,
    implicit_source_enabled: bool,
) -> ResolvedConnectorSelection:
    selection = ResolvedConnectorSelection(
        selection_revision="",
        enable_connectors=config.enable_connectors,
        implicit_source_enabled=implicit_source_enabled,
        connector_settings=tuple(
            ResolvedConnectorSetting(
                alias=connector.name,
                disabled=connector.disabled,
                disabled_tools=frozenset(connector.disabled_tools),
            )
            for connector in config.connectors
        ),
        enabled_tools=tuple(config.enabled_tools),
        disabled_tools=tuple(config.disabled_tools),
    )
    return replace(
        selection,
        selection_revision=_selection_revision(
            selection,
            (
                (
                    connector.alias,
                    tuple(tool.raw_name for tool in connector.tools),
                    connector.is_builtin,
                )
                for connector in (catalog.connectors if catalog is not None else ())
            ),
        ),
    )


def _selection_revision(
    selection: ResolvedConnectorSelection,
    sources: Iterable[tuple[str, Iterable[str], bool]],
) -> str:
    source_items = {
        alias: (tuple(tool_names), is_builtin)
        for alias, tool_names, is_builtin in sources
    }
    decisions = [
        {
            "alias": alias,
            "sourceEnabled": connector_source_enabled(selection, alias),
            "tools": [
                {
                    "name": tool_name,
                    "enabled": connector_tool_enabled(
                        selection,
                        alias=alias,
                        raw_tool_name=tool_name,
                        is_builtin=is_builtin,
                    ),
                }
                for tool_name in sorted(tool_names)
            ],
        }
        for alias, (tool_names, is_builtin) in sorted(source_items.items())
    ]
    return hashlib.sha256(_canonical_json(decisions)).hexdigest()


def _resolve_selection_for_state(
    config: VibeConfigSchema,
    state: SessionConnectorState,
    *,
    implicit_source_enabled: bool,
) -> ResolvedConnectorSelection:
    selection = resolve_connector_selection(
        config, None, implicit_source_enabled=implicit_source_enabled
    )
    return replace(
        selection,
        selection_revision=_selection_revision(
            selection,
            tuple(
                (
                    source.alias,
                    tuple(tool.raw_name for tool in source.tools),
                    source.raw_id in _BUILTIN_CONNECTOR_NAMES,
                )
                for source in state.sources
            ),
        ),
    )


def connector_source_enabled(selection: ResolvedConnectorSelection, alias: str) -> bool:
    if not selection.enable_connectors:
        return False
    setting = next(
        (item for item in selection.connector_settings if item.alias == alias), None
    )
    if setting is None:
        return selection.implicit_source_enabled
    return not setting.disabled


def connector_tool_config_name(alias: str, raw_tool_name: str) -> str:
    return f"connector_{alias}_{raw_tool_name}"


def connector_tool_enabled(
    selection: ResolvedConnectorSelection,
    *,
    alias: str,
    raw_tool_name: str,
    is_builtin: bool = False,
) -> bool:
    if (
        is_builtin
        and raw_tool_name in _WEB_SEARCH_CONNECTOR_EXCLUDED_TOOLS
        and (
            alias == _WEB_SEARCH_CONNECTOR_NAME
            or alias.startswith(f"{_WEB_SEARCH_CONNECTOR_NAME}_")
        )
    ):
        return False
    if not connector_source_enabled(selection, alias):
        return False
    setting = next(
        (item for item in selection.connector_settings if item.alias == alias), None
    )
    if setting is not None and raw_tool_name in setting.disabled_tools:
        return False
    published_name = connector_tool_config_name(alias, raw_tool_name)
    if selection.enabled_tools and not name_matches(
        published_name, list(selection.enabled_tools)
    ):
        return False
    return not (
        selection.disabled_tools
        and name_matches(published_name, list(selection.disabled_tools))
    )


def _atomic_write_json(path: Path, payload: object) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            descriptor = -1
            json.dump(payload, file, separators=(",", ":"), sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)
        raise


@dataclass(frozen=True, slots=True)
class _Confirmation:
    confirmed_at: int
    entry_stored_at: int
    entry_digest: str

    def vouches_for(self, raw_entry: object) -> bool:
        if not isinstance(raw_entry, dict):
            return False
        digest = _entry_digest(raw_entry)
        return (
            digest is not None
            and raw_entry.get("stored_at") == self.entry_stored_at
            and digest == self.entry_digest
        )

    def to_json(self) -> dict[str, object]:
        return {
            "confirmed_at": self.confirmed_at,
            "entry_stored_at": self.entry_stored_at,
            "entry_digest": self.entry_digest,
        }


class ConnectorCatalogCache:
    """Read and atomically write bounded connector bootstrap cache records.

    A sibling ``.freshness`` file holds, per fingerprint, the last time an
    unchanged catalog was confirmed still current, bound to the ``stored_at``
    and content digest of the main-file entry it vouches for. ``write`` bumps
    it instead of rewriting the (possibly large, multi-account) main file when
    nothing changed. ``read`` takes no lock: it adopts a confirmation only when
    it matches the entry it just read, so a torn pair, a crash between the two
    writes, or a Vibe that predates the marker falls back to the entry's own
    ``stored_at``.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._freshness_path = path.with_name(f".{path.name}.freshness")

    def read(self, provider_fingerprint: str, *, now: int) -> _CacheHit | None:
        raw_entry = self._read_entries().get(provider_fingerprint)
        confirmation = self._read_freshness().get(provider_fingerprint)
        return _parse_cache_entry(
            provider_fingerprint,
            raw_entry,
            now=now,
            fresh_at=_confirmed_at(confirmation, raw_entry),
        )

    def write(
        self,
        catalog: ResolvedConnectorCatalog,
        *,
        stored_at: int,
        now: int | None = None,
    ) -> bool:
        now = stored_at if now is None else now
        raw_entry = _cache_entry(catalog, stored_at=stored_at)
        size = _json_size(raw_entry)
        fits = size <= _MAX_CACHE_ENTRY_BYTES
        if not fits:
            logger.warning(
                "Connector catalog not cached: it is too large for the disk cache",
                extra={
                    "connector_operation": "cache_write",
                    "connector_outcome": "rejected",
                    "connector_cache_bytes": size,
                    "connector_cache_limit_bytes": _MAX_CACHE_ENTRY_BYTES,
                },
            )

        fingerprint = catalog.provider_fingerprint
        with exclusive_file_lock(self._path):
            entries = self._read_entries()
            freshness = self._read_freshness()
            existing = entries.get(fingerprint)
            unchanged = fits and _cache_entry_unchanged(existing, raw_entry, now=now)
            if unchanged and not _has_prunable_sibling(
                entries, fingerprint, freshness, now=now
            ):
                self._confirm(fingerprint, existing, freshness, stored_at, now=now)
                return True
            if unchanged:
                raw_entry["stored_at"] = max(
                    stored_at,
                    _effective_stored_at(existing, freshness.get(fingerprint), now=now),
                )
            # The account's previous entry goes even when this one does not fit,
            # so an older catalog is never served in place of the fetched one.
            fresh_entries = {
                other_fingerprint: entry
                for other_fingerprint, entry in entries.items()
                if other_fingerprint != fingerprint
                and _sibling_not_expired(
                    entry, freshness.get(other_fingerprint), now=now
                )
            }
            if fits:
                fresh_entries[fingerprint] = raw_entry
            self._write_entries(fresh_entries)
            kept_freshness = {
                other_fingerprint: confirmation
                for other_fingerprint, confirmation in freshness.items()
                if other_fingerprint != fingerprint
                and other_fingerprint in fresh_entries
            }
            if kept_freshness != freshness:
                self._write_freshness(kept_freshness)
        return fits

    def _confirm(
        self,
        fingerprint: str,
        existing: object,
        freshness: dict[str, _Confirmation],
        stored_at: int,
        *,
        now: int,
    ) -> None:
        assert isinstance(existing, dict)
        entry_stored_at = existing["stored_at"]
        assert isinstance(entry_stored_at, int)
        current = freshness.get(fingerprint)
        confirmed_at = max(stored_at, _confirmed_at(current, existing, now=now) or 0)
        if confirmed_at <= entry_stored_at and current is None:
            return
        digest = _entry_digest(existing)
        if digest is None:
            return
        confirmation = _Confirmation(
            confirmed_at=confirmed_at,
            entry_stored_at=entry_stored_at,
            entry_digest=digest,
        )
        if confirmation == current:
            return
        freshness[fingerprint] = confirmation
        self._write_freshness(freshness)

    def _read_entries(self) -> dict[str, object]:
        try:
            with self._path.open(encoding="utf-8") as file:
                payload = json.load(file)
        except (OSError, ValueError):
            return {}
        if not isinstance(payload, dict):
            return {}
        return {str(key): value for key, value in payload.items()}

    def _read_freshness(self) -> dict[str, _Confirmation]:
        try:
            with self._freshness_path.open(encoding="utf-8") as file:
                payload = json.load(file)
        except (OSError, ValueError):
            return {}
        if not isinstance(payload, dict):
            return {}
        confirmations: dict[str, _Confirmation] = {}
        for key, value in payload.items():
            if not isinstance(value, dict):
                continue
            confirmed_at = value.get("confirmed_at")
            entry_stored_at = value.get("entry_stored_at")
            entry_digest = value.get("entry_digest")
            if (
                isinstance(confirmed_at, int)
                and isinstance(entry_stored_at, int)
                and isinstance(entry_digest, str)
            ):
                confirmations[str(key)] = _Confirmation(
                    confirmed_at, entry_stored_at, entry_digest
                )
        return confirmations

    def _write_entries(self, entries: Mapping[str, object]) -> None:
        _atomic_write_json(self._path, entries)

    def _write_freshness(self, freshness: Mapping[str, _Confirmation]) -> None:
        _atomic_write_json(
            self._freshness_path,
            {key: confirmation.to_json() for key, confirmation in freshness.items()},
        )


class _DiskConnectorCatalogStore:
    def __init__(self, path: Path | None, clock: Callable[[], float]) -> None:
        self._path = path
        self._clock = clock

    def load(self, key: _ConnectorProvider) -> Cached[ResolvedConnectorCatalog] | None:
        assert key.fingerprint is not None
        hit = self._cache().read(key.fingerprint, now=int(self._clock()))
        return Cached(hit.catalog, stored_at=hit.stored_at) if hit else None

    def save(
        self, key: _ConnectorProvider, entry: Cached[ResolvedConnectorCatalog]
    ) -> None:
        del key
        started_at = time.perf_counter()
        try:
            written = self._cache().write(
                entry.value, stored_at=int(entry.stored_at), now=int(self._clock())
            )
        except OSError:
            _record_cache_write(started_at, "failure")
            raise
        _record_cache_write(started_at, "success" if written else "rejected")

    def _cache(self) -> ConnectorCatalogCache:
        # Resolved per call: VIBE_HOME is read when the file is used.
        return ConnectorCatalogCache(self._path or CONNECTOR_BOOTSTRAP_CACHE_FILE.path)


class SharedConnectorCatalog:
    """The connector catalog, held and refreshed once per OS process.

    Every channel's ``ConnectorCatalogService`` reads it, and every session
    follows it (``followed``) and loads a changed catalog at its next turn
    boundary. One fetch is in flight per account whatever the number of
    sessions, and a failed one is not retried before a backoff.
    """

    def __init__(
        self,
        *,
        cache_path: Path | None = None,
        fetch_bootstrap: BootstrapFetcher | None = None,
        policy: RefreshPolicy = CONNECTOR_CATALOG_POLICY,
        first_wait_s: float = CONNECTOR_CATALOG_FETCH_TIMEOUT_S,
        clock: Callable[[], float] = time.time,
        identity: IdentityCache,
        account_reads: SharedAccountGateway,
    ) -> None:
        self.identity = identity
        self.account_reads = account_reads
        self._fetch_bootstrap = fetch_bootstrap or _fetch_bootstrap
        self._first_wait_s = first_wait_s
        # The accounts a live session follows, and by how many sessions.
        self._followers: Counter[_ConnectorProvider] = Counter()
        self._warmed: set[_ConnectorProvider] = set()
        self._cache: RemoteCache[_ConnectorProvider, ResolvedConnectorCatalog] = (
            RemoteCache(
                "Connector catalog",
                policy,
                self._fetch,
                store=_DiskConnectorCatalogStore(cache_path, clock),
                clock=clock,
            )
        )

    def cached(self, key: _ConnectorProvider) -> ResolvedConnectorCatalog | None:
        if key.fingerprint is None:
            return None
        entry = self._cache.cached(key)
        return entry.value if entry is not None else None

    async def held(self, key: _ConnectorProvider) -> ResolvedConnectorCatalog | None:
        """The catalog held, reading the disk the first time; never fetches."""
        if key.fingerprint is None:
            return None
        entry = await self._cache.load(key)
        return entry.value if entry is not None else None

    def check(self, key: _ConnectorProvider) -> None:
        """Start a refresh when the catalog is old or missing; never waits."""
        if key.fingerprint is not None:
            self._cache.check(key)

    async def first(self, key: _ConnectorProvider) -> ResolvedConnectorCatalog:
        """The catalog held, or the first fetch's when there is none.

        Raises ``ConnectorCatalogUnavailableError`` when that fetch fails,
        failed recently, or outlasts the first wait; it carries on then.
        """
        if key.fingerprint is None:
            return await self._fetch(key)
        try:
            entry = await self._cache.first(key, timeout_s=self._first_wait_s)
        except RemoteFetchFailedError as exc:
            raise _unavailable(exc) from None
        if entry is None:
            raise ConnectorCatalogUnavailableError(
                "Failed to load connectors: TimeoutError"
            )
        return entry.value

    async def refresh(self, key: _ConnectorProvider) -> ResolvedConnectorCatalog:
        """Fetch now for every session, whatever the age or a recent failure."""
        if key.fingerprint is None:
            return await self._fetch(key)
        try:
            entry = await self._cache.refresh(key)
        except RemoteFetchFailedError as exc:
            raise _unavailable(exc) from None
        return entry.value

    async def warm_up(self, key: _ConnectorProvider) -> ResolvedConnectorCatalog:
        """Fetch once per process, whatever the age of the copy on disk: a
        connector connected while no app server ran reaches every session at
        its next turn boundary. Every other channel's warm-up joins or reuses
        that fetch.
        """
        if key.fingerprint is None:
            return await self._fetch(key)
        if key in self._warmed:
            return await self.first(key)
        self._warmed.add(key)
        # No session asked for it: a failure leaves the first one's load free
        # to retry at once rather than wait out a backoff it did not start.
        try:
            entry = await self._cache.refresh(key, backoff=False)
        except RemoteFetchFailedError as exc:
            raise _unavailable(exc) from None
        return entry.value

    async def refresh_all(
        self, key: _ConnectorProvider | None
    ) -> ResolvedConnectorCatalog | None:
        """Fetch now ``key``, if any, and every account a live session
        follows: what a client reporting that connectors changed asks for,
        naming no session. Answers ``key``'s catalog; the others' failures
        stay in their backoff.
        """
        others = [other for other in self._followers if other != key]
        catalog, *_ = await asyncio.gather(
            self.refresh(key) if key is not None else asyncio.sleep(0, None),
            *(self.refresh(other) for other in others),
            return_exceptions=True,
        )
        if isinstance(catalog, BaseException):
            raise catalog
        return catalog

    def follow(self, key: _ConnectorProvider) -> FollowedCatalog:
        """``key``'s catalog, as a session follows it until it ``release``s it."""
        self._followers[key] += 1
        return FollowedCatalog(self, key)

    def source(
        self, key: _ConnectorProvider
    ) -> Followed[_ConnectorProvider, ResolvedConnectorCatalog]:
        return self._cache.followed(key)

    def release(self, key: _ConnectorProvider) -> None:
        self._followers[key] -= 1
        if self._followers[key] <= 0:
            del self._followers[key]

    def invalidate_principal(self, principal: str | None) -> None:
        if principal is None:
            self._warmed.clear()
            self._cache.invalidate(lambda _key: True)
            return
        self._warmed = {key for key in self._warmed if key.principal != principal}
        self._cache.invalidate(lambda key: key.principal == principal)

    async def close(self) -> None:
        self._followers.clear()
        self._warmed.clear()
        await self._cache.close()

    async def _fetch(self, key: _ConnectorProvider) -> ResolvedConnectorCatalog:
        started_at = time.perf_counter()
        with _tracer.start_as_current_span("connector_catalog.bootstrap") as span:
            try:
                payload = await self._fetch_bootstrap_or_none(key)
                catalog = await asyncio.to_thread(
                    _resolve_catalog, payload, key.fingerprint or ""
                )
            except asyncio.CancelledError:
                _record_bootstrap(span, started_at, "cancelled")
                raise
            except ConnectorCatalogValidationError:
                _record_bootstrap(span, started_at, "invalid")
                logger.warning(
                    "Connector catalog bootstrap was invalid",
                    extra={
                        "connector_operation": "bootstrap",
                        "connector_outcome": "invalid",
                    },
                )
                raise
            except Exception as exc:
                _record_bootstrap(span, started_at, "unavailable")
                logger.warning(
                    "Failed to refresh the connector catalog",
                    extra={
                        "connector_operation": "bootstrap",
                        "connector_outcome": "unavailable",
                        "error_type": type(exc).__name__,
                    },
                )
                raise ConnectorCatalogUnavailableError(
                    _redacted_bootstrap_error(exc)
                ) from exc
            _record_bootstrap(span, started_at, "success")
        if key.fingerprint is not None and key.current_fingerprint() != key.fingerprint:
            # A user token names no account itself: a sign-in during the fetch
            # made this another account's catalog.
            raise ConnectorCatalogUnavailableError(
                "Failed to load connectors: the signed-in account changed"
            )
        return catalog

    async def _fetch_bootstrap_or_none(self, key: _ConnectorProvider) -> object:
        """The bootstrap, or an empty one where the server has no connectors.

        A server without the connector service (self-hosted, Private Cloud, or
        a proxy in front of the API) answers 404: it has no connectors, rather
        than failing to load them.
        """
        try:
            return await self._fetch_bootstrap(
                key.base_url, key.credentials, key.builtins
            )
        except httpx2.HTTPStatusError as exc:
            if exc.response.status_code != httpx2.codes.NOT_FOUND:
                raise
        logger.info("The server has no connector service: no connectors")
        return {"connectors": []}


class FollowedCatalog:
    """One session's hold on an account's catalog in ``SharedConnectorCatalog``."""

    def __init__(self, shared: SharedConnectorCatalog, key: _ConnectorProvider) -> None:
        self._shared = shared
        self.key = key
        self._source = shared.source(key)
        self._released = False

    def held(self) -> ResolvedConnectorCatalog | None:
        return self._source.held()

    def check(self) -> None:
        self._source.check()

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._shared.release(self.key)


def _unavailable(exc: RemoteFetchFailedError) -> ConnectorCatalogError:
    cause = exc.cause
    if isinstance(cause, ConnectorCatalogError):
        return cause
    return ConnectorCatalogUnavailableError(_redacted_bootstrap_error(cause))


def _record_cache_write(started_at: float, outcome: ConnectorCatalogOutcome) -> None:
    record_connector_catalog_operation(
        time.perf_counter() - started_at,
        operation="cache_write",
        outcome=outcome,
        backend="unified",
    )


def _record_bootstrap(
    span: trace.Span, started_at: float, outcome: ConnectorCatalogOutcome
) -> None:
    span.set_attribute("mistral_ai.vibe.connector.outcome", outcome)
    record_connector_catalog_operation(
        time.perf_counter() - started_at,
        operation="bootstrap",
        outcome=outcome,
        backend="unified",
    )


class ConnectorCatalogService:
    """One channel's connector RPCs and selection defaults, over the catalog
    the process holds (``SharedConnectorCatalog``).
    """

    def __init__(
        self,
        shared: SharedConnectorCatalog,
        *,
        implicit_source_enabled: bool,
        sessionless_catalog_factory: SessionlessCatalogFactory | None = None,
        credentials: PlatformCredentialFactory | None = None,
    ) -> None:
        self._shared = shared
        self._credentials = credentials
        self._implicit_source_enabled = implicit_source_enabled
        self._backend: Literal["legacy", "unified"] = (
            "unified" if implicit_source_enabled else "legacy"
        )
        self._sessionless_catalog_factory = sessionless_catalog_factory
        self._auth_requests_seen: set[tuple[str, str, str, str]] = set()
        self._broker_tasks: set[asyncio.Task[None]] = set()
        self._pending_convergence: dict[str, _ConnectorCandidate] = {}
        self._terminal_convergence: dict[str, _TerminalConvergence] = {}

    @staticmethod
    def handles(method: str) -> bool:
        return method.startswith("connector_catalog/") or method in {
            "connectors/read",
            "connectors/refresh",
            "connectors/auth/read",
        }

    async def dispatch(
        self,
        method: str,
        raw_params: dict[str, object],
        *,
        root: SessionBackend | None,
        notify: Notify,
    ) -> DispatchResult:
        if method == "connectors/read":
            params = validate_params(ConnectorsReadParams, raw_params)
            response: ProtocolModel = await self._compat_read(params, root)
            return DispatchResult(response=response)
        if method == "connectors/refresh":
            params = validate_params(ConnectorRefreshParams, raw_params)
            response = await self._compat_refresh(params, root)
            return DispatchResult(response=response, runtime_updated=True)
        if method == "connectors/auth/read":
            params = validate_params(ConnectorAuthReadParams, raw_params)
            response = await self._compat_auth_read(params, root)
            return DispatchResult(response=response)
        canonical = _ALIASES.get(method, method)
        match canonical:
            case "connector_catalog/read":
                params = validate_params(ConnectorCatalogReadParams, raw_params)
                response: ProtocolModel = await self._read(params, root)
                runtime_updated = False
                after_response = None
            case "connector_catalog/refresh":
                params = validate_params(ConnectorCatalogRefreshParams, raw_params)
                response, runtime_updated = await self._refresh_request(params, root)
                after_response = None
            case "connector_catalog/toggle":
                params = validate_params(ConnectorCatalogToggleParams, raw_params)
                response, runtime_updated = await self._toggle(params, root)
                after_response = None
            case "connector_catalog/auth/request":
                params = validate_params(ConnectorCatalogAuthRequestParams, raw_params)
                response, broker = await self._request_auth(params, root, notify)
                runtime_updated = False
                after_response = broker
            case "connector_catalog/connect":
                params = validate_params(ConnectorCatalogConnectParams, raw_params)
                response, runtime_updated = await self._connect(params, root)
                after_response = None
            case _:
                raise method_not_found(method)
        return DispatchResult(
            response=response,
            runtime_updated=runtime_updated,
            after_response=after_response,
        )

    async def _compat_read(
        self, params: ConnectorsReadParams, root: SessionBackend | None
    ) -> ConnectorsReadResponse:
        context = await self._target(params.session_id, root)
        state = await context.require_control().read_connectors()
        return ConnectorsReadResponse(
            counts=ConnectorCounts(
                connected=sum(source.status == "connected" for source in state.sources),
                total=len(state.sources),
            )
        )

    async def _compat_refresh(
        self, params: ConnectorRefreshParams, root: SessionBackend | None
    ) -> ConnectorRefreshResponse:
        mutation, _runtime_updated = await self._refresh_request(
            ConnectorCatalogRefreshParams(session_id=params.session_id), root
        )
        context = await self._target(params.session_id, root)
        state = await context.require_control().read_connectors()
        source = next(
            (item for item in state.sources if item.alias == params.name), None
        )
        if source is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND, f"Connector not found: {params.name}"
            )
        if mutation.runtime is None:
            raise RequestFailure(
                ProtocolErrorCode.INTERNAL_ERROR,
                "Connector refresh did not produce a runtime projection",
            )
        return ConnectorRefreshResponse(
            tool_count=sum(tool.enabled for tool in source.tools),
            runtime=mutation.runtime,
        )

    async def _compat_auth_read(
        self, params: ConnectorAuthReadParams, root: SessionBackend | None
    ) -> ConnectorAuthReadResponse:
        context = await self._target(params.session_id, root)
        request = await context.require_control().request_connector_auth(
            alias=params.name
        )
        provider = _resolve_provider(context.orchestrator.config, self._credentials)
        if provider is None:
            return ConnectorAuthReadResponse()
        return ConnectorAuthReadResponse(
            url=await _connector_auth_url(provider, request.raw_connector_id)
        )

    async def _read(
        self, params: ConnectorCatalogReadParams, root: SessionBackend | None
    ) -> ConnectorCatalogReadResponse:
        context = await self._read_context(params.session_id, root)
        result = await self.read_catalog(context.orchestrator)
        # What is shown may be a week old: the next read shows the refresh.
        await self.check(context.orchestrator)
        session = (
            await context.require_control().read_connectors()
            if context.control is not None
            else None
        )
        manage_url, private_connectors_hidden = await asyncio.gather(
            _manage_connectors_url(
                context.orchestrator.config,
                self._shared.identity,
                self._credentials,
                account_reads=self._shared.account_reads,
            ),
            _private_connectors_hidden(
                context.orchestrator.config,
                account_reads=self._shared.account_reads,
                credentials=self._credentials,
            ),
        )
        return ConnectorCatalogReadResponse(
            catalog=_project_catalog(result),
            selections=_project_selections(context.orchestrator.config, result.catalog),
            session=_project_session(session) if session is not None else None,
            manage_url=manage_url,
            private_connectors_hidden=private_connectors_hidden,
        )

    async def _refresh_request(
        self, params: ConnectorCatalogRefreshParams, root: SessionBackend | None
    ) -> tuple[ConnectorCatalogMutationResponse, bool]:
        """Fetch the catalog now for the whole process; every session loads a
        changed one at its next turn boundary, the targeted one at once.

        Without a session, a client reporting that connectors changed: every
        account the process serves is fetched again.
        """
        context = await self._read_context(params.session_id, root)
        key = await _resolve_provider_async(
            context.orchestrator.config, self._credentials
        )
        if (
            key is None
            and params.session_id is not None
            and await asyncio.to_thread(
                _cli_sign_in_expired, context.orchestrator.config, self._credentials
            )
        ):
            raise RequestFailure(
                ProtocolErrorCode.INTERNAL_ERROR, _CLI_SIGN_IN_EXPIRED_ERROR
            )
        try:
            if params.session_id is None:
                catalog = await self._shared.refresh_all(key)
            elif key is not None:
                catalog = await self._shared.refresh(key)
            else:
                catalog = None
        except ConnectorCatalogError as exc:
            raise RequestFailure(ProtocolErrorCode.INTERNAL_ERROR, str(exc)) from exc
        if catalog is None:
            return ConnectorCatalogMutationResponse(), False
        selection = self.resolve_selection(context.orchestrator, catalog)
        if context.control is None:
            return ConnectorCatalogMutationResponse(
                catalog_revision=catalog.revision,
                selection_revision=selection.selection_revision,
            ), False
        state = await self._accept_candidate(
            context,
            _ConnectorCandidate(catalog=catalog, selection=selection, force=True),
        )
        return self._mutation_response(context, catalog, selection, state), True

    async def _toggle(
        self, params: ConnectorCatalogToggleParams, root: SessionBackend | None
    ) -> tuple[ConnectorCatalogMutationResponse, bool]:
        _validate_toggle(params.alias, params.tool_name)
        context = await self._mutation_context(params.session_id, root)
        accepted = (
            await context.require_control().read_connectors()
            if context.control is not None
            else None
        )
        if accepted is not None and not any(
            source.alias == params.alias for source in accepted.sources
        ):
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND,
                f"Connector alias not found in the accepted session catalog: {params.alias}",
            )

        # The catalog the session runs, not the one the process holds: a
        # newer one reaches the session only at its next turn boundary.
        catalog = (
            context.require_control().accepted_connector_catalog()
            if accepted is not None
            else (await self.read_catalog(context.orchestrator)).catalog
        )
        if (
            catalog is not None
            and accepted is not None
            and catalog.revision != accepted.accepted_catalog_revision
        ):
            catalog = None
        if accepted is not None and catalog is None:
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT,
                "The host connector catalog does not match the target session",
            )

        candidate_selection: ResolvedConnectorSelection | None = None

        async def preflight(candidate_config: VibeConfigSchema) -> None:
            nonlocal candidate_selection
            candidate_selection = resolve_connector_selection(
                candidate_config,
                catalog,
                implicit_source_enabled=self._implicit_source_enabled,
            )
            live_control = self._live_control(context)
            if context.control is not None or live_control is None:
                return
            live_state = await live_control.read_connectors()
            live_candidate = _resolve_selection_for_state(
                candidate_config,
                live_state,
                implicit_source_enabled=self._implicit_source_enabled,
            )
            if (
                live_candidate.selection_revision
                == live_state.accepted_selection_revision
            ):
                return
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT,
                "The connector selection affects a live session; provide sessionId",
            )

        try:
            await persist_mcp_toggle(
                context.orchestrator,
                name=params.alias,
                is_connector=True,
                disabled=params.disabled,
                tool_name=params.tool_name,
                published_name=(
                    connector_tool_config_name(params.alias, params.tool_name)
                    if params.tool_name is not None
                    else None
                ),
                preflight=preflight,
            )
        except ConcurrencyConflictError as exc:
            raise RequestFailure(ProtocolErrorCode.CONFLICT, str(exc)) from exc
        except ValueError as exc:
            raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, str(exc)) from exc

        if candidate_selection is None:
            raise RuntimeError("Connector config mutation skipped candidate preflight")

        pending = catalog is None or not any(
            connector.alias == params.alias for connector in catalog.connectors
        )
        if context.control is None or catalog is None:
            return (
                ConnectorCatalogMutationResponse(
                    catalog_revision=catalog.revision if catalog is not None else None,
                    selection_revision=candidate_selection.selection_revision,
                    pending_selection=pending,
                ),
                False,
            )
        state = await self._accept_candidate(
            context,
            _ConnectorCandidate(
                catalog=catalog, selection=candidate_selection, force=False
            ),
        )
        return self._mutation_response(
            context, catalog, candidate_selection, state
        ), True

    async def _request_auth(
        self,
        params: ConnectorCatalogAuthRequestParams,
        root: SessionBackend | None,
        notify: Notify,
    ) -> tuple[ConnectorCatalogAuthRequestResponse, Callable[[], None]]:
        _validate_toggle(params.alias, None)
        context = await self._target(params.session_id, root)
        request = await context.require_control().request_connector_auth(
            alias=params.alias
        )
        if request.alias != params.alias or request.session_id != params.session_id:
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT,
                "The connector authorization request does not match the target",
            )
        request_id, start_broker, _ = self._reserve_authorization(
            request, context=context, notify=notify, emit_required=True
        )

        return (
            ConnectorCatalogAuthRequestResponse(
                request_id=request_id,
                session_id=request.session_id,
                alias=request.alias,
                accepted_catalog_revision=request.accepted_catalog_revision,
            ),
            start_broker,
        )

    async def _connect(
        self, params: ConnectorCatalogConnectParams, root: SessionBackend | None
    ) -> tuple[ConnectorCatalogMutationResponse, bool]:
        """Create the user's connection for a no-auth connector, then refresh."""
        _validate_toggle(params.alias, None)
        context = await self._target(params.session_id, root)
        request = await context.require_control().request_connector_connect(
            alias=params.alias
        )
        provider = _resolve_provider(context.orchestrator.config, self._credentials)
        if provider is None:
            raise RequestFailure(
                ProtocolErrorCode.UNAUTHORIZED,
                "Connectors need a Mistral API key to connect",
            )
        started_at = time.perf_counter()
        outcome = "failure"
        try:
            await _connect_without_credentials(provider, request.raw_connector_id)
            outcome = "success"
        except Exception as exc:
            logger.warning(
                "Failed to connect a no-auth connector",
                extra={
                    "provider_fingerprint": (provider.fingerprint or "")[:12],
                    "connector_error": type(exc).__name__,
                    "http_status": getattr(exc, "status_code", None),
                },
            )
            raise RequestFailure(
                ProtocolErrorCode.INTERNAL_ERROR,
                _connect_failure_message(exc, request.display_name),
            ) from exc
        finally:
            record_connector_catalog_operation(
                time.perf_counter() - started_at,
                operation="connect",
                outcome=outcome,
                backend=self._backend,
            )
        return await self._refresh_request(
            ConnectorCatalogRefreshParams(session_id=params.session_id), root
        )

    async def accept_auth_required(
        self,
        params: ConnectorAuthRequiredParams,
        *,
        raw_connector_id: str,
        action: str,
        root: SessionBackend | None,
        notify: Notify,
    ) -> ConnectorRuntimeAuthorization | None:
        # An event, not a request: one for a session this server does not serve
        # is dropped, never raised into the loop that forwards every event.
        if root is None or root.session_id != params.session_id:
            return None
        context = await self._target(params.session_id, root)
        request = await context.require_control().request_connector_auth(
            alias=params.alias
        )
        if (
            request.raw_connector_id != raw_connector_id
            or request.accepted_catalog_revision != params.accepted_catalog_revision
            or request.action != action
        ):
            return None
        request = replace(request, reason="gateway_rejected")
        try:
            _request_id, start_broker, release_reservation = (
                self._reserve_authorization(
                    request, context=context, notify=notify, emit_required=False
                )
            )
        except RequestFailure as exc:
            if exc.code is ProtocolErrorCode.CONFLICT:
                return None
            raise
        if context.root is None or not isinstance(
            context.root, SessionBackendRuntimeView
        ):
            release_reservation()
            return None
        try:
            return ConnectorRuntimeAuthorization(
                runtime_updated=context.root.runtime_updated_params(),
                start_broker=start_broker,
                release_reservation=release_reservation,
            )
        except BaseException:
            release_reservation()
            raise

    def _reserve_authorization(
        self,
        request: ConnectorAuthRequest,
        *,
        context: _CatalogContext,
        notify: Notify,
        emit_required: bool,
    ) -> tuple[str, Callable[[], None], Callable[[], None]]:
        key = (
            request.session_id,
            request.raw_connector_id,
            request.accepted_catalog_revision,
            request.action,
        )
        if key in self._auth_requests_seen:
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT,
                "Connector authorization is already pending for this catalog revision",
            )
        self._auth_requests_seen.add(key)
        request_id = str(uuid4())
        started = False
        reserved = True

        def release_reservation() -> None:
            nonlocal reserved
            if started or not reserved:
                return
            self._auth_requests_seen.discard(key)
            reserved = False

        def start_broker() -> None:
            nonlocal reserved, started
            if started or not reserved:
                return
            started = True
            reserved = False
            task = asyncio.create_task(
                self._broker_authorization(
                    request_id=request_id,
                    request=request,
                    context=context,
                    notify=notify,
                    emit_required=emit_required,
                    reservation_key=key,
                ),
                name=f"connector-auth-{request_id}",
            )
            self._broker_tasks.add(task)
            task.add_done_callback(self._broker_tasks.discard)

        return request_id, start_broker, release_reservation

    async def _broker_authorization(
        self,
        *,
        request_id: str,
        request: ConnectorAuthRequest,
        context: _CatalogContext,
        notify: Notify,
        emit_required: bool,
        reservation_key: tuple[str, str, str, str],
    ) -> None:
        started_at = time.perf_counter()
        outcome = "failure"
        required = ConnectorAuthRequiredParams(
            session_id=request.session_id,
            alias=request.alias,
            accepted_catalog_revision=request.accepted_catalog_revision,
            reason=request.reason,
        )
        try:
            with _tracer.start_as_current_span(
                "connector_catalog.authorization"
            ) as span:
                span.set_attribute("mistral_ai.vibe.harness.backend", self._backend)
                if emit_required:
                    await notify("connector_catalog/authRequired", required)
                state = await context.require_control().read_connectors()
                if (
                    state.accepted_catalog_revision != request.accepted_catalog_revision
                    or not any(
                        source.raw_id == request.raw_connector_id
                        and source.alias == request.alias
                        for source in state.sources
                    )
                ):
                    outcome = "stale"
                    span.set_attribute("mistral_ai.vibe.connector.outcome", outcome)
                    await notify(
                        "connector_catalog/authFailed",
                        ConnectorAuthFailedParams(
                            **required.model_dump(),
                            request_id=request_id,
                            code="stale_request",
                        ),
                    )
                    return
                provider = _resolve_provider(
                    context.orchestrator.config, self._credentials
                )
                if provider is None:
                    outcome = "unavailable"
                    span.set_attribute("mistral_ai.vibe.connector.outcome", outcome)
                    await notify(
                        "connector_catalog/authFailed",
                        ConnectorAuthFailedParams(
                            **required.model_dump(),
                            request_id=request_id,
                            code="auth_url_unavailable",
                        ),
                    )
                    return
                url = await _connector_auth_url(provider, request.raw_connector_id)
                if url is None:
                    outcome = "unavailable"
                    span.set_attribute("mistral_ai.vibe.connector.outcome", outcome)
                    await notify(
                        "connector_catalog/authFailed",
                        ConnectorAuthFailedParams(
                            **required.model_dump(),
                            request_id=request_id,
                            code="auth_url_unavailable",
                        ),
                    )
                    return
                await notify(
                    "connector_catalog/authUrl",
                    ConnectorAuthUrlParams(
                        **required.model_dump(), request_id=request_id, url=url
                    ),
                )
                outcome = "success"
                span.set_attribute("mistral_ai.vibe.connector.outcome", outcome)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            self._auth_requests_seen.discard(reservation_key)
            record_connector_catalog_operation(
                time.perf_counter() - started_at,
                operation="authorization",
                outcome=outcome,
                backend=self._backend,
            )
            logger.debug(
                "Connector authorization broker completed",
                extra={
                    "connector_operation": "authorization",
                    "connector_outcome": outcome,
                },
            )

    async def _read_context(
        self, session_id: str | None, root: SessionBackend | None
    ) -> _CatalogContext:
        if session_id is not None:
            return await self._target(session_id, root)
        if root is not None and isinstance(root, SessionConnectorCatalogBinding):
            return _CatalogContext(root.connector_config_orchestrator, None, root)
        return _CatalogContext(await self._sessionless_orchestrator(), None, None)

    async def _mutation_context(
        self, session_id: str | None, root: SessionBackend | None
    ) -> _CatalogContext:
        if session_id is not None:
            return await self._target(session_id, root)
        if (
            root is not None
            and isinstance(root, SessionConnectorCatalogBinding)
            and isinstance(root, SessionConnectorControl)
        ):
            return _CatalogContext(root.connector_config_orchestrator, None, root)
        if root is not None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED,
                "The selected session backend does not support connector catalog control",
            )
        return _CatalogContext(await self._sessionless_orchestrator(), None, None)

    async def _target(
        self, session_id: str, root: SessionBackend | None
    ) -> _CatalogContext:
        if root is None or root.session_id != session_id:
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND, f"Session not found: {session_id}"
            )
        if not isinstance(root, SessionConnectorCatalogBinding) or not isinstance(
            root, SessionConnectorControl
        ):
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED,
                "The selected session backend does not support connector catalog control",
            )
        return _CatalogContext(root.connector_config_orchestrator, root, root)

    async def _sessionless_orchestrator(self) -> ConfigOrchestrator[VibeConfigSchema]:
        if self._sessionless_catalog_factory is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED,
                "Sessionless connector catalog operations are not configured",
            )
        return await self._sessionless_catalog_factory()

    def _mutation_response(
        self,
        context: _CatalogContext,
        catalog: ResolvedConnectorCatalog,
        selection: ResolvedConnectorSelection,
        state: SessionConnectorState,
    ) -> ConnectorCatalogMutationResponse:
        runtime = None
        if context.root is not None and isinstance(
            context.root, SessionBackendRuntimeView
        ):
            runtime = context.root.runtime_updated_params().runtime
        return ConnectorCatalogMutationResponse(
            catalog_revision=catalog.revision,
            selection_revision=selection.selection_revision,
            accepted_catalog_revision=state.accepted_catalog_revision,
            accepted_selection_revision=state.accepted_selection_revision,
            route_revision=state.route_revision,
            runtime=runtime,
        )

    @staticmethod
    def _live_control(context: _CatalogContext) -> SessionConnectorControl | None:
        if context.control is not None:
            return context.control
        if isinstance(context.root, SessionConnectorControl):
            return context.root
        return None

    async def _accept_candidate(
        self, context: _CatalogContext, candidate: _ConnectorCandidate
    ) -> SessionConnectorState:
        started_at = time.perf_counter()
        control = context.require_control()
        if context.root is None:
            raise RuntimeError("A connector convergence target has no session backend")
        session_id = context.root.session_id
        terminal = self._terminal_convergence.get(session_id)
        if terminal is not None and terminal.key == candidate.key:
            record_connector_catalog_operation(
                time.perf_counter() - started_at,
                operation="convergence",
                outcome="rejected",
                backend=self._backend,
            )
            raise RequestFailure(terminal.code, terminal.message)
        if terminal is not None:
            self._terminal_convergence.pop(session_id, None)

        try:
            state = await control.reconfigure_connectors(
                candidate.catalog, candidate.selection, force=candidate.force
            )
        except SessionBackendError as exc:
            if exc.code is ProtocolErrorCode.CONFLICT:
                if candidate.kept_over is None:
                    candidate = replace(
                        candidate, kept_over=control.accepted_connector_catalog()
                    )
                self._pending_convergence[session_id] = candidate
                outcome = "busy"
            else:
                self._pending_convergence.pop(session_id, None)
                self._terminal_convergence[session_id] = _TerminalConvergence(
                    key=candidate.key, code=exc.code, message=str(exc)
                )
                outcome = "rejected"
            record_connector_catalog_operation(
                time.perf_counter() - started_at,
                operation="convergence",
                outcome=outcome,
                backend=self._backend,
            )
            logger.debug(
                "Connector catalog convergence deferred or rejected",
                extra={
                    "connector_operation": "convergence",
                    "connector_outcome": outcome,
                },
            )
            raise
        except Exception:
            self._pending_convergence.pop(session_id, None)
            record_connector_catalog_operation(
                time.perf_counter() - started_at,
                operation="convergence",
                outcome="failure",
                backend=self._backend,
            )
            logger.warning(
                "Connector catalog convergence failed",
                extra={
                    "connector_operation": "convergence",
                    "connector_outcome": "failure",
                },
            )
            raise

        self._pending_convergence.pop(session_id, None)
        self._terminal_convergence.pop(session_id, None)
        record_connector_catalog_operation(
            time.perf_counter() - started_at,
            operation="convergence",
            outcome="success",
            backend=self._backend,
        )
        logger.debug(
            "Connector catalog convergence completed",
            extra={
                "connector_operation": "convergence",
                "connector_outcome": "success",
            },
        )
        return state

    async def converge_pending_connector_candidate(
        self, session_id: str, root: SessionBackend | None
    ) -> RuntimeUpdatedParams | None:
        candidate = self._pending_convergence.get(session_id)
        if candidate is None:
            return None
        try:
            context = await self._target(session_id, root)
            candidate = await self._current_candidate(context, candidate)
            if (
                candidate.force
                and context.require_control().accepted_connector_catalog()
                != candidate.kept_over
            ):
                # A turn boundary moved the session to a newer catalog since,
                # rebuilding its routes: forcing would push it to Core again.
                candidate = replace(candidate, force=False)
            await self._accept_candidate(context, candidate)
        except (RequestFailure, SessionBackendError) as exc:
            if getattr(exc, "code", None) is not ProtocolErrorCode.CONFLICT:
                logger.warning(
                    "Connector candidate was rejected at the idle boundary",
                    extra={
                        "connector_operation": "convergence",
                        "connector_outcome": "rejected",
                    },
                )
            return None
        except Exception:
            logger.warning(
                "Connector candidate failed at the idle boundary",
                extra={
                    "connector_operation": "convergence",
                    "connector_outcome": "failure",
                },
            )
            return None
        if isinstance(root, SessionBackendRuntimeView):
            return root.runtime_updated_params()
        return None

    async def _current_candidate(
        self, context: _CatalogContext, candidate: _ConnectorCandidate
    ) -> _ConnectorCandidate:
        """The candidate on the catalog the process holds now: a refresh since
        it was kept must not put the session back on an older one.
        """
        key = await _resolve_provider_async(
            context.orchestrator.config, self._credentials
        )
        held = self._shared.cached(key) if key is not None else None
        if held is None or held == candidate.catalog:
            return candidate
        return replace(
            candidate,
            catalog=held,
            selection=self.resolve_selection(context.orchestrator, held),
        )

    def discard_session(self, session_id: str) -> None:
        self._pending_convergence.pop(session_id, None)
        self._terminal_convergence.pop(session_id, None)
        self._auth_requests_seen = {
            key for key in self._auth_requests_seen if key[0] != session_id
        }

    def resolve_selection(
        self,
        orchestrator: ConfigOrchestrator[VibeConfigSchema],
        catalog: ResolvedConnectorCatalog | None,
    ) -> ResolvedConnectorSelection:
        return resolve_connector_selection(
            orchestrator.config,
            catalog,
            implicit_source_enabled=self._implicit_source_enabled,
        )

    async def read_catalog(
        self, orchestrator: ConfigOrchestrator[VibeConfigSchema]
    ) -> ConnectorCatalogReadResult:
        """The catalog the process holds, without reaching the service."""
        key = await _resolve_provider_async(orchestrator.config, self._credentials)
        if key is None:
            return _catalog_read_result(None, "not_loaded", backend=self._backend)
        held = self._shared.cached(key)
        if held is not None:
            return _catalog_read_result(held, "memory", backend=self._backend)
        loaded = await self._shared.held(key)
        disposition: CacheDisposition = "fresh_cache" if loaded else "not_loaded"
        return _catalog_read_result(loaded, disposition, backend=self._backend)

    async def check(self, orchestrator: ConfigOrchestrator[VibeConfigSchema]) -> None:
        """Start a refresh of the account's catalog when it is old; never waits."""
        key = await _resolve_provider_async(orchestrator.config, self._credentials)
        if key is not None:
            self._shared.check(key)

    async def resolve_provider(
        self, orchestrator: ConfigOrchestrator[VibeConfigSchema]
    ) -> _ConnectorProvider | None:
        """Resolve the current account's connector provider key off the event loop."""
        return await _resolve_provider_async(orchestrator.config, self._credentials)

    def cached_catalog(
        self,
        config: VibeConfigSchema,
        *,
        provider_key: _ConnectorProvider | None = None,
    ) -> ResolvedConnectorCatalog | None:
        """Return the in-memory catalog currently held for *config*, without I/O."""
        if not config.enable_connectors:
            return None
        if provider_key is not None:
            return self._shared.cached(provider_key)
        key = _resolve_provider(config, self._credentials)
        return self._shared.cached(key) if key is not None else None

    async def read_cached_catalog(
        self, orchestrator: ConfigOrchestrator[VibeConfigSchema]
    ) -> ResolvedConnectorCatalog | None:
        """The catalog the process holds, however old, without waiting on the
        service; checking it starts a refresh when it is old.
        """
        key = await _resolve_provider_async(orchestrator.config, self._credentials)
        if key is None:
            return None
        catalog = await self._shared.held(key)
        self._shared.check(key)
        return catalog

    async def resolve_catalog(
        self,
        orchestrator: ConfigOrchestrator[VibeConfigSchema],
        *,
        force_refresh: bool = False,
    ) -> ResolvedConnectorCatalog | None:
        """The catalog held, or the first fetch's when there is none.

        ``force_refresh`` fetches now for the whole process, whatever the age
        of the copy held or a recent failure.
        """
        config = orchestrator.config
        key = await _resolve_provider_async(config, self._credentials)
        if key is None:
            if config.enable_connectors and config.get_mistral_provider() is None:
                raise ConnectorCatalogUnavailableError(_NO_MISTRAL_PROVIDER_ERROR)
            if await asyncio.to_thread(_cli_sign_in_expired, config, self._credentials):
                raise ConnectorCatalogUnavailableError(_CLI_SIGN_IN_EXPIRED_ERROR)
            return None
        if force_refresh:
            return await self._shared.refresh(key)
        return await self._shared.first(key)

    async def warm_up(self, orchestrator: ConfigOrchestrator[VibeConfigSchema]) -> None:
        key = await _resolve_provider_async(orchestrator.config, self._credentials)
        if key is not None:
            await self._shared.warm_up(key)

    async def follow(
        self, orchestrator: ConfigOrchestrator[VibeConfigSchema]
    ) -> FollowedCatalog | None:
        """The catalog of the account ``orchestrator`` names, for a session to
        follow; ``None`` without connectors. Run at every turn boundary, so it
        never discovers an OIDC tenant: a fetch does, and stores it.
        """
        key = await asyncio.to_thread(
            _resolve_provider, orchestrator.config, self._credentials
        )
        if key is None or key.fingerprint is None:
            return None
        return self._shared.follow(key)

    async def follows(
        self,
        orchestrator: ConfigOrchestrator[VibeConfigSchema],
        followed: FollowedCatalog | None,
    ) -> bool:
        """Whether ``followed`` is still the account ``orchestrator`` names: a
        login, ``/reload`` or worktree config can move it.
        """
        key = await asyncio.to_thread(
            _resolve_provider, orchestrator.config, self._credentials
        )
        return (followed.key if followed is not None else None) == key


async def _fetch_bootstrap(
    base_url: str,
    credentials: PlatformCredentialProvider,
    builtins: tuple[str, ...] = _DEFAULT_BUILTIN_CONNECTORS,
) -> object:
    url = f"{base_url.rstrip('/')}/v1/connectors/bootstrap"
    client = await asyncio.to_thread(_build_bootstrap_http_client)
    async with client:
        response = await credential_request(
            credentials,
            "GET",
            url,
            client=client,
            params={
                "include_auth_actionable_connectors": "true",
                "builtin_connectors": builtins,
                "supports_mcp": "true",
            },
        )
        response.raise_for_status()
        return await asyncio.to_thread(response.json)


def _build_bootstrap_http_client() -> VibeAsyncHTTPClient:
    return VibeAsyncHTTPClient(
        timeout=CONNECTOR_CATALOG_FETCH_TIMEOUT_S, verify=build_ssl_context()
    )


async def _connector_auth_url(
    provider: _ConnectorProvider, raw_connector_id: str
) -> str | None:
    snapshot = await _provider_snapshot(provider)
    if snapshot is None:
        return None
    http_client = VibeAsyncHTTPClient(
        verify=build_ssl_context(), follow_redirects=snapshot.follows_redirects
    )
    try:
        from mistralai.client import Mistral

        sdk_client = Mistral(
            api_key="", server_url=provider.base_url, async_client=http_client
        )
        async with sdk_client as client:
            result = await client.beta.connectors.get_auth_url_async(
                connector_id_or_name=raw_connector_id,
                http_headers=dict(snapshot.headers),
            )
        return result.auth_url
    except Exception:
        logger.warning(
            "Failed to obtain a connector authorization URL",
            extra={"provider_fingerprint": (provider.fingerprint or "")[:12]},
        )
        return None
    finally:
        await http_client.aclose()


async def _connect_without_credentials(
    provider: _ConnectorProvider, raw_connector_id: str
) -> None:
    # Mirrors the dashboard's connect button: a no-auth connector becomes usable
    # once the user owns a default connection, which carries no secret.
    snapshot = await _provider_snapshot(provider)
    if snapshot is None:
        raise RuntimeError("Mistral sign-in required to connect a connector")
    http_client = VibeAsyncHTTPClient(
        verify=build_ssl_context(), follow_redirects=snapshot.follows_redirects
    )
    try:
        from mistralai.client import Mistral

        sdk_client = Mistral(
            api_key="", server_url=provider.base_url, async_client=http_client
        )
        async with sdk_client as client:
            await client.beta.connectors.update_credentials_async(
                connector_id_or_name=raw_connector_id,
                consumer_scope="user",
                name=_DEFAULT_CONNECTION_NAME,
                is_default=True,
                credentials={"headers": {}},
                http_headers=dict(snapshot.headers),
            )
    finally:
        await http_client.aclose()


def _connect_failure_message(exc: Exception, display_name: str) -> str:
    # Redacted like bootstrap failures: the status explains it, the body stays in logs.
    from mistralai.client.errors import MistralError

    prefix = f"Could not connect {display_name}"
    if isinstance(exc, httpx2.TransportError):
        return f"{prefix}: the Mistral API could not be reached. Try again in a moment."
    if not isinstance(exc, MistralError):
        return f"{prefix}: {type(exc).__name__}."
    match exc.status_code:
        case httpx2.codes.UNAUTHORIZED | httpx2.codes.FORBIDDEN:
            return (
                f"{prefix}: your API key may not create connections "
                f"(HTTP {exc.status_code}). Check your MISTRAL_API_KEY."
            )
        case httpx2.codes.NOT_FOUND:
            return f"{prefix}: the connector no longer exists (HTTP 404)."
        case _:
            return (
                f"{prefix} (HTTP {exc.status_code}). Try again, "
                "or enable it in the Mistral dashboard."
            )


def _catalog_read_result(
    catalog: ResolvedConnectorCatalog | None,
    disposition: CacheDisposition,
    *,
    backend: Literal["legacy", "unified"],
) -> ConnectorCatalogReadResult:
    add_connector_cache_read(disposition=disposition, backend=backend)
    logger.debug(
        "Connector catalog cache read",
        extra={
            "connector_operation": "cache_read",
            "connector_cache_disposition": disposition,
            "harness_backend": backend,
        },
    )
    return ConnectorCatalogReadResult(catalog=catalog, disposition=disposition)


def _project_catalog(result: ConnectorCatalogReadResult) -> ConnectorCatalogView:
    catalog = result.catalog
    return ConnectorCatalogView(
        disposition=result.disposition,
        catalog_revision=catalog.revision if catalog is not None else None,
        connectors=(
            [_project_catalog_entry(connector) for connector in catalog.connectors]
            if catalog is not None
            else []
        ),
    )


def _project_catalog_entry(connector: ResolvedConnector) -> ConnectorCatalogEntryView:
    return ConnectorCatalogEntryView(
        alias=connector.alias,
        display_name=connector.display_name,
        readiness=connector_readiness(connector),
        auth_action=connector.auth_action,
        tools=[
            ConnectorCatalogToolView(name=tool.raw_name, description=tool.description)
            for tool in connector.tools
        ],
        diagnostic="; ".join(connector.diagnostics) or None,
    )


def connector_readiness(
    connector: ResolvedConnector,
) -> Literal["ready", "needs_auth", "needs_setup", "needs_connect", "unavailable"]:
    """What the user must do before the connector's tools load, if anything."""
    if connector.ready:
        return "ready"
    if connector.auth_action == "oauth":
        return "needs_auth"
    if connector.auth_action == "credentials_setup":
        return "needs_setup"
    if connector.auth_action == "no_auth_connect":
        return "needs_connect"
    return "unavailable"


def _project_selections(
    config: VibeConfigSchema, catalog: ResolvedConnectorCatalog | None
) -> list[ConnectorSelectionView]:
    resolved_aliases = (
        {connector.alias for connector in catalog.connectors}
        if catalog is not None
        else set()
    )
    return [
        ConnectorSelectionView(
            alias=selection.name,
            disabled=selection.disabled,
            disabled_tools=selection.disabled_tools,
            state="resolved" if selection.name in resolved_aliases else "pending",
        )
        for selection in config.connectors
    ]


def _project_session(state: SessionConnectorState) -> SessionConnectorStateView:
    return SessionConnectorStateView(
        accepted_catalog_revision=state.accepted_catalog_revision,
        accepted_selection_revision=state.accepted_selection_revision,
        route_revision=state.route_revision,
        sources=[
            SessionConnectorSourceView(
                alias=source.alias,
                display_name=source.display_name,
                status=source.status,
                tools=[
                    SessionConnectorToolView(
                        name=tool.raw_name,
                        description=tool.description,
                        enabled=tool.enabled,
                    )
                    for tool in source.tools
                ],
                error=source.error,
            )
            for source in state.sources
        ],
    )


def _validate_toggle(alias: str, tool_name: str | None) -> None:
    if alias != normalize_connector_alias(alias):
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            "Connector alias must already be normalized",
        )
    if tool_name is not None and (
        not tool_name.strip() or len(tool_name) > _MAX_PUBLIC_NAME_CHARACTERS
    ):
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            "Connector tool name must contain 1 to 256 characters",
        )


def _resolve_provider(
    config: VibeConfigSchema, credentials: PlatformCredentialFactory | None = None
) -> _ConnectorProvider | None:
    if not config.enable_connectors:
        return None
    mistral = mistral_credentials(config, credentials)
    if mistral is None:
        return None
    provider = mistral.provider
    base_url = get_server_url_from_api_base(provider.api_base) or _DEFAULT_BASE_URL
    base_url = base_url.rstrip("/")
    builtins = builtin_connectors(
        enable_document_library_connector=(
            config.experimental_enable_document_library_connector
        ),
        enable_mistral_mcp_connector=config.experimental_enable_mistral_mcp_connector,
    )
    fetch_with = mistral.credentials
    if isinstance(fetch_with, ApiKeyPlatformCredentialProvider):
        # An API key names its account: a followed account is refetched with
        # the key it was followed with, not the one the environment holds now.
        fetch_with = fetch_with.pinned()
    principal = mistral.cached_principal()
    return _ConnectorProvider(
        fingerprint=connector_cache_fingerprint(principal, base_url, builtins),
        base_url=base_url,
        credentials=fetch_with,
        builtins=builtins,
        principal=principal,
    )


_CLI_SIGN_IN_EXPIRED_ERROR: Final = (
    "Your Mistral sign-in has expired. Run `/login` (or `vibe --setup`) "
    "to sign in again."
)

_NO_MISTRAL_PROVIDER_ERROR: Final = (
    "Connectors need a provider with the Mistral backend."
)


def _cli_sign_in_expired(
    config: VibeConfigSchema, credentials: PlatformCredentialFactory | None = None
) -> bool:
    """Whether connectors are off because the CLI's Mistral sign-in is gone,
    as after a rejected refresh, rather than because none was ever needed.
    """
    return config.enable_connectors and is_cli_oidc_sign_in_expired(config, credentials)


async def _resolve_provider_async(
    config: VibeConfigSchema, credentials: PlatformCredentialFactory | None = None
) -> _ConnectorProvider | None:
    """``_resolve_provider``, first resolving the principal like other caches."""
    from vibe.core.telemetry.send import resolve_credential_cache_key

    if config.enable_connectors:
        await resolve_credential_cache_key(config, credentials)
    return await asyncio.to_thread(_resolve_provider, config, credentials)


async def _provider_snapshot(
    provider: _ConnectorProvider,
) -> PlatformCredentialSnapshot | None:
    """The credential for the connector API, or ``None`` without one.

    Its headers go on each SDK call (``http_headers``): the SDK sends its own
    ``Authorization`` from ``api_key`` on every request, over any header the
    HTTP client carries, and an empty ``api_key`` sends an empty bearer.
    """
    snapshot = await resolve_snapshot(provider.credentials, provider.base_url)
    if isinstance(snapshot, PlatformCredentialRequired):
        return None
    return snapshot


async def _manage_connectors_url(
    config: VibeConfigSchema,
    identity_cache: IdentityCache,
    credentials: PlatformCredentialFactory | None = None,
    *,
    account_reads: SharedAccountGateway,
) -> str | None:
    """Build the console "manage connectors" link for the caller's tenant.

    Prefers the authoritative org/workspace IDs from ``account-context`` when
    available (OIDC sessions), falling back to ``/v1/users/me`` identity only
    for API-key credentials, and combines them with ``console_base_url``.
    Returns ``None`` when connectors are disabled, no Mistral provider/key is
    configured, or tenant IDs cannot be resolved, so the UI can hide the link.
    """
    provider = _resolve_provider(config, credentials)
    if provider is None:
        return None
    mistral_provider = config.get_mistral_provider()
    if mistral_provider is None:
        return None
    whoami = await account_reads.resolve_cached(
        base_url=config.console_base_url,
        credentials=provider.credentials,
        timeout=_WHOAMI_TIMEOUT_SECONDS,
        retry_after_s=_WHOAMI_RETRY_SECONDS,
    )
    organization_id, workspace_id = resolve_tenant_ids(whoami)
    if (not organization_id or not workspace_id) and await trusts_identity_tenant(
        provider.credentials,
        base_url=config.console_base_url,
        principal=provider.principal,
    ):
        # Identity lives under the versioned API base (/v1/users/me), not the bare
        # server root that provider.base_url uses for the connectors bootstrap path.
        identity = await identity_cache.resolve(
            base_url=mistral_provider.api_base, credentials=provider.credentials
        )
        organization_id, workspace_id = resolve_tenant_ids(
            whoami,
            fallback_organization_id=(
                identity.organization.id if identity and identity.organization else None
            ),
            fallback_workspace_id=(
                identity.workspace.id if identity and identity.workspace else None
            ),
        )
    if not organization_id or not workspace_id:
        return None
    share_context = json.dumps(
        {"organizationId": organization_id, "workspaceId": workspace_id},
        separators=(",", ":"),
    )
    console_base_url = config.console_base_url.rstrip("/")
    return (
        f"{console_base_url}/build/connectors"
        f"?shareContext={quote(share_context, safe='')}"
    )


async def _private_connectors_hidden(
    config: VibeConfigSchema,
    *,
    account_reads: SharedAccountGateway,
    credentials: PlatformCredentialFactory | None = None,
) -> bool:
    provider = _resolve_provider(config, credentials)
    if provider is None or provider.fingerprint is None:
        return False
    whoami = await account_reads.resolve_cached(
        base_url=config.console_base_url,
        credentials=provider.credentials,
        timeout=_WHOAMI_TIMEOUT_SECONDS,
        retry_after_s=_WHOAMI_RETRY_SECONDS,
    )
    return whoami is not None and whoami.can_access_private_resources is False


def _resolve_catalog(
    payload: object, provider_fingerprint: str
) -> ResolvedConnectorCatalog:
    # Structurally valid, id-sorted connectors. Only a broken envelope is fatal;
    # malformed items and duplicate ids are isolated so healthy siblings survive.
    ordered_connectors = _prepare_bootstrap_connectors(payload)

    aliases: set[str] = set()
    connectors: list[ResolvedConnector] = []
    truncated = False
    for raw_id, alias_source, display_name, raw_connector in ordered_connectors:
        # Reserve the alias for every structurally valid connector in id order so
        # dropping one below (bad tools, over cap) never shifts a sibling's alias.
        # Alias stays derived from name (not display_name) so connector
        # ids/config/tool names stay stable when the backend sends a display_name.
        alias = _unique_alias(normalize_connector_alias(alias_source), aliases)
        # Count only kept connectors against the cap so invalid rows never crowd
        # out a healthy tail; excess healthy connectors are truncated, not the
        # ones that happen to sort first.
        if len(connectors) >= _MAX_CONNECTORS:
            truncated = True
            continue
        is_builtin = _is_builtin_connector(raw_connector, raw_id=raw_id)
        try:
            tools = _resolve_connector_tools(
                raw_connector,
                raw_id=raw_id,
                excluded_tools=(
                    _WEB_SEARCH_CONNECTOR_EXCLUDED_TOOLS
                    if _is_builtin_web_search(
                        raw_connector, raw_id=raw_id, is_builtin=is_builtin
                    )
                    else frozenset()
                ),
            )
        except ConnectorCatalogValidationError as exc:
            logger.warning(
                "Dropping connector that violates the bounded catalog contract",
                extra={
                    "connector_operation": "bootstrap",
                    "connector_outcome": "invalid",
                    "connector_drop_reason": exc.reason or "invalid",
                },
            )
            continue
        connectors.append(
            ResolvedConnector(
                raw_id=raw_id,
                alias=alias,
                display_name=display_name,
                ready=raw_connector.status.is_ready,
                auth_action=_auth_action(raw_connector.auth_action),
                tools=tools,
                diagnostics=_bounded_diagnostics(raw_connector.bootstrap_errors),
                is_builtin=is_builtin,
            )
        )

    if truncated:
        logger.warning(
            "Truncating connector catalog to the bounded maximum",
            extra={
                "connector_operation": "bootstrap",
                "connector_drop_reason": "catalog_truncated",
                "connector_total": len(ordered_connectors),
                "connector_limit": _MAX_CONNECTORS,
            },
        )

    revision_payload = [_connector_revision_payload(item) for item in connectors]
    revision = hashlib.sha256(_canonical_json(revision_payload)).hexdigest()
    return ResolvedConnectorCatalog(
        provider_fingerprint=provider_fingerprint,
        revision=revision,
        connectors=tuple(connectors),
    )


def _prepare_bootstrap_connectors(
    payload: object,
) -> list[tuple[str, str, str, _BootstrapConnector]]:
    """Parse each connector individually and drop the ones we cannot trust.

    Only a structurally broken envelope (not a mapping, or ``connectors`` not a
    list) is fatal. Malformed connector items are dropped, and every copy of a
    duplicated id is dropped since its identity is ambiguous. Returns id-sorted
    ``(raw_id, alias_source, display_name, connector)`` tuples for the
    structurally valid rows.
    """
    if not isinstance(payload, Mapping):
        raise ConnectorCatalogValidationError(
            "Connector bootstrap payload is malformed"
        )
    raw_items = payload.get("connectors")
    if raw_items is None:
        return []
    if not isinstance(raw_items, list):
        raise ConnectorCatalogValidationError(
            "Connector bootstrap payload is malformed"
        )

    parsed: list[_BootstrapConnector] = []
    malformed = 0
    for raw_item in raw_items:
        try:
            parsed.append(_BootstrapConnector.model_validate(raw_item))
        except ValidationError:
            malformed += 1
    if malformed:
        logger.warning(
            "Dropping connectors with a malformed bootstrap payload",
            extra={
                "connector_operation": "bootstrap",
                "connector_drop_reason": "malformed_connector",
                "connector_dropped": malformed,
            },
        )

    id_counts = Counter(raw_id for c in parsed if (raw_id := (c.id or "").strip()))
    duplicate_ids = {raw_id for raw_id, count in id_counts.items() if count > 1}
    if duplicate_ids:
        logger.warning(
            "Dropping connectors that share a duplicate id",
            extra={
                "connector_operation": "bootstrap",
                "connector_drop_reason": "duplicate_connector_id",
                "connector_dropped": len(duplicate_ids),
            },
        )

    prepared: list[tuple[str, str, str, _BootstrapConnector]] = []
    for connector in parsed:
        raw_id = (connector.id or "").strip()
        if not raw_id or raw_id in duplicate_ids:
            continue
        # Alias stays derived from name so ids/config/tool names stay stable even
        # when the backend sends a differing display_name; display_name falls back
        # to name then id when absent on older backends.
        alias_source = (connector.name or raw_id).strip() or raw_id
        display_name = (
            connector.display_name or connector.name or raw_id
        ).strip() or raw_id
        prepared.append((raw_id, alias_source, display_name, connector))
    prepared.sort(key=lambda item: item[0])
    return prepared


def _resolve_connector_tools(
    raw_connector: _BootstrapConnector,
    *,
    raw_id: str,
    excluded_tools: frozenset[str] = frozenset(),
) -> tuple[ResolvedConnectorTool, ...]:
    """Resolve one connector's tools, raising on per-connector contract breaches."""
    # Drop a single unusable tool (malformed wire, oversized schema, missing name)
    # on its own so the connector keeps its remaining tools.
    resolved: list[ResolvedConnectorTool] = []
    drop_counts: Counter[str] = Counter()
    for raw_tool in raw_connector.tools:
        try:
            tool = _BootstrapTool.model_validate(raw_tool)
            if tool.name.strip() in excluded_tools:
                continue
            ui = connector_tool_ui(tool.meta)
            # An MCP App calls its app-only tools itself; the model never sees them.
            if not ui.model_visible:
                continue
            resolved.append(_resolve_tool(tool, ui.resource_uri, raw_id=raw_id))
        except ValidationError:
            drop_counts["malformed_tool"] += 1
        except ConnectorCatalogValidationError as exc:
            drop_counts[exc.reason or "invalid"] += 1
    if drop_counts:
        # One summary per connector instead of one line per tool, so a connector
        # shipping many unusable tools cannot flood the logs.
        logger.warning(
            "Dropping connector tools that violate the bounded contract",
            extra={
                "connector_operation": "bootstrap",
                "connector_drop_reason": "tools_dropped",
                "connector_tool_drop_counts": dict(drop_counts),
            },
        )
    tool_names = [tool.raw_name for tool in resolved]
    if len(tool_names) != len(set(tool_names)):
        raise ConnectorCatalogValidationError(
            f"Connector {raw_id!r} contains duplicate tool names",
            reason="duplicate_tool_names",
        )
    return tuple(sorted(resolved, key=lambda tool: tool.raw_name))


def _resolve_tool(
    tool: _BootstrapTool, ui_resource_uri: str | None, *, raw_id: str
) -> ResolvedConnectorTool:
    name = tool.name.strip()
    if not name:
        raise ConnectorCatalogValidationError(
            f"Connector {raw_id!r} contains a tool without a name",
            reason="unnamed_tool",
        )
    if _json_size(tool.input_schema) > _MAX_INPUT_SCHEMA_BYTES:
        raise ConnectorCatalogValidationError(
            f"Connector tool {name!r} input schema exceeds 64 KiB",
            reason="oversized_tool_schema",
        )
    return ResolvedConnectorTool(
        raw_name=name,
        description=tool.description,
        input_schema=dict(tool.input_schema),
        ui_resource_uri=ui_resource_uri,
    )


def _unique_alias(candidate: str, used: set[str]) -> str:
    alias = candidate
    suffix = 2
    while alias in used:
        suffix_text = f"_{suffix}"
        alias = f"{candidate[: _MAX_PUBLIC_NAME_CHARACTERS - len(suffix_text)]}{suffix_text}"
        suffix += 1
    used.add(alias)
    return alias


def _auth_action(action: _BootstrapAuthAction | None) -> ConnectorAuthAction:
    if action is None:
        return "none"
    if action.type == "oauth":
        return "oauth"
    if action.type == "credentials_setup":
        return "credentials_setup"
    if action.type == "no_auth_connect":
        return "no_auth_connect"
    return "unknown"


def _bounded_diagnostics(value: JsonValue) -> tuple[str, ...]:
    values = value if isinstance(value, list) else [value]
    diagnostics: list[str] = []
    for raw in values:
        if len(diagnostics) == _MAX_DIAGNOSTICS_PER_CONNECTOR:
            break
        if not isinstance(raw, str):
            continue
        text = " ".join(raw.split()).strip()
        if not text:
            continue
        if text == "Connector failed to bootstrap." or re.fullmatch(
            r"Connector bootstrap issue: [a-z][a-z0-9_]{0,63}", text
        ):
            diagnostics.append(text)
            continue
        code, separator, _detail = text.partition(":")
        if separator and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
            diagnostic = f"Connector bootstrap issue: {code}"
        else:
            diagnostic = "Connector failed to bootstrap."
        diagnostics.append(diagnostic[:_MAX_DIAGNOSTIC_CHARACTERS])
    return tuple(diagnostics)


def _cache_entry(
    catalog: ResolvedConnectorCatalog, *, stored_at: int
) -> dict[str, object]:
    return {
        "format": _BOOTSTRAP_CACHE_FORMAT,
        "stored_at": stored_at,
        "payload": {
            "connectors": [
                _connector_cache_payload(item) for item in catalog.connectors
            ]
        },
    }


def _is_builtin_connector(raw_connector: _BootstrapConnector, *, raw_id: str) -> bool:
    """Identify Mistral's builtin connectors without matching normalized aliases.

    ``GET /v1/connectors/bootstrap`` does not currently emit ``is_builtin`` on
    the wire: legacy DB-backed builtins carry a UUID ``id``, exact builtin
    ``name`` (e.g. ``"web_search"`` after ``apply_connectors_swap``), and
    ``template_ref=None``, while custom connectors in ``integrations`` receive
    unique suffixed slugs whenever a global builtin occupies that name (or
    carry non-matching raw wire names such as ``"web search"``). Persisting
    ``is_builtin`` in the v3 cache preserves that distinction across reloads.
    """
    if raw_connector.is_builtin is not None:
        return raw_connector.is_builtin
    if raw_id in _BUILTIN_CONNECTOR_NAMES:
        return True
    if raw_connector.template_ref in _BUILTIN_CONNECTOR_NAMES:
        return True
    raw_name = (raw_connector.name or "").strip()
    return raw_name in _BUILTIN_CONNECTOR_NAMES and raw_connector.template_ref is None


def _is_builtin_web_search(
    raw_connector: _BootstrapConnector, *, raw_id: str, is_builtin: bool
) -> bool:
    if not is_builtin:
        return False
    raw_name = (raw_connector.name or "").strip()
    return _WEB_SEARCH_CONNECTOR_NAME in {
        raw_id,
        raw_connector.template_ref,
        raw_name,
    } or raw_name.startswith(f"{_WEB_SEARCH_CONNECTOR_NAME}_")


def _connector_cache_payload(connector: ResolvedConnector) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": connector.raw_id,
        # Persist the alias in the name slot so the round-trip re-derives the
        # same (already-normalized, idempotent) alias; display_name is stored
        # separately to preserve the backend title across cache hits.
        "name": connector.alias,
        "display_name": connector.display_name,
        "protocol": "mcp",
        "is_builtin": connector.is_builtin,
        "status": {"is_ready": connector.ready},
        "tools": [_tool_cache_payload(tool) for tool in connector.tools],
    }
    if connector.auth_action != "none":
        payload["auth_action"] = {"type": connector.auth_action}
    if connector.diagnostics:
        payload["diagnostics"] = list(connector.diagnostics)
    return payload


def _tool_cache_payload(tool: ResolvedConnectorTool) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": tool.raw_name,
        "description": tool.description,
        "inputSchema": dict(tool.input_schema),
    }
    if tool.ui_resource_uri is not None:
        payload["_meta"] = {"ui": {"resourceUri": tool.ui_resource_uri}}
    return payload


def _entry_stored_at(raw_entry: dict[object, object]) -> int | None:
    cache_format = raw_entry.get("format")
    if cache_format is None:
        stored_at = raw_entry.get("stored_at_timestamp")
    elif cache_format == _BOOTSTRAP_CACHE_FORMAT:
        stored_at = raw_entry.get("stored_at")
    else:
        return None
    return stored_at if isinstance(stored_at, int) else None


def _cache_entry_header(
    raw_entry: object, *, now: int, fresh_at: int | None = None
) -> tuple[dict[object, object], int] | None:
    """The entry's payload and effective ``stored_at``, without resolving
    connectors.

    Bounded and cheap: a size check and two dict lookups, no pydantic
    validation. Used on every write to decide whether a sibling account's
    entry is still worth keeping, and as the first half of `_parse_cache_entry`.
    ``fresh_at`` is a confirmation already checked against this exact entry;
    it replaces the entry's own ``stored_at`` only when it is newer and not in
    the future, so a confirmation from a clock that ran ahead is ignored
    rather than turning the entry into a miss.
    """
    if (
        not isinstance(raw_entry, dict)
        or _json_size(raw_entry) > _MAX_CACHE_ENTRY_BYTES
    ):
        return None
    stored_at = _entry_stored_at(raw_entry)
    if stored_at is None:
        return None
    if fresh_at is not None and stored_at < fresh_at <= now:
        stored_at = fresh_at
    if not _servable(stored_at, now=now):
        return None
    payload = raw_entry.get("payload")
    if not isinstance(payload, dict):
        return None
    return payload, stored_at


def _entry_digest(raw_entry: dict[object, object]) -> str | None:
    """Digest of everything in a cache entry except its ``stored_at``, or
    ``None`` when the entry cannot be canonically encoded. ``None`` must
    never be treated as a digest two entries could share: callers compare it
    through ``_Confirmation.vouches_for``, which never matches on it.
    """
    try:
        encoded = _canonical_json({
            key: value for key, value in raw_entry.items() if key != "stored_at"
        })
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(encoded).hexdigest()


def _confirmed_at(
    confirmation: _Confirmation | None, raw_entry: object, *, now: int | None = None
) -> int | None:
    """``confirmation``'s time if it vouches for exactly ``raw_entry``."""
    if confirmation is None or not confirmation.vouches_for(raw_entry):
        return None
    if now is not None and confirmation.confirmed_at > now:
        return None
    return confirmation.confirmed_at


def _effective_stored_at(
    raw_entry: object, confirmation: _Confirmation | None, *, now: int
) -> int:
    assert isinstance(raw_entry, dict)
    stored_at = _entry_stored_at(raw_entry)
    assert stored_at is not None
    return max(stored_at, _confirmed_at(confirmation, raw_entry, now=now) or 0)


def _sibling_not_expired(
    raw_entry: object, confirmation: _Confirmation | None, *, now: int
) -> bool:
    """Whether a sibling entry is still structurally safe and unexpired.

    Deliberately skips `_resolve_catalog`: a write only needs to know whether
    to keep or drop a sibling account's bytes, not to revalidate every one of
    its connectors and tools. A corrupt-but-unexpired sibling may therefore
    linger on disk a little longer than before; `read` still fully validates
    before ever serving it. The sibling's confirmation is only digested when
    its own ``stored_at`` has expired.
    """
    if _cache_entry_header(raw_entry, now=now) is not None:
        return True
    fresh_at = _confirmed_at(confirmation, raw_entry, now=now)
    return (
        fresh_at is not None
        and _cache_entry_header(raw_entry, now=now, fresh_at=fresh_at) is not None
    )


def _has_prunable_sibling(
    entries: Mapping[str, object],
    fingerprint: str,
    freshness: Mapping[str, _Confirmation],
    *,
    now: int,
) -> bool:
    """Whether a rewrite would drop another account's expired or malformed entry.

    Checks timestamps and shape only, and digests a sibling only when its own
    ``stored_at`` has expired, so an unchanged refresh stays cheap. An
    oversized sibling is left for the next rewrite; `read` never serves it.
    """
    for other_fingerprint, entry in entries.items():
        if other_fingerprint == fingerprint:
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("payload"), dict):
            return True
        stored_at = _entry_stored_at(entry)
        if stored_at is None:
            return True
        if _servable(stored_at, now=now):
            continue
        fresh_at = _confirmed_at(freshness.get(other_fingerprint), entry, now=now)
        if fresh_at is None or not _servable(fresh_at, now=now):
            return True
    return False


def _cache_entry_unchanged(
    existing_entry: object, raw_entry: dict[str, object], *, now: int
) -> bool:
    """Whether ``raw_entry`` (this write's record, `stored_at` aside) is
    already what is stored for this account, so the write may skip
    rewriting the full entry and only confirm it.

    Compares payloads through canonical JSON rather than Python ``==``, so a
    JSON type change that Python treats as equal (``True``/``1``,
    ``0.0``/``0``/``False``, ``1.0``/``1``) still counts as changed and
    rewrites the entry instead of only advancing freshness underneath a
    stale schema. Also requires the stored entry's own ``stored_at`` to be a
    valid integer no later than ``now``: a malformed value, or one a clock
    glitch left in the future, can never be served, so either forces a full
    rewrite that replaces it. A stored ``stored_at`` newer than this write's
    but not in the future is a later confirmation of the same content, and
    is kept.
    """
    if (
        not isinstance(existing_entry, dict)
        or existing_entry.get("format") != raw_entry["format"]
    ):
        return False
    existing_stored_at = existing_entry.get("stored_at")
    if not isinstance(existing_stored_at, int) or existing_stored_at > now:
        return False
    try:
        return _canonical_json(existing_entry.get("payload")) == _canonical_json(
            raw_entry["payload"]
        )
    except (TypeError, ValueError):
        return False


def _parse_cache_entry(
    provider_fingerprint: str,
    raw_entry: object,
    *,
    now: int,
    fresh_at: int | None = None,
) -> _CacheHit | None:
    header = _cache_entry_header(raw_entry, now=now, fresh_at=fresh_at)
    if header is None:
        return None
    payload, stored_at = header

    normalized_payload = _normalize_cache_payload(payload)
    try:
        catalog = _resolve_catalog(normalized_payload, provider_fingerprint)
    except ConnectorCatalogValidationError:
        return None
    return _CacheHit(catalog=catalog, stored_at=stored_at)


def _normalize_cache_payload(payload: dict[object, object]) -> dict[str, object]:
    connectors = payload.get("connectors")
    if not isinstance(connectors, list):
        return {"connectors": connectors}
    normalized: list[object] = []
    for item in connectors:
        if not isinstance(item, dict):
            normalized.append(item)
            continue
        connector = dict(item)
        diagnostics = connector.pop("diagnostics", None)
        source_diagnostics = (
            diagnostics
            if diagnostics is not None
            else connector.get("bootstrap_errors")
        )
        if source_diagnostics is not None:
            connector["bootstrap_errors"] = source_diagnostics
        normalized.append(connector)
    return {"connectors": normalized}


def _connector_revision_payload(connector: ResolvedConnector) -> dict[str, object]:
    return {
        "raw_id": connector.raw_id,
        "alias": connector.alias,
        "display_name": connector.display_name,
        "ready": connector.ready,
        "auth_action": connector.auth_action,
        "tools": [
            {
                "raw_name": tool.raw_name,
                "description": tool.description,
                "input_schema": dict(tool.input_schema),
                # Only when set, so a catalog without apps keeps its revision.
                **(
                    {"ui_resource_uri": tool.ui_resource_uri}
                    if tool.ui_resource_uri is not None
                    else {}
                ),
            }
            for tool in connector.tools
        ],
        "diagnostics": list(connector.diagnostics),
        # Only when True, so a non-builtin catalog keeps its existing revision.
        **({"is_builtin": True} if connector.is_builtin else {}),
    }


def _servable(stored_at: int, *, now: int) -> bool:
    if stored_at > now:
        return False
    return stored_at > now - CONNECTOR_CATALOG_POLICY.max_age_s


def _json_size(value: object) -> int:
    try:
        return len(_canonical_json(value))
    except (TypeError, ValueError):
        return _MAX_CACHE_ENTRY_BYTES + 1


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _redacted_bootstrap_error(exc: Exception) -> str:
    if isinstance(exc, httpx2.HTTPStatusError):
        return f"Failed to load connectors (HTTP {exc.response.status_code})."
    return f"Failed to load connectors: {type(exc).__name__}"


__all__ = [
    "CONNECTOR_CATALOG_FETCH_TIMEOUT_S",
    "ConnectorCatalogCache",
    "ConnectorCatalogError",
    "ConnectorCatalogReadResult",
    "ConnectorCatalogService",
    "ConnectorCatalogUnavailableError",
    "ConnectorCatalogValidationError",
    "FollowedCatalog",
    "SharedConnectorCatalog",
    "connector_cache_fingerprint",
    "connector_source_enabled",
    "connector_tool_config_name",
    "connector_tool_enabled",
    "normalize_connector_alias",
    "resolve_connector_selection",
]
