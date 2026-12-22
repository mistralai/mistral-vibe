"""Idle subagents skip eager follow on open, read on demand, and re-attach on wake."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any
from weakref import ReferenceType, ref

from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime.observability import (
    ToolOperationCompleted,
    ToolOperationFinished,
)
import pytest

from mistralai_vibe_local_harness import protocol as hp
from mistralai_vibe_local_harness.session_api.app_server.session import (
    models as am,
    procedures as ap,
)
from mistralai_vibe_local_harness.vibe import (
    _local_actions,
    _session_api_extensions as ext,
    _session_api_transport as tr,
)
from tests.app_server import _session_api_harness as sah
from tests.stubs.subagent_programs import spawn_only
from vibe.app_server import (
    _process_services,
    _session_api_commands as cmds,
    _session_api_path as sap,
    _session_api_projection as sproj,
    _session_api_session as ss,
    _session_api_streams as sm,
    _session_hosts,
    _target_observations as tobs,
    _unified_harness_backend_adapter as bm,
    events as ev,
    models as md,
    protocol as pr,
)
from vibe.app_server._session_backend_port import SessionBackendEvent as BackendEvent

_WAKE_JSON = (
    '{"event_id":"99","emitted_at":1,"session_id":"__CID__","payload":'
    '{"type":"history_entry_added","entry":{"type":"tool_call","id":"e1",'
    '"index":0,"generation_status":"complete","created_at":1,"updated_at":1,'
    '"tool_call_id":"w1","tool_kind":"builtin","name":"agents.send_message",'
    '"arguments":{"agent_path":"../researcher"}}}}'
)


class _SpyTransport(tr.LocalSessionApiTransport):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.reads, self.streams, self.fail_reads = set[str](), set[str](), set[str]()
        self.open_streams: dict[str, int] = {}
        self.inject_cb: dict[str, am.ApprovalCallback] = {}
        self.fail_cb_tree, self.started, self.starting = False, True, False
        self.fail_stream_close, self.read_while_closing = set[str](), set[str]()
        self.hold_read: dict[str, asyncio.Event] = {}
        self.hold_close: dict[str, asyncio.Event] = {}
        self.compact_gate: tuple[asyncio.Event, asyncio.Event] | None = None

    async def request[ResultT: am.SessionModel](
        self, method: str, params: am.SessionModel, result_type: type[ResultT]
    ) -> ResultT:
        if self.fail_cb_tree and method == "app_server/session/callbacks/tree":
            raise RuntimeError("callbacks/tree unavailable")
        if method == "app_server/session/compact" and self.compact_gate is not None:
            started, release = self.compact_gate
            self.compact_gate = None
            started.set()
            await release.wait()
            raise RuntimeError("compact refused")
        return await super().request(method, params, result_type)

    async def read_with_extensions(
        self, params: ap.SessionReadParams
    ) -> tuple[ap.SessionReadResponse, ext.VibeSessionReadResponse]:
        sid = params.session_id
        if self.open_streams.get(sid, 0) > 0:
            self.read_while_closing.add(sid)
        if (gate := self.hold_read.pop(sid, None)) is not None:
            await gate.wait()
        if sid in self.fail_reads:
            self.fail_reads.discard(sid)
            raise RuntimeError("transient read failure")
        self.reads.add(sid)
        read, rx = await super().read_with_extensions(params)
        if (cb := self.inject_cb.pop(sid, None)) is not None:
            st = read.state.model_copy(update={"active_callbacks": [cb]})
            read = read.model_copy(update={"state": st})
        return read, rx

    async def read_stream(
        self, params: ap.EventsReadParams
    ) -> AsyncIterator[ext.StreamBatch]:
        sid = params.session_id
        self.streams.add(sid)
        self.open_streams[sid] = self.open_streams.get(sid, 0) + 1
        try:
            async for batch in super().read_stream(params):
                yield batch
        finally:
            if (gate := self.hold_close.pop(sid, None)) is not None:
                await gate.wait()
            self.open_streams[sid] -= 1
            if sid in self.fail_stream_close:
                self.fail_stream_close.discard(sid)
                raise RuntimeError("stale")


def _spawn_js(*names: str, send: str = "") -> str:
    body = (
        f'await tools.agents.send_message({{agent_path: "/root/{names[0]}", message: {json.dumps(send)}}});'
        if send
        else f'for (const n of {json.dumps(list(names))}) await tools.agents.spawn({{name: n, instructions: "Brief.", message: "hi"}});'
    )
    return (
        f"async function main() {{ {body}"
        " for (let i = 0; i < 150; i++) { const {agents} = await tools.agents.list({});"
        f' if (agents.length >= {len(names)} && agents.every((a) => a.status !== "running")) break;'
        ' await tools.self.sleep({seconds: 0.05}); } return "done"; }'
    )


def _done(s: list[BackendEvent]) -> int:
    return sum(isinstance(e.event, ev.TurnCompleted) for e in s if not e.child_session)


def _cevs(seen: list[BackendEvent], cid: str) -> list[BackendEvent]:
    def match(e: object) -> bool:
        if isinstance(e, ev.SessionSnapshot):
            return e.state.session.id == cid
        return isinstance(e, ev.HistoryEntryAdded) and e.entry.session_id == cid

    return [e for e in seen if e.child_session and match(e.event)]


def _stale(a: bm.UnifiedHarnessBackendAdapter, cid: str) -> None:
    a._child_listings[cid] = a._child_listings[cid].model_copy(update={"updated_at": 0})
    assert a._translated_state is not None
    a._translated_state = a._state_with_child_summaries(a._translated_state)


def _summary_hit(evs: list[BackendEvent], cid: str) -> bool:
    return any(
        isinstance(e.event, ev.ChildSessionUpdated) and e.event.child_session.id == cid
        for e in evs
    )


async def _turn(a: bm.UnifiedHarnessBackendAdapter, text: str) -> None:
    msg: list[md.ContentBlock] = [md.TextContentBlock(text=text)]
    await a.start_turn(pr.TurnStartParams(session_id=a.session_id, message=msg))


async def _open_target(
    stack: AsyncExitStack,
    h: sah.ApiAdapter,
    pre_wake: str | None = None,
    *,
    on_target: bool = False,
) -> tuple[_SpyTransport, bm.UnifiedHarnessBackendAdapter, list[BackendEvent]]:
    b, raw = h.adapter, h.runtime_session
    spy = _SpyTransport(raw, tr.session_api_view_of(raw), children=h.host._host)
    api = cmds.SessionApiCommands(
        b._session, h.host._host, transport=spy, on_target=on_target
    )
    kw: dict[str, Any] = {"api": api, "runtime_host": b.runtime_host, "host": None}
    kw["session_hosts"] = _session_hosts.NO_SESSION_HOSTS
    t = bm.UnifiedHarnessBackendAdapter(b._session, b._context, b._running, **kw)
    assert t._api_path is not None
    stack.push_async_callback(t._api_path.close)
    await (t._api_path.wake_child(pre_wake) if pre_wake else t.start_session_follower())
    sub = await t.subscribe(
        pr.SessionReadParams(session_id=b.session_id, history=pr.PageRequest(limit=50))
    )
    ctx = sah.ApiAdapter(h.host, t, sub, sub.events, raw)
    return spy, t, await stack.enter_async_context(sah.forwarding(ctx))


def _ts_call(action: Any, cid: str, code: str) -> Any:
    part = hp.RustCompletionResultToolCallPart(
        id=cid, name="run_typescript", arguments_json=json.dumps({"code": code})
    )
    return sah.model_answer(action, [part], finish_reason="tool_call")


@pytest.mark.asyncio
async def test_idle_subagent_open_read_wake_goal_and_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: _process_services.ProcessServices,
) -> None:
    calls, hold, held = 0, asyncio.Event(), asyncio.Event()

    async def complete(action: Any, *_a: Any, **_kw: Any) -> Any:
        nonlocal calls
        if action.turn_id and action.turn_id.startswith("child-"):
            return sah.model_answer(action, [hp.RustTextContentBlock(text="ok")])
        calls += 1
        if calls in {1, 4}:
            names = ("researcher", "writer") if calls == 1 else ("analyst",)
            return _ts_call(action, f"s-{calls}", _spawn_js(*names))
        if calls == 3:
            held.set()
            await hold.wait()
        return sah.model_answer(action, [hp.RustTextContentBlock(text="done")])

    monkeypatch.setattr(_local_actions, "execute_completion", complete)
    opts = pr.SessionOptions(cwd=str(tmp_path), auto_approve=True, trust_workspace=True)
    page = pr.PageRequest(limit=50)
    async with AsyncExitStack() as stack:
        h = await stack.enter_async_context(
            sah.api_adapter(tmp_path, process_services=process_services, options=opts)
        )
        root_id, raw = h.adapter.session_id, h.runtime_session
        rp = pr.SessionReadParams(session_id=root_id, history=page)
        async with sah.forwarding(h) as seed:
            await _turn(h.adapter, "go")
            await sah.until(lambda: _done(seed) >= 1)
        by_name = {
            c.name: c.id for c in (await h.adapter.read(rp)).state.child_sessions
        }
        res_id, wr_id = by_name["researcher"], by_name["writer"]

        # 1. Subscriber upgrade skips idle children; on-demand read does not pin.
        t_stack = await stack.enter_async_context(AsyncExitStack())
        spy, adapter, seen = await _open_target(t_stack, h)
        by_id = {c.id: c for c in (await adapter.read(rp)).state.child_sessions}
        assert res_id in by_id and by_id[wr_id].token_usage.total_tokens == 0
        assert not ({res_id, wr_id} & (spy.reads | spy.streams))
        cr = await adapter.read(pr.SessionReadParams(session_id=res_id, history=page))
        assert cr.state.history and cr.state.session.token_usage
        assert res_id not in spy.streams

        # 2. Goal baseline excludes pre-existing idle usage; reconnect keeps followed.
        goal = {"sessionId": root_id, "objective": "go", "tokenBudget": 10_000}
        await adapter.dispatch_extension("goal/set", goal)
        ap_inst = adapter._api_path
        assert ap_inst is not None and ap_inst._streams is not None
        await _turn(adapter, "t1")
        await held.wait()
        await ap_inst.wake_child(wr_id)
        await sah.until(lambda: wr_id in spy.streams and bool(_cevs(seen, wr_id)))
        hold.set()
        await sah.until(lambda: _done(seen) >= 1)
        g1 = (await adapter.read(rp)).state.session.goal
        assert g1 is not None and g1.tokens_used == 15

        spy.streams.clear()
        _stale(adapter, res_id)
        old_s, ap_inst._streams, b0 = ap_inst._streams, None, len(seen)
        assert await ap_inst._try_resume_stream(ap_inst._last_root_event_id or "0")
        await old_s.close()
        assert wr_id in spy.streams and res_id not in spy.streams
        await sah.until(lambda: _summary_hit(seen[b0:], res_id))
        assert not _cevs(seen[b0:], wr_id)
        _stale(adapter, res_id)
        s, b1 = ap_inst._streams, len(seen)
        assert s and await ap_inst._recover_children_once(s) == "ok"
        await sah.until(lambda: _summary_hit(seen[b1:], res_id))

        # 3. Relative sibling send_message wakes target with ordered reattach snapshot.
        cb = am.ApprovalCallback(id="cb-1", tool_call_id="tc-1", title="bash")
        spy.inject_cb[res_id], before = cb, len(seen)
        wake_ev = am.Event.model_validate_json(_WAKE_JSON.replace("__CID__", wr_id))
        assert ap_inst._streams is not None
        ap_inst._streams.add(sm.SessionBatch(wr_id, ext.StreamBatch(events=(wake_ev,))))
        await sah.until(lambda: len(_cevs(seen[before:], res_id)) >= 2)
        c0, c1 = _cevs(seen[before:], res_id)[:2]
        assert isinstance(c0.event, ev.SessionSnapshot) and c0.event_id is not None
        assert isinstance(c1.event, ev.HistoryEntryAdded) and c1.event_id is not None
        assert res_id in spy.streams and c0.event_id < c1.event_id

        # 4. Fast-finishing new child is charged 100% to active Goal.
        await _turn(adapter, "t2")
        await sah.until(lambda: _done(seen) >= 2)
        g2 = (await adapter.read(rp)).state.session.goal
        assert g2 is not None and g2.tokens_used == 60
        await t_stack.aclose()

        # 5. callbacks/tree fail-open/strict, retry recovery, and stream detach guards.
        spy = _SpyTransport(raw, tr.session_api_view_of(raw), children=h.host._host)
        await spy.open()
        errs: list[bool] = []
        fb = sm.SessionApiStreams(spy, on_child_error=lambda: errs.append(True))
        st = sm.SessionApiStreams(spy, strict=True)
        for c in (spy, fb, st):
            stack.push_async_callback(c.close)
        spy.fail_cb_tree, spy.fail_reads = True, {wr_id}
        r0 = await spy.read_with_extensions(ap.SessionReadParams(session_id=root_id))
        await fb.start(r0[0].last_event_id)
        assert res_id in spy.reads and wr_id not in spy.streams and errs
        errs.clear()
        spy.fail_cb_tree = False
        assert wr_id in await fb.active_subagents(include_new=True)
        assert await fb.add_child(wr_id) is not None
        assert await fb.unfollowed_children() == []
        await sah.until(lambda: spy.open_streams.get(wr_id, 0) == 1)
        empty = ext.StreamBatch(events=())
        fb.add(sm.SessionBatch(wr_id, empty))
        assert fb.detach_child(root_id) is None and fb.detach_child(wr_id) is None
        it = aiter(fb)
        assert (await anext(it)).session_id == wr_id
        assert not fb.has_queued_batches(wr_id)
        spy.hold_close[wr_id] = c_gate = asyncio.Event()
        spy.fail_stream_close.add(wr_id)
        spy.fail_reads.add(wr_id)
        finish = fb.detach_child(wr_id)
        assert finish and wr_id not in await fb.active_subagents(include_new=True)
        reattach = asyncio.create_task(fb.add_child(wr_id))
        await asyncio.sleep(0.02)
        waiter = asyncio.create_task(fb.wait_observed(wr_id, "never"))
        await asyncio.sleep(0)
        assert not reattach.done() and not waiter.done()
        c_gate.set()
        await finish()
        with pytest.raises(RuntimeError, match="transient read failure"):
            await reattach
        await asyncio.wait_for(waiter, timeout=1.0)
        assert await fb.add_child(wr_id) is not None
        await sah.until(lambda: spy.open_streams.get(wr_id) == 1)
        fb.add(sm.SessionBatch(root_id, empty))
        assert (await anext(it)).session_id == root_id and not errs
        assert wr_id not in spy.read_while_closing
        spy.fail_cb_tree = True
        with pytest.raises(RuntimeError, match="callbacks/tree unavailable"):
            await st.start("0")

        # 6. Mid-open wake_child pins one child; resume reattaches pending wake child.
        spy2, a2, seen2 = await _open_target(stack, h, pre_wake=wr_id)
        await sah.until(lambda: wr_id in spy2.streams and res_id not in spy2.streams)
        assert (ap2 := a2._api_path) and ap2._streams
        old_s2, ap2._streams, b2 = ap2._streams, None, len(seen2)
        await ap2.wake_child(res_id)
        assert await ap2._try_resume_stream(ap2._last_root_event_id or "0")
        await old_s2.close()
        await sah.until(lambda: bool(_cevs(seen2[b2:], res_id)))
        c_re = _cevs(seen2[b2:], res_id)[0].event
        assert isinstance(c_re, ev.SessionSnapshot) and not _cevs(seen2[b2:], wr_id)


def test_target_telemetry_facts_tracks_pending_compaction() -> None:
    f = bm._TargetTelemetryFacts()
    f.called("c1", "m1", 500)
    f.ran("c1", "r1")
    f.ran("c2", "r2")
    f.approve("c1", "r1", bm._TargetApproval("execute", "always", "config"))
    f.compacted(tobs.CompactionRecord("c1", "t1", "cmp-1", {}, True, 1000, None))
    assert f.first_attempt("c1", "a1") and f.has_unreported_for("c1")
    f.discard_unreported_for("c1")
    assert not f.has_unreported_for("c1") and f.has_unreported_for("c2")
    assert f.model("c1") == "m1" and not f.first_attempt("c1", "a1")
    f.compacted(tobs.CompactionRecord("c1", "t2", "cmp-2", {}, True, 1000, None))
    c = f.take_compaction("history:cmp-2")
    assert c and c.context_tokens_before == 500 and not f.has_unreported_for("c1")


@dataclass
class _EvictionTarget:
    host: sah.ApiAdapter
    spy: _SpyTransport
    adapter: bm.UnifiedHarnessBackendAdapter
    seen: list[BackendEvent]
    path: sap.SessionApiPath
    observations: tobs.TargetObservations
    target_stack: AsyncExitStack
    tasks_before: set[asyncio.Task[Any]]
    seq: int = 0

    def push(self, session_id: str, *items: Any) -> None:
        assert self.path._streams is not None
        self.seq += 1
        events = tuple(
            x
            if isinstance(x, am.Event | ext.VibeExtensionEvent)
            else am.Event(
                event_id=f"p-{self.seq}-{i}",
                emitted_at=1,
                session_id=session_id,
                payload=x,
            )
            for i, x in enumerate(items)
        )
        self.path._streams.add(
            sm.SessionBatch(session_id, ext.StreamBatch(events=events))
        )


async def _open_eviction_target(
    stack: AsyncExitStack,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: _process_services.ProcessServices,
) -> _EvictionTarget:
    opts = pr.SessionOptions(cwd=str(tmp_path), auto_approve=True, trust_workspace=True)
    h = await stack.enter_async_context(
        sah.api_adapter(tmp_path, process_services=process_services, options=opts)
    )
    obs, queue = tobs.TargetObservations(), tobs.TargetObservationQueue()
    obs.follow(h.adapter.session_id, queue, host_context=lambda: {})
    monkeypatch.setattr(h.adapter._session, "observations", queue, raising=False)
    monkeypatch.setattr(h.adapter._session, "image_source_roots", (), raising=False)
    tasks_before = asyncio.all_tasks()
    target_stack = await stack.enter_async_context(AsyncExitStack())
    spy, adapter, seen = await _open_target(target_stack, h, on_target=True)
    assert adapter._api_path is not None
    return _EvictionTarget(
        h, spy, adapter, seen, adapter._api_path, obs, target_stack, tasks_before
    )


@pytest.mark.asyncio
async def test_live_eviction_and_goal_reattach(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: _process_services.ProcessServices,
) -> None:
    monkeypatch.setattr(sap, "CHILD_IDLE_EVICTION_GRACE_S", 0.06)
    root_n, child_n = 0, 0
    r4_go, r4_rel = asyncio.Event(), asyncio.Event()

    async def complete(action: Any, *_a: Any, **_kw: Any) -> Any:
        nonlocal root_n, child_n
        if action.turn_id and action.turn_id.startswith("child-"):
            child_n += 1
            parts: list[Any] = [hp.RustTextContentBlock(text=f"c{child_n}")]
            if child_n > 1:
                return sah.model_answer(action, parts)
            z = hp.RustTokenUsage(input_tokens=0, output_tokens=0, total_tokens=0)
            res = hp.RustCompletionResult(parts=parts, finish_reason="stop", usage=z)
            return hp.RustCompletionSucceededEvent(
                action_id=action.action_id, result=res
            )
        root_n += 1
        if root_n in {1, 3, 5}:
            send = "" if root_n == 1 else f"w{root_n}"
            return _ts_call(action, f"tc-{root_n}", _spawn_js("researcher", send=send))
        if root_n == 7:
            r4_go.set()
            await r4_rel.wait()
        return sah.model_answer(action, [hp.RustTextContentBlock(text="ok")])

    monkeypatch.setattr(_local_actions, "execute_completion", complete)
    page = pr.PageRequest(limit=50)
    async with AsyncExitStack() as stack:
        target = await _open_eviction_target(
            stack, tmp_path, monkeypatch, process_services
        )
        h, adapter, seen = target.host, target.adapter, target.seen
        root_id = adapter.session_id
        rp = pr.SessionReadParams(session_id=root_id, history=page)

        # Spawn zero-token child; evicts after grace and drops its history projection.
        projections: dict[str, ReferenceType[sproj.ApiHistoryProjection]] = {}
        commit_child = target.path._commit_child_state_locked

        def record_projection(
            child_id: str, state: ss.ApiSessionState, *, has_history: bool
        ) -> md.PublicSession | None:
            projections.setdefault(child_id, ref(state.history_projection))
            return commit_child(child_id, state, has_history=has_history)

        # Capture at adoption: the child may already be evicted when the root finishes.
        monkeypatch.setattr(
            target.path, "_commit_child_state_locked", record_projection
        )
        await _turn(adapter, "spawn")
        await sah.until(lambda: _done(seen) >= 1)
        res_id = (await adapter.read(rp)).state.child_sessions[0].id
        target.observations.adopt(res_id, root_id)

        def n_open() -> int:
            return target.spy.open_streams.get(res_id, 0)

        await sah.until(
            lambda: (
                res_id in projections
                and n_open() == 0
                and projections[res_id]() is None
            )
        )
        cr_p = pr.SessionReadParams(session_id=res_id, history=page)
        assert (await adapter.read(cr_p)).state.history and n_open() == 0

        # Set Goal; two wakes preserve monotonic event_id and exact Goal tokens.
        async def _goal_tok() -> int:
            g = (await adapter.read(rp)).state.session.goal
            assert g is not None
            return g.tokens_used

        goal = {"sessionId": root_id, "objective": "go", "tokenBudget": 10_000}
        await adapter.dispatch_extension("goal/set", goal)
        prev_ev = 0
        for turn_no, exp_tok in ((2, 45), (3, 90)):
            before = len(seen)
            await _turn(adapter, f"wake-{turn_no}")
            await sah.until(lambda n=turn_no: _done(seen) >= n and n_open() == 0)
            evs = _cevs(seen[before:], res_id)
            ids = [e.event_id for e in evs if e.event_id is not None]
            assert evs and isinstance(evs[0].event, ev.SessionSnapshot)
            assert ids[0] > prev_ev and ids == sorted(set(ids))
            prev_ev = ids[-1]
            assert await _goal_tok() == exp_tok
            assert (await adapter.read(cr_p)).last_event_id >= prev_ev

        # Publish the matching tool call, then let its follower evict before the result.
        wake_root = _WAKE_JSON.replace("__CID__", root_id).replace("../", "/root/")
        wake_call = am.Event.model_validate_json(wake_root)
        streams = target.path._streams
        assert streams is not None
        target.push(root_id, wake_call)
        await sah.until(lambda: streams.is_observed(root_id, wake_call.event_id))
        await sah.until(lambda: res_id not in target.path._states and n_open() == 0)

        # The child finishes before the tool result reattaches its follower.
        try:
            await _turn(adapter, "wake-delayed")
            await r4_go.wait()
            msg = await h.host._host.message_idle_child(root_id, res_id, "fast")
            child = h.host._host.live_child(root_id, res_id)
            assert msg.outcome == "started" and child is not None
            await sah.until(lambda: child_n >= 4 and child.active_turn_id is None)
            assert n_open() == 0
            before = len(seen)
            wk_m = {
                "generation_status": "complete",
                "created_at": 1,
                "updated_at": 1,
                "tool_call_id": "w1",
                "name": "agents.send_message",
            }
            wk_r = am.ToolResultHistoryEntry(
                id="wr1", index=80, result={"ok": True}, **wk_m
            )
            target.push(root_id, am.HistoryEntryCompletedEvent(entry=wk_r))
            await sah.until(
                lambda: _summary_hit(seen[before:], res_id) and n_open() == 0
            )
            evs4 = _cevs(seen[before:], res_id)
            assert evs4 and evs4[0].event_id is not None and evs4[0].event_id > prev_ev
            assert await _goal_tok() == 105
        finally:
            r4_rel.set()
        await sah.until(lambda: _done(seen) >= 4)
        assert await _goal_tok() >= 120


@pytest.mark.asyncio
async def test_live_eviction_guards_and_compaction_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: _process_services.ProcessServices,
) -> None:
    monkeypatch.setattr(sap, "CHILD_IDLE_EVICTION_GRACE_S", 0.06)
    spawned = False

    async def complete(action: Any, *_a: Any, **_kw: Any) -> Any:
        nonlocal spawned
        if not spawned and not (action.turn_id and action.turn_id.startswith("child-")):
            spawned = True
            return _ts_call(action, "spawn", spawn_only("researcher", "hi"))
        return sah.model_answer(action, [hp.RustTextContentBlock(text="ok")])

    monkeypatch.setattr(_local_actions, "execute_completion", complete)
    async with AsyncExitStack() as stack:
        target = await _open_eviction_target(
            stack, tmp_path, monkeypatch, process_services
        )
        spy, adapter, obs = target.spy, target.adapter, target.observations
        root_id = adapter.session_id
        rp = pr.SessionReadParams(session_id=root_id, history=pr.PageRequest(limit=50))
        await _turn(adapter, "spawn")
        await sah.until(lambda: _done(target.seen) >= 1)
        res_id = (await adapter.read(rp)).state.child_sessions[0].id
        await target.host.host._host.wait_for_children_settled(root_id)
        obs.adopt(res_id, root_id)

        def n_open() -> int:
            return spy.open_streams.get(res_id, 0)

        async def _wake() -> None:
            await target.path.wake_child(res_id)
            await sah.until(lambda: n_open() == 1)

        async def _stay(delay: float = 0.09) -> None:
            await asyncio.sleep(delay)
            assert n_open() == 1

        cb = am.ApprovalCallback(id="cb-h", tool_call_id="tcb", title="bash")
        proc = am.BackgroundProcess(
            process_id="p1", command="sleep 10", status="running", started_at=1
        )
        done_p = proc.model_copy(update={"status": "completed", "exit_code": 0})
        await _wake()
        target.push(res_id, am.BackgroundProcessesUpdatedEvent(processes=[proc]))
        await _stay()
        obs.remember_turn(res_id, "t-obs")
        ok = ToolOperationCompleted(result=core_protocol.ToolSuccessResult())

        def _emit_tool(
            cid: str, name: str = "file_system.read_file", core: bool = False
        ) -> None:
            kw: dict[str, Any] = dict(
                action_id=cid,
                call_id=cid,
                turn_id="t-obs",
                tool_name=name,
                category="runtime_builtin",
                duration_seconds=0.1,
                outcome=ok,
                executed_by_core=core,
            )
            obs.emit(ToolOperationFinished(**kw))
            adapter._drain_target_observations()

        _emit_tool("c-ts", "run_typescript", True)
        _emit_tool("c-sp", "agents.spawn")
        _emit_tool("c-rd")
        target.push(res_id, am.BackgroundProcessesUpdatedEvent(processes=[done_p]))
        await _stay(0.08)
        m: dict[str, Any] = {
            "generation_status": "complete",
            "created_at": 1,
            "updated_at": 1,
        }
        rd = {**m, "tool_call_id": "c-rd", "name": "file_system.read_file"}
        tc = am.ToolCallHistoryEntry(
            id="rc1", index=50, tool_kind="builtin", arguments={"path": "a.py"}, **rd
        )
        tr_e = am.ToolResultHistoryEntry(id="rr1", index=51, result={"ok": True}, **rd)
        target.push(
            res_id,
            am.HistoryEntryAddedEvent(entry=tc),
            am.HistoryEntryCompletedEvent(entry=tr_e),
        )
        facts = adapter._target_facts
        await sah.until(lambda: not facts.has_unreported_for(res_id))
        # Late observation for recorded tool drains on repeat completion; orphan evicts after 1 retry.
        _emit_tool("c-rd")
        assert facts.has_unreported_for(res_id)
        tr2 = tr_e.model_copy(update={"result": {"ok": 2}})
        target.push(res_id, am.HistoryEntryCompletedEvent(entry=tr2))
        await sah.until(lambda: not facts.has_unreported_for(res_id))
        assert n_open() == 1
        _emit_tool("c-orphan")
        assert facts.has_unreported_for(res_id)
        await sah.until(lambda: n_open() == 0 and not facts.has_unreported_for(res_id))

        # Compaction drain protects held child callback while root batch awaits I/O.
        await _wake()
        c_go, c_rel, d_gate = asyncio.Event(), asyncio.Event(), asyncio.Event()
        spy.compact_gate, spy.hold_read["pending-child"] = (c_go, c_rel), d_gate
        spy.fail_reads.add("pending-child")
        cmp_t = asyncio.create_task(
            adapter.compact(pr.SessionCompactParams(session_id=root_id))
        )
        try:
            await c_go.wait()
            sub_ev = ext.VibeExtensionEvent(
                event_id="e-sub",
                emitted_at=1,
                session_id=root_id,
                type=ext.SUBAGENT_REGISTERED,
                data={"sessionId": "pending-child"},
            )
            target.push(root_id, sub_ev)
            target.push(res_id, am.CallbackOpenedEvent(callback=cb))
            await asyncio.sleep(0.02)
            c_rel.set()
            with pytest.raises((RuntimeError, bm.SessionBackendError)):
                await cmp_t
            await _stay()
        finally:
            c_rel.set()
            d_gate.set()
            if not cmp_t.done():
                cmp_t.cancel()
                with suppress(asyncio.CancelledError):
                    await cmp_t
        await _stay()
        monkeypatch.setattr(sap, "CHILD_IDLE_EVICTION_GRACE_S", 0.08)
        target.push(res_id, am.CallbackResolvedEvent(callback_id="cb-h"))

        # Activity and wake tool-call each reset the grace timer before eviction; clean close.
        await asyncio.sleep(0.05)
        target.push(res_id, am.BackgroundProcessesUpdatedEvent(processes=[done_p]))
        await _stay(0.05)
        wake_root = _WAKE_JSON.replace("__CID__", root_id).replace("../", "/root/")
        target.push(root_id, am.Event.model_validate_json(wake_root))
        await _stay(0.05)
        await sah.until(lambda: n_open() == 0)

        await _wake()
        # Check before host shutdown can end any leaked followers.
        await target.target_stack.aclose()
        pfx = ("session-api-child-evict-", "session-api-stream-")
        leaked = [
            t
            for t in asyncio.all_tasks() - target.tasks_before
            if not t.done() and t.get_name().startswith(pfx)
        ]
        assert not any(spy.open_streams.values()) and not leaked


@pytest.mark.asyncio
async def test_local_eviction_clears_stale_execution_metadata_in_place(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: _process_services.ProcessServices,
) -> None:
    monkeypatch.setattr(sap, "CHILD_IDLE_EVICTION_GRACE_S", 0.05)
    calls = 0

    async def complete(action: Any, *_a: Any, **_kw: Any) -> Any:
        nonlocal calls
        if action.turn_id and action.turn_id.startswith("child-"):
            return sah.model_answer(action, [hp.RustTextContentBlock(text="ok")])
        calls += 1
        if calls == 1:
            return _ts_call(action, "spawn-1", _spawn_js("researcher"))
        return sah.model_answer(action, [hp.RustTextContentBlock(text="done")])

    monkeypatch.setattr(_local_actions, "execute_completion", complete)
    opts = pr.SessionOptions(cwd=str(tmp_path), auto_approve=True, trust_workspace=True)
    async with sah.api_adapter(
        tmp_path, process_services=process_services, options=opts
    ) as h:
        adapter, api_path = h.adapter, h.adapter._api_path
        assert api_path is not None and not api_path.commands.on_target
        rp = pr.SessionReadParams(
            session_id=adapter.session_id, history=pr.PageRequest(limit=50)
        )
        async with sah.forwarding(h) as seen:
            await _turn(adapter, "spawn")
            await sah.until(lambda: _done(seen) >= 1)
            res_id = (await adapter.read(rp)).state.child_sessions[0].id
            await sah.until(lambda: res_id not in api_path._states)
            child = h.host._host.live_child(adapter.session_id, res_id)
            assert child is not None
            meta = child._runtime_for_host()._execution_metadata
            assert child._execution_metadata is meta
            meta["stale-entry"] = ("stale-model", None, None)
            assert api_path._has_pending_child_work(res_id)
            monkeypatch.setattr(sap, "CHILD_IDLE_EVICTION_GRACE_S", 0.15)
            await api_path.wake_child(res_id)
            assert res_id in api_path._states
            await asyncio.sleep(0.21)
            assert res_id in api_path._states and "stale-entry" in meta
            await sah.until(lambda: res_id not in api_path._states)
            assert meta == {} and child._execution_metadata is meta
            assert child._runtime_for_host()._execution_metadata is meta
            assert not api_path._has_pending_child_work(res_id)
            assert api_path._streams is not None
            assert res_id not in await api_path._streams.active_subagents()
            assert res_id not in await api_path._streams.active_subagents(
                include_new=True
            )
