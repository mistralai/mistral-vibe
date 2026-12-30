from __future__ import annotations

import asyncio
from contextlib import contextmanager, nullcontext
import gzip
from io import BytesIO
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, cast

from mistralai.observability.otel import Observability
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
import pytest
import requests

from tests.stubs.process_services import fake_process_services
from vibe.app_server import _otel, _serving, _shared_serving, local, stdio
from vibe.app_server._cut_sessions import CutSessions
from vibe.app_server._shared_server import SharedServerEndpoint, SharedServerTimings
from vibe.app_server.protocol import ClientInfo
from vibe.core.config import OtelRedactionMode, ProviderConfig
from vibe.core.config._external_monitoring import set_external_monitoring_disabled
from vibe.core.config.otel import OtelConfig
from vibe.core.tracing import DEFAULT_OTEL_ENDPOINT
from vibe.setup.auth._oidc_otel import OidcOTelTransport

_PO = _otel.ProcessOtel
_DEF, _DEF_T = DEFAULT_OTEL_ENDPOINT, f"{DEFAULT_OTEL_ENDPOINT}/v1/traces"
_C, _CT, _PC = "https://c:4318", "https://c:4318/v1/traces", "https://pc.ex"
_PUB, _EU = "https://API.MISTRAL.AI:443/telemetry/", "https://api.eu.mistral.ai/v1"
_OIDC_STORED = "vibe.setup.auth._oidc_runtime.has_stored_oidc_session"
_CLI = local.ClientDescriptor(ClientInfo(name="t", version="1"))
_opts = lambda cfg=None: local.LocalHarnessOptions(_CLI, user_config=cfg)


def _spans(payload: bytes) -> list[str]:
    raw = gzip.decompress(payload) if payload[:2] == b"\x1f\x8b" else payload
    req = trace_service_pb2.ExportTraceServiceRequest.FromString(raw)
    return [s.name for r in req.resource_spans for c in r.scope_spans for s in c.spans]


def _env(mp, **kv):
    for k, v in kv.items():
        mp.delenv(k, raising=False) if v is None else mp.setenv(k, v)


def _cfg(on=True, url="", base=None, red=OtelRedactionMode.DEFAULT, telemetry=True):
    p = {"name": "m", "api_base": base, "api_key_env_var": "PC", "backend": "mistral"}
    kw = {
        "enable_telemetry": telemetry,
        "enable_otel": on,
        "otel_endpoint": url,
        "otel_redaction": red,
    }
    return OtelConfig.model_validate(kw | {"mistral_provider": p if base else None})


def _capture_otlp(mp):
    reqs = []

    def _send(_self, prep, **_kw):
        body = prep.body if isinstance(prep.body, bytes) else b""
        reqs.append((prep.url, {k.lower(): v for k, v in prep.headers.items()}, body))
        resp = requests.Response()
        resp.status_code, resp._content = 200, b""
        return resp

    mp.setattr(requests.Session, "send", _send)
    return reqs


@contextmanager
def _running(cfg: OtelConfig, exporter=None):
    owner = _PO()
    owner.configure(cfg, span_exporter=exporter)
    try:
        yield owner
    finally:
        owner.shutdown()


class _Hanging(InMemorySpanExporter):
    def __init__(self):
        super().__init__()
        self.entered, self.release, self.calls = threading.Event(), threading.Event(), 0

    def shutdown(self):
        self.calls += 1
        self.entered.set()
        self.release.wait(timeout=5.0)


def test_disabled_otel_imports_no_otel_modules():
    code = (
        "import sys; from vibe.app_server import stdio; from vibe.core.config.otel import OtelConfig\n"
        "from vibe.app_server._otel import ProcessOtel\n"
        "o = ProcessOtel(); assert o.facade is None; o.configure(OtelConfig()); assert o.facade is None; o.shutdown(); assert o.facade is None\n"
        "o2 = ProcessOtel(); o2.configure(OtelConfig(enable_telemetry=False, enable_otel=True, otel_endpoint='https://c:4318')); assert o2.configured and not o2.enabled and o2.facade is None; o2.shutdown()\n"
        "assert not [m for m in sys.modules if m.startswith(('opentelemetry', 'mistralai.observability'))]\n"
        "from vibe.app_server._process_services import ProcessServices; from vibe.app_server.local import LocalHarnessHost\n"
        "assert not [m for m in sys.modules if m.startswith(('opentelemetry.sdk', 'opentelemetry.exporter', 'mistralai.observability'))]\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize(
    ("on", "url", "base", "flag", "warn"),
    [
        (False, "", None, "mk", None),
        (True, _C, None, "no_tel", None),
        (True, _C, None, "ext", None),
        (True, "", None, "", "MISTRAL_API_KEY"),
        (True, _DEF, None, "", "MISTRAL_API_KEY"),
        (True, _PUB, f"{_PC}/v1", "", "MISTRAL_API_KEY"),
        (True, _DEF, f"{_PC}/v1", "", "MISTRAL_API_KEY"),
        (True, "", _PC, "", "MISTRAL_API_KEY"),
        (True, "", _EU, "", "MISTRAL_API_KEY"),
        (True, "", None, "oidc", "CLI OIDC"),
        (True, "http://[::1", None, "", "Could not configure"),
    ],
)
def test_export_gates(on, url, base, flag, warn, monkeypatch, caplog):
    mk = "mk" if flag in {"mk", "ext", "oidc"} else None
    pc = "corp-secret" if base else None
    _env(monkeypatch, VIBE_AUTH_MECHANISM="api_key", MISTRAL_API_KEY=mk, PC=pc)
    if flag == "ext":
        set_external_monitoring_disabled(True)
    elif flag == "oidc":
        monkeypatch.setattr(_otel, "uses_cli_oidc_credential", lambda _: True)
        monkeypatch.setattr(_OIDC_STORED, lambda: False)
    cfg = _cfg(on, url, base, telemetry=flag != "no_tel")
    with caplog.at_level("WARNING"), _running(cfg) as t:
        assert t.configured and not t.enabled and t.facade is None
        assert t.configured_endpoint is None
        assert t.configured_redaction is None
        assert t.state_snapshot() == (None, True, None, None)
        assert warn is None or warn in caplog.text
        assert not any(s in caplog.text for s in ("mk", "corp-secret"))


@pytest.mark.parametrize(
    ("url", "base", "is_oidc", "exp_url", "auth", "hdr"),
    [
        (_C, None, False, _CT, None, "dd-s"),
        (
            f"{_C}/api/public/otel",
            None,
            False,
            f"{_C}/api/public/otel/v1/traces",
            None,
            "dd-s",
        ),
        (
            "https://api.mistral.ai",
            None,
            False,
            "https://api.mistral.ai/v1/traces",
            None,
            None,
        ),
        (
            "https://api.mistral.ai./telemetry",
            None,
            False,
            "https://api.mistral.ai./telemetry/v1/traces",
            None,
            None,
        ),
        (
            "https://api.eu.mistral.ai/telemetry",
            None,
            False,
            "https://api.eu.mistral.ai/telemetry/v1/traces",
            None,
            None,
        ),
        (_PC, f"{_PC}/v1", False, f"{_PC}/v1/traces", None, None),
        (_PC, _PC, False, f"{_PC}/v1/traces", None, None),
        ("", f"{_PC}/v1", False, f"{_PC}/telemetry/v1/traces", "Bearer pk", None),
        (_PUB, f"{_PC}/v1", False, _DEF_T, "Bearer ak", None),
        ("", _PC, False, _DEF_T, "Bearer ak", None),
        ("", _EU, False, _DEF_T, "Bearer ak", None),
        ("", "https://api.us.mistral.ai/v1", False, _DEF_T, "Bearer ak", None),
        ("", None, True, _DEF_T, None, None),
    ],
)
def test_export_routing(url, base, is_oidc, exp_url, auth, hdr, monkeypatch):
    reqs = _capture_otlp(monkeypatch)
    ak = None if is_oidc else "ak"
    _env(monkeypatch, VIBE_AUTH_MECHANISM="api_key", MISTRAL_API_KEY=ak, PC="pk")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "dd-api-key=dd-s")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "dd-api-key=dd-s")
    if is_oidc:

        def fake_req(_s, m, u, *, headers=None, data=b"", **_k):
            assert m == "POST"
            reqs.append((u, {k.lower(): v for k, v in (headers or {}).items()}, data))
            return SimpleNamespace(status_code=200, reason="OK")

        monkeypatch.setattr(_otel, "uses_cli_oidc_credential", lambda _: True)
        monkeypatch.setattr(_OIDC_STORED, lambda: True)
        monkeypatch.setattr(OidcOTelTransport, "request", fake_req)
    with _running(_cfg(True, url, base)) as t:
        assert t.configured and t.enabled and (facade := t.facade) is not None
        assert t.configured_endpoint == exp_url.removesuffix("/v1/traces")
        with facade.operation("chat", model="m", span_name="routed") as op:
            op.completion(input_tokens=3, output_tokens=2)
            op.log("dropped-log")
            op.event("dropped-event")
    assert len(reqs) == 1
    u, h, b = reqs[0]
    got = (u, h.get("authorization"), h.get("dd-api-key"), _spans(b))
    assert got == (exp_url, auth, hdr, ["routed"])


@pytest.mark.parametrize("mode", list(OtelRedactionMode))
def test_redaction_mode(mode):
    spans = InMemorySpanExporter()
    with _running(_cfg(True, _C, red=mode), spans) as t:
        assert (facade := t.facade) is not None
        msg = [{"role": "user", "parts": [{"type": "text", "content": "jane@x.com"}]}]
        with facade.operation(
            "chat",
            model="m",
            include_content=True,
            system_instructions="secret prompt for jane@x.com",
        ) as op:
            op.completion(input_messages=msg)
    attrs = spans.get_finished_spans()[0].attributes or {}
    for key in ("gen_ai.input.messages", "gen_ai.system_instructions"):
        val = str(attrs[key])
        assert ("jane@x.com" in val) is (mode is OtelRedactionMode.NONE)
        assert (val == "[REDACTED]") is (mode is OtelRedactionMode.STRICT)
        assert ("[REDACTED]" in val) is (mode is not OtelRedactionMode.NONE)


def test_resolves_api_key_from_keyring(monkeypatch):
    reqs = _capture_otlp(monkeypatch)
    _env(monkeypatch, VIBE_AUTH_MECHANISM="api_key", MISTRAL_API_KEY=None)
    monkeypatch.setattr("keyring.get_password", lambda _svc, _user: "keyring-key")
    with _running(_cfg(True, "")) as t:
        assert t.configured_endpoint == _DEF
        assert (facade := t.facade) is not None
        with facade.operation("chat", span_name="keyring"):
            pass
    assert len(reqs) == 1
    assert reqs[0][0] == _DEF_T
    assert reqs[0][1].get("authorization") == "Bearer keyring-key"


@pytest.mark.parametrize(
    ("raw", "api_base", "expected"),
    [
        ("", None, _DEF),
        ("", f"{_PC}/v1", f"{_PC}/telemetry"),
        ("", _EU, _DEF),
        ("", "https://api.us.mistral.ai/v1", _DEF),
        ("", _PC, _DEF),
        (_PUB, f"{_PC}/v1", _DEF),
        (f"{_PC}:443/telemetry/", f"{_PC}/v1", f"{_PC}/telemetry"),
        (f"{_C}/api/public/otel/", None, f"{_C}/api/public/otel"),
    ],
)
def test_effective_otel_endpoint(raw, api_base, expected):
    provider = (
        ProviderConfig.model_validate({
            "name": "m",
            "api_base": api_base,
            "backend": "mistral",
        })
        if api_base
        else None
    )
    assert _otel.effective_otel_endpoint(raw, provider) == expected


def test_early_facade_and_bounded_shutdown(monkeypatch, caplog):
    cfg, spans, early = _cfg(True, _C), InMemorySpanExporter(), _PO()
    assert early.state_snapshot() == (None, False, None, None)
    pre_configured, pre_endpoint, pre_redaction, pre_facade = (
        early.configured,
        early.configured_endpoint,
        early.configured_redaction,
        early.facade,
    )
    assert (
        not pre_configured
        and pre_endpoint is None
        and pre_redaction is None
        and pre_facade is None
    )
    early.configure(cfg, span_exporter=spans)
    assert early.configured and early.configured_endpoint == _C
    assert early.configured_redaction is OtelRedactionMode.DEFAULT
    assert early.enabled and (facade := early.facade) is not None
    assert early.state_snapshot() == (facade, True, _C, OtelRedactionMode.DEFAULT)
    with facade.operation("chat", span_name="post-cfg"):
        pass
    early.shutdown()
    assert early.configured and early.configured_endpoint is None
    assert early.configured_redaction is None
    assert not early.enabled and early.facade is None
    assert early.state_snapshot() == (None, True, None, None)
    assert [s.name for s in spans.get_finished_spans()] == ["post-cfg"]
    monkeypatch.setattr(_otel, "_SHUTDOWN_TIMEOUT_SECONDS", 0.1)
    h1, h2, raced = _Hanging(), _Hanging(), _PO()
    t, orig = _PO(), Observability.create
    t.configure(cfg, span_exporter=h1)
    wrap = staticmethod(lambda c=None, **k: (o := orig(c, **k), raced.shutdown(), o)[2])
    monkeypatch.setattr(Observability, "create", wrap)
    with caplog.at_level("WARNING"):
        for h, fn in (
            (h1, lambda: (t.shutdown(), t.shutdown())),
            (h2, lambda: raced.configure(cfg, span_exporter=h2)),
        ):
            caplog.clear()
            started = time.monotonic()
            fn()
            assert h.entered.wait(timeout=1.0)
            h.release.set()
            assert time.monotonic() - started < 1.0 and "timed out" in caplog.text
    assert h1.calls == 1 and not t.enabled and t.facade is None
    assert not raced.enabled and raced.facade is None


@pytest.mark.asyncio
async def test_configure_otel_fail_open_and_policy(config_dir, caplog, monkeypatch):
    (config_dir / "config.toml").write_text("enable_otel = [bad\n")
    owner = _PO()
    with caplog.at_level("WARNING"):
        await _otel.configure_process_otel(owner)
    assert owner.configured and not owner.enabled and owner.facade is None
    assert "Could not read OTel config" in caplog.text
    (config_dir / "config.toml").write_text(
        f'enable_telemetry = false\nenable_otel = true\notel_endpoint = "{_C}"\n'
    )
    owner_no_tel = _PO()
    with monkeypatch.context() as mp:
        mp.setattr(
            _otel, "_create_observability", lambda *_a, **_k: pytest.fail("disabled")
        )
        await _otel.configure_process_otel(owner_no_tel)
        owner_direct = _PO()
        owner_direct._configure(
            _cfg(True, _C, telemetry=False), target=_otel._ExportTarget(_C)
        )
    assert (
        owner_no_tel.configured
        and not owner_no_tel.enabled
        and owner_no_tel.facade is None
    )
    assert (
        owner_direct.configured
        and not owner_direct.enabled
        and owner_direct.facade is None
    )
    set_external_monitoring_disabled(True)
    build = "vibe.core.config.otel.build_process_otel_config"
    monkeypatch.setattr(build, lambda *_a, **_k: pytest.fail("short-circuit"))
    owner2 = _PO()
    await _otel.configure_process_otel(owner2)
    assert owner2.configured and not owner2.enabled and owner2.facade is None


@pytest.mark.asyncio
async def test_configured_stays_false_while_configure_in_flight(
    config_dir, monkeypatch
):
    # Enabled path via configure_process_otel: configured stays False while
    # _configure() is in flight and flips True atomically with the facade.
    (config_dir / "config.toml").write_text(
        f'enable_otel = true\notel_endpoint = "{_C}"\n'
    )
    entered, release = threading.Event(), threading.Event()
    orig_create = _otel._create_observability
    spans = InMemorySpanExporter()

    def gated_create(cfg, target, _exporter, reader):
        entered.set()
        assert release.wait(timeout=5.0)
        return orig_create(cfg, target, spans, reader)

    monkeypatch.setattr(_otel, "_create_observability", gated_create)
    enabled_owner = _PO()
    task = asyncio.create_task(_otel.configure_process_otel(enabled_owner))
    try:
        assert await asyncio.to_thread(entered.wait, 5.0)
        assert not enabled_owner.configured
        assert not enabled_owner.enabled and enabled_owner.facade is None
        assert enabled_owner.start_configure() is None
        enabled_owner.configure(_cfg(True, _C), span_exporter=spans)
        assert not enabled_owner.configured
        release.set()
        await task
        assert enabled_owner.configured and enabled_owner.enabled
        assert enabled_owner.facade is not None
        assert enabled_owner.configured_endpoint == _C
    finally:
        release.set()
        if not task.done():
            await task
        enabled_owner.shutdown()

    # Disabled path via configure_process_otel (enable_otel = false): configured
    # stays False while in flight, becomes True on completion, and stays False
    # if cancelled.
    (config_dir / "config.toml").write_text("enable_otel = false\n")
    from vibe.core.config import otel as otel_cfg_mod

    orig_build = otel_cfg_mod.build_process_otel_config
    cfg_entered, cfg_release = asyncio.Event(), asyncio.Event()

    async def gated_build(*args, **kwargs):
        cfg_entered.set()
        await cfg_release.wait()
        return await orig_build(*args, **kwargs)

    monkeypatch.setattr(otel_cfg_mod, "build_process_otel_config", gated_build)
    disabled_owner = _PO()
    disabled_task = asyncio.create_task(_otel.configure_process_otel(disabled_owner))
    await cfg_entered.wait()
    assert not disabled_owner.configured
    cfg_release.set()
    await disabled_task
    assert disabled_owner.configured and not disabled_owner.enabled
    assert disabled_owner.facade is None

    cfg_entered.clear()
    cfg_release.clear()
    cancelled_owner = _PO()
    cancelled_task = asyncio.create_task(_otel.configure_process_otel(cancelled_owner))
    await cfg_entered.wait()
    assert not cancelled_owner.configured
    cancelled_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_task
    assert not cancelled_owner.configured

    # Disabled inside _configure() (e.g. target resolves to None): configured
    # stays False while _resolve_export_target runs and flips True on exit.
    monkeypatch.setattr(otel_cfg_mod, "build_process_otel_config", orig_build)
    (config_dir / "config.toml").write_text("enable_otel = true\n")
    _env(monkeypatch, VIBE_AUTH_MECHANISM="api_key", MISTRAL_API_KEY=None)
    res_entered, res_release = threading.Event(), threading.Event()
    orig_resolve = _otel._resolve_export_target

    def gated_resolve(cfg):
        res_entered.set()
        assert res_release.wait(timeout=5.0)
        return orig_resolve(cfg)

    monkeypatch.setattr(_otel, "_resolve_export_target", gated_resolve)
    no_target_owner = _PO()
    no_target_task = asyncio.create_task(_otel.configure_process_otel(no_target_owner))
    try:
        assert await asyncio.to_thread(res_entered.wait, 5.0)
        assert not no_target_owner.configured
        assert not no_target_owner.enabled and no_target_owner.facade is None
        res_release.set()
        await no_target_task
        assert no_target_owner.configured and not no_target_owner.enabled
        assert no_target_owner.facade is None
    finally:
        res_release.set()
        if not no_target_task.done():
            await no_target_task


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [None, "target_runtimes", "background"])
async def test_process_services_close_order(failing, monkeypatch):
    order: list[str] = []
    svc = fake_process_services()
    monkeypatch.setattr(svc.otel, "shutdown", lambda: order.append("otel"))
    for name in ("target_runtimes", "background"):
        comp, orig = getattr(svc, name), getattr(svc, name).close

        async def _close(n=name, fn=orig):
            order.append(n)
            await fn()
            if failing == n:
                raise RuntimeError("boom")

        monkeypatch.setattr(comp, "close", _close)
    with pytest.raises(RuntimeError, match="boom") if failing else nullcontext():
        await svc.close()
    assert order == ["target_runtimes", "background", "otel"]


@pytest.mark.asyncio
async def test_startup_non_blocking_and_close_cancels_in_flight_configure(monkeypatch):
    entered, events = asyncio.Event(), []

    async def crashing_cfg(_otel_owner, **_kw):
        raise RuntimeError("cfg boom")

    monkeypatch.setattr(_otel, "configure_process_otel", crashing_cfg)
    svc2 = fake_process_services()
    monkeypatch.setattr(svc2.otel, "shutdown", lambda: events.append("shutdown"))
    assert svc2.otel.start_configure() is not None
    await asyncio.sleep(0)
    await svc2.close()
    assert events == ["shutdown"]

    events.clear()

    async def stalled_cfg(_otel_owner, **_kw):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            events.append("cancelled")
            raise

    monkeypatch.setattr(_otel, "configure_process_otel", stalled_cfg)

    svc = fake_process_services()
    monkeypatch.setattr(svc.otel, "shutdown", lambda: events.append("shutdown"))
    cfg_task = svc.otel.start_configure()
    assert cfg_task is not None and svc.otel.start_configure() is None
    await entered.wait()
    await svc.close()
    assert cfg_task.cancelled() and events == ["cancelled", "shutdown"]
    assert svc.otel.facade is None and svc.otel.start_configure() is None

    entered.clear()
    events.clear()
    host = local.LocalHarnessHost()
    monkeypatch.setattr(
        host.services.otel, "shutdown", lambda: events.append("shutdown")
    )
    client = await asyncio.wait_for(host.connect(_opts()), timeout=2.0)
    await entered.wait()
    await client.close()
    await host.close()
    assert events == ["cancelled", "shutdown"]

    entered.clear()
    events.clear()

    async def _serve(_t, s, **_kw):
        assert s.otel._configure_task is not None
        monkeypatch.setattr(s.otel, "shutdown", lambda: events.append("shutdown"))
        await entered.wait()

    monkeypatch.setattr(_serving, "serve_with", _serve)
    await asyncio.wait_for(
        stdio.serve_stdio(reader=BytesIO(), writer=BytesIO()), timeout=2.0
    )
    assert events == ["cancelled", "shutdown"]


@pytest.mark.asyncio
async def test_local_owners_isolate_export(config_dir, monkeypatch):
    reqs = _capture_otlp(monkeypatch)
    l_u, r_u = "https://l.ex/v1/traces", "https://r.ex/v1/traces"
    cfg_toml = 'enable_otel = true\notel_endpoint = "https://l.ex"\n'
    (config_dir / "config.toml").write_text(cfg_toml)
    left, right = local.LocalHarnessHost(), local.LocalHarnessHost()
    r_cfg = {"enable_otel": True, "otel_endpoint": "https://r.ex"}
    c1, c2 = await left.connect(_opts()), await left.connect(_opts())
    c3 = await right.connect(_opts(r_cfg))
    try:
        for owner in (left.services.otel, right.services.otel):
            if (cfg_task := owner._configure_task) is not None:
                await cfg_task
        await c1.close()
        assert (l_facade := left.services.otel.facade) is not None
        with l_facade.operation("chat", span_name="left-1"):
            pass
        await left.close()
        assert left.services.otel.facade is None
        assert [(u, _spans(b)) for u, _, b in reqs] == [(l_u, ["left-1"])]
        await c3.list_sessions()
        assert (r_facade := right.services.otel.facade) is not None
        with r_facade.operation("chat", span_name="right-1"):
            pass
        r_facade.flush()
    finally:
        for obj in (c1, c2, c3, left, right):
            await obj.close()
    got = [(u, _spans(b)) for u, _, b in reqs]
    assert got == [(l_u, ["left-1"]), (r_u, ["right-1"])]


@pytest.mark.asyncio
async def test_local_host_lifecycle_locking_and_cancel_retry(monkeypatch):
    started, allow, task = asyncio.Event(), asyncio.Event(), asyncio.create_task
    orig_create = local.create_harness_server

    async def slow_create(*args, **kw):
        started.set()
        await allow.wait()
        return await orig_create(*args, **kw)

    monkeypatch.setattr(local, "create_harness_server", slow_create)
    h1, opts = local.LocalHarnessHost(), _opts()
    ct = task(h1.connect(opts))
    await started.wait()
    cl = task(h1.close())
    await asyncio.sleep(0)
    assert not cl.done()
    allow.set()
    await (await asyncio.gather(cl, ct))[1].close()
    assert h1.process_credentials() is not None
    with pytest.raises(RuntimeError, match="closed"):
        await h1.connect(opts)
    monkeypatch.setattr(local, "create_harness_server", orig_create)
    h2 = local.LocalHarnessHost()
    await (await h2.connect(opts)).close()
    assert (proc := h2._process) is not None
    p_started, p_calls, s_calls = asyncio.Event(), [], []
    otel = h2.services.otel
    orig_pc, orig_sd = proc.close, otel.shutdown

    async def flaky_pc():
        p_calls.append(1)
        if len(p_calls) == 1:
            p_started.set()
            await asyncio.Event().wait()
        await orig_pc()

    monkeypatch.setattr(proc, "close", flaky_pc)
    monkeypatch.setattr(otel, "shutdown", lambda: (s_calls.append(1), orig_sd()))
    cl1 = task(h2.close())
    await p_started.wait()
    ct2, cl2 = task(h2.connect(opts)), task(h2.close())
    await asyncio.sleep(0)
    assert not cl2.done()
    cl1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cl1
    with pytest.raises(RuntimeError, match="closed"):
        await ct2
    for done in (cl2, h2.close()):
        await done
        assert (len(p_calls), len(s_calls)) == (2, 2)


@pytest.mark.asyncio
async def test_stdio_multiplex_isolates_desktop(config_dir, monkeypatch):
    observed: list[bool] = []

    async def _serve(_t, svc, **_kw):
        assert (cfg_task := svc.otel._configure_task) is not None
        await cfg_task
        observed.append(svc.otel.enabled)

    monkeypatch.setattr(_serving, "serve_with", _serve)
    _env(monkeypatch, MISTRAL_API_KEY="cli-secret")
    auth = "vibe.setup.auth._auth_mechanism.effective_cli_auth_mechanism"
    monkeypatch.setattr(auth, lambda *_a, **_k: pytest.fail("no CLI OIDC probe"))
    custom = f'enable_otel = true\notel_endpoint = "{_C}"\n'
    for toml in ("enable_otel = true\n", custom):
        (config_dir / "config.toml").write_text(toml)
        await stdio.serve_stdio(reader=BytesIO(), writer=BytesIO(), multiplex=True)
    assert observed == [False, True]


@pytest.mark.asyncio
async def test_serve_shared_configures_and_closes_otel(config_dir, monkeypatch):
    reqs = _capture_otlp(monkeypatch)
    (config_dir / "config.toml").write_text(
        f'enable_otel = true\notel_endpoint = "{_C}"\n'
    )
    observed: dict[str, Any] = {}

    class _FakeListener:
        exit_reason = "idle"
        peak_clients = 0

        def __init__(self, host, setup, **_kw):
            self._host = host
            self.cuts = CutSessions(setup.build)

        async def serve(self):
            otel = self._host._services.otel
            observed["otel"] = otel
            assert (cfg_task := otel._configure_task) is not None
            await cfg_task
            assert otel.enabled and (facade := otel.facade) is not None
            orig_sd = otel.shutdown

            def _track_sd():
                observed["shutdown"] = True
                orig_sd()

            monkeypatch.setattr(otel, "shutdown", _track_sd)
            with facade.operation("chat", span_name="shared-1"):
                pass

        def stop(self, _reason):
            pass

    monkeypatch.setattr(_shared_serving, "_peer_checks", lambda *_a, **_kw: None)
    monkeypatch.setattr(_shared_serving, "SharedListenerServer", _FakeListener)
    setup = cast(
        SharedServerEndpoint,
        SimpleNamespace(
            endpoint=SimpleNamespace(key="k"),
            build="b",
            address="fake-addr",
            timings=SharedServerTimings(),
            test_cli=None,
            session_job=None,
            telemetry_allowed=False,
            remove_endpoint=lambda: None,
            release_lock=lambda: None,
        ),
    )
    await _shared_serving.serve_shared(setup)
    otel = observed["otel"]
    assert observed.get("shutdown") is True
    assert not otel.enabled and otel.facade is None
    assert [(u, _spans(b)) for u, _, b in reqs] == [(_CT, ["shared-1"])]


def test_session_otel_gate_fails_closed_without_config() -> None:
    assert _otel.SessionOtelGate.session_enabled(None) is False
    with _running(_cfg(True, _C), InMemorySpanExporter()) as owner:
        gate = _otel.SessionOtelGate(owner, "local")
        assert gate.resolve_facade("s1", None) is None
