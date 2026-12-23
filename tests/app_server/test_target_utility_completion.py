"""Behavioral tests for target-runtime utility completions."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import nullcontext
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any, cast

import httpcore2
import httpx
from mistralai.vibe.harness.runtime.http_pool import HttpTransportPool
import pytest
import respx

from mistralai_vibe_local_harness.vibe import CompletionPricing
from tests.stubs.mistral_responses import mistral_sse_payload
from vibe.app_server._target_utility_completion import TargetUtilityCompletionBackend
from vibe.core import types as vt
from vibe.core.config import ModelConfig, ProviderConfig
from vibe.core.llm import completion as comp
from vibe.core.llm.completion_budget import CompletionSpendBudget

_URL = "https://api.mistral.test/v1/chat/completions"
_HDR = {"content-type": "text/event-stream"}
_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGPgEpEDAABoAD1UCKP3AAAAAElFTkSuQmCC",
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGPQMLIBAAEcAJevsGkbAAAAAElFTkSuQmCC",
)
_ANTHROPIC_SSE = (
    b'event: message_start\ndata: {"type":"message_start","message":{"id":"m","type":"message","role":"assistant","content":[],"model":"c","stop_reason":null,"usage":{"input_tokens":5,"output_tokens":0}}}\n\n'
    b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"claude-ok"}}\n\n'
    b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n'
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)


def _prov(name: str = "mistral", **kw: Any) -> ProviderConfig:
    d: dict[str, Any] = {"name": name, "api_base": "https://api.mistral.test/v1"}
    d |= {"api_key_env_var": "MISTRAL_API_KEY", "backend": vt.Backend.MISTRAL} | kw
    return ProviderConfig(**d)


def _mod(name: str = "devstral-small", prov: str = "mistral") -> ModelConfig:
    return ModelConfig(name=name, provider=prov, alias=prov)


class _Cred:
    def __init__(self, tok: str | None = "k", **kw: Any) -> None:
        self._tok, self._kw, self.rejections = tok, kw, []

    async def resolve(self) -> Any:
        rev, aws = self._kw.get("rev", "r1"), self._kw.get("aws")
        h = {"X-Tenant": "acme"}
        return SimpleNamespace(token=self._tok, headers=h, revision=rev, aws=aws)

    async def reject(self, *, observed_revision: str, reason: str) -> None:
        if not self._kw.get("ok", True):
            raise RuntimeError("reject failed")
        self.rejections.append((observed_revision, reason))


class _Stream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...], **kw: Any) -> None:
        self._ch, self._kw = chunks, kw

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if gate := self._kw.get("gate"):
            gate[0].set()
            await gate[1].wait()
        for ch in self._ch:
            if d := self._kw.get("delay", 0.0):
                await asyncio.sleep(d)
            yield ch
        if self._kw.get("drop"):
            raise httpcore2.RemoteProtocolError("dropped")


def _sse(*parts: str, finish: str = "stop", raw: bytes | None = None, **kw: Any) -> Any:
    if raw is not None:
        return httpx.Response(200, headers=_HDR, stream=_Stream((raw,), **kw))
    deltas = parts if kw.get("drop") else parts[:-1]
    tpl = 'data: {{"id":"c","object":"chat.completion.chunk","model":"m","choices":[{{"index":0,"delta":{{"role":"assistant","content":{}}},"finish_reason":null}}]}}\n\n'
    frames = tuple(tpl.format(json.dumps(p)).encode() for p in deltas)
    if not kw.get("drop"):
        e = mistral_sse_payload(
            parts[-1], None, finish_reason=finish, completion_tokens=4
        )
        frames += (e + b"\n\n",)
    return httpx.Response(200, headers=_HDR, stream=_Stream(frames, **kw))


async def _call(*, t: float = 5.0, r: float = 0.0, **kw: Any) -> comp.UtilityReply:
    idle, pl = kw.pop("idle", None), kw.pop("pool", None)
    tr = comp.CompletionTransport(t, r, idle, False, None, None)
    msg = [vt.LLMMessage(role=vt.Role.user, content="hi")]
    b: dict[str, Any] = {"provider": _prov(), "model": _mod(), "messages": msg}
    b |= {"max_tokens": 64, "metadata": {"call_type": "title"}, "transport": tr}
    b |= {"credentials": _Cred(), "extra_headers": {"X-Affinity": "aff-42"}}
    b |= {"completion_backend": TargetUtilityCompletionBackend(pl)} | kw
    return await comp.complete_once(**b)


@pytest.mark.asyncio
async def test_wire_contract_images_and_output_limit(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    seen: list[str] = []
    p = tmp_path / "shot.png"
    p.write_bytes(base64.b64decode(_PNG[0]))
    mk = lambda src, a: vt.ImageAttachment(source=src, alias=a, mime_type="image/png")
    i1 = mk(vt.InlineImageSource(data=_PNG[1]), "i")
    i2 = mk(vt.FileImageSource(path=p), "f")
    fx = [_sse("hello ", "world"), _sse("trunc", finish="length"), _sse("pic")]
    route = respx_mock.post(_URL).mock(side_effect=fx)
    meta = {"call_type": "side_question", "session_id": "s99"}
    m0 = vt.LLMMessage(role=vt.Role.system, content="Be brief.")
    m1 = vt.LLMMessage(role=vt.Role.user, content="Say hi")
    kw: dict[str, Any] = {"messages": [m0, m1], "max_tokens": 128, "metadata": meta}
    kw |= {"temperature": 0.0, "request_thinking": "lowest", "reasoning": None}
    rep, trunc = await _call(**kw, on_request=seen.append), await _call(max_tokens=16)
    pic = await _call(
        messages=[vt.LLMMessage(role=vt.Role.user, content="S", images=[i1, i2])]
    )
    req0 = route.calls[0].request
    body0 = json.loads(req0.content)
    assert (rep.text, rep.finish_reason, seen) == ("hello world", "stop", ["off"])
    assert rep.usage == comp.UtilityTokenUsage(100, 4, 104)
    assert req0.headers["authorization"] == "Bearer k"
    assert (req0.headers["x-tenant"], req0.headers["x-affinity"]) == ("acme", "aff-42")
    assert body0["max_tokens"] == 128 and body0["metadata"] == meta
    assert (route.call_count, trunc.finish_reason, trunc.text) == (3, "length", "trunc")
    wire = route.calls[2].request.content.decode()
    assert pic.text == "pic" and all(f"data:image/png;base64,{d}" in wire for d in _PNG)


@pytest.mark.asyncio
async def test_on_text_streaming_and_retry_reset(respx_mock: respx.MockRouter) -> None:
    evs: list[tuple[str, Any]] = []
    rec = lambda k: lambda x: asyncio.sleep(0, evs.append((k, x)))
    fx = [_sse("stale-", "p", delay=0.02, drop=True), _sse("fresh ", "ok", delay=0.02)]
    route = respx_mock.post(_URL).mock(side_effect=fx)
    rep = await _call(t=10.0, r=5.0, on_text=rec("t"), on_retry=rec("r"))
    idx = next(i for i, (k, v) in enumerate(evs) if k == "r" and v is not None)
    after = [v for k, v in evs[idx + 1 :] if k == "t"]
    assert route.call_count == 2 and rep.text == "fresh ok"
    assert any("stale-" in v for k, v in evs[:idx] if k == "t")
    assert after[-1] == "fresh ok" and all("stale-" not in v for v in after)
    assert [v for k, v in evs if k == "r"][-1] is None


@pytest.mark.asyncio
async def test_auth_budget_pool_timeout_and_cancel(
    respx_mock: respx.MockRouter,
) -> None:
    for st, exp in ((401, "http_unauthorized"), (403, "http_forbidden")):
        cred, bad = _Cred(rev="r7"), _Cred(rev="r8", ok=False)
        route = respx_mock.post(_URL).mock(return_value=httpx.Response(st, text="no"))
        with pytest.raises(comp.UtilityCompletionError) as e1:
            await _call(credentials=cred)
        with pytest.raises(comp.UtilityCompletionError) as e2:
            await _call(credentials=bad)
        assert (e1.value.status, e1.value.rejection, e2.value.status) == (st, exp, st)
        assert cred.rejections == [("r7", exp)] and bad.rejections == []
        assert route.call_count == 2
        route.reset()
    budget, pricing = CompletionSpendBudget(max_price=0.001), CompletionPricing(10, 20)
    pool = HttpTransportPool()
    try:
        route = respx_mock.post(_URL).mock(return_value=_sse("done"))
        rep = await _call(pool=pool, budget=budget, pricing=pricing)
        with pytest.raises(comp.UtilityCompletionError) as denied:
            await _call(budget=budget, pricing=pricing)
        assert rep.text == "done" and route.call_count == 1 and not pool.is_closed
        cause = denied.value.__cause__
        assert isinstance(cause, comp.CompletionBudgetDenied)
        assert cause.reason == "price_limit"
    finally:
        await pool.aclose()
    g1, g2 = (asyncio.Event(), asyncio.Event()), (asyncio.Event(), asyncio.Event())
    r1 = httpx.Response(200, headers=_HDR, stream=_Stream((), gate=g1))
    r2 = httpx.Response(200, headers=_HDR, stream=_Stream((), gate=g2))
    r3 = _sse("one ", "two ", "three ", "four", delay=0.06)
    respx_mock.post(_URL).mock(side_effect=[r1, r2, r3])
    with pytest.raises(comp.UtilityCompletionError) as to:
        await _call(t=0.12)
    g1[1].set()
    assert isinstance(to.value.__cause__, TimeoutError)
    task = asyncio.create_task(_call())
    await asyncio.wait_for(g2[0].wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    g2[1].set()
    assert (await _call(t=0.12, idle=0.5)).text == "one two three four"


@pytest.mark.asyncio
async def test_errors_bedrock_and_local_harness_isolation(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter
) -> None:
    gen = {"api_base": "", "api_key_env_var": "", "backend": vt.Backend.GENERIC}
    bad_style = _prov("bad", **gen, api_style="custom")
    with pytest.raises(comp.UtilityCompletionError, match="not supported"):
        await _call(provider=bad_style, model=_mod("m", "bad"))
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    b = _prov("b", **gen, api_style="bedrock-anthropic", region="us-east-1")
    aws = SimpleNamespace(access_key_id="A", secret_access_key="S", session_token=None)
    with pytest.raises(comp.UtilityCompletionError, match="Dynamic AWS credentials"):
        await _call(provider=b, model=_mod("c", "b"), credentials=_Cred(None, aws=aws))
    pfx = "mistralai_vibe_local_harness"
    for m in [k for k in sys.modules if k == pfx or k.startswith(f"{pfx}.")]:
        monkeypatch.setitem(sys.modules, m, None)
    monkeypatch.setitem(sys.modules, pfx, None)
    monkeypatch.setitem(sys.modules, f"{pfx}.vibe", None)
    respx_mock.post(_URL).mock(return_value=_sse("isolated"))
    assert (await _call()).text == "isolated"


@pytest.mark.asyncio
@pytest.mark.parametrize("session_credential", [False, True])
async def test_a_vertex_utility_call_sends_the_app_servers_google_token(
    session_credential: bool,
) -> None:
    """*Prepare*: A utility call on a Vertex AI provider, with no Session
        credential, then with one.
    *Do*: Build the credential its completion sends.
    *Assert*: Without one, the app server's Google token, not the runtime's
        own; with one, the Session's, as before.
    """
    # Prepare
    from vibe.app_server import _target_utility_completion as tuc, _vertex_credentials

    vertex = _prov(
        "v",
        backend=vt.Backend.GENERIC,
        api_key_env_var="",
        api_style="vertex-anthropic",
        project_id="a-project",
        region="us-east5",
    )
    tr = comp.CompletionTransport(5.0, 0.0, None, False, None, None)
    resolved = (
        SimpleNamespace(token="session", headers={}, revision="r")
        if session_credential
        else None
    )
    request = comp.UtilityCompletionRequest(
        provider=vertex,
        model=_mod("claude@1", "v"),
        messages=[vt.LLMMessage(role=vt.Role.user, content="hi")],
        max_tokens=64,
        metadata={},
        transport=tr,
        resolved_credential=resolved,
    )
    runner = tuc._TargetRunner(request, http_transport_pool=None)

    # Do
    credentials, _, _ = runner._build_credentials("vertex_anthropic")

    # Assert
    sent = credentials.for_completion(cast(Any, None))
    if session_credential:
        assert sent is runner
    else:
        assert sent is _vertex_credentials.GOOGLE_TOKEN_CREDENTIAL


@pytest.mark.asyncio
async def test_vertex_utility_call_forwards_extra_and_env_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server import _vertex_credentials

    monkeypatch.setattr(_vertex_credentials, "vertex_access_token", lambda: "adc-token")
    monkeypatch.setenv("VERTEX_PROJECT_HDR", "env-proj")
    vertex = _prov(
        "v",
        backend=vt.Backend.GENERIC,
        api_key_env_var="",
        api_style="vertex-anthropic",
        project_id="a-project",
        region="us-east5",
        extra_headers={"X-Static": "v1", "authorization": "Custom override"},
        env_http_headers={"x-project-id": "VERTEX_PROJECT_HDR"},
    )
    url = (
        "https://us-east5-aiplatform.googleapis.com/v1/projects/a-project"
        "/locations/us-east5/publishers/anthropic/models/claude@1:streamRawPredict"
    )
    with respx.mock(using="httpcore", assert_all_called=False) as router:
        route = router.post(url).mock(return_value=_sse(raw=_ANTHROPIC_SSE))
        reply = await _call(
            provider=vertex,
            model=_mod("claude@1", "v"),
            credentials=None,
            extra_headers=None,
        )
    req = route.calls.last.request
    assert reply.text == "claude-ok"
    assert req.headers.get_list("authorization") == ["Custom override"]
    assert (req.headers["x-static"], req.headers["x-project-id"]) == ("v1", "env-proj")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("project_id", "region", "named"),
    [
        ("example.com:a-project", "us-east5", "characters other than"),
        ("a-project", "US-EAST5", "characters other than"),
        ("", "us-east5", "without project_id or region"),
    ],
)
async def test_a_vertex_utility_call_the_target_runtime_cannot_make_is_refused_by_name(
    project_id: str, region: str, named: str
) -> None:
    """*Prepare*: A Vertex AI provider whose project_id or region the target
        runtime's config refuses, or lacks.
    *Do*: Run a utility call on it.
    *Assert*: It fails before any request, with an error naming the cause,
        as a target Session's start does.
    """
    # Prepare
    vertex = _prov(
        "v",
        backend=vt.Backend.GENERIC,
        api_key_env_var="",
        api_style="vertex-anthropic",
        project_id=project_id,
        region=region,
    )

    # Do
    with pytest.raises(comp.UtilityCompletionError) as refused:
        await _call(provider=vertex, model=_mod("claude@1", "v"))

    # Assert
    assert named in str(refused.value)
    assert "not supported on the target runtime" in str(refused.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raised", "reason"),
    [
        ("transport", "unavailable"),
        ("retryable", "unavailable"),
        ("no credentials", "missing"),
    ],
)
async def test_the_google_token_credential_waits_out_an_unreachable_google(
    monkeypatch: pytest.MonkeyPatch, raised: str, reason: str
) -> None:
    """*Prepare*: Minting the app server's Google token fails: Google could
        not be reached, a retryable refresh error, or no credentials.
    *Do*: Resolve the credential.
    *Assert*: The first two are unavailable, which the runtime waits out and
        retries, as its own Google credential does; no credentials is missing.
    """
    # Prepare
    from google.auth import exceptions as google_errors

    from vibe.app_server import _vertex_credentials as vc

    retryable = google_errors.RefreshError("try again")
    retryable._retryable = True
    errors = {
        "transport": google_errors.TransportError("no route to host"),
        "retryable": retryable,
        "no credentials": google_errors.DefaultCredentialsError("none found"),
    }

    def failing() -> str:
        raise errors[raised]

    monkeypatch.setattr(vc, "vertex_access_token", failing)

    # Do
    resolved = await vc.GOOGLE_TOKEN_CREDENTIAL.resolve()

    # Assert
    assert getattr(resolved, "reason", None) == reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "dropped"), [("http_unauthorized", True), ("http_forbidden", False)]
)
async def test_the_google_token_credential_drops_a_token_vertex_refuses(
    monkeypatch: pytest.MonkeyPatch, reason: Any, dropped: bool
) -> None:
    """*Prepare*: The app server's Google token cache holding a token.
    *Do*: Resolve the credential, then report a refusal of it.
    *Assert*: It sends the cached token as a bearer; a 401 drops it so the
        next call mints a new one, a 403 keeps it.
    """
    # Prepare
    from vibe.app_server import _vertex_credentials as vc

    class _Minted:
        valid = True
        token = "app-token"

    monkeypatch.setattr(vc.VERTEX_CREDENTIALS, "_credentials", _Minted())

    # Do
    resolved = await vc.GOOGLE_TOKEN_CREDENTIAL.resolve()
    await vc.GOOGLE_TOKEN_CREDENTIAL.reject(
        observed_revision=getattr(resolved, "revision", ""), reason=reason
    )

    # Assert
    assert getattr(resolved, "token", None) == "app-token"
    assert (vc.VERTEX_CREDENTIALS._credentials is None) is dropped


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("style", "model_name", "levels", "expected", "expected_text"),
    [
        ("mistral", "mistral-medium-latest", None, {"reasoning_effort": "none"}, "ok"),
        ("mistral", "mistral-large-4", None, {"reasoning_effort": "low"}, "ok"),
        (
            "mistral",
            "custom-unknown",
            ["high", "medium"],
            {"reasoning_effort": "medium"},
            "ok",
        ),
        ("openai", "gpt-5", None, {"reasoning_effort": "low"}, "ok"),
        (
            "anthropic",
            "claude-sonnet-4-5",
            None,
            {"thinking": {"type": "disabled"}},
            "claude-ok",
        ),
    ],
)
async def test_unset_thinking_matches_lowest_reasoning_on_wire(
    respx_mock: respx.MockRouter,
    style: str,
    model_name: str,
    levels: list[str] | None,
    expected: dict[str, Any],
    expected_text: str,
) -> None:
    if style == "mistral":
        provider, url, resp = _prov(), _URL, _sse("ok")
        router_ctx: Any = nullcontext(respx_mock)
    else:
        base, url, resp = (
            ("https://o.test/v1", "https://o.test/v1/chat/completions", _sse("ok"))
            if style == "openai"
            else (
                "https://a.test",
                "https://a.test/v1/messages",
                _sse(raw=_ANTHROPIC_SSE),
            )
        )
        provider = _prov(
            style,
            api_base=base,
            api_key_env_var="",
            backend=vt.Backend.GENERIC,
            api_style=style,
        )
        router_ctx = respx.mock(using="httpcore")
    model_kw: dict[str, Any] = {"thinking_levels": levels} if levels is not None else {}
    model = ModelConfig(
        name=model_name, provider=provider.name, alias=provider.name, **model_kw
    )
    with router_ctx as router:
        route = router.post(url).mock(return_value=resp)
        reply = await _call(provider=provider, model=model, extra_headers={})
    assert reply.text == expected_text
    body = json.loads(route.calls[0].request.content)
    for key, value in expected.items():
        actual = body.get(key)
        if isinstance(value, dict):
            assert isinstance(actual, dict) and value.items() <= actual.items()
        else:
            assert actual == value


@pytest.mark.asyncio
async def test_request_reasoning_override_applies_only_to_lowest(
    respx_mock: respx.MockRouter,
) -> None:
    route = respx_mock.post(_URL).mock(side_effect=[_sse("a"), _sse("b")])
    override = SimpleNamespace(levels=("high",), can_turn_off=False)
    model = _mod("mistral-medium-latest")
    await _call(model=model, reasoning=override, extra_headers={})
    await _call(
        model=model, request_thinking="lowest", reasoning=override, extra_headers={}
    )
    assert json.loads(route.calls[0].request.content)["reasoning_effort"] == "none"
    assert json.loads(route.calls[1].request.content)["reasoning_effort"] == "high"


@pytest.mark.asyncio
async def test_multi_turn_messages_preserve_roles_and_order_on_wire(
    respx_mock: respx.MockRouter,
) -> None:
    route = respx_mock.post(_URL).mock(return_value=_sse("answer"))
    messages = [
        vt.LLMMessage(role=vt.Role.system, content="System prompt."),
        vt.LLMMessage(role=vt.Role.user, content="First question"),
        vt.LLMMessage(role=vt.Role.assistant, content="First answer"),
        vt.LLMMessage(role=vt.Role.user, content="Follow-up question"),
    ]
    reply = await _call(messages=messages)
    assert reply.text == "answer"
    wire_messages = json.loads(route.calls[0].request.content)["messages"]
    assert [m["role"] for m in wire_messages] == ["system", "user", "assistant", "user"]
    assert "System prompt." in wire_messages[0]["content"]
    assert [m["content"] for m in wire_messages[1:]] == [
        "First question",
        "First answer",
        "Follow-up question",
    ]


@pytest.mark.asyncio
async def test_retry_budget_caps_multi_attempt_wait_on_429(
    respx_mock: respx.MockRouter,
) -> None:
    retries: list[Any] = []
    record = lambda notice: asyncio.sleep(0, retries.append(notice))

    route = respx_mock.post(_URL).mock(
        return_value=httpx.Response(429, text="rate limited")
    )
    with pytest.raises(comp.UtilityCompletionError) as exc:
        await _call(r=1.6, on_retry=record)
    assert exc.value.status == 429
    assert 2 <= route.call_count < 5
    assert sum(notice is not None for notice in retries) == route.call_count - 1
    assert retries[-1] is None

    for budget, headers in ((1.6, {"Retry-After": "60"}), (0.2, {})):
        route.reset()
        retries.clear()
        route.mock(
            return_value=httpx.Response(429, headers=headers, text="rate limited")
        )
        with pytest.raises(comp.UtilityCompletionError) as capped:
            await _call(r=budget, on_retry=record)
        assert capped.value.status == 429
        assert route.call_count == 1
        assert all(notice is None for notice in retries)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "kind", "status_code", "message", "details", "expected"),
    [
        pytest.param(
            _prov(),
            "provider",
            400,
            "The model provider request for model 'mistral-next' failed with HTTP status 400: temperature/top_p must be omitted or 1.0",
            {"reason": "invalid_request_message_error"},
            True,
            id="mistral-400-sampling",
        ),
        pytest.param(
            _prov(),
            "context_overflow",
            None,
            "The model provider request for model 'mistral-next' failed with HTTP status 400: Prompt too large",
            {"reason": "invalid_request_message_error"},
            False,
            id="context-overflow",
        ),
        pytest.param(
            _prov(),
            "provider",
            400,
            "The model provider request for model 'temperature-model' failed with HTTP status 400: Prompt too large",
            {"reason": "invalid_request_message_error"},
            False,
            id="model-name-not-detail",
        ),
        pytest.param(
            _prov(),
            "provider",
            400,
            "The model provider request for model 'mistral-next' failed with HTTP status 400: temperature/top_p must be omitted or 1.0",
            {"reason": "invalid_request_error"},
            False,
            id="other-reason",
        ),
        pytest.param(
            _prov(),
            "provider",
            400,
            "The model provider request for model 'mistral-next' failed with HTTP status 400: temperature/top_p must be omitted or 1.0",
            {"reason": "invalid_request_message_error", "code": "3054"},
            False,
            id="other-code",
        ),
        pytest.param(
            _prov(),
            "provider",
            422,
            "The model provider request for model 'mistral-next' failed with HTTP status 422: temperature/top_p must be omitted or 1.0",
            {"reason": "invalid_request_message_error"},
            False,
            id="other-status",
        ),
        pytest.param(
            _prov(
                "openai",
                backend=vt.Backend.GENERIC,
                api_style="openai",
                api_base="https://api.openai.test/v1",
            ),
            "provider",
            400,
            "The model provider request for model 'gpt-next' failed with HTTP status 400: temperature/top_p must be omitted or 1.0",
            {"reason": "invalid_request_message_error"},
            False,
            id="non-mistral-provider",
        ),
    ],
)
async def test_target_runner_marks_mistral_400_sampling_refusal_only(
    provider: ProviderConfig,
    kind: Any,
    status_code: int | None,
    message: str,
    details: Any,
    expected: bool,
) -> None:
    from mistralai.vibe.harness.runtime.completion.models import CompletionFailure
    from mistralai.vibe.harness.runtime.genai import (
        ModelOperationFailed,
        ModelOperationFinished,
    )

    from vibe.app_server._target_utility_completion import _TargetRunner

    tr = comp.CompletionTransport(5.0, 0.0, None, False, None, None)
    request = comp.UtilityCompletionRequest(
        provider=provider,
        model=_mod("mistral-next", provider.name),
        messages=[vt.LLMMessage(role=vt.Role.user, content="hi")],
        max_tokens=64,
        metadata={},
        transport=tr,
    )
    runner = _TargetRunner(request, http_transport_pool=None)
    runner.emit(
        ModelOperationFinished(
            action_id="a1",
            provider=provider.name,
            model="mistral-next",
            purpose="agent",
            attempt=1,
            outcome=ModelOperationFailed(
                failure=CompletionFailure(
                    kind=kind, message=message, status_code=status_code, details=details
                )
            ),
        )
    )
    with pytest.raises(comp.UtilityCompletionError) as exc:
        await runner._finalize("r1")
    assert exc.value.sampling_refused is expected


@pytest.mark.asyncio
async def test_target_smart_approve_retries_without_sampling_on_mistral_3051(
    respx_mock: respx.MockRouter,
) -> None:
    from uuid import uuid4

    from vibe.app_server.smart_approve._classifier import (
        ClassifierRoute,
        ModelClassifier,
    )
    from vibe.app_server.smart_approve._request import (
        ClassificationRequest,
        ClassificationVerdict,
    )

    model_name = f"mistral-next-target-{uuid4().hex[:8]}"
    safe_reply = '{"safe": true, "risk_level": "low", "user_authorization": "high", "reason": "ok"}'
    sampling_refused = {
        "object": "error",
        "message": "temperature/top_p must be omitted or 1.0",
        "type": "invalid_request_message_error",
        "param": None,
        "code": "3051",
    }
    sampled: list[bool] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        has_sampling = "temperature" in body or "top_p" in body
        sampled.append(has_sampling)
        if has_sampling:
            return httpx.Response(400, json=sampling_refused)
        return _sse(safe_reply)

    respx_mock.post(_URL).mock(side_effect=handle)
    tr = comp.CompletionTransport(5.0, 0.0, None, False, None, None)
    route = ClassifierRoute(
        model=_mod(model_name),
        provider=_prov(),
        credentials=cast(Any, _Cred()),
        session_model=_mod("other-session-model"),
        pricing=None,
        transport=tr,
        max_tokens=64,
        session_reasoning=None,
        completion_backend=TargetUtilityCompletionBackend(),
    )
    reports: Any = SimpleNamespace(
        request_metadata=lambda: {"call_type": "smart_approve"},
        affinity_id=lambda: None,
        request_sent=lambda **_kw: None,
        budget=lambda: None,
    )
    classifier = ModelClassifier(lambda: route, reports)
    req = ClassificationRequest("bash", {"command": "printf ok"}, "print", [], [], [])

    first = await classifier.classify(req)
    second = await classifier.classify(req)

    assert first.verdict == ClassificationVerdict.ALLOW
    assert second.verdict == ClassificationVerdict.ALLOW
    assert sampled == [True, False, False]
