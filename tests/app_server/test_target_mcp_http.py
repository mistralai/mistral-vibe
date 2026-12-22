from __future__ import annotations

import ast
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
from typing import Any, Literal

import httpx
from mistralai.vibe.harness.core.protocol import TextContentBlock
from mistralai.vibe.harness.runtime.capabilities import models as m
from mistralai.vibe.harness.runtime.capabilities.plugins import mcp as p
from mistralai.vibe.harness.runtime.hosts import (
    mcp as h_mcp,
    mcp_http,
    mcp_http_credentials as creds,
)
from mistralai.vibe.harness.runtime.http_pool import HttpTransportPool
import pytest

from vibe import __version__
from vibe.app_server import (
    _mcp_naming,
    _session_backend_port as port,
    _target_mcp_http as mod,
)
from vibe.utils.http import MCP_CLIENT_NAME, mcp_user_agent

URL = "https://mcp.example.test/v1"
AuthReq, AuthSnap = port.MCPAuthorizationRequired, port.MCPAuthorizationSnapshot
UnavailErr, RejectErr = p.McpSourceUnavailableError, p.McpCredentialRejectedError
OAuthErr, HttpAuthReq = p.McpOAuthRequiredError, creds.McpHttpAuthRequired
MCP_HTTP = h_mcp.MCP_HTTP


def _srv(
    name: str = "demo",
    kind: Literal["none", "static", "oauth"] = "oauth",
    owner: port.MCPCatalogOwner = "config",
    url: str | None = URL,
    *,
    fp: str | None = None,
    transport: Literal["http", "streamable-http", "stdio"] = "http",
    prompt: str | None = None,
    disabled: bool = False,
    disabled_tools: frozenset[str] = frozenset(),
) -> port.ResolvedMCPServerConfig:
    auth = port.MCPAuthorizationRef(name, fp or f"fp-{name}", kind, "d1", owner=owner)
    return port.ResolvedMCPServerConfig(
        name,
        transport,
        url,
        None,
        (),
        None,
        {},
        auth,
        prompt,
        10.0,
        30.0,
        False,
        disabled,
        disabled_tools,
    )


def _src(name="demo", url=URL):
    cls = m.McpHttpSourceConfiguration
    return cls(id=name, name=name, namespace=f"mcp_{name}", url=url)


def _call(name="demo", tool="ping", *, url=URL, args=None):
    kw = {"action_id": "a", "turn_id": "t", "call_id": "c", "arguments": args or {}}
    return p.McpToolCallRequest(source=_src(name, url), remote_tool_name=tool, **kw)


def _snap(tok, rev, desc="d1"):
    return AuthSnap({"Authorization": f"Bearer {tok}"}, rev, desc)


def _rej(status):
    req = MCP_HTTP.Request("POST", URL)
    resp = MCP_HTTP.Response(status, request=req)
    err = RejectErr(f"HTTP {status}")
    err.__cause__ = ExceptionGroup(
        "h", [MCP_HTTP.HTTPStatusError("err", request=req, response=resp)]
    )
    return err


def _cat(*names, instructions=None):
    tools = [m.McpRemoteToolDefinition(name=n) for n in names]
    return m.McpToolCatalog(tools=tools, instructions=instructions)


class _FakeAuth(port.MCPAuthorizationProvider):
    def __init__(self, resolves=None, rejects=None, *, on_resolve=None):
        self.resolves = list(resolves or [])
        self.rejects = list(rejects or [])
        self.resolve_calls, self.reject_calls, self._on = [], [], on_resolve

    async def resolve(self, reference):
        self.resolve_calls.append(reference)
        if self._on:
            self._on()
        if not self.resolves:
            return AuthSnap({}, "r1", reference.descriptor_revision)
        return self.resolves.pop(0) if len(self.resolves) > 1 else self.resolves[0]

    async def reject(self, reference, *, observed_connection_revision, reason):
        self.reject_calls.append((reference, observed_connection_revision, reason))
        return self.rejects.pop(0) if len(self.rejects) > 1 else self.rejects[0]


class _FakeClient(mcp_http.McpHttpClient):
    def __init__(self, lists=None, *, on_call=None):
        self.lists = list(lists or [_cat("run")])
        self.list_reqs, self.call_reqs, self._on = [], [], on_call

    async def list_tools(self, request):
        self.list_reqs.append(request)
        out = self.lists.pop(0) if len(self.lists) > 1 else self.lists[0]
        if isinstance(out, Exception):
            raise out
        return out

    async def call_tool(self, request):
        self.call_reqs.append(request)
        if self._on:
            self._on()
        return m.McpToolCallSucceeded(content=[])


class _Pool(HttpTransportPool):
    def __init__(self, transport):
        super().__init__()
        self._transport, self.borrowed = transport, []

    @asynccontextmanager
    async def borrow_transport(
        self, *, pool_class="completion", tls=None, http_module=httpx
    ):
        self.borrowed.append(pool_class)
        yield self._transport


def _host(servers, prov=None, client=None, *, allowed_tools=None, **kw):
    sigs: list[Any] = []
    kw.setdefault("authorization_provider", prov or _FakeAuth())
    h = mod.TargetHttpMcpHost(on_auth_required=sigs.append, client=client, **kw)
    h.configure(servers, allowed_tools=allowed_tools)
    return h, sigs


def _wire(token=None, rec=None, *, tools=("echo",), resources=None):
    rec = {} if rec is None else rec

    def handler(req):
        if token is not None and req.headers.get("authorization") != f"Bearer {token}":
            rec["unauth"] = rec.get("unauth", 0) + 1
            return MCP_HTTP.Response(401)
        body = json.loads(req.content)
        if "id" not in body:
            return MCP_HTTP.Response(202)
        p_, m_ = body.get("params") or {}, body["method"]
        rec.setdefault("methods", []).append(m_)
        if m_ == "initialize":
            h = req.headers
            rec["ua"], rec["ae"] = h.get("user-agent"), h.get("accept-encoding")
            rec["ci"] = p_.get("clientInfo")
            res: Any = {
                "protocolVersion": p_["protocolVersion"],
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "w", "version": "1"},
                "instructions": "remote",
            }
        elif m_ == "tools/list":
            res = {
                "tools": [
                    n
                    if isinstance(n, dict)
                    else {"name": n, "inputSchema": {"type": "object"}}
                    for n in tools
                ]
            }
        elif m_ == "resources/read":
            u = p_["uri"]
            res = (resources or {}).get(u, {"contents": [{"uri": u, "text": f"r:{u}"}]})
        else:
            msg = p_.get("arguments", {}).get("msg", p_.get("name", ""))
            res = {"content": [{"type": "text", "text": f"echo:{msg}"}]}
        rpc = {"jsonrpc": "2.0", "id": body["id"], "result": res}
        return MCP_HTTP.Response(200, json=rpc)

    return MCP_HTTP.MockTransport(handler)


@pytest.mark.asyncio
async def test_credential_resolve_mappings_and_guards():
    sigs: list[Any] = []
    srvs = {
        "st": _srv("st", "static"),
        "inv": _srv("inv"),
        "plug": _srv("plug", "static", "plugin"),
        "off": _srv("off", disabled=True),
    }
    prov = _FakeAuth([
        AuthSnap({"X-Api-Key": "k1"}, "c1", "d1"),
        AuthReq("invalid", "d2", "c0"),
        AuthReq("missing", "d3"),
    ])
    cp_cls = mod.TargetHttpMcpCredentialProvider
    cp = cp_cls(prov, server_lookup=srvs.get, on_auth_required=sigs.append)
    snap = await cp.resolve(_src("st"))
    inv, plug = await cp.resolve(_src("inv")), await cp.resolve(_src("plug"))
    unavail = [await cp.resolve(_src(n)) for n in ("missing", "off")]
    assert snap == creds.McpHttpCredentialSnapshot({"X-Api-Key": "k1"}, "fp-st:c1")
    assert isinstance(inv, HttpAuthReq) and inv.reason == "expired" and inv.oauth
    assert isinstance(plug, HttpAuthReq) and plug.oauth
    assert [s.reason for s in sigs] == ["invalid", "missing"]
    assert len(prov.resolve_calls) == 3
    assert all(
        isinstance(r, HttpAuthReq) and r.reason == "unavailable" for r in unavail
    )


@pytest.mark.asyncio
async def test_401_refresh_403_static_and_failed_replay_dedupe():
    req, fp = AuthReq("rejected", "d1", "r1"), _FakeAuth()
    sp = _FakeAuth([_snap("bad", "r1"), req], [req])
    sh, ss = _host([_srv("st", "static")], sp, _FakeClient([_rej(401)]))
    fh, fs = _host([_srv("fb")], fp, _FakeClient([_rej(403)]))
    old, fresh = _snap("old", "r1"), _snap("fresh", "r2")
    rc = _FakeClient([_rej(401), _cat("ping")])
    rh, rs = _host([_srv("ok")], _FakeAuth([old, fresh], [fresh]), rc)
    with pytest.raises(RejectErr) as s_exc:
        await sh.list_tools(_src("st"))
    with pytest.raises(RejectErr):
        await fh.list_tools(_src("fb"))
    cat = await rh.list_tools(_src("ok"))
    assert not isinstance(s_exc.value, OAuthErr)
    assert sp.reject_calls[0][1] == "r1"
    assert not (ss or fs or rs or fp.reject_calls)
    assert [t.name for t in cat.tools] == ["ping"]
    hdrs = [r.endpoint.headers["Authorization"] for r in rc.list_reqs]
    assert hdrs == ["Bearer old", "Bearer fresh"]

    req_d2 = AuthReq("rejected", "d2", "r1")
    q1 = [_snap("bad", "r1"), req_d2, req_d2, _snap("ok", "r3", "d3")]
    c1 = _FakeClient([_rej(401), _cat("ok")])
    h1, s1 = _host([_srv()], _FakeAuth(q1, [req_d2]), c1)
    with pytest.raises(OAuthErr):
        await h1.list_tools(_src())
    assert len(s1) == 1 and s1[0].descriptor_revision == "d2"
    with pytest.raises(OAuthErr):
        await h1.list_tools(_src())
    assert [t.name for t in (await h1.list_tools(_src())).tools] == ["ok"]

    bad2 = _snap("bad2", "r2")
    p2 = _FakeAuth([old, bad2], [bad2, AuthReq("rejected", "d2", "r2")])
    h2, s2 = _host([_srv()], p2, _FakeClient([_rej(401), _rej(401)]))
    with pytest.raises(RejectErr):
        await h2.list_tools(_src())
    assert len(s2) == 1 and s2[0].observed_connection_revision == "r2"


@pytest.mark.asyncio
async def test_disabled_unknown_non_http_and_prompt_override():
    srvs = [
        _srv("off", disabled=True),
        _srv("st", url=None, transport="stdio"),
        _srv("over", prompt="custom"),
        _srv("def"),
    ]
    h, _ = _host(srvs, client=_FakeClient([_cat("run", instructions="remote")]))
    assert await h.list_tools(_src("off")) == m.McpToolCatalog()
    with pytest.raises(UnavailErr):
        await h.call_tool(_call("off", "run"))
    for missing in ("st", "unknown"):
        with pytest.raises(UnavailErr):
            await h.list_tools(_src(missing))
    bad = m.McpHostSourceConfiguration(
        id="x", name="x", namespace="mcp_x", source_ref="r"
    )
    with pytest.raises(ValueError, match="non-HTTP"):
        await h.list_tools(bad)
    assert (await h.list_tools(_src("over"))).instructions == "custom"
    assert (await h.list_tools(_src("def"))).instructions == "remote"


@pytest.mark.asyncio
async def test_session_meta_injects_only_on_mistral_hosts():
    meta: dict[str, Any] = {"trace": "1"}
    tm: dict[str, Any] = {"startup_timeout_seconds": 10.0, "tool_timeout_seconds": 30.0}
    cases = (
        ("https://mistral.ai/mcp", True),
        ("https://MCP.MISTRAL.AI:8443/v1", True),
        ("https://evilmistral.ai/mcp", False),
        ("https://mistral.ai.evil.com/mcp", False),
        ("https://example.com/mistral.ai", False),
    )
    for url, inject in cases:
        inner = _FakeClient()
        ep = mcp_http.McpHttpEndpoint(url=url)
        req = mcp_http.McpHttpToolCallRequest(
            endpoint=ep, tool_name="ping", arguments={}, meta=meta, **tm
        )
        await mod._SessionMetaMcpHttpClient(inner, "s42").call_tool(req)
        await mod._SessionMetaMcpHttpClient(inner, None).call_tool(req)
        want = {**meta, mod.SESSION_ID_META_KEY: "s42"} if inject else meta
        assert inner.call_reqs[0].meta == want and inner.call_reqs[1].meta == meta


@pytest.mark.asyncio
async def test_url_mismatch_and_midflight_replace_protect_credentials():
    old_url, new_srv = "https://old.example/v1", _srv(url="https://new.example/v2")
    old_src = _src(url=old_url)
    prov = _FakeAuth([_snap("tok", "r1")], [AuthReq("rejected", "d1", "r1")])
    client = _FakeClient()
    h, sigs = _host([new_srv], prov, client)
    res = await h._credentials.resolve(old_src)
    await h._credentials.reject(
        old_src, observed_revision="r1", reason="http_unauthorized"
    )
    for coro in (h.list_tools(old_src), h.call_tool(_call(tool="run", url=old_url))):
        with pytest.raises(UnavailErr, match="URL mismatch"):
            await coro
    assert isinstance(res, HttpAuthReq) and res.reason == "unavailable"
    assert not (prov.resolve_calls or prov.reject_calls or sigs)
    assert not (client.list_reqs or client.call_reqs)

    sc = _FakeClient()
    sh, _ = _host([_srv()], _FakeAuth(on_resolve=lambda: sh.configure([new_srv])), sc)
    with pytest.raises(UnavailErr):
        await sh.call_tool(_call(tool="run"))
    assert sc.call_reqs == []

    r_prov = _FakeAuth([_snap("old", "r1")], [AuthReq("rejected", "d1", "r1")])

    def swap_401():
        rh.configure([new_srv])
        raise _rej(401)

    rh, r_sigs = _host([_srv()], r_prov, _FakeClient(on_call=swap_401))
    with pytest.raises(UnavailErr):
        await rh.call_tool(_call(tool="run"))
    assert r_prov.reject_calls == [] and r_sigs == []


@pytest.mark.asyncio
async def test_same_url_fingerprint_swap_during_401_does_not_reject_replacement():
    old_srv, new_srv = _srv(fp="fp-old"), _srv(fp="fp-new")
    prov = _FakeAuth(
        [_snap("old", "r1"), _snap("new", "r1")], [AuthReq("rejected", "d1", "r1")]
    )
    client: _FakeClient

    def swap_same_url_on_first_401() -> None:
        if len(client.call_reqs) == 1:
            h.configure([new_srv])
            raise _rej(401)

    client = _FakeClient(on_call=swap_same_url_on_first_401)
    h, sigs = _host([old_srv], prov, client)
    res = await h.call_tool(_call(tool="run"))
    assert isinstance(res, m.McpToolCallSucceeded)
    assert prov.reject_calls == [] and sigs == []
    assert prov.resolve_calls == [old_srv.authorization, new_srv.authorization]
    hdrs = [r.endpoint.headers["Authorization"] for r in client.call_reqs]
    assert hdrs == ["Bearer old", "Bearer new"]


@pytest.mark.asyncio
async def test_wire_http_pool_policy_and_401_replay():
    url = "https://mcp.example.test/mcp"
    stale, fresh = _snap("stale", "r1"), _snap("fresh", "r2")
    rec: dict[str, Any] = {}
    pool = _Pool(_wire("fresh", rec))
    h, sigs = _host(
        [_srv("loc", url=url, prompt="local override")],
        _FakeAuth([stale, fresh], [fresh]),
        session_id="sess-e2e",
        http_transport_pool=pool,
    )
    cat = await h.list_tools(_src("loc", url))
    res = await h.call_tool(_call("loc", "echo", url=url, args={"msg": "hello"}))
    assert rec["unauth"] == 1 and rec["ua"] == mcp_user_agent("cli")
    assert rec["ae"] != "identity"
    assert rec["ci"] == {"name": MCP_CLIENT_NAME, "version": __version__}
    assert [t.name for t in cat.tools] == ["echo"]
    assert cat.instructions == "local override"
    assert "mcp" in pool.borrowed and not sigs
    assert isinstance(res, m.McpToolCallSucceeded)
    assert res.content == [TextContentBlock(text="echo:hello")]


@pytest.mark.asyncio
async def test_allowed_tools_callback_and_suspend():
    all_t, s = ["read-p", "del-p", "sec-k", "off"], "my-docs"
    d, prov, cli = _src(s), _FakeAuth(), _FakeClient([_cat(*all_t)])
    srvs = [_srv(s, disabled_tools=frozenset({"off"})), _srv("keep")]
    seen: list[tuple[str, list[str]]] = []

    def allow(server: str, names: Any) -> set[str]:
        seen.append((server, list(names)))
        return {n for n in names if server == s and n in {"read-p", "off"}}

    h, _ = _host(srvs, prov, cli, allowed_tools=allow)
    assert [t.name for t in (await h.list_unfiltered_tools(d)).tools] == all_t
    assert [t.name for t in (await h.list_tools(d)).tools] == ["read-p"]
    assert seen[-1] == (s, all_t)
    assert (await h.list_tools(_src("keep"))).tools == []
    await h.call_tool(_call(s, "read-p"))
    n0 = (len(cli.call_reqs), len(prov.resolve_calls))
    for pair in ((s, "del-p"), (s, "sec-k"), (s, "off"), ("keep", "read-p")):
        with pytest.raises(UnavailErr):
            await h.call_tool(_call(*pair))
    assert (len(cli.call_reqs), len(prov.resolve_calls)) == n0
    h.configure([_srv(s), _srv("keep")])
    h.suspend(s, "del-p")
    assert [t.name for t in (await h.list_tools(d)).tools] == ["read-p", "sec-k", "off"]
    with pytest.raises(UnavailErr):
        await h.call_tool(_call(s, "del-p"))
    h.suspend(s)
    n_list = len(cli.list_reqs)
    assert await h.list_tools(d) == m.McpToolCatalog()
    assert await h.list_unfiltered_tools(d) == m.McpToolCatalog()
    assert len(cli.list_reqs) == n_list
    await h.call_tool(_call("keep", "read-p"))
    h.configure([_srv(s)])
    assert [t.name for t in (await h.list_tools(d)).tools] == all_t
    h.configure([_srv(s)], allowed_tools=lambda _s, _ns: set())
    assert (await h.list_tools(d)).tools == []
    with pytest.raises(UnavailErr):
        await h.call_tool(_call(s, "read-p"))


@pytest.mark.asyncio
async def test_read_resource_and_suspend():
    rec: dict[str, Any] = {}
    body = {"contents": [{"uri": "ui://d", "text": "ok"}], "_meta": {"v": 1}}
    pool = _Pool(_wire(rec=rec, resources={"ui://d": body}))
    h, _ = _host([_srv("demo", "none")], http_transport_pool=pool)
    res = await h.read_resource(_src("demo"), "ui://d")
    assert res.contents == body["contents"] and res.meta == {"v": 1}
    assert "mcp" in pool.borrowed
    with pytest.raises(UnavailErr, match="URL mismatch"):
        await h.read_resource(_src("demo", "https://other.test/mcp"), "ui://d")
    h.suspend("demo")
    with pytest.raises(UnavailErr, match="unavailable"):
        await h.read_resource(_src("demo"), "ui://d")
    assert rec["methods"].count("resources/read") == 1


def test_module_import_boundaries():
    assert mod.TargetMcpAuthRequiredSignal is _mcp_naming.TargetMcpAuthRequiredSignal

    def imports(mod_obj):
        tree = ast.parse(Path(mod_obj.__file__).read_text(encoding="utf-8"))
        roots: set[str] = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                roots.update(a.name.split(".")[0] for a in n.names)
            elif isinstance(n, ast.ImportFrom) and n.module:
                roots.add(n.module.split(".")[0])
        return roots

    assert imports(_mcp_naming) <= sys.stdlib_module_names
    assert "mistralai_vibe_local_harness" not in imports(_mcp_naming) | imports(mod)
