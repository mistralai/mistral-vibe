from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from typing import Any, cast

import pytest

from scripts.perf import shared, shared_probe, shared_subagents as subs
from scripts.perf.launch import Launcher, Variant
from tests.scripts.perf.test_perf_shared import _run_isolated_probe


def _snapshot(
    *, footprint: float, objects: int, backends: int, traced: float | None = None
) -> dict[str, Any]:
    return {
        "phys_footprint_mib": footprint,
        "phys_footprint_after_relief_mib": footprint - 5,
        "resident_mib": footprint + 20,
        "traced_mib": traced,
        "gc_objects": objects,
        "threads": 10,
        "open_fds": 20,
        "class_counts": {"UnifiedHarnessSessionBackend": backends} if backends else {},
        "os_tree": {"live_children": 1},
    }


def _post(port: int, messages: list[dict[str, Any]]) -> asyncio.Future[str]:
    async def request() -> str:
        body = json.dumps({"messages": messages, "stream": True}).encode()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        raw = await reader.readuntil(b"0\r\n\r\n")
        writer.close()
        await writer.wait_closed()
        return raw.decode()

    return asyncio.ensure_future(request())


def test_model_spawns_children_messages_them_and_answers_for_them() -> None:
    async def exercise() -> tuple[str, str, str, subs.SubagentModel]:
        model = subs.SubagentModel(children=2, reply_bytes=3000)
        port = await model.start()
        try:
            spawn = await _post(port, [{"role": "user", "content": "SPAWN_SUBAGENTS"}])
            follow = await _post(port, [{"role": "user", "content": "FOLLOWUPS 1"}])
            child = await _post(
                port, [{"role": "user", "content": "Child child-1 of R: report"}]
            )
            return spawn, follow, child, model
        finally:
            await model.close()

    spawn, follow, child, model = asyncio.run(exercise())

    assert "tools.agents.spawn" in spawn and "child-2" in spawn
    assert "tools.agents.send_message" in follow and "child-1" in follow
    assert "FOLLOWUP 1" in follow
    assert child.count("data:") > 2 and "run_typescript" not in child
    assert len(model.child_requests["child-1"]) == 1


def test_model_history_is_intact_only_when_every_answer_stays_in_the_history() -> None:
    model = subs.SubagentModel(children=1, reply_bytes=1)
    model.child_requests = {
        "child-1": [{"assistant_messages": 0}, {"assistant_messages": 1}],
        "child-2": [{"assistant_messages": 0}, {"assistant_messages": 1}],
    }
    assert model.history_intact()

    model.child_requests["child-2"][1]["assistant_messages"] = 0
    assert not model.history_intact()
    assert not subs.SubagentModel(children=1, reply_bytes=1).history_intact()


def test_busy_model_streams_the_answer_over_the_window() -> None:
    async def exercise() -> tuple[int, float]:
        model = subs.SubagentModel(children=1, reply_bytes=1000, stream_s=0.3)
        port = await model.start()
        try:
            loop = asyncio.get_running_loop()
            start = loop.time()
            raw = await _post(
                port, [{"role": "user", "content": "Child child-1 of R: report"}]
            )
            return raw.count("data:"), loop.time() - start
        finally:
            await model.close()

    chunks, took = asyncio.run(exercise())

    assert chunks > 5
    assert took >= 0.25


def test_child_sessions_reads_ids_from_either_listing_shape() -> None:
    assert subs._child_sessions({
        "subagents": [{"sessionId": "child-a"}, {"session": {"id": "child-b"}}]
    }) == ["child-a", "child-b"]
    assert subs._child_sessions({}) == []


def test_memory_result_reports_per_child_cost_idle_state_and_checks() -> None:
    model = subs.SubagentModel(children=4, reply_bytes=1)
    model.first_child_request["followup"] = 10.5
    model.last_child_request["followup"] = 11.0
    model.child_requests = {"c": [{"assistant_messages": 0}]}
    run = subs._MemoryRun(
        snapshots={
            key: subs._view(snap, local=True)
            for key, snap in {
                "0_empty": _snapshot(footprint=200, objects=30_000, backends=0),
                "1_root": _snapshot(
                    footprint=220, objects=40_000, backends=1, traced=0
                ),
                "2_loaded": _snapshot(
                    footprint=300, objects=80_000, backends=5, traced=40
                ),
                "3_idle": _snapshot(
                    footprint=290, objects=48_000, backends=1, traced=12
                ),
                "4_restored": _snapshot(footprint=310, objects=80_000, backends=5),
                "5_closed": {
                    **_snapshot(footprint=250, objects=35_000, backends=0),
                    "gc_objects_held_by_timers": 7,
                },
            }.items()
        },
        child_ids=["a", "b", "c", "d"],
        t_followup=10.0,
        read_ms=[12.0],
        child_turns_seen=4,
    )
    spec = shared.SharedSpec()

    result = subs._memory_result(run, model, spec, "large", 6)

    summary = result["summary"]
    assert summary["loaded_mib_per_child"] == 20.0
    assert summary["idle_mib_per_child"] == 17.5
    assert summary["idle_reclaimed_mib"] == 10.0
    assert summary["children_loaded_after_settle"] == 4
    assert summary["children_loaded_after_idle"] == 0
    assert summary["children_loaded_after_followup"] == 4
    assert summary["gc_objects_per_child_loaded"] == 10_000
    assert summary["gc_objects_per_child_idle"] == 2_000
    assert summary["traced_mib_per_child_loaded"] == 10.0
    assert summary["children_loaded_after_close"] == 0
    assert summary["gc_objects_after_close"] == -5000
    assert summary["gc_objects_after_close_from_empty"] == 5000
    assert summary["open_fds_after_close"] == 0.0
    assert summary["gc_objects_held_by_timers_after_close"] == 7
    assert result["followup"]["to_first_child_request_ms"] == 500
    assert result["followup"]["to_last_child_request_ms"] == 1000
    assert result["checks"]["child_turns_seen_after_followup"] == 4


def test_memory_result_can_report_the_footprint_after_relief() -> None:
    model = subs.SubagentModel(children=1, reply_bytes=1)
    snapshots = {
        "0_empty": _snapshot(footprint=100, objects=1, backends=0),
        "1_root": _snapshot(footprint=100, objects=1, backends=1),
        "2_loaded": _snapshot(footprint=140, objects=2, backends=2),
        "3_idle": _snapshot(footprint=140, objects=2, backends=1),
        "4_restored": _snapshot(footprint=140, objects=2, backends=2),
        "5_closed": _snapshot(footprint=110, objects=1, backends=0),
    }
    snapshots["3_idle"]["phys_footprint_after_relief_mib"] = 95
    run = subs._MemoryRun(
        snapshots={k: subs._view(v, local=True) for k, v in snapshots.items()}
    )

    plain = subs._memory_result(run, model, shared.SharedSpec(), "small", 1)
    relieved = subs._memory_result(
        run,
        model,
        shared.SharedSpec(subagent_load=shared.SubagentLoadSpec(relief=True)),
        "small",
        1,
    )

    assert plain["summary"]["idle_mib_per_child"] == 40.0
    assert relieved["summary"]["idle_mib_per_child"] == 0.0


def test_busy_result_computes_cpu_per_active_child_and_probe_percentiles() -> None:
    rows = [
        {
            "t": 100.0 + second,
            "process": {"cpu_s": 10.0 + 0.5 * second},
            "loop": {"lag_p99_ms": float(second), "lag_max_ms": 2.0 * second},
            "gil": {"p99_ms": 1.0, "max_ms": 3.0},
        }
        for second in range(5)
    ]

    result = subs._busy_result(
        rows, 4, 4, _snapshot(footprint=250, objects=1, backends=5), local=True
    )

    summary = result["summary"]
    assert summary["cpu_pct_of_core"] == 50.0
    assert summary["cpu_ms_per_active_child_s"] == 125.0
    assert summary["children_streaming_at_window_end"] == 4

    fewer = subs._busy_result(
        rows, 4, 2, _snapshot(footprint=250, objects=1, backends=5), local=True
    )["summary"]
    assert fewer["cpu_ms_per_active_child_s"] == 250.0
    assert summary["loop_lag_max_ms"] == 8.0
    assert summary["gil_wait_p95_ms"] == 1.0
    assert summary["footprint_mib"] == 250
    with pytest.raises(RuntimeError, match="perf probe wrote 1 rows"):
        subs._busy_result(rows[:1], 4, 4, {}, local=True)


def test_report_renders_and_compares_the_subagent_scenarios() -> None:
    combo = {
        "history": "large",
        "children": 5,
        "summary": {
            "loaded_mib_per_child": 20.0,
            "idle_mib_per_child": 2.0,
            "children_loaded_after_settle": 5,
            "children_loaded_after_idle": 0,
            "gc_objects_per_child_loaded": 9000,
            "gc_objects_per_child_idle": 800,
        },
        "followup": {"to_first_child_request_ms": 80, "to_last_child_request_ms": 400},
        "checks": {"history_intact": True, "child_turns_seen_after_followup": 5},
    }
    memory = {
        "name": subs.MEMORY,
        "kind": subs.MEMORY,
        "status": "ok",
        "idle_s": 25.0,
        "idle_unload_s": 20.0,
        "relief": False,
        "combos": {"large_5": combo},
        "summary": subs._flatten({"large_5": combo}),
    }
    after = {
        **memory,
        "summary": {**memory["summary"], "large_5_idle_mib_per_child": 20.0},
    }

    run_md = shared.render_run_markdown({
        "variant": "v",
        "sha": "a" * 40,
        "scenarios": {subs.MEMORY: memory},
    })
    compare_md = shared.render_compare_markdown(
        {"variant": "a", "scenarios": {subs.MEMORY: memory}},
        {"variant": "b", "scenarios": {subs.MEMORY: after}},
    )

    assert "| large | 5 | 20 | 2 | 5 | 0 |" in run_md
    assert "large_5_idle_mib_per_child | 2 | 20 | +900% | 🔺" in compare_md


def test_subagent_scenarios_are_opt_in() -> None:
    assert not set(shared.OPT_IN_SCENARIOS) & set(shared.parse_scenarios(None))
    assert shared.parse_scenarios("subagent_memory,subagent_busy") == (
        "subagent_memory",
        "subagent_busy",
    )
    with pytest.raises(ValueError, match="unknown scenario"):
        shared.parse_scenarios("subagent_idle")


def test_log_warnings_count_messages_without_timestamps(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "vibe.log").write_text(
        "2026-12-04T12:00:00+00:00 10 11 WARNING channel=2 Stopped following x\n"
        "2026-12-04T12:00:01+00:00 10 11 WARNING channel=2 Stopped following x\n"
        "2026-12-04T12:00:02+00:00 10 11 INFO channel=2 fine\n"
    )

    assert subs._log_warnings(tmp_path) == {"Stopped following x": 2}
    assert subs._log_warnings(tmp_path / "missing") == {}


def test_probe_limits_idle_child_unload_only_in_builds_that_have_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import BaseModel

    from mistralai_vibe_local_harness.vibe._subagents import _configuration

    class Limits(BaseModel):
        max_children: int = 32
        idle_child_unload_s: float = 300.0

    class OldLimits(BaseModel):
        max_children: int = 32

    def limits() -> Any:
        return _configuration._adapter_limits(cast(Any, None))

    monkeypatch.setattr(shared_probe, "_idle_unload_applied", None)
    monkeypatch.setattr(_configuration, "_adapter_limits", lambda _adapter: Limits())
    shared_probe._limit_idle_child_unload("7")
    assert limits().idle_child_unload_s == 7.0
    assert shared_probe._idle_unload_applied is True

    monkeypatch.setattr(shared_probe, "_idle_unload_applied", None)
    monkeypatch.setattr(_configuration, "_adapter_limits", lambda _adapter: OldLimits())
    shared_probe._limit_idle_child_unload("7")
    assert limits() == OldLimits()
    assert shared_probe._idle_unload_applied is False

    monkeypatch.setattr(shared_probe, "_idle_unload_applied", None)
    shared_probe._limit_idle_child_unload(None)
    assert limits() == OldLimits()
    assert shared_probe._idle_unload_applied is None


def test_play_memory_walks_the_states_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shared, "POST_CLOSE_DELAY_S", 0.0)
    monkeypatch.setattr(subs, "SETTLE_QUIET_S", 0.0)
    monkeypatch.setattr(subs, "FOLLOWUP_SETTLE_S", 0.0)
    events: list[str] = []
    listed_at: list[float] = []

    class StubApp:
        def __init__(self) -> None:
            self.on_notification: list[Any] = []

        def new_channel(self) -> str:
            return "2"

        async def request(
            self, _channel: str, method: str, params: dict[str, Any], **_kw: Any
        ) -> dict[str, Any]:
            events.append(method)
            if method == "session/start":
                return {"state": {"session": {"id": "root"}}}
            if method == "session/subagents/read":
                listed_at.append(time.time())
                return {"subagents": [{"sessionId": "child-1"}]}
            return {}

    class StubDriver:
        app = StubApp()

        async def init_channel(self, _channel: str) -> None:
            pass

        async def close_channel(self, _channel: str) -> None:
            events.append("close")

        async def run_turn(self, _channel: str, _session: str, text: str) -> None:
            events.append(text)
            model.request_count += 3
            model.last_activity = 0.0

        async def snapshot(
            self, *, relief: bool = False, drain_timers: bool = False
        ) -> dict[str, Any]:
            events.append(f"snapshot relief={relief} drain={drain_timers}")
            return _snapshot(footprint=200, objects=1000, backends=1)

    model = subs.SubagentModel(children=1, reply_bytes=1)
    sub = shared.SubagentLoadSpec(idle_s=0.0)

    run = asyncio.run(
        subs._play_memory(cast(Any, StubDriver()), model, tmp_path, sub, 2, local=True)
    )

    assert list(run.snapshots) == [
        "0_empty",
        "1_root",
        "2_loaded",
        "3_idle",
        "4_restored",
        "5_closed",
    ]
    assert [e for e in events if not e.startswith("snapshot")] == [
        "session/start",
        "SPAWN_SUBAGENTS",
        "FOLLOWUPS 1",
        "session/subagents/read",
        "session/read",
        "FOLLOWUPS 2",
        "close",
    ]
    assert run.child_ids == ["child-1"] and run.reads_ok
    assert run.idle_window[0] >= listed_at[0]
    assert [e for e in events if e.startswith("snapshot")] == [
        *["snapshot relief=False drain=False"] * 5,
        "snapshot relief=True drain=True",
    ]


def test_over_limit_spawns_are_not_counted_in_the_followup_latency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shared, "POST_CLOSE_DELAY_S", 0.0)
    monkeypatch.setattr(subs, "SETTLE_QUIET_S", 0.0)
    monkeypatch.setattr(subs, "FOLLOWUP_SETTLE_S", 0.0)
    marks_at: dict[str, bool] = {}

    class StubApp:
        def __init__(self) -> None:
            self.on_notification: list[Any] = []

        def new_channel(self) -> str:
            return "2"

        async def request(
            self, _channel: str, method: str, _params: dict[str, Any], **_kw: Any
        ) -> dict[str, Any]:
            if method == "session/start":
                return {"state": {"session": {"id": "root"}}}
            return {}

    class StubDriver:
        app = StubApp()

        async def init_channel(self, _channel: str) -> None:
            pass

        async def close_channel(self, _channel: str) -> None:
            pass

        async def run_turn(self, _channel: str, _session: str, text: str) -> None:
            marks_at[text.split()[0]] = "followup" in model.marks
            model.request_count += 1000
            model.last_activity = 0.0

        async def snapshot(self, *, relief: bool = False, **_kw: Any) -> dict[str, Any]:
            return _snapshot(footprint=200, objects=1000, backends=1)

    model = subs.SubagentModel(children=subs.MAX_CHILDREN, reply_bytes=1)

    asyncio.run(
        subs._play_memory(
            cast(Any, StubDriver()),
            model,
            tmp_path,
            shared.SubagentLoadSpec(idle_s=0.0),
            2,
            local=True,
        )
    )

    assert marks_at["FOLLOWUPS"] is True
    assert marks_at["SPAWN_MORE"] is False


def test_budgets_ceil_the_deterministic_subagent_metrics_of_every_combo() -> None:
    from scripts.perf import shared_budget

    report = {
        "runtime": "local",
        "scenarios": {
            subs.MEMORY: {
                "status": "ok",
                "counts": [5],
                "histories": ["small"],
                "summary": {
                    "small_5_gc_objects_per_child_loaded": 4000,
                    "small_5_open_fds_per_child_loaded": 1.5,
                    "small_5_children_loaded_after_close": 0,
                    "small_5_idle_mib_per_child": 12.0,
                },
            }
        },
    }

    limits = shared_budget.updated([report])["local"][subs.MEMORY]

    assert limits == {
        "counts": [5],
        "histories": ["small"],
        "small_5_gc_objects_per_child_loaded": 5000,
        "small_5_open_fds_per_child_loaded": 4,
        "small_5_children_loaded_after_close": 0,
    }
    budgets = {"runtimes": {"local": {subs.MEMORY: limits}}}
    assert shared_budget.check(report, budgets) == []
    report["scenarios"][subs.MEMORY]["summary"][
        "small_5_children_loaded_after_close"
    ] = 2
    assert (
        "children_loaded_after_close: 2, budget 0"
        in shared_budget.check(report, budgets)[0]
    )


def test_no_backend_in_the_probe_counts_means_no_loaded_child() -> None:
    assert subs._live_children_of({"class_counts": {}}, local=True) == 0
    assert (
        subs._live_children_of(
            {"class_counts": {"UnifiedHarnessSessionBackend": 1}}, local=True
        )
        == 0
    )
    assert (
        subs._live_children_of(
            {"class_counts": {"UnifiedHarnessSessionBackend": 4}}, local=True
        )
        == 3
    )
    assert (
        subs._live_children_of(
            {"class_counts": {"UnifiedHarnessSessionBackend": 4}}, local=False
        )
        is None
    )


def test_a_missing_footprint_is_not_measured_rather_than_zero() -> None:
    model = subs.SubagentModel(children=2, reply_bytes=1)
    snapshots = {
        key: _snapshot(footprint=100, objects=1, backends=1)
        for key in ("0_empty", "1_root", "2_loaded", "3_idle", "4_restored", "5_closed")
    }
    snapshots["2_loaded"] = _snapshot(footprint=100, objects=1, backends=3)
    snapshots["3_idle"]["phys_footprint_after_relief_mib"] = None
    run = subs._MemoryRun(
        snapshots={k: subs._view(v, local=True) for k, v in snapshots.items()}
    )
    spec = shared.SharedSpec(subagent_load=shared.SubagentLoadSpec(relief=True))

    summary = subs._memory_result(run, model, spec, "small", 1)["summary"]

    assert summary["idle_mib_per_child"] is None
    assert summary["idle_reclaimed_mib"] is None
    assert summary["loaded_mib_per_child"] == 0.0


def test_compare_marks_fewer_child_turns_seen_as_a_regression() -> None:
    def scenario(seen: int) -> dict[str, Any]:
        return {"summary": {"large_5_child_turns_seen_after_followup": seen}}

    markdown = "\n".join(
        subs.render_compare("subagent_memory", "base", "head", scenario(5), scenario(0))
    )

    assert "large_5_child_turns_seen_after_followup | 5 | 0 | -100% | 🔺" in markdown


def test_compare_marks_fewer_restored_children_as_a_regression() -> None:
    def scenario(loaded: int) -> dict[str, Any]:
        return {"summary": {"large_5_children_loaded_after_followup": loaded}}

    markdown = "\n".join(
        subs.render_compare("subagent_memory", "base", "head", scenario(5), scenario(1))
    )

    assert "large_5_children_loaded_after_followup | 5 | 1 | -80% | 🔺" in markdown


def test_probe_leaves_a_build_without_the_hook_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mistralai_vibe_local_harness.vibe._subagents import _configuration

    monkeypatch.delattr(_configuration, "_adapter_limits")

    shared_probe._limit_idle_child_unload("7")

    assert not hasattr(_configuration, "_adapter_limits")


def test_probe_wraps_the_limits_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from mistralai_vibe_local_harness.vibe._subagents import _configuration

    monkeypatch.setattr(_configuration, "_adapter_limits", lambda _adapter: None)

    shared_probe._limit_idle_child_unload("7")
    wrapped = _configuration._adapter_limits
    shared_probe._limit_idle_child_unload("9")

    assert _configuration._adapter_limits is wrapped


def test_a_report_of_another_workload_is_not_checked_against_the_budget() -> None:
    from scripts.perf import shared_budget

    report = {
        "runtime": "local",
        "scenarios": {
            subs.MEMORY: {
                "status": "ok",
                "counts": [5],
                "histories": ["small"],
                "idle_unload_s": 1.0,
                "summary": {"small_5_gc_objects_per_child_loaded": 1},
            },
            subs.BUSY: {"status": "ok", "counts": [5], "summary": {}},
        },
    }
    budgets = {
        "runtimes": {
            "local": {
                subs.MEMORY: {
                    "counts": [5],
                    "histories": ["small"],
                    "idle_unload_s": 20.0,
                }
            }
        }
    }

    problems = shared_budget.check(report, budgets)

    assert len(problems) == 1 and "budgeted for" in problems[0]


def test_a_child_left_after_the_root_closed_is_counted_without_the_root() -> None:
    one_left = {"class_counts": {"UnifiedHarnessSessionBackend": 1}}

    assert subs._live_children_of(one_left, local=True, root_open=False) == 1
    assert subs._live_children_of(one_left, local=True) == 0


def test_a_loaded_state_that_was_already_unloaded_is_not_measured() -> None:
    model = subs.SubagentModel(children=4, reply_bytes=1)
    backends = {"2_loaded": 3, "3_idle": 1, "4_restored": 5}
    snapshots = {
        key: _snapshot(footprint=100, objects=10, backends=backends.get(key, 1))
        for key in ("0_empty", "1_root", "2_loaded", "3_idle", "4_restored", "5_closed")
    }
    run = subs._MemoryRun(
        snapshots={k: subs._view(v, local=True) for k, v in snapshots.items()}
    )

    result = subs._memory_result(run, model, shared.SharedSpec(), "small", 1)

    assert result["checks"]["all_children_loaded_after_settle"] is False
    assert result["summary"]["gc_objects_per_child_loaded"] is None
    assert result["summary"]["open_fds_per_child_loaded"] is None
    assert result["summary"]["loaded_mib_per_child"] is None


def test_both_runtimes_get_the_same_idle_phase_and_target_no_unload_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, shared.SubagentLoadSpec] = {}

    async def combo(
        _launcher: Any, _workdir: Path, spec: shared.SharedSpec, *_args: Any
    ) -> dict[str, Any]:
        seen[_launcher.variant.runtime] = spec.subagent_load
        return {
            "history": "small",
            "children": 1,
            "summary": {},
            "followup": {"to_first_child_request_ms": 1, "to_last_child_request_ms": 2},
            "checks": {"history_intact": True, "child_turns_seen_after_followup": 1},
        }

    monkeypatch.setattr(subs, "_memory_combo", combo)
    spec = shared.SharedSpec(
        subagent_load=shared.SubagentLoadSpec(histories=("small",), memory_counts=(1,))
    )

    reports = {
        runtime: asyncio.run(
            subs.run_memory(
                Launcher(Variant.parse(f".@{runtime}"), tmp_path, "c" * 40),
                tmp_path,
                spec,
                scratch_root=tmp_path / runtime,
            )
        )
        for runtime in ("local", "target")
    }

    assert seen["local"].idle_s == seen["target"].idle_s == 75.0
    assert seen["local"].idle_unload_s == 60.0
    assert seen["target"].idle_unload_s is None
    assert reports["local"]["idle_s"] == reports["target"]["idle_s"]
    assert reports["local"]["idle_unload_applied"] is False
    assert "60.0 s, not applied" in "\n".join(
        subs.render_section(subs.MEMORY, {**reports["local"], "combos": {}})
    )
    report = reports["target"]
    assert report["idle_unload_s"] is None
    assert report["idle_unload_applied"] is None
    assert "unload delay n/a" in "\n".join(
        subs.render_section(subs.MEMORY, {**report, "combos": {}})
    )


def test_a_follow_up_no_child_answered_has_no_latency() -> None:
    model = subs.SubagentModel(children=1, reply_bytes=1)
    snapshots = {
        key: subs._view(_snapshot(footprint=100, objects=1, backends=2), local=True)
        for key in ("0_empty", "1_root", "2_loaded", "3_idle", "4_restored", "5_closed")
    }
    run = subs._MemoryRun(snapshots=snapshots, t_followup=10.0)

    followup = subs._memory_result(run, model, shared.SharedSpec(), "small", 1)[
        "followup"
    ]

    assert followup["to_first_child_request_ms"] is None
    assert followup["to_last_child_request_ms"] is None


def test_only_the_local_runtime_must_have_a_subagent_memory_table() -> None:
    from scripts.perf import shared_budget

    report = {
        "runtime": "target",
        "scenarios": {subs.MEMORY: {"status": "ok", "counts": [5], "summary": {}}},
    }
    local_only = {"runtimes": {"local": {subs.MEMORY: {"counts": [5]}}}}

    assert shared_budget.check(report, local_only) == []
    assert shared_budget.check({**report, "runtime": "local"}, local_only) == []
    assert shared_budget.check({**report, "runtime": "local"}, {"runtimes": {}}) == [
        "[local/subagent_memory]: no budget (unbudgeted scenario)"
    ]
    assert shared_budget.check(
        {"runtime": "target", "scenarios": {"empty": {"status": "ok", "summary": {}}}},
        local_only,
    ) == ["[target/empty]: no budget (unbudgeted scenario)"]


def test_cpu_per_child_uses_the_cpu_threshold_not_the_latency_one() -> None:
    assert subs._threshold("n5_cpu_ms_per_active_child_s") == subs._threshold(
        "n5_cpu_pct_of_core"
    )
    assert subs._threshold("large_5_followup_first_child_request_ms") > subs._threshold(
        "n5_cpu_pct_of_core"
    )


def test_fewer_children_streaming_is_marked_as_a_regression() -> None:
    _pct, mark = subs._compare_mark("n16_children_streaming_at_window_end", 16, 8)

    assert mark == "🔺"


def _probe_row(
    t: float, *, cpu_ms: float, gc_ms: float = 0.0, lag_ms: float = 1.0
) -> dict[str, Any]:
    return {
        "t": t,
        "dt": 1.0,
        "process": {"cpu_interval_s": cpu_ms / 1000},
        "gc": {"max_ms": gc_ms},
        "loop": {"lag_max_ms": lag_ms},
    }


def test_idle_metrics_leave_out_the_snapshot_collection_and_are_per_second(
    tmp_path: Path,
) -> None:
    lo = 1000.0
    rows = [
        _probe_row(lo + 0.5, cpu_ms=60.0, gc_ms=45.0, lag_ms=48.0),
        *(_probe_row(lo + 0.5 + s, cpu_ms=15.0) for s in range(1, 11)),
        _probe_row(lo + 11.5, cpu_ms=70.0, gc_ms=68.0, lag_ms=70.0),
    ]
    (tmp_path / "metrics-1.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows)
    )

    idle = subs._idle_probe(tmp_path, (lo, lo + 11.0))

    assert idle == {
        "idle_window_s": 10.0,
        "idle_cpu_ms_per_s": 15.0,
        "idle_loop_lag_max_ms": 1.0,
        "idle_gc_pause_max_ms": 0.0,
    }


def test_idle_metrics_are_not_measured_without_probe_rows(tmp_path: Path) -> None:
    idle = subs._idle_probe(tmp_path, (0.0, 10.0))

    assert idle["idle_cpu_ms_per_s"] is None
    assert idle["idle_window_s"] is None
    assert idle["idle_gc_pause_max_ms"] is None


def test_idle_cpu_rate_counts_only_the_time_of_rows_that_measured_cpu(
    tmp_path: Path,
) -> None:
    lo = 1000.0
    rows = [_probe_row(lo + 1 + s, cpu_ms=15.0) for s in range(4)]
    del rows[2]["process"]
    (tmp_path / "metrics-1.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows)
    )

    idle = subs._idle_probe(tmp_path, (lo, lo + 10.0))

    assert idle["idle_cpu_ms_per_s"] == 15.0
    assert idle["idle_window_s"] == 4.0


def test_an_idle_phase_shorter_than_the_target_release_is_flagged(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def combo(*_args: Any) -> dict[str, Any]:
        return {"history": "small", "children": 1, "summary": {}, "checks": {}}

    monkeypatch.setattr(subs, "_memory_combo", combo)
    monkeypatch.setattr(subs, "_flatten", lambda _combos: {})
    short = shared.SharedSpec(
        subagent_load=shared.SubagentLoadSpec(
            histories=("small",), memory_counts=(1,), idle_s=25.0
        )
    )
    launcher = Launcher(Variant.parse(".@target"), tmp_path, "c" * 40)

    report = asyncio.run(
        subs.run_memory(launcher, tmp_path, short, scratch_root=tmp_path / "run")
    )

    assert "ends before the target runtime releases" in capsys.readouterr().err
    assert "Warning: the idle phase ends before" in "\n".join(
        subs.render_section(subs.MEMORY, {**report, "combos": {}})
    )
    default = {**report, "idle_s": shared.SubagentLoadSpec().idle_s, "combos": {}}
    assert "Warning" not in "\n".join(subs.render_section(subs.MEMORY, default))


def test_a_short_idle_phase_is_flagged_on_the_cycles_scenario_too(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def combo(*_args: Any) -> dict[str, Any]:
        return {"history": "small", "children": 1, "summary": {}}

    monkeypatch.setattr(subs, "_cycles_combo", combo)
    short = shared.SharedSpec(
        subagent_load=shared.SubagentLoadSpec(
            histories=("small",), memory_counts=(1,), idle_s=25.0
        )
    )
    launcher = Launcher(Variant.parse(".@target"), tmp_path, "c" * 40)

    report = asyncio.run(
        subs.run_cycles(launcher, tmp_path, short, scratch_root=tmp_path / "run")
    )

    assert "subagent_cycles: the idle phase ends before" in capsys.readouterr().err
    assert "Warning: the idle phase ends before" in "\n".join(
        subs.render_section(subs.CYCLES, {**report, "combos": {}})
    )


def _stub_cycle_driver(
    events: list[str], drained: list[bool], model: subs.SubagentModel
) -> Any:
    class StubApp:
        def __init__(self) -> None:
            self.on_notification: list[Any] = []
            self.channels = 1

        def new_channel(self) -> str:
            self.channels += 1
            return str(self.channels)

        async def request(
            self, channel: str, method: str, _params: dict[str, Any], **_kw: Any
        ) -> dict[str, Any]:
            events.append(f"{method}@{channel}")
            if method == "session/start":
                return {"state": {"session": {"id": f"root-{channel}"}}}
            if method == "session/subagents/read":
                return {"subagents": [{"sessionId": "child-1"}]}
            return {}

    class StubDriver:
        app = StubApp()

        async def init_channel(self, _channel: str) -> None:
            pass

        async def close_channel(self, channel: str) -> None:
            events.append(f"close@{channel}")

        async def run_turn(self, channel: str, _session: str, text: str) -> None:
            model.child_requests.setdefault("child-1", []).append({
                "assistant_messages": len(model.child_requests.get("child-1", []))
            })
            model.request_count += 3
            model.last_activity = 0.0
            if text.startswith("FOLLOWUPS"):
                for handler in list(self.app.on_notification):
                    handler(channel, "turn/completed", {"sessionId": "child-1"})

        async def snapshot(
            self, *, relief: bool = False, drain_timers: bool = False
        ) -> dict[str, Any]:
            drained.append(drain_timers)
            return {
                **_snapshot(footprint=200, objects=1000, backends=1),
                "timers_drained": 2 if drain_timers else 0,
            }

    return StubDriver()


def test_play_cycles_walks_every_root_in_one_server_and_drains_only_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shared, "POST_CLOSE_DELAY_S", 0.0)
    monkeypatch.setattr(subs, "SETTLE_QUIET_S", 0.0)
    monkeypatch.setattr(subs, "FOLLOWUP_SETTLE_S", 0.0)
    events: list[str] = []
    drained: list[bool] = []
    model = subs.SubagentModel(children=1, reply_bytes=1)
    driver = _stub_cycle_driver(events, drained, model)
    sub = shared.SubagentLoadSpec(idle_s=0.0, cycles=3)

    snapshots, intact, seen, last = asyncio.run(
        subs._play_cycles(driver, model, tmp_path, sub, 1, local=True)
    )

    assert list(snapshots) == [
        "0_empty",
        "c1_root",
        "c1_closed",
        "c2_root",
        "c2_closed",
        "c3_root",
        "c3_closed",
    ]
    assert drained == [False, False, True, False, True, False, True]
    assert [e for e in events if e.startswith(("session/start", "close"))] == [
        "session/start@2",
        "close@2",
        "session/start@3",
        "close@3",
        "session/start@4",
        "close@4",
    ]
    assert intact == [True, True, True]
    assert seen == [1, 1, 1]
    assert last.child_ids == ["child-1"]
    assert snapshots["c2_closed"]["timers_drained"] == 2
    assert driver.app.on_notification == []


def _cycle_view(objects: int, *, fds: int = 20, **classes: int) -> dict[str, Any]:
    snap = {
        **_snapshot(footprint=100, objects=objects, backends=0),
        "timers_drained": 3,
    }
    snap["open_fds"] = fds
    snap["class_counts"] = classes
    return subs._view(snap, local=False, root_open=False)


def test_cycles_result_counts_growth_from_the_second_root() -> None:
    snapshots = {
        "0_empty": _cycle_view(10_000),
        "c1_root": _cycle_view(30_000),
        "c1_closed": _cycle_view(50_000, SessionLease=1),
        "c2_root": _cycle_view(52_000),
        "c2_closed": _cycle_view(51_000, fds=21, SessionLease=1, AgentManager=1),
        "c3_root": _cycle_view(53_000),
        "c3_closed": _cycle_view(51_200, fds=22, SessionLease=2, AgentManager=1),
        "c4_root": _cycle_view(53_000),
        "c4_closed": _cycle_view(51_300, fds=22, SessionLease=3, ToolManager=1),
    }
    for key, held, relieved, traced in (
        ("c1_closed", 900, 100.0, 40.0),
        ("c2_closed", 30, 101.0, 41.0),
        ("c3_closed", None, 104.0, 41.5),
        ("c4_closed", 45, 104.5, 42.25),
    ):
        snapshots[key]["gc_objects_held_by_timers"] = held
        snapshots[key]["phys_footprint_after_relief_mib"] = relieved
        snapshots[key]["traced_mib"] = traced
    last = subs._MemoryRun(child_ids=["a"], child_turns_seen=5)

    result = subs._cycles_result(
        snapshots,
        [True, True, False, True],
        [5, 4, 5, 5],
        last,
        history="small",
        children=5,
        cycles=4,
    )

    assert result["summary"] == {
        "cycle_gc_objects_growth": 300,
        "cycle_tracked_classes_grown": 2,
        "cycle_open_fds_growth": 1.0,
        "cold_gc_objects_after_close": 20_000,
        "cycle_timers_drained": 12,
        "cycle_gc_objects_held_by_timers": 900,
        "cycle_footprint_growth_mib": 3.5,
        "cycle_traced_growth_mib": 1.25,
        "history_intact": 0,
        "child_turns_seen_after_followup": 4,
    }
    assert result["checks"]["gc_objects_held_by_timers_per_cycle"] == [
        900,
        30,
        None,
        45,
    ]
    assert result["checks"]["child_turns_seen_per_cycle"] == [5, 4, 5, 5]
    assert result["checks"]["tracked_classes_grown"] == ["SessionLease", "ToolManager"]
    assert result["cycle_gc_objects_after_close"] == [50_000, 51_000, 51_200, 51_300]
    assert result["checks"]["growth_drained"] is True
    snapshots["c3_closed"]["timers_drained"] = None
    middle = subs._cycles_result(
        snapshots, [True], [5], last, history="small", children=5, cycles=4
    )
    assert middle["summary"]["cycle_timers_drained"] is None
    assert middle["summary"]["cycle_gc_objects_growth"] == 300
    snapshots["c4_closed"]["timers_drained"] = None
    undrained = subs._cycles_result(
        snapshots, [True], [5], last, history="small", children=5, cycles=4
    )
    assert undrained["checks"]["growth_drained"] is False
    assert undrained["summary"]["cycle_gc_objects_growth"] is None
    assert undrained["summary"]["cycle_tracked_classes_grown"] is None


def test_fewer_than_three_cycles_are_rejected() -> None:
    from scripts.perf import __main__ as perf_main

    assert shared.SubagentLoadSpec().cycles == 5
    args = perf_main.build_parser().parse_args([
        "shared",
        "run",
        ".@target",
        "--scenarios",
        "subagent_cycles",
        "--subagent-cycles",
        "2",
    ])
    with pytest.raises(ValueError, match="at least 3"):
        perf_main._shared_spec(args)
    args.subagent_cycles = 3
    assert perf_main._shared_spec(args).subagent_load.cycles == 3
    args.scenarios, args.subagent_cycles = "subagent_memory", 2
    assert perf_main._shared_spec(args).subagent_load.cycles == 2


# The timer drop visits every running loop of the process and waits up to
# DRAIN_TIMEOUT_S for each, and the class counts see every instance: a test worker
# holds other tests' running loops and objects, so these run in a fresh interpreter.


@pytest.mark.timeout(60)
def test_probe_drops_only_the_cancelled_timers_on_the_loops_thread(
    tmp_path: Path,
) -> None:
    _run_isolated_probe(
        tmp_path / "probe_drop.py",
        """
        import asyncio
        import threading

        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        handles = []
        ready = threading.Event()

        def schedule():
            # The earliest stays live: asyncio itself drops cancelled handles at the head.
            handles.extend(loop.call_later(600 + i, lambda: None) for i in range(5))
            for handle in handles[1:4]:
                handle.cancel()
            ready.set()

        loop.call_soon_threadsafe(schedule)
        assert ready.wait(5)

        drop = shared_probe.drain_cancelled_timers()
        assert drop is not None and drop[0] == 3
        assert loop._scheduled == [handles[0], handles[4]]
        assert not any(h._scheduled for h in handles[1:4])
        assert loop._timer_cancelled_count == 0
        assert shared_probe.drain_cancelled_timers() == (0, 0)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()
        """,
    )


@pytest.mark.timeout(60)
def test_probe_reports_no_drain_unless_asked(tmp_path: Path) -> None:
    _run_isolated_probe(
        tmp_path / "probe_no_drain.py",
        """
        snapshot = shared_probe.SharedProbe().take_snapshot()

        assert snapshot["timers_drained"] == 0
        assert snapshot["gc_objects_held_by_timers"] is None
        assert snapshot["class_counts_before_drain"] is None
        """,
    )


@pytest.mark.timeout(60)
def test_probe_counts_what_the_dropped_timers_held_and_the_classes_before(
    tmp_path: Path,
) -> None:
    _run_isolated_probe(
        tmp_path / "probe_held.py",
        """
        import asyncio
        import contextvars
        import gc
        import threading

        class UnifiedHarnessSessionBackend:
            \"\"\"Stands for a child backend that only a cancelled timer keeps alive.\"\"\"

        held = contextvars.ContextVar("held")
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        ready = threading.Event()

        def schedule():
            # A live head, so asyncio does not drop the cancelled handle on its own.
            loop.call_later(300, lambda: None)
            held.set([UnifiedHarnessSessionBackend(), *([] for _ in range(2_000))])
            loop.call_later(600, lambda: None).cancel()
            ready.set()

        loop.call_soon_threadsafe(schedule)
        assert ready.wait(5)
        gc.disable()
        for _ in range(3_000):
            cycle = []
            cycle.append(cycle)

        snapshot = shared_probe.SharedProbe().take_snapshot(drain_timers=True)

        assert snapshot["timers_drained"] == 1
        assert 2_000 <= snapshot["gc_objects_held_by_timers"] < 2_100
        before = snapshot["class_counts_before_drain"]
        assert before["UnifiedHarnessSessionBackend"] == 1
        assert "UnifiedHarnessSessionBackend" not in snapshot["class_counts"]
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()
        """,
    )


def test_children_loaded_after_close_count_from_before_the_timer_drop() -> None:
    closed = {
        **_snapshot(footprint=100, objects=1, backends=0),
        "class_counts_before_drain": {"UnifiedHarnessSessionBackend": 1},
    }

    assert subs._view(closed, local=True, root_open=False)["loaded_children"] == 1
    assert (
        subs._view(
            {**closed, "class_counts_before_drain": {}}, local=True, root_open=False
        )["loaded_children"]
        == 0
    )
    assert (
        subs._live_children_of(
            _snapshot(footprint=100, objects=1, backends=2), local=True
        )
        == 1
    )


def _cycles_scenario(growth: int) -> dict[str, Any]:
    combo = {
        "history": "small",
        "children": 5,
        "cycle_gc_objects_after_close": [90_000, 91_000, 91_000 + growth],
        "summary": {
            "cycle_gc_objects_growth": growth,
            "cycle_tracked_classes_grown": 0,
            "cycle_open_fds_growth": 0.0,
            "cold_gc_objects_after_close": 20_000,
            "cycle_timers_drained": 14,
            "cycle_gc_objects_held_by_timers": 900 + growth,
            "cycle_footprint_growth_mib": 0.5,
            "cycle_traced_growth_mib": None,
            "history_intact": 1,
            "child_turns_seen_after_followup": 5,
        },
    }
    return {
        "name": subs.CYCLES,
        "kind": subs.CYCLES,
        "status": "ok",
        "cycles": 3,
        "idle_s": 5.0,
        "combos": {"small_5": combo},
        "summary": subs._flatten(
            {"small_5": combo}, combo_metrics=lambda combo: combo["summary"]
        ),
    }


def test_report_renders_and_compares_the_cycles_scenario() -> None:
    run_md = shared.render_run_markdown({
        "variant": "v",
        "sha": "a" * 40,
        "scenarios": {subs.CYCLES: _cycles_scenario(40)},
    })
    compare_md = shared.render_compare_markdown(
        {"variant": "a", "scenarios": {subs.CYCLES: _cycles_scenario(40)}},
        {"variant": "b", "scenarios": {subs.CYCLES: _cycles_scenario(2040)}},
    )

    assert "3 roots one after another" in run_md
    assert "idle phase 5.0 s per root" in run_md
    assert "closed snapshots drop cancelled timers" in run_md
    assert (
        "| small | 5 | 40 | 0 | 0 | 20000 | 14 | 940 | 0.5 | – | 1 | 5 | 90000, 91000, 91040 |"
        in run_md
    )
    assert "small_5_cycle_gc_objects_growth | 40 | 2040 | +2000 | 🔺" in compare_md
    assert "small_5_cold_gc_objects_after_close | 20000 | 20000 | +0% | ≈" in (
        compare_md
    )
    assert "small_5_cycle_gc_objects_held_by_timers | 940 | 2940 | +213% |  |" in (
        compare_md
    )


def test_cycles_scenario_is_opt_in_and_unbudgeted() -> None:
    from scripts.perf import multiplicity, shared_budget

    assert subs.CYCLES in shared.OPT_IN_SCENARIOS
    assert shared.OPT_IN_MODULES[subs.CYCLES] == "scripts.perf.shared_subagents"
    assert subs.CYCLES not in shared.parse_scenarios(None)
    report = {"runtime": "target", "scenarios": {subs.CYCLES: _cycles_scenario(40)}}
    assert shared_budget.check(report, {"runtimes": {}}) == []
    assert shared_budget.updated([report]) == {}
    assert multiplicity.check_report(report) == []


def test_run_cycles_dispatches_and_drops_the_unload_delay_on_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[shared.SubagentLoadSpec] = []

    async def combo(
        _launcher: Any, _workdir: Path, spec: shared.SharedSpec, *_args: Any
    ) -> dict[str, Any]:
        seen.append(spec.subagent_load)
        return _cycles_scenario(10)["combos"]["small_5"]

    monkeypatch.setattr(subs, "_cycles_combo", combo)
    spec = shared.SharedSpec(
        subagent_load=shared.SubagentLoadSpec(histories=("small",), memory_counts=(5,))
    )

    report = asyncio.run(
        subs.run_scenario(
            subs.CYCLES,
            Launcher(Variant.parse(".@target"), tmp_path, "c" * 40),
            tmp_path,
            spec,
            scratch_root=tmp_path / "run",
        )
    )

    assert seen[0].idle_unload_s is None
    assert report["kind"] == subs.CYCLES and report["cycles"] == 5
    assert report["summary"]["small_5_cycle_gc_objects_growth"] == 10


def test_probe_finds_a_loop_the_frozen_collector_hides() -> None:
    import gc
    import threading

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    gc.freeze()
    try:
        assert not any(obj is loop for obj in gc.get_objects())
        assert loop in shared_probe._running_loops()
    finally:
        gc.unfreeze()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()


def test_a_growth_change_within_the_snapshot_noise_is_not_a_regression() -> None:
    assert subs._compare_mark("small_5_cycle_gc_objects_growth", 10, 260) == (
        "+250",
        "≈",
    )
    assert subs._compare_mark("small_5_cycle_gc_objects_growth", 10, 261) == (
        "+251",
        "🔺",
    )
    assert subs._compare_mark("small_5_cycle_gc_objects_growth", 300, -40) == (
        "-340",
        "✅",
    )
    assert subs._compare_mark("small_5_cycle_gc_objects_growth", 300, 49) == (
        "-251",
        "✅",
    )
    assert subs._compare_mark("small_5_cycle_gc_objects_growth", 300, 50) == (
        "-250",
        "≈",
    )
    assert subs._compare_mark("small_5_cycle_open_fds_growth", 1.0, 0.0) == (
        "-1.0",
        "≈",
    )
    assert subs._compare_mark("small_5_cycle_open_fds_growth", 0.0, 2.0) == (
        "+2.0",
        "🔺",
    )
    assert subs._compare_mark("small_5_cycle_open_fds_growth", 0.0, 1.0) == (
        "+1.0",
        "≈",
    )


def _rule_combo(
    growth: int | None,
    grown: int | None,
    *,
    intact: int = 1,
    seen: int = 5,
    **combo: Any,
) -> dict[str, Any]:
    return {
        "history": "small",
        "children": 5,
        "summary": {
            "cycle_gc_objects_growth": growth,
            "cycle_tracked_classes_grown": grown,
            "history_intact": intact,
            "child_turns_seen_after_followup": seen,
        },
        **combo,
    }


def test_the_pass_rule_judges_target_combos_at_its_own_settings() -> None:
    sc = {"cycles": 5, "idle_s": 75.0, "large_rounds": 6, "large_reply_bytes": 100_000}

    assert subs.cycles_rule(sc, _rule_combo(500, 0), "target") == ("pass", "")
    assert subs.cycles_rule(sc, _rule_combo(501, 0), "target") == (
        "fail",
        "cycle_gc_objects_growth 501 > 500",
    )
    assert subs.cycles_rule(sc, _rule_combo(10, 1), "target") == (
        "fail",
        "cycle_tracked_classes_grown 1 > 0",
    )
    assert subs.cycles_rule(sc, _rule_combo(None, None), "target")[0] == "fail"
    assert subs.cycles_rule(sc, _rule_combo(9999, 3), "local")[0] == "n/a"
    large = _rule_combo(10, 0, history="large")
    assert subs.cycles_rule(sc, large, "target") == ("pass", "")
    for other_sc, combo in (
        ({**sc, "cycles": 3}, _rule_combo(10, 0)),
        ({**sc, "idle_s": 25.0}, _rule_combo(10, 0)),
        (sc, _rule_combo(10, 0, children=32)),
        (sc, _rule_combo(10, 0, history="tools")),
        ({**sc, "large_rounds": 1}, large),
        ({**sc, "large_reply_bytes": 10}, large),
    ):
        assert subs.cycles_rule(other_sc, combo, "target")[0] == "n/a"
    smaller = subs.cycles_rule({**sc, "large_rounds": 1}, large, "target")[1]
    assert "large (1 rounds of 100000-byte replies)" in smaller
    assert subs.cycles_rule(
        {**sc, "large_rounds": 1}, _rule_combo(10, 0), "target"
    ) == ("pass", "")


def test_the_pass_rule_judges_a_run_at_the_default_settings() -> None:
    spec = shared.SubagentLoadSpec()
    sc = {
        "cycles": spec.cycles,
        "idle_s": spec.idle_s,
        "large_rounds": spec.large_rounds,
        "large_reply_bytes": spec.large_reply_bytes,
    }

    for history in spec.histories:
        combo = _rule_combo(10, 0, history=history)
        assert subs.cycles_rule(sc, combo, "target") == ("pass", "")


def test_the_pass_rule_fails_a_combo_whose_roots_did_not_do_their_work() -> None:
    sc = {"cycles": 5, "idle_s": 75.0, "large_rounds": 6, "large_reply_bytes": 100_000}

    assert subs.cycles_rule(sc, _rule_combo(10, 0, intact=0), "target") == (
        "fail",
        "history not intact in every root",
    )
    assert subs.cycles_rule(sc, _rule_combo(10, 0, seen=4), "target") == (
        "fail",
        "child turns seen after the follow-up 4 < 5",
    )
    assert subs.cycles_rule(sc, _rule_combo(None, None, seen=4), "target") == (
        "fail",
        "child turns seen after the follow-up 4 < 5; "
        "not measured: a timer drop failed at the second or last close",
    )
    assert subs.cycles_rule(sc, _rule_combo(9999, 3, intact=0), "local")[0] == "n/a"


def test_check_fails_a_target_combo_that_fails_the_pass_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.perf import shared_budget

    growth = {"small": 120, "large": 900}

    async def combo(
        _launcher: Any, _workdir: Path, _spec: Any, history: str, *_args: Any
    ) -> dict[str, Any]:
        return {
            **_rule_combo(growth[history], 0, history=history),
            "cycle_gc_objects_after_close": [],
            "checks": {},
        }

    monkeypatch.setattr(subs, "_cycles_combo", combo)
    spec = shared.SharedSpec(
        subagent_load=shared.SubagentLoadSpec(
            histories=("small", "large"), memory_counts=(5,)
        )
    )
    runs = {
        runtime: asyncio.run(
            subs.run_cycles(
                Launcher(Variant.parse(f".@{runtime}"), tmp_path, "c" * 40),
                tmp_path,
                spec,
                scratch_root=tmp_path / runtime,
            )
        )
        for runtime in ("target", "local")
    }

    problems = {
        runtime: shared_budget.check(
            {"runtime": runtime, "scenarios": {subs.CYCLES: report}}, {"runtimes": {}}
        )
        for runtime, report in runs.items()
    }

    assert problems["target"] == [
        "[target/subagent_cycles] large_5: pass rule failed: "
        "cycle_gc_objects_growth 900 > 500"
    ]
    assert problems["local"] == []
    rendered = "\n".join(subs.render_section(subs.CYCLES, runs["target"]))
    assert "| pass |" in rendered
    assert "| fail: cycle_gc_objects_growth 900 > 500 |" in rendered


def test_timers_drained_gets_no_mark_in_a_compare() -> None:
    assert subs._compare_mark("large_5_cycle_timers_drained", 285, 324) == ("+14%", "")
    for metric in (
        "large_5_cycle_gc_objects_held_by_timers",
        "large_5_gc_objects_held_by_timers_after_close",
        "large_5_cycle_footprint_growth_mib",
        "large_5_cycle_traced_growth_mib",
    ):
        assert subs._compare_mark(metric, 10, 30)[1] == ""
