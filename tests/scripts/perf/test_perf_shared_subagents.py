from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast

import pytest

from scripts.perf import shared, shared_probe, shared_subagents as subs
from scripts.perf.launch import Launcher, Variant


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
                "5_closed": _snapshot(footprint=250, objects=35_000, backends=0),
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
    assert summary["gc_objects_after_close"] == 5000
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

    monkeypatch.setattr(_configuration, "_adapter_limits", lambda _adapter: Limits())
    shared_probe._limit_idle_child_unload("7")
    assert limits().idle_child_unload_s == 7.0

    monkeypatch.setattr(_configuration, "_adapter_limits", lambda _adapter: OldLimits())
    shared_probe._limit_idle_child_unload("7")
    assert limits() == OldLimits()

    shared_probe._limit_idle_child_unload(None)
    assert limits() == OldLimits()


def test_play_memory_walks_the_states_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shared, "POST_CLOSE_DELAY_S", 0.0)
    monkeypatch.setattr(subs, "SETTLE_QUIET_S", 0.0)
    monkeypatch.setattr(subs, "FOLLOWUP_SETTLE_S", 0.0)
    events: list[str] = []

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

        async def snapshot(self, *, relief: bool = False) -> dict[str, Any]:
            events.append("snapshot-relief" if relief else "snapshot")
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

        async def snapshot(self, *, relief: bool = False) -> dict[str, Any]:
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


def test_the_target_runtime_gets_no_unload_delay_and_an_idle_phase_past_its_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[shared.SubagentLoadSpec] = []

    async def combo(
        _launcher: Any, _workdir: Path, spec: shared.SharedSpec, *_args: Any
    ) -> dict[str, Any]:
        seen.append(spec.subagent_load)
        return {
            "history": "small",
            "children": 1,
            "summary": {},
            "followup": {"to_first_child_request_ms": 1, "to_last_child_request_ms": 2},
            "checks": {"history_intact": True, "child_turns_seen_after_followup": 1},
        }

    monkeypatch.setattr(subs, "_memory_combo", combo)
    launcher = Launcher(Variant.parse(".@target"), tmp_path, "c" * 40)
    spec = shared.SharedSpec(
        subagent_load=shared.SubagentLoadSpec(histories=("small",), memory_counts=(1,))
    )

    report = asyncio.run(
        subs.run_memory(launcher, tmp_path, spec, scratch_root=tmp_path / "run")
    )

    assert seen[0].idle_unload_s is None
    assert seen[0].idle_s > subs.TARGET_IDLE_RELEASE_S
    assert report["idle_unload_s"] is None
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
