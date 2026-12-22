"""Behavior-level caller tests for target-runtime utility LLM completions."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness import vibe as lv
from mistralai_vibe_local_harness.vibe import _utility_completion as local_util
from tests.app_server._runtime_hosts import LocalTestRuntime
from tests.app_server._session_api_harness import api_adapter
from tests.app_server.test_unified_harness_backend_adapter import _RecordingSession
from tests.conftest import build_test_vibe_config
from tests.stubs.fake_utility_completion import FakeUtilityCompletion
from vibe.app_server import (
    _runtime as rt_mod,
    _session_hosts as sh,
    _target_utility_completion as tc,
    _unified_harness_backend_adapter as uha,
    _worktree_session as ws,
    protocol as ap,
)
from vibe.app_server.smart_approve import _classifier as sa_cls, _request as sa_req
from vibe.core.config import ProviderConfig
from vibe.core.git.worktree import naming_model as nm
from vibe.core.llm import (
    completion as comp,
    model_probe as mp,
    utility_completion as uc,
)
from vibe.core.llm.completion_budget import CompletionSpendBudget
from vibe.core.types import Backend
from vibe.utils.session_environment import SessionEnvironment, using_session_environment

_SAFE = '{"safe":true,"risk_level":"low","user_authorization":"high","reason":"ok"}'
_REAL_PROBE = mp._probe
_NOOP = lambda *_a, **_k: None
_NS = lambda: SimpleNamespace(on_auth_required=None)


class _TargetRuntime(LocalTestRuntime):
    runtime_type: Any = property(lambda _: "target")


class _TargetSession(_RecordingSession):
    def __init__(self, cwd: str) -> None:
        super().__init__()
        self.cwd, self.mcp, self.connectors = cwd, _NS(), _NS()


def _record(m: pytest.MonkeyPatch, *replies: str) -> list[tuple[Any, Any, Any]]:
    async def _forbid(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Target caller must not invoke local harness")

    for mod in (lv, local_util):
        m.setattr(mod, "execute_utility_completion", _forbid)
    rem, calls = list(replies), []

    async def _fake(
        self: tc.TargetUtilityCompletionBackend, request: comp.UtilityCompletionRequest
    ) -> comp.UtilityReply:
        calls.append((self.http_transport_pool, request.budget, request.pricing))
        text = rem.pop(0) if rem else "ok"
        if request.on_text is not None:
            await request.on_text(text)
        return comp.UtilityReply(text, comp.UtilityTokenUsage(4, 2, 6), "stop")

    m.setattr(tc.TargetUtilityCompletionBackend, "complete_once", _fake)
    return calls


def _patch_flag(m: pytest.MonkeyPatch, flag: bool) -> None:
    async def _load(**_kw: Any) -> Any:
        c = build_test_vibe_config(experimental_target_runtime=flag)
        return SimpleNamespace(config=c)

    m.setattr(nm, "build_default_orchestrator", _load)


async def _narration(adp: Any, sid: str) -> str | None:
    pay = {"sessionId": sid, "userMessage": "fix", "assistantText": "Done."}
    res = await adp.dispatch_extension("narration/summarize", pay)
    assert isinstance(res.response, ap.NarrationSummarizeResponse)
    return res.response.summary


@pytest.mark.asyncio
async def test_sessionless_target_callers_probe_and_worktree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.delenv("VIBE_DISABLE_UTILITY_MODEL_PROBE", raising=False)
    monkeypatch.setattr(mp, "_probe", _REAL_PROBE)
    cache = mp.ModelAvailabilityCache(source=mp.CompletionProbeSource())
    monkeypatch.setattr(uc, "MODEL_AVAILABILITY", cache)
    tp = object()
    backend = tc.TargetUtilityCompletionBackend(http_transport_pool=tp)
    fake_hp: Any = SimpleNamespace(target=tp)
    calls = _record(monkeypatch, "pong", "auto-name")
    url, env = "https://custom.mistral.example/v1", "MISTRAL_API_KEY"
    p_d: dict[str, Any] = {"name": "mistral", "api_base": url, "api_key_env_var": env}
    cfg = build_test_vibe_config(
        providers=[ProviderConfig(**p_d, backend=Backend.MISTRAL)]
    )
    await uc.ensure_utility_models_probed(cfg, completion_backend=backend)
    _patch_flag(monkeypatch, True)
    name = await nm.suggest_worktree_name(
        "auto",
        cwd=tmp_path,
        completion_backend=lambda c: ws.worktree_completion_backend_for_config(
            c, http_pool=fake_hp
        ),
    )
    assert name == "auto-name" and calls == [(tp, None, None)] * 2


@pytest.mark.asyncio
async def test_process_smart_approve_and_narration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: Any
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    proc = rt_mod.HarnessProcess(services=process_services)
    opts = ap.SessionOptions(cwd=str(tmp_path))
    t_ctx = await proc.build_unified_session_context(opts, runtime_type="target")
    l_ctx = await proc.build_unified_session_context(opts, runtime_type="local")
    deriv = t_ctx.derive(uha.UnifiedSessionSettings())
    l_sa = l_ctx.derive(uha.UnifiedSessionSettings()).smart_approve
    assert deriv.smart_approve.route and l_sa.route
    t_rt, l_rt = deriv.smart_approve.route(), l_sa.route()
    hp = process_services.http_pool
    assert isinstance(
        t_ctx.utility_completion_backend, tc.TargetUtilityCompletionBackend
    )
    assert t_ctx.utility_completion_backend.http_transport_pool is hp.target
    assert l_ctx.utility_completion_backend is None
    assert t_rt.completion_backend is t_ctx.utility_completion_backend
    assert l_rt.completion_backend is None
    assert l_rt.transport.http_transport_pool is hp.local
    budget = CompletionSpendBudget(max_price=5.0)
    calls = _record(monkeypatch, _SAFE, "Target summary.")
    rkw = {"request_metadata": lambda: {"call_type": "smart_approve"}}
    rkw |= {"affinity_id": _NOOP, "request_sent": _NOOP, "budget": lambda: budget}
    rep: Any = SimpleNamespace(**rkw)
    req = sa_req.ClassificationRequest("bash", {"command": "ls"}, "list", [], [], [])
    verdict = await sa_cls.ModelClassifier(lambda: t_rt, rep).classify(req)
    assert verdict.verdict == sa_req.ClassificationVerdict.ALLOW
    assert calls[0] == (hp.target, budget, t_rt.pricing)
    sess = _TargetSession(str(tmp_path))
    adp = uha.UnifiedHarnessBackendAdapter(
        cast(Any, sess),
        t_ctx,
        deriv,
        runtime_host=_TargetRuntime(),
        session_hosts=sh.NO_SESSION_HOSTS,
    )
    assert await _narration(adp, sess.session_id) == "Target summary."
    assert calls[-1] == (hp.target, None, None)


@pytest.mark.asyncio
async def test_local_fallback_stays_on_local_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: Any
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")

    async def _forbid(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Local path must not invoke target utility completion")

    monkeypatch.setattr(tc.TargetUtilityCompletionBackend, "complete_once", _forbid)
    l_calls = FakeUtilityCompletion("local-branch", "Local summary.").install(
        monkeypatch
    )
    fake_hp: Any = SimpleNamespace(target=object())
    _patch_flag(monkeypatch, True)
    env = SessionEnvironment(vars={"MISTRAL_API_KEY": "k"})
    with using_session_environment(env):
        got_name = await nm.suggest_worktree_name(
            "env",
            cwd=tmp_path,
            completion_backend=lambda c: ws.worktree_completion_backend_for_config(
                c, http_pool=fake_hp
            ),
        )
        assert got_name == "local-branch"
    async with api_adapter(tmp_path, process_services=process_services) as l_api:
        got = await _narration(l_api.adapter, l_api.adapter.session_id)
        assert got == "Local summary."
    hp = process_services.http_pool
    assert [r.config.http_transport_pool for r in l_calls.requests] == [None, hp.local]
