from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import Mock

import httpx
from mistralai.vibe.harness.runtime.capabilities import (
    MistralConnectorConfiguration as ConnectorCfg,
    models as cm,
)
from mistralai.vibe.harness.runtime.capabilities.plugins.mcp import (
    McpSourceUnavailableError as UnavailableErr,
    McpToolCallRequest,
)
import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from tests.stubs.fake_platform_credentials import FakePlatformCredentials
from vibe.app_server import _session_backend_port as port
from vibe.app_server._target_connectors import (
    CONNECTOR_SOURCE_REF_PREFIX as PREFIX,
    TargetConnectorAuthSignal,
    TargetSessionConnectors,
)
from vibe.app_server._target_session_store import _SessionConnectorHost
from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionContext
from vibe.app_server._unified_permissions import ProvidedToolNames
from vibe.core.platform_auth import PlatformCredentialRequired

pytestmark = pytest.mark.asyncio
_OBJ: dict[str, Any] = {"type": "object", "properties": {}}
_OK = {
    "jsonrpc": "2.0",
    "id": 1,
    "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
}
_ERR = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "boom"}}


class _Creds(FakePlatformCredentials):
    def __init__(self, *, error: Exception | None = None, **kw: Any) -> None:
        super().__init__(**kw)
        self._error = error
        self.rejections: list[str] = []

    async def resolve(self, target: Any) -> Any:
        if self._error is not None:
            raise self._error
        return await super().resolve(target)

    async def reject(self, target: Any, *, reason: str = "", **_: Any) -> Any:
        self.rejections.append(reason)
        return await super().reject(target)


class _Pool:
    is_closed = False

    def __init__(self, h: Callable[[httpx.Request], Any]) -> None:
        self._h, self.borrows = h, []

    async def aclose(self) -> None:
        self.is_closed = True

    @asynccontextmanager
    async def borrow_client(
        self, *, pool_class: Any = "mcp", follow_redirects: bool = False
    ) -> AsyncIterator[httpx.AsyncClient]:
        self.borrows.append((pool_class, follow_redirects))
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(self._h), follow_redirects=follow_redirects
        ) as c:
            yield c


def _tool(spec: Any) -> port.ResolvedConnectorTool:
    n, sc = (spec, _OBJ) if isinstance(spec, str) else spec
    return port.ResolvedConnectorTool(n, n, sc)


def _conn(
    alias: str = "linear",
    *,
    ready: bool = True,
    auth: Any = "oauth",
    tools: Any = ("search",),
) -> Any:
    return port.ResolvedConnector(
        f"raw-{alias}",
        alias,
        alias.title(),
        ready,
        auth,
        tuple(_tool(t) for t in tools),
    )


def _cat(*cs: Any, rev: str = "rev-1") -> port.ResolvedConnectorCatalog:
    return port.ResolvedConnectorCatalog("fp-1", rev, cs)


def _sel(*s: Any) -> port.ResolvedConnectorSelection:
    return port.ResolvedConnectorSelection("sel-1", True, True, s, (), ())


def _resp(
    status: int = 200, proxy: str | None = None, body: Any = None, *, sse: bool = False
) -> Any:
    h = {"Proxy-Status": f'mistral; details="{proxy}"'} if proxy else {}
    if sse:
        txt = f"event: message\ndata: {json.dumps(body)}\n\n"
        return lambda _: httpx.Response(
            status, headers={**h, "content-type": "text/event-stream"}, text=txt
        )
    return lambda _: httpx.Response(
        status, headers=h, **({} if body is None else {"json": body})
    )


def _raise(exc: Exception) -> Any:
    def _h(_: httpx.Request) -> httpx.Response:
        raise exc

    return _h


_UNAUTH = _resp(401, "connector_connection_unavailable")


def _build(*conns: Any, **kw: Any) -> tuple[TargetSessionConnectors, _Pool, _Creds]:
    creds, pool = (
        kw.get("creds") or _Creds(),
        _Pool(kw.get("handler") or _resp(body=_OK)),
    )
    ctx = Mock(
        spec=UnifiedSessionContext,
        connector_base_url=kw.get("base_url", "https://api.mistral.ai"),
        mcp_user_agent="test-vibe/1.0",
        mcp_client_info=SimpleNamespace(name="mistral-vibe-test"),
        connector_catalog=kw.get("catalog") or _cat(*(conns or (_conn(),))),
        connector_selection=kw.get("selection") or _sel(),
        provided_names=kw.get("names") or ProvidedToolNames(),
        platform_credentials=creds,
        config_orchestrator=FakeConfigOrchestrator(build_test_vibe_config()),
    )
    meta = kw.get("metadata") or (lambda: {})
    return (
        TargetSessionConnectors(
            ctx,
            "session-1",
            meta,
            http_transport_pool=None if kw.get("no_pool") else pool,
        ),
        pool,
        creds,
    )


def _req(alias: str, tool: str = "search", args: Any = None) -> McpToolCallRequest:
    src = cm.McpHostSourceConfiguration(
        id=f"{PREFIX}{alias}",
        name=alias,
        namespace=f"connector_{alias}",
        source_ref=f"{PREFIX}{alias}",
    )
    return McpToolCallRequest(
        action_id="a1",
        turn_id="t1",
        call_id="c1",
        source=src,
        remote_tool_name=tool,
        arguments=args or {},
    )


async def test_errors_closed_names_and_schema_filtering() -> None:
    names = ProvidedToolNames()
    c, _, _ = _build(
        _conn("linear", tools=("search-issues", ("bad", {"type": "array"}))),
        names=names,
    )
    tools = [t.remote_name for g in (await c.read()).groups for t in g.tools]
    assert tools == ["search-issues"]
    assert (
        names.resolve("connector_linear.search_issues")
        == "connector_linear_search-issues"
    )
    for alias, tool, match in (
        ("linear", "missing", "has no tool"),
        ("unknown", "search", "not configured"),
    ):
        with pytest.raises(UnavailableErr, match=match):
            await c.call_tool(_req(alias, tool))
    bad = cm.McpHttpSourceConfiguration(
        id="x", name="x", namespace="connector_x", url="https://e.test"
    )
    with pytest.raises(ValueError, match="host connector sources only"):
        await c.list_tools(bad)
    assert (
        await _SessionConnectorHost({}, "closed").list_connectors(ConnectorCfg()) == []
    )
    await c.aclose()
    with pytest.raises(UnavailableErr, match="closed"):
        await c.call_tool(_req("linear"))


async def test_configuration_listing_and_suspend() -> None:
    unready = [
        _conn(a, ready=False, auth=k)
        for a, k in (
            ("linear", "oauth"),
            ("down", "none"),
            ("setup", "credentials_setup"),
            ("connect", "no_auth_connect"),
        )
    ]
    sel = _sel(
        port.ResolvedConnectorSetting("muted", False, frozenset({"search"})),
        port.ResolvedConnectorSetting("disabled", True, frozenset()),
    )
    c, _, _ = _build(
        _conn("github", tools=("search", "create")),
        *unready,
        _conn("empty", tools=()),
        _conn("muted"),
        _conn("disabled"),
        selection=sel,
    )
    await c.read()
    agent = c.agent_configuration()
    assert agent and agent.authentication == "existing_only"
    assert agent.selection.model_dump(by_alias=False)["connector_ids"] == ["github"]
    listed = await c.list_connectors(ConnectorCfg())
    assert isinstance(listed, list) and [d.id for d in listed] == ["github"]
    src, cat = listed[0].mcp_source, listed[0].tool_catalog
    assert isinstance(src, cm.McpHostSourceConfiguration) and cat is not None
    assert (src.source_ref, src.namespace) == ("connector:github", "connector_github")
    assert [t.name for t in cat.tools] == ["create", "search"]
    no_cat = await c.list_connectors(
        ConnectorCfg(), without_tool_catalogs=frozenset({"github"})
    )
    assert isinstance(no_cat, list) and no_cat[0].tool_catalog is None
    await c.suspend(alias="github", tool_name="create")
    after = await c.list_connectors(ConnectorCfg())
    assert isinstance(after, list) and after[0].tool_catalog is not None
    assert [t.name for t in after[0].tool_catalog.tools] == ["search"]
    await c.suspend(alias="github", tool_name=None)
    assert (
        c.agent_configuration() is None
        and await c.list_connectors(ConnectorCfg()) == []
    )
    await c.aclose()


_META = {"call_source": "vibe_code", "message_id": "m1", "call_type": "turn"}


@pytest.mark.parametrize(
    ("alias", "meta_in", "exp_hdr", "exp_meta", "sse"),
    [
        ("linear", _META, {"call_source": "vibe_code"}, None, False),
        ("mistral_mcp", {}, None, {"ai.mistral/session_id": "session-1"}, True),
        ("linear", RuntimeError("boom"), None, None, False),
    ],
)
async def test_call_tool_headers_metadata_and_session_meta(
    alias: str, meta_in: Any, exp_hdr: Any, exp_meta: Any, sse: bool
) -> None:
    def _meta() -> Mapping[str, str]:
        if isinstance(meta_in, Exception):
            raise meta_in
        return meta_in

    sent: list[httpx.Request] = []
    ok = _resp(body=_OK, sse=sse)
    c, pool, _ = _build(
        _conn(alias), handler=lambda r: (sent.append(r), ok(r))[1], metadata=_meta
    )
    res = await c.call_tool(_req(alias, args={"q": "hi"}))
    await c.aclose()
    assert isinstance(res, cm.McpToolCallSucceeded) and pool.borrows == [("mcp", False)]
    [req] = sent
    assert (
        str(req.url) == f"https://api.mistral.ai/v1/connectors-gateway/raw-{alias}/mcp"
    )
    assert req.headers["authorization"] == "Bearer fake-id-token:oidc:v1:user-a"
    assert req.headers["user-agent"] == "test-vibe/1.0"
    assert (
        json.loads(req.headers["x-metadata"]) if "x-metadata" in req.headers else None
    ) == exp_hdr
    body = json.loads(req.content)
    exp = {
        "name": "search",
        "arguments": {"q": "hi"},
        **({"_meta": exp_meta} if exp_meta else {}),
    }
    assert body["method"] == "tools/call" and body["params"] == exp


@pytest.mark.parametrize(
    ("handler", "unavail", "match", "quar", "rej"),
    [
        (_UNAUTH, None, "authorization", True, False),
        (_resp(401), None, "Mistral sign-in", False, True),
        (_resp(403, "connector_permission_denied"), None, "may not use", True, False),
        (_resp(403), None, "HTTP 403", False, False),
        (None, "transient", "briefly unavailable", False, False),
        (None, "credential_unavailable", "authorization", True, False),
        (
            None,
            RuntimeError("boom"),
            "Failed to resolve Mistral credentials",
            False,
            False,
        ),
        (_resp(404, "connector_not_found"), None, "not found", False, False),
        (_resp(body=_ERR), None, "boom", False, False),
        (_raise(httpx.ReadTimeout("x")), None, "timed out", False, False),
        (_raise(httpx.ConnectError("x")), None, "disconnected", False, False),
    ],
)
async def test_call_tool_error_quarantine_and_credential_rejection(
    handler: Any,
    unavail: Literal["transient", "credential_unavailable"] | Exception | None,
    match: str,
    quar: bool,
    rej: bool,
) -> None:
    creds_in = (
        _Creds(error=unavail)
        if isinstance(unavail, Exception)
        else _Creds(
            unavailable=PlatformCredentialRequired(reason=unavail) if unavail else None
        )
    )
    sent: list[httpx.Request] = []

    def _track(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        assert handler is not None
        return handler(request)

    c, _, creds = _build(handler=_track, creds=creds_in)
    sigs: list[TargetConnectorAuthSignal] = []
    quars: list[bool] = []
    c.on_auth_required, c.on_quarantine = sigs.append, lambda: quars.append(True)
    with pytest.raises(UnavailableErr, match=match):
        await c.call_tool(_req("linear"))
    assert len(sent) == (0 if handler is None else 1)
    assert (await c.read()).sources[0].status == ("needs_auth" if quar else "connected")
    assert (
        quars == ([True] if quar else []) and (c.agent_configuration() is None) is quar
    )
    assert [(s.alias, s.raw_connector_id, s.reason) for s in sigs] == (
        [("linear", "raw-linear", "gateway_rejected")] if quar else []
    )
    assert creds.rejections == (["http_unauthorized"] if rej else [])
    await c.aclose()


async def test_call_tool_rate_limit_resolves_credentials_per_attempt() -> None:
    sent: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if len(sent) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json=_OK)

    creds = _Creds(principal="rev1", switch_to="rev2")
    c, _, _ = _build(handler=_handler, creds=creds)
    res = await c.call_tool(_req("linear"))
    await c.aclose()
    assert isinstance(res, cm.McpToolCallSucceeded)
    assert creds.resolved == 2
    assert [r.headers["authorization"] for r in sent] == [
        "Bearer fake-id-token:rev1",
        "Bearer fake-id-token:rev2",
    ]


async def test_call_tool_without_pool_uses_env_proxy_and_no_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _serve(hits: list[str]) -> tuple[asyncio.Server, int]:
        body = json.dumps(_OK).encode()
        reply = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            b"Connection: close\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )

        async def _handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            line = await reader.readline()
            hits.append(line.decode("latin1").strip())
            length = 0
            while (hdr := await reader.readline()) not in (b"", b"\r\n", b"\n"):
                name, _, value = hdr.decode("latin1").partition(":")
                if name.strip().lower() == "content-length":
                    length = int(value.strip())
            if length:
                await reader.readexactly(length)
            writer.write(reply)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        srv = await asyncio.start_server(_handle, "127.0.0.1", 0)
        return srv, int(srv.sockets[0].getsockname()[1])

    proxy_hits: list[str] = []
    origin_hits: list[str] = []
    proxy_srv, proxy_port = await _serve(proxy_hits)
    origin_srv, origin_port = await _serve(origin_hits)
    for var in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_port}")
    c, _, _ = _build(base_url=f"http://127.0.0.1:{origin_port}", no_pool=True)
    try:
        res1 = await c.call_tool(_req("linear"))
        assert isinstance(res1, cm.McpToolCallSucceeded)
        assert len(proxy_hits) == 1 and origin_hits == []
        assert proxy_hits[0].startswith(
            f"POST http://127.0.0.1:{origin_port}/v1/connectors-gateway/raw-linear/mcp "
        )
        monkeypatch.setenv("NO_PROXY", "127.0.0.0/8")
        res2 = await c.call_tool(_req("linear"))
        assert isinstance(res2, cm.McpToolCallSucceeded)
        assert len(proxy_hits) == 1 and len(origin_hits) == 1
        assert origin_hits[0].startswith("POST /v1/connectors-gateway/raw-linear/mcp ")
    finally:
        await c.aclose()
        proxy_srv.close()
        origin_srv.close()
        await proxy_srv.wait_closed()
        await origin_srv.wait_closed()


async def test_reconfigure_override_retention_and_hold_calls() -> None:
    c, _, _ = _build(handler=_UNAUTH)
    with pytest.raises(UnavailableErr):
        await c.call_tool(_req("linear"))
    s1 = await c.reconfigure(_cat(_conn(), rev="rev-2"), _sel(), push_to_core=False)
    s2 = await c.reconfigure(_cat(_conn(), rev="rev-3"), _sel(), push_to_core=True)
    assert (s1.sources[0].status, s2.sources[0].status) == ("needs_auth", "connected")
    await c.aclose()
    empty, _, _ = _build(catalog=_cat(rev="rev-0"))
    async with empty.hold_calls(timeout_s=2.0):
        task = asyncio.create_task(empty.call_tool(_req("linear")))
        await asyncio.sleep(0)
        assert not task.done()
        await empty.reconfigure(_cat(_conn(), rev="rev-1"), _sel())
    assert isinstance(await task, cm.McpToolCallSucceeded)
    await empty.aclose()


async def test_concurrent_quarantine_and_stale_reconfigure() -> None:
    ready, started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    phase, count = "concurrent", 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        if phase == "concurrent":
            count += 1
            if count == 3:
                ready.set()
            await ready.wait()
        else:
            started.set()
            await release.wait()
        return _UNAUTH(request)

    two = (_conn("github"), _conn("linear"))
    c, _, _ = _build(*two, handler=handler)
    sigs: list[TargetConnectorAuthSignal] = []
    quars: list[bool] = []
    c.on_auth_required, c.on_quarantine = sigs.append, lambda: quars.append(True)
    res = await asyncio.gather(
        *(c.call_tool(_req(a)) for a in ("github", "linear", "linear")),
        return_exceptions=True,
    )
    assert all(isinstance(r, UnavailableErr) for r in res)
    assert {s.alias: s.status for s in (await c.read()).sources} == {
        "github": "needs_auth",
        "linear": "needs_auth",
    }
    assert sorted(s.alias for s in sigs) == ["github", "linear"] and len(quars) == 2
    await c.reconfigure(_cat(*two, rev="rev-2"), _sel())
    sigs.clear()
    quars.clear()
    phase = "stale"
    stale = asyncio.create_task(c.call_tool(_req("linear")))
    await started.wait()
    await c.reconfigure(_cat(*two, rev="rev-3"), _sel())
    release.set()
    with pytest.raises(UnavailableErr):
        await stale
    assert {s.alias: s.status for s in (await c.read()).sources} == {
        "github": "connected",
        "linear": "connected",
    }
    assert not sigs and not quars
    await c.aclose()
