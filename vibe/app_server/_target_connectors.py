from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping, Set as AbstractSet
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import logging
import re
from typing import TYPE_CHECKING, Any, Literal, cast

import httpx
from mistralai.vibe.harness.app_server.session import (
    ConnectorAllowlistSelection as AgentConnectorAllowlistSelection,
    MistralConnectorConfiguration as AgentMistralConnectorConfiguration,
)
from mistralai.vibe.harness.runtime.capabilities import (
    MistralConnectorConfiguration,
    MistralConnectorDescriptor,
    tool_input_schemas,
)
from mistralai.vibe.harness.runtime.capabilities.models import (
    McpHostSourceConfiguration,
    McpRemoteToolDefinition,
    McpToolCatalog,
)
from mistralai.vibe.harness.runtime.capabilities.plugins.mcp import (
    McpCredentialRejectedError,
    McpSourceUnavailableError,
    McpToolCallRequest,
)
from mistralai.vibe.harness.runtime.capabilities.plugins.mistral_connectors import (
    MistralConnectorHost,
    MistralConnectorHostListing,
    MistralConnectorNotFoundError,
)
from mistralai.vibe.harness.runtime.hosts import mistral_connectors as mc
from mistralai.vibe.harness.runtime.http import env_proxy_transport

from vibe.app_server import _session_backend_port as port, connector_catalog as cc
from vibe.app_server.connector_catalog import connector_tool_config_name
from vibe.core import platform_auth as pauth
from vibe.core.platform_auth import _mistral as mauth
from vibe.utils.http import build_ssl_context

if TYPE_CHECKING:
    from mistralai.client.httpclient import AsyncHttpClient
    from mistralai.vibe.harness.runtime.capabilities.models import (
        McpSourceConfiguration,
        McpToolCallResult,
    )

    from vibe.app_server._http_pool import TargetHttpTransportPool
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionContext

logger = logging.getLogger(__name__)
CONNECTOR_SOURCE_REF_PREFIX = "connector:"
_NON_ID = re.compile(r"[^A-Za-z0-9_$]")
_DROP_META = frozenset({"call_type", "message_id"})
type _Status = Literal[
    "disabled", "connected", "needs_auth", "needs_setup", "needs_connect", "unavailable"
]
_AUTH_MSG = "Connector authorization is required"
_NOT_FOUND_MSG = "Connector gateway route was not found"
_AUTH_STATUS: Mapping[port.ConnectorAuthAction, _Status] = {
    "oauth": "needs_auth",
    "credentials_setup": "needs_setup",
    "no_auth_connect": "needs_connect",
}
_HTTP_ERRORS: Mapping[int, tuple[str, bool, bool]] = {
    401: ("Mistral sign-in was rejected", False, True),
    404: (_NOT_FOUND_MSG, False, False),
    429: ("Connector gateway rate limit reached", False, False),
}
_EXC_ERRORS: tuple[tuple[Any, str | None, bool], ...] = (
    (mc.ConnectorAuthenticationRequiredError, _AUTH_MSG, True),
    (McpCredentialRejectedError, None, True),
    (MistralConnectorNotFoundError, _NOT_FOUND_MSG, False),
    (httpx.TimeoutException, "Connector gateway timed out", False),
    (httpx.TransportError, "Connector gateway transport disconnected", False),
    ((RuntimeError, ValueError), None, False),
)
_cred_slot: ContextVar[list[Any] | None] = ContextVar("_tc_cred", default=None)


@dataclass(frozen=True, slots=True)
class _Tool:
    alias: str
    remote_name: str
    group_name: str
    programmatic_name: str
    display_name: str
    description: str
    input_schema: dict[str, Any]
    enabled: bool


@dataclass(frozen=True, slots=True)
class _Group:
    tools: tuple[_Tool, ...]


@dataclass(frozen=True, slots=True)
class _Source:
    raw_id: str
    alias: str
    display_name: str
    status: _Status
    tools: tuple[_Tool, ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True)
class TargetConnectorRouteSnapshot:
    catalog_revision: str = ""
    selection_revision: str = ""
    route_revision: str = ""
    sources: tuple[_Source, ...] = ()

    @property
    def groups(self) -> tuple[_Group, ...]:
        return tuple(
            _Group(ts)
            for s in self.sources
            if (ts := tuple(t for t in s.tools if t.enabled))
        )


@dataclass(frozen=True, slots=True)
class TargetConnectorAuthSignal:
    raw_connector_id: str
    alias: str
    accepted_catalog_revision: str
    action: port.ConnectorAuthAction
    reason: Literal["needs_auth", "needs_setup", "gateway_rejected"]


class TargetSessionConnectors(MistralConnectorHost):
    def __init__(
        self,
        context: UnifiedSessionContext,
        session_id: str,
        metadata: Callable[[], Mapping[str, str]],
        *,
        http_transport_pool: TargetHttpTransportPool | None = None,
    ) -> None:
        info = context.mcp_client_info
        name = info.name if info and isinstance(info.name, str) else "mistral-vibe"
        http = _ConnectorHttpClient(http_transport_pool, context, metadata, session_id)
        self._client = mc.MistralConnectorsClient(
            cast("AsyncHttpClient", http),
            server_url=context.connector_base_url,
            api_key=None,
            timeout_s=300.0,
            client_name=name,
        )
        self._session_id = session_id
        self.on_auth_required: Callable[[TargetConnectorAuthSignal], None] | None = None
        self.on_quarantine: Callable[[], None] | None = None
        self._catalog = context.connector_catalog or port.ResolvedConnectorCatalog(
            "", "", ()
        )
        self._selection = (
            context.connector_selection
            or port.ResolvedConnectorSelection("", False, False, (), (), ())
        )
        self._snapshot = TargetConnectorRouteSnapshot()
        self._overrides: dict[str, _Status] = {}
        self._suspended: set[tuple[str, str]] = set()
        self._provided_names = context.provided_names
        self._lock = asyncio.Lock()
        self._configured = self._closed = False
        self._generation = 0
        self._hold: tuple[asyncio.Event, float] | None = None

    @staticmethod
    def is_connector_source(source: McpSourceConfiguration) -> bool:
        return isinstance(
            source, McpHostSourceConfiguration
        ) and source.source_ref.startswith(CONNECTOR_SOURCE_REF_PREFIX)

    def agent_configuration(self) -> AgentMistralConnectorConfiguration | None:
        aliases = sorted(s.alias for s in self._snapshot.sources if _mountable(s))
        if not aliases:
            return None
        return AgentMistralConnectorConfiguration(
            selection=AgentConnectorAllowlistSelection(connector_ids=aliases),
            authentication="existing_only",
        )

    async def read(self) -> TargetConnectorRouteSnapshot:
        await self._ensure_configured()
        return self._snapshot

    async def reconfigure(
        self,
        catalog: port.ResolvedConnectorCatalog,
        selection: port.ResolvedConnectorSelection,
        *,
        push_to_core: bool = True,
    ) -> TargetConnectorRouteSnapshot:
        async with self._lock:
            if self._closed:
                raise RuntimeError("Connector runtime is closed")
            keep = () if push_to_core else {c.alias for c in catalog.connectors}
            self._catalog, self._selection = catalog, selection
            self._overrides = {
                a: st
                for a, st in self._overrides.items()
                if st == "needs_auth" and a in keep
            }
            self._suspended.clear()
            self._generation += 1
            return self._apply_snapshot(warn_dropped=True)

    async def suspend(
        self, *, alias: str, tool_name: str | None
    ) -> TargetConnectorRouteSnapshot:
        await self._ensure_configured()
        async with self._lock:
            if self._closed:
                raise RuntimeError("Connector runtime is closed")
            if (conn := self._catalog_connector(alias)) is None:
                raise ValueError("Connector is not in the accepted catalog")
            if tool_name is None:
                self._overrides[alias] = "disabled"
            elif any(t.raw_name == tool_name for t in conn.tools):
                self._suspended.add((alias, tool_name))
            else:
                raise ValueError("Connector tool is not in the accepted catalog")
            return self._apply_snapshot()

    @asynccontextmanager
    async def hold_calls(self, *, timeout_s: float) -> AsyncIterator[None]:
        loading = asyncio.Event()
        self._hold = (loading, timeout_s)
        try:
            yield
        finally:
            if self._hold is not None and self._hold[0] is loading:
                self._hold = None
            loading.set()

    async def list_connectors(
        self,
        configuration: MistralConnectorConfiguration,
        *,
        without_tool_catalogs: AbstractSet[str] = frozenset(),
    ) -> MistralConnectorHostListing:
        del configuration
        await self._ensure_configured()
        return [
            d
            for s in self._snapshot.sources
            if (
                d := _descriptor(
                    s, include_catalog=s.alias not in without_tool_catalogs
                )
            )
            is not None
        ]

    async def apply_connected_connectors(
        self, connector_ids: list[str]
    ) -> Mapping[str, Mapping[str, str]] | None:
        del connector_ids
        return None

    async def list_tools(self, source: McpSourceConfiguration) -> McpToolCatalog:
        alias = _connector_alias(source)
        await self._ensure_configured()
        state = self._source(alias)
        if state is None or state.status != "connected":
            raise McpSourceUnavailableError(f"Connector {alias!r} is not available")
        enabled = [t for t in state.tools if t.enabled]
        if not enabled:
            return McpToolCatalog()
        return McpToolCatalog(
            tools=[_listed(t) for t in enabled],
            instructions=f"Tools provided by connector {state.display_name}.",
        )

    async def call_tool(self, request: McpToolCallRequest) -> McpToolCallResult:
        alias = _connector_alias(request.source)
        if (hold := self._hold) is not None:
            with suppress(TimeoutError):
                await asyncio.wait_for(hold[0].wait(), timeout=hold[1])
        await self._ensure_configured()
        async with self._lock:
            if self._closed:
                raise McpSourceUnavailableError("Connector runtime is closed")
            if (state := self._source(alias)) is None:
                raise McpSourceUnavailableError(
                    f"Connector {alias!r} is not configured"
                )
            rname = request.remote_tool_name
            tool = next(
                (t for t in state.tools if t.enabled and t.programmatic_name == rname),
                None,
            )
            if tool is None:
                raise McpSourceUnavailableError(
                    f"Connector {alias!r} has no tool {rname!r}"
                )
            gen = self._generation
        sent: list[Any] = []
        tok = _cred_slot.set(sent)
        sid_meta: dict[str, Any] = {"ai.mistral/session_id": self._session_id}
        try:
            return await self._client.call_tool(
                state.raw_id,
                tool.remote_name,
                dict(request.arguments),
                credentials_name=None,
                meta=sid_meta if alias == "mistral_mcp" else None,
            )
        except Exception as exc:
            msg, quar, rej = _classify_error(exc)
            if quar:
                await self._quarantine(alias, gen)
            elif rej and sent:
                prov, target, ident = sent[-1]
                with suppress(Exception):
                    await prov.reject(
                        target, observed=ident, reason="http_unauthorized"
                    )
            raise McpSourceUnavailableError(msg) from exc
        finally:
            _cred_slot.reset(tok)

    async def aclose(self) -> None:
        async with self._lock:
            self._closed = True

    async def _quarantine(self, alias: str, gen: int) -> None:
        async with self._lock:
            state, conn = self._source(alias), self._catalog_connector(alias)
            if self._closed or self._generation != gen or conn is None:
                return
            if state is None or state.status != "connected":
                return
            self._overrides[alias] = "needs_auth"
            self._apply_snapshot()
            sig = TargetConnectorAuthSignal(
                conn.raw_id,
                conn.alias,
                self._catalog.revision,
                conn.auth_action,
                "gateway_rejected",
            )
        if self.on_quarantine:
            self.on_quarantine()
        if self.on_auth_required:
            self.on_auth_required(sig)

    def _source(self, alias: str) -> _Source | None:
        return next((s for s in self._snapshot.sources if s.alias == alias), None)

    def _catalog_connector(self, alias: str) -> port.ResolvedConnector | None:
        return next((c for c in self._catalog.connectors if c.alias == alias), None)

    async def _ensure_configured(self) -> None:
        async with self._lock:
            if not self._configured:
                self._apply_snapshot(warn_dropped=True)

    def _build_tools(
        self, c: port.ResolvedConnector, grp: str, status: _Status, warn: bool
    ) -> tuple[_Tool, ...]:
        raw_names = sorted({t.raw_name for t in c.tools})
        names = _unique_names([(r, _ident(r)) for r in raw_names], exact=True)
        out: list[_Tool] = []
        for t in sorted(c.tools, key=lambda x: x.raw_name):
            r, schema = t.raw_name, dict(t.input_schema)
            bad = tool_input_schemas.type_is_not_object(schema)
            if bad and warn:
                logger.warning(
                    'Connector %r, tool %r: input schema type is not "object"; tool unavailable',
                    c.alias,
                    r,
                )
            ok = (
                status == "connected"
                and not bad
                and (c.alias, r) not in self._suspended
                and cc.connector_tool_enabled(
                    self._selection,
                    alias=c.alias,
                    raw_tool_name=r,
                    is_builtin=c.is_builtin,
                )
            )
            cfg = _ident(connector_tool_config_name(c.alias, r))
            out.append(
                _Tool(
                    c.alias,
                    r,
                    grp,
                    names[r],
                    cfg,
                    t.description or f"Connector tool {r}.",
                    schema,
                    ok,
                )
            )
        return tuple(out)

    def _apply_snapshot(
        self, *, warn_dropped: bool = False
    ) -> TargetConnectorRouteSnapshot:
        cat, sel = self._catalog, self._selection
        conns = sorted(cat.connectors, key=lambda c: (c.alias, c.raw_id))
        groups = _unique_names(
            [(c.raw_id, f"connector_{_ident(c.alias, digit=True)}") for c in conns],
            prefix=b"connector\0",
        )
        sources, rev_rows = [], []
        for c in conns:
            st: _Status = (
                "disabled"
                if not cc.connector_source_enabled(sel, c.alias)
                else self._overrides.get(c.alias)
                or (
                    "connected"
                    if c.ready
                    else _AUTH_STATUS.get(c.auth_action, "unavailable")
                )
            )
            tools = self._build_tools(c, groups[c.raw_id], st, warn_dropped)
            sources.append(
                _Source(
                    c.raw_id,
                    c.alias,
                    c.display_name,
                    st,
                    tools,
                    "; ".join(c.diagnostics) or None,
                )
            )
            rev_rows.append((
                c.raw_id,
                c.alias,
                st,
                [
                    (d.group_name, d.programmatic_name, d.remote_name, d.input_schema)
                    for d in tools
                    if d.enabled
                ],
            ))
        rev = hashlib.sha256(
            json.dumps(
                [cat.revision, rev_rows], sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        snap = TargetConnectorRouteSnapshot(
            cat.revision, sel.selection_revision, rev, tuple(sources)
        )
        self._snapshot, self._configured = snap, True
        self._register_names(snap)
        return snap

    def _register_names(self, snapshot: TargetConnectorRouteSnapshot) -> None:
        self._provided_names.register(
            "connector",
            {
                f"{t.group_name}.{t.programmatic_name}": connector_tool_config_name(
                    t.alias, t.remote_name
                )
                for g in snapshot.groups
                for t in g.tools
            },
        )


@dataclass(slots=True)
class _ConnectorHttpClient:
    pool: TargetHttpTransportPool | None
    context: UnifiedSessionContext
    metadata: Callable[[], Mapping[str, str]]
    session_id: str
    _meta_err: bool = False

    def build_request(
        self, method: str, url: Any, *, timeout: Any = None, **kw: Any
    ) -> httpx.Request:
        if not isinstance(timeout, httpx.Timeout):
            read = float(timeout) if isinstance(timeout, int | float) else 300.0
            timeout = httpx.Timeout(30.0, read=read, pool=10.0)
        return httpx.Request(
            method, url, extensions={"timeout": timeout.as_dict()}, **kw
        )

    async def send(
        self, request: httpx.Request, *, stream: bool = False, **_: Any
    ) -> httpx.Response:
        if stream:
            raise ValueError("Streaming connector responses are not supported")
        url, ctx = str(request.url), self.context
        try:
            mp = ctx.config_orchestrator.config.get_mistral_provider()
            fac = ctx.platform_credentials or mauth.default_platform_credentials
            prov = fac(mp.api_key_env_var if mp else "MISTRAL_API_KEY")
            snap = await mauth.resolve_snapshot(prov, url)
        except Exception as exc:
            raise McpSourceUnavailableError(
                "Failed to resolve Mistral credentials"
            ) from exc
        if isinstance(snap, pauth.PlatformCredentialRequired):
            if snap.reason == "transient":
                raise McpSourceUnavailableError(
                    "The Mistral sign-in is briefly unavailable"
                )
            raise mc.ConnectorAuthenticationRequiredError
        tgt, slot = mauth.platform_target(url), _cred_slot.get()
        if tgt and slot is not None:
            slot[:] = [(prov, tgt, snap.identity)]
        if ctx.mcp_user_agent:
            request.headers["User-Agent"] = ctx.mcp_user_agent
        try:
            meta = {k: v for k, v in self.metadata().items() if k not in _DROP_META}
            if meta:
                request.headers["x-metadata"] = json.dumps(meta, separators=(",", ":"))
        except Exception as exc:
            log = logger.debug if self._meta_err else logger.warning
            log(
                "Connector call metadata unavailable for session %s: %s",
                self.session_id,
                type(exc).__name__,
            )
            self._meta_err = True
        request.headers.update(snap.headers)
        cm = (
            self.pool.borrow_client(pool_class="mcp", follow_redirects=False)
            if self.pool
            else httpx.AsyncClient(
                transport=env_proxy_transport(httpx, verify=build_ssl_context()),
                follow_redirects=False,
                trust_env=False,
            )
        )
        async with cm as client:
            return await client.send(request, stream=False, follow_redirects=False)

    async def aclose(self) -> None:
        return None


def _classify_error(exc: Exception) -> tuple[str, bool, bool]:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return _HTTP_ERRORS.get(
            code, (f"Connector gateway returned HTTP {code}", False, False)
        )
    for exc_type, msg, quar in _EXC_ERRORS:
        if isinstance(exc, exc_type):
            return (str(exc) if msg is None else msg, quar, False)
    raise exc


def _unique_names(
    pairs: list[tuple[str, str]], *, prefix: bytes = b"", exact: bool = False
) -> dict[str, str]:
    counts, result, used = Counter(c for _, c in pairs), {}, set()
    for key, cand in pairs:
        if (exact and key == cand) or (counts[cand] == 1 and cand not in used):
            name = cand
        else:
            d = hashlib.sha256(prefix + key.encode()).hexdigest()
            name = next(
                n for i in range(8, len(d) + 1) if (n := f"{cand}_{d[:i]}") not in used
            )
        result[key] = name
        used.add(name)
    return result


def _ident(value: str, *, digit: bool = False) -> str:
    norm = _NON_ID.sub("_", value) or "_"
    return norm if digit or not norm[0].isdigit() else f"_{norm}"


def _connector_alias(source: McpSourceConfiguration) -> str:
    if not isinstance(source, McpHostSourceConfiguration):
        raise ValueError(
            f"Vibe serves host connector sources only, not {source.transport!r}"
        )
    if not source.source_ref.startswith(CONNECTOR_SOURCE_REF_PREFIX):
        raise ValueError(f"Not a connector source ref: {source.source_ref!r}")
    return source.source_ref.removeprefix(CONNECTOR_SOURCE_REF_PREFIX)


def _mountable(source: _Source) -> bool:
    return source.status == "connected" and any(t.enabled for t in source.tools)


def _descriptor(
    source: _Source, *, include_catalog: bool
) -> MistralConnectorDescriptor | None:
    if not _mountable(source):
        return None
    enabled = [t for t in source.tools if t.enabled]
    ref = f"{CONNECTOR_SOURCE_REF_PREFIX}{source.alias}"
    return MistralConnectorDescriptor(
        id=source.alias,
        name=source.display_name,
        status="authenticated",
        mcp_source=McpHostSourceConfiguration(
            id=ref,
            name=source.display_name,
            namespace=enabled[0].group_name,
            source_ref=ref,
        ),
        tool_catalog=(
            McpToolCatalog(
                tools=[_listed(t) for t in enabled],
                instructions=f"Tools provided by connector {source.display_name}.",
            )
            if include_catalog
            else None
        ),
    )


def _listed(tool: _Tool) -> McpRemoteToolDefinition:
    return McpRemoteToolDefinition.model_validate({
        "name": tool.programmatic_name,
        "description": tool.description,
        "inputSchema": tool.input_schema,
    })


__all__ = [
    "CONNECTOR_SOURCE_REF_PREFIX",
    "TargetConnectorAuthSignal",
    "TargetConnectorRouteSnapshot",
    "TargetSessionConnectors",
]
