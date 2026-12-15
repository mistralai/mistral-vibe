from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

from scripts.perf import sessions, sessions_model
from scripts.perf.client import JsonObject, NotificationHandler
from scripts.perf.launch import Launcher, Variant
from scripts.perf.sessions_model import SessionsFakeModel, StreamRound, marker

VIBE_DIR = Path(__file__).resolve().parents[3]


def test_parse_ps_counts_the_tree_by_kind_and_keeps_cpu_to_the_app_server() -> None:
    ps_out = (
        "  100     1 102400   0:10.50 /venv/bin/python3 -c from vibe.app_server.stdio import main\n"
        "  200   100  10240   0:00.50 /venv/bin/vibe-background --worker\n"
        "  300   100   5120   0:00.20 /usr/bin/python3 /perf/fake_mcp.py fake_mcp_1\n"
        "  400   100   2048   0:00.01 /bin/bash -c sleep 0.5\n"
        "  401   400   1024   0:00.00 sleep 0.5\n"
        "  402   100      0   0:00.00 (git)\n"
        "  403   100      0   0:00.00 [sh] <defunct>\n"
        "  999     1  50000   1:00.00 /usr/bin/other\n"
    )

    cpu, root_rss, tree_rss, kinds = sessions.parse_ps(ps_out, [100])

    assert cpu == {100: pytest.approx(10.5)}
    assert root_rss == 100.0
    assert tree_rss == 118.0
    assert kinds == {
        "app_server": 1,
        "defunct": 2,
        "mcp": 1,
        "shell": 2,
        "vibe-background": 1,
    }


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("0:01.25", 1.25),
        ("12:03", 723.0),
        ("01:00:00", 3600.0),
        ("2-00:00:01", 172801.0),
    ],
)
def test_cpu_time_reads_every_ps_format(text: str, seconds: float) -> None:
    assert sessions._cpu_seconds(text) == pytest.approx(seconds)


def test_an_empty_scenario_list_is_refused() -> None:
    with pytest.raises(ValueError, match="--scenarios is empty"):
        sessions.SessionsSpec(scenarios=())


@pytest.mark.asyncio
async def test_a_stopped_peer_leaves_its_running_turn_to_the_next_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run()
    peer = sessions.Session(_FakeConnection(alive=True), "3", "sid", "s001")
    settled: list[bool] = []

    async def turn(*_args: Any, **_kwargs: Any) -> sessions.TurnRecord:
        raise TimeoutError("s001 turn 1 did not complete")

    async def probe_turns(_probe: sessions.Session) -> list[sessions.TurnRecord]:
        await asyncio.sleep(0.01)
        return []

    async def settle_leftovers() -> int:
        settled.append(True)
        return 1

    monkeypatch.setattr(run, "turn", turn)
    monkeypatch.setattr(run, "probe_turns", probe_turns)
    monkeypatch.setattr(run, "settle_leftovers", settle_leftovers)
    monkeypatch.setattr(
        sessions, "sample_tree", lambda _roots: sessions.Sample(0.0, {}, 0.0, 0.0, {})
    )

    _, stats, leftover = await sessions._isolation_step(run, peer, [peer])

    assert stats.stopped == 1
    assert settled == [True]
    assert leftover == 1


def _fake_open_sessions(run: sessions.SessionsRun) -> Any:
    async def open_sessions(count: int) -> None:
        while len(run.sessions) < count:
            index = len(run.sessions)
            conn: Any = _FakeConnection(alive=True)
            run.sessions.append(
                sessions.Session(conn, "2", f"sid{index}", f"s{index:03d}")
            )

    return open_sessions


@pytest.mark.asyncio
async def test_idle_times_a_fresh_probe_at_every_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run()
    probes: list[str] = []

    async def idle_window() -> dict[str, Any]:
        return {}

    async def probe_turns(probe: sessions.Session) -> list[sessions.TurnRecord]:
        probes.append(probe.label)
        return []

    async def measured(work: Any, **_kwargs: Any) -> tuple[Any, dict[str, Any]]:
        return await work, {}

    monkeypatch.setattr(sessions, "SETTLE_S", 0.0)
    monkeypatch.setattr(run, "open_sessions", _fake_open_sessions(run))
    monkeypatch.setattr(run, "idle_window", idle_window)
    monkeypatch.setattr(run, "probe_turns", probe_turns)
    monkeypatch.setattr(run, "measured", measured)

    await sessions.scenario_idle(run)

    assert probes == ["s000", "s009", "s029", "s059", "s099"]


@pytest.mark.asyncio
async def test_isolation_times_a_fresh_probe_at_every_step_never_a_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run()
    seen: list[tuple[str, list[str]]] = []
    alike = {m: {"p50": 1.0, "p95": 1.0} for m in sessions.RATIO_METRICS}

    async def build_history(*_args: Any) -> None:
        return None

    async def isolation_step(
        _run: sessions.SessionsRun,
        probe: sessions.Session,
        peers: list[sessions.Session],
    ) -> tuple[dict[str, Any], sessions.PeerStats, int]:
        seen.append((probe.label, [p.label for p in peers]))
        stats = sessions.PeerStats()
        stats.turns = len(peers)
        return dict(alike), stats, 0

    monkeypatch.setattr(run, "open_sessions", _fake_open_sessions(run))
    monkeypatch.setattr(run, "build_history", build_history)
    monkeypatch.setattr(sessions, "_isolation_step", isolation_step)

    await sessions.scenario_isolation(run)

    probes = [probe for probe, _ in seen]
    peers = [peer for _, step_peers in seen for peer in step_peers]
    assert probes == ["s000", "s001", "s002", "s003"]
    assert not set(peers) & set(probes)
    assert [len(step_peers) for _, step_peers in seen] == [0, 1, 5, 9]
    # Fresh peers at every step: no peer streams in two steps and carries extra history.
    assert len(peers) == len(set(peers)) == 15


def test_isolation_needs_the_probe_alone_as_its_baseline() -> None:
    with pytest.raises(ValueError, match="must start with 0"):
        sessions.SessionsSpec(peer_counts=(1, 5))


def test_isolation_measures_the_probe_alone_before_any_peer() -> None:
    with pytest.raises(ValueError, match="must start with 0"):
        sessions.SessionsSpec(peer_counts=(1, 5, 0))


def test_busy_cannot_ask_for_more_working_sessions_than_open_ones() -> None:
    with pytest.raises(ValueError, match="from 1 to --sessions"):
        sessions.SessionsSpec(sessions=5, busy_counts=(1, 10))


def test_idle_counts_must_grow_since_sessions_are_only_ever_opened() -> None:
    with pytest.raises(ValueError, match="increasing"):
        sessions.SessionsSpec(idle_counts=(10, 1))


class _FakeConnection:
    """A connection whose server answers ``turn/start`` and never completes the turn."""

    def __init__(self, *, alive: bool) -> None:
        self.pid: int | None = None
        self.on_notification: list[NotificationHandler] = []
        self._alive = alive

    @property
    def alive(self) -> bool:
        return self._alive

    def new_channel(self) -> str:
        return "2"

    async def initialize(self, channel: str, *, timeout: float = 0) -> JsonObject:
        return {}

    async def request(
        self,
        channel: str,
        method: str,
        params: JsonObject,
        *,
        kind: str | None = None,
        timeout: float = 0,
    ) -> JsonObject:
        return {"turn": {"id": "t1"}}

    async def close_channel(self, channel: str) -> None:
        return None

    async def stop(self, grace: float = 0, *, close_first: bool = False) -> int | None:
        return None


def _run() -> sessions.SessionsRun:
    launcher = Launcher(Variant("HEAD"), VIBE_DIR, "0" * 40)
    return sessions.SessionsRun(launcher, sessions.SessionsSpec(), VIBE_DIR, "busy")


def test_chunks_written_in_the_same_microsecond_each_count_once() -> None:
    run, conn = _run(), _FakeConnection(alive=True)
    handle = run._handler(conn)
    record = sessions.TurnRecord("s001", 2, t_send=100.0)
    run._active[id(conn), "2"] = record
    stamps = "BENCHTS{100.5|s001.2.0.0} a BENCHTS{100.5|s001.2.0.1} b"

    handle("2", "session/updated", {"text": stamps})
    handle("2", "session/updated", {"text": stamps})

    assert len(record.event_ms) == 2


@pytest.mark.asyncio
async def test_a_turn_fails_at_once_when_the_app_server_exits() -> None:
    run = _run()
    session = sessions.Session(_FakeConnection(alive=False), "2", "sid", "s001")
    started = time.monotonic()

    with pytest.raises(RuntimeError, match="exited during s001 turn 1"):
        await run.turn(session, "fast", tools=False)

    assert time.monotonic() - started < 1


@pytest.mark.asyncio
async def test_a_history_turn_that_fails_stops_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run()
    sessions_ = [
        sessions.Session(_FakeConnection(alive=True), "2", f"sid{i}", f"s{i:03d}")
        for i in range(2)
    ]

    async def turn(
        session: sessions.Session, _stream: str, *, tools: bool
    ) -> sessions.TurnRecord:
        record = sessions.TurnRecord(session.label, 1, t_send=0.0)
        failed = session.label == "s001"
        record.status, record.error = (
            ("failed", "boom") if failed else ("completed", None)
        )
        return record

    monkeypatch.setattr(run, "turn", turn)

    with pytest.raises(RuntimeError, match="1 history turn.*s001 turn 1: failed: boom"):
        await run.build_history(sessions_, 3)


async def _post(port: int, body: dict[str, Any]) -> str:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    data = json.dumps(body).encode()
    writer.write(
        b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n"
        + f"Content-Length: {len(data)}\r\n\r\n".encode()
        + data
    )
    await writer.drain()
    received = b""
    while b"[DONE]" not in received:
        chunk = await reader.read(65536)
        if not chunk:
            break
        received += chunk
    writer.close()
    return received.decode()


@pytest.mark.asyncio
async def test_the_fake_model_calls_the_shell_then_the_mcp_servers_then_streams_stamped_text() -> (
    None
):
    model = SessionsFakeModel(mcp_servers=("fake_mcp_1",))
    port = model.start()
    tools = [
        {"type": "function", "function": {"name": "bash"}},
        {"type": "function", "function": {"name": "run_typescript"}},
    ]
    user = {"role": "user", "content": f"{marker('s001', 3, 'fast', tools=True)} go"}
    tool_turn = {"role": "assistant", "tool_calls": [{"id": "c"}]}
    try:
        shell = await _post(port, {"stream": True, "tools": tools, "messages": [user]})
        mcp = await _post(
            port, {"stream": True, "tools": tools, "messages": [user, tool_turn]}
        )
        text = await _post(
            port,
            {"stream": True, "tools": tools, "messages": [user, tool_turn, tool_turn]},
        )
    finally:
        model.stop()

    assert '"name": "bash"' in shell and "sleep 0.5" in shell
    assert '"name": "run_typescript"' in mcp and "mcp_fake_mcp_1" in mcp
    assert "BENCHTS{" in text and '"finish_reason": "stop"' in text
    assert [(r.label, r.turn, r.round) for r in model.requests] == [
        ("s001", 3, 0),
        ("s001", 3, 1),
        ("s001", 3, 2),
    ]
    assert [(t.round, t.tool_s) for t in model.tool_rounds] == [(0, 0.5), (1, 0.0)]


@pytest.mark.asyncio
async def test_the_fake_model_records_an_error_when_tools_are_asked_but_not_offered() -> (
    None
):
    model = SessionsFakeModel()
    port = model.start()
    user = {"role": "user", "content": f"{marker('s001', 1, 'fast', tools=True)} go"}
    try:
        text = await _post(port, {"stream": True, "tools": [], "messages": [user]})
    finally:
        model.stop()

    assert "BENCHTS{" in text
    assert model.errors == ["s001#1: tools asked, but no bash or shell tool offered"]


def test_cpu_is_reported_per_app_server_process_and_summed() -> None:
    first = sessions.Sample(0.0, {1: 0.0, 2: 0.0}, 100.0, 120.0, {"app_server": 2})
    last = sessions.Sample(2.0, {1: 1.6, 2: 0.4}, 100.0, 130.0, {"app_server": 2})

    result = sessions.resources([first, last])

    assert result["cpu_pct_per_process"] == [80.0, 20.0]
    assert result["cpu_pct_of_core"] == 100.0
    assert result["cpu_pct_max_process"] == 80.0


@pytest.mark.asyncio
async def test_stopping_peers_cancels_turns_that_outlast_the_drain() -> None:
    async def finishes() -> None:
        await asyncio.sleep(0)

    async def hangs() -> None:
        await asyncio.sleep(3600)

    peers = [asyncio.create_task(finishes()), asyncio.create_task(hangs())]

    cancelled = await sessions._stop_peers(peers, drain_s=0.05)

    assert cancelled == 1
    assert all(p.done() for p in peers)


def test_p95_interpolates_instead_of_returning_the_max_of_twenty_values() -> None:
    stats = sessions.summary([float(v) for v in range(1, 21)])

    assert stats == {"n": 20, "p50": 10.5, "p95": 19.05, "max": 20.0}


def test_pacing_is_judged_per_stream_and_reported_for_probe_and_peers_apart() -> None:
    run = _run()
    run.model.streams.extend([
        StreamRound(1.0, "s000", 1, 20.0, 21.0),
        StreamRound(1.0, "s001", 1, 2.0, 4.0),
        StreamRound(1.0, "s002", 1, 2.0, 5.0),
    ])

    health = run._model_health(0.0, 2.0, {"probe": {"s000"}, "peers": {"s001", "s002"}})

    assert health["model_pacing_ratio"]["probe"]["p50"] == 1.05
    assert health["model_pacing_ratio"]["peers"]["p50"] == 2.25
    assert health["model_slow_streams"] == ["peers"]
    assert health["model_saturated"]


@pytest.mark.asyncio
async def test_settling_leftovers_counts_turns_still_running_and_unconfirmed_starts() -> (
    None
):
    run = _run()
    finished, running = (1, "2", "t1"), (1, "3", "t2")
    run._turn_done[finished] = asyncio.Event()
    run._turn_done[finished].set()
    run._turn_done[running] = asyncio.Event()
    run._inflight.update({finished, running})
    run.unconfirmed_starts = 1

    left = await run.settle_leftovers(timeout=0.05)

    assert left == 2
    assert run._inflight == {running}
    assert run.unconfirmed_starts == 0


def test_a_low_open_file_limit_is_raised_or_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import resource

    limits = {"soft": 256}
    tried: list[int] = []

    def getrlimit(_kind: int) -> tuple[int, int]:
        return limits["soft"], resource.RLIM_INFINITY

    def setrlimit(_kind: int, value: tuple[int, int]) -> None:
        tried.append(value[0])
        if value[0] == 65536:
            raise ValueError("over kern.maxfilesperproc")
        limits["soft"] = value[0]

    monkeypatch.setattr(resource, "getrlimit", getrlimit)
    monkeypatch.setattr(resource, "setrlimit", setrlimit)

    assert sessions.ensure_open_files()["open_files_soft"] == 10240
    assert tried == [65536, 10240]

    monkeypatch.setattr(resource, "getrlimit", lambda _kind: (256, 1024))
    with pytest.raises(RuntimeError, match="open-file limit 1024 is under 4096"):
        sessions.ensure_open_files()


def test_a_high_finite_open_file_limit_is_kept_under_an_unlimited_hard_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import resource

    tried: list[int] = []
    monkeypatch.setattr(
        resource, "getrlimit", lambda _kind: (184320, resource.RLIM_INFINITY)
    )
    monkeypatch.setattr(
        resource, "setrlimit", lambda _kind, value: tried.append(value[0])
    )

    assert sessions.ensure_open_files()["open_files_soft"] == 184320
    assert tried == []


def test_an_unlimited_open_file_soft_limit_is_lowered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import resource

    tried: list[int] = []
    monkeypatch.setattr(
        resource,
        "getrlimit",
        lambda _kind: (resource.RLIM_INFINITY, resource.RLIM_INFINITY),
    )
    monkeypatch.setattr(
        resource, "setrlimit", lambda _kind, value: tried.append(value[0])
    )

    limits = sessions.ensure_open_files()

    assert limits["open_files_soft"] == sessions.OPEN_FILES_CAP
    assert limits["open_files_soft_before"] == resource.RLIM_INFINITY
    assert tried == [sessions.OPEN_FILES_CAP]


def test_an_unlimited_open_file_soft_limit_falls_back_when_the_cap_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import resource

    tried: list[int] = []

    def setrlimit(_kind: int, value: tuple[int, int]) -> None:
        tried.append(value[0])
        if value[0] == sessions.OPEN_FILES_CAP:
            raise ValueError("over kern.maxfilesperproc")

    monkeypatch.setattr(
        resource,
        "getrlimit",
        lambda _kind: (resource.RLIM_INFINITY, resource.RLIM_INFINITY),
    )
    monkeypatch.setattr(resource, "setrlimit", setrlimit)

    assert sessions.ensure_open_files()["open_files_soft"] == 10240
    assert tried == [sessions.OPEN_FILES_CAP, 10240]


@pytest.mark.asyncio
async def test_a_refused_open_file_limit_leaves_no_scratch_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[str] = []

    def refuse() -> dict[str, Any]:
        raise RuntimeError("open-file limit 256 is under 4096")

    monkeypatch.setattr(sessions, "ensure_open_files", refuse)
    monkeypatch.setattr(sessions.tempfile, "mkdtemp", lambda **_kw: created.append("x"))

    with pytest.raises(RuntimeError, match="under 4096"):
        await sessions.run_variant(_run().launcher, sessions.SessionsSpec())

    assert created == []


def test_idle_cpu_shows_the_busiest_process_when_there_are_several() -> None:
    idle = {
        "cpu_pct_of_core": 3.0,
        "cpu_pct_max_process": 2.0,
        "cpu_pct_per_process": [2.0, 1.0],
    }

    assert sessions._cpu(idle) == "3.0 (max 2.0)"


@pytest.mark.asyncio
async def test_the_idle_window_keeps_cpu_per_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run()
    first = sessions.Sample(0.0, {1: 0.0, 2: 0.0}, 1.0, 1.0, {"app_server": 2})
    later = sessions.Sample(1.0, {1: 0.2, 2: 0.1}, 1.0, 1.0, {"app_server": 2})
    samples = iter([first])
    monkeypatch.setattr(sessions, "sample_tree", lambda _roots: next(samples, later))
    monkeypatch.setattr(sessions, "IDLE_WINDOW_S", 0)
    monkeypatch.setattr(sessions, "SAMPLE_EVERY_S", 3600)

    idle = await run.idle_window()

    assert idle["cpu_pct_per_process"] == [20.0, 10.0]


def _stats(p50: float, p95: float, n: int = 20) -> dict[str, Any]:
    return {"n": n, "p50": p50, "p95": p95, "max": p95}


def test_the_report_has_a_table_per_scenario_and_the_processes_left_after_close() -> (
    None
):
    step = {
        "turns": 20,
        "first_model_request_ms": _stats(40.0, 220.0),
        "turn_ms": _stats(700.0, 900.0, n=3),
        "tool_turnaround_ms": _stats(90.0, 120.0),
        "cpu_pct_of_core": 55.0,
        "cpu_pct_max_process": 55.0,
        "cpu_pct_per_process": [55.0],
        "tree_rss_peak_mib": 300.0,
        "processes_peak_by_kind": {"app_server": 1, "mcp": 4},
        "failed_turns": 0,
        "model_saturated": True,
    }
    after = {"processes_by_kind": {"app_server": 1}, "tree_rss_mib": 250.0}
    report = {
        "variant": "vibe",
        "sha": "0123456789abcdef",
        "wall_s": 12.0,
        "spec": {
            "transport": "stdio-multiplex",
            "processes": 1,
            "stream": "normal",
            "peer_stream": "saturated",
            "tools": True,
            "mcp_servers": 2,
        },
        "machine": {
            "platform": "darwin",
            "machine": "arm64",
            "cpus": 14,
            "python": "3.12",
            "load_avg": [1.0, 1.0, 1.0],
        },
        "scenarios": {
            "busy": {
                "history_turns": 0,
                "history_build_s": 0.0,
                "steps": [{"open_sessions": 30, "busy": 30, **step}],
                "after_close": after,
            },
            "paced": {
                "history_turns": 200,
                "history_build_s": 0.0,
                "pause_s": [2.0, 10.0],
                "steps": [
                    {
                        "open_sessions": 30,
                        "busy": 10,
                        "working_at_once": {"n": 20, "p50": 2.0, "p95": 3.6, "max": 4},
                        **step,
                    }
                ],
                "after_close": after,
            },
            "isolation": {
                "peer_history_turns": 200,
                "history_build_s": 3.0,
                "steps": [
                    {"peers": 0, **step, "valid": True},
                    {
                        "peers": 5,
                        **step,
                        "peer_turns": 40,
                        "peer_failed": 1,
                        "peers_stopped": 2,
                        "peers_cancelled": 1,
                        "invalid_reasons": ["peers stopped 2"],
                        "valid": False,
                        "slowdown_vs_alone": {
                            "first_model_request_ms": {"p50": 2.0, "p95": 3.5},
                            "first_event_ms": {"p50": None, "p95": None},
                            "turn_ms": {"p50": 1.1, "p95": 1.2},
                        },
                    },
                ],
                "after_close": after,
            },
            "churn": {
                "sessions": 30,
                "rounds": [
                    {
                        "round": 1,
                        "created": 60,
                        "root_rss_mib": 400.0,
                        "tree_rss_mib": 450.0,
                        "processes_by_kind": {"app_server": 1},
                    }
                ],
                "after_close": after,
            },
        },
    }

    md = sessions.render_markdown(report)

    assert "| 30 | 30 | 20 | 40 / 220 |" in md
    assert "every round starting together: a stress test" in md
    assert "own pace (history 200 turns, pauses 2-10 s between turns" in md
    assert "| 30 | 10 | 2 / 4 | 20 | 40 / 220 |" in md
    assert "| 700 / max 900 | 90 / 120 |" in md
    assert "app_server 1, mcp 4" in md
    assert "⚠ model" in md
    assert "| 5 | 40 (1) | ×2.0 / ×3.5 · – / – · ×1.1 / ×1.2 |" in md
    assert "⚠ peers stopped 2" in md
    assert "peers cancelled 1" in md
    assert "| 1 | 60 | 400.0 | 450.0 | app_server 1 |" in md
    assert "| busy | app_server 1 | 250.0 | 0 |" in md


def test_paced_spreads_the_starts_and_keeps_every_pause_in_bounds() -> None:
    plan = sessions.paced_plan(10, 4, (2.0, 10.0), "seed")

    assert plan == sessions.paced_plan(10, 4, (2.0, 10.0), "seed")
    assert all(len(waits) == 4 for waits in plan)
    starts = [waits[0] for waits in plan]
    assert all(0 <= start <= 10.0 for start in starts)
    assert max(starts) - min(starts) > 2.0
    assert all(2.0 <= pause <= 10.0 for waits in plan for pause in waits[1:])


def test_working_at_once_counts_the_turns_running_when_each_was_sent() -> None:
    records = [
        sessions.TurnRecord("s000", 1, t_send=0.0, t_done=3.0),
        sessions.TurnRecord("s001", 1, t_send=1.0, t_done=2.0),
        sessions.TurnRecord("s002", 1, t_send=2.0, t_done=4.0),
        sessions.TurnRecord("s003", 1, t_send=5.0, t_done=6.0),
    ]

    assert sessions.working_at_once(records) == [1, 2, 2, 1]


def test_a_pause_longer_at_its_shortest_than_at_its_longest_is_refused() -> None:
    with pytest.raises(ValueError, match="--pause"):
        sessions.SessionsSpec(pause_s=(5.0, 1.0))


@pytest.mark.asyncio
async def test_paced_sessions_wait_their_own_pauses_then_take_agent_turns_with_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = sessions.SessionsRun(
        Launcher(Variant("HEAD"), VIBE_DIR, "0" * 40),
        sessions.SessionsSpec(sessions=3, busy_counts=(2,), rounds=2, pause_s=(0, 0)),
        VIBE_DIR,
        "paced",
    )
    sent: list[tuple[str, float, str, bool]] = []
    started = time.perf_counter()
    plan = [[0.0, 0.05], [0.02, 0.0]]

    async def turn(
        session: sessions.Session, stream: str, *, tools: bool
    ) -> sessions.TurnRecord:
        now = time.perf_counter()
        sent.append((session.label, now - started, stream, tools))
        return sessions.TurnRecord(session.label, 1, t_send=now, t_done=now)

    async def measured(work: Any, **_kwargs: Any) -> tuple[Any, dict[str, Any]]:
        return await work, {}

    monkeypatch.setattr(sessions, "N_MIN", 4)
    monkeypatch.setattr(sessions, "paced_plan", lambda *_args: plan)
    monkeypatch.setattr(run, "open_sessions", _fake_open_sessions(run))
    monkeypatch.setattr(run, "turn", turn)
    monkeypatch.setattr(run, "measured", measured)

    result = await sessions.scenario_paced(run)

    assert sorted(label for label, *_ in sent) == ["s000", "s000", "s001", "s001"]
    assert {(stream, tools) for *_, stream, tools in sent} == {("agent", True)}
    s000 = [at for label, at, *_ in sent if label == "s000"]
    s001 = [at for label, at, *_ in sent if label == "s001"]
    assert s001[0] >= 0.02 and s000[1] - s000[0] >= 0.05
    [step] = result["steps"]
    assert step["busy"] == 2 and step["turns_per_session"] == 2
    assert step["working_at_once"]["max"] == 1


class _StartingConnection(_FakeConnection):
    """A connection whose server answers ``session/start`` with a session id."""

    async def request(
        self,
        channel: str,
        method: str,
        params: JsonObject,
        *,
        kind: str | None = None,
        timeout: float = 0,
    ) -> JsonObject:
        return {"state": {"session": {"id": "sid"}}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "tools", "warm_up_tools"),
    [("paced", False, True), ("busy", False, False), ("busy", True, True)],
)
async def test_warm_up_turns_use_tools_whenever_the_measured_turns_do(
    monkeypatch: pytest.MonkeyPatch, scenario: str, tools: bool, warm_up_tools: bool
) -> None:
    run = sessions.SessionsRun(
        Launcher(Variant("HEAD"), VIBE_DIR, "0" * 40),
        sessions.SessionsSpec(sessions=2, busy_counts=(1,), tools=tools),
        VIBE_DIR,
        scenario,
    )
    run.conns = [_StartingConnection(alive=True)]
    warm_ups: list[bool] = []

    async def turn(
        session: sessions.Session, _stream: str, *, tools: bool
    ) -> sessions.TurnRecord:
        warm_ups.append(tools)
        record = sessions.TurnRecord(session.label, 1, t_send=0.0)
        record.status = "completed"
        return record

    monkeypatch.setattr(run, "turn", turn)

    await run.open_sessions(2)

    assert warm_ups == [warm_up_tools, warm_up_tools]


@pytest.mark.asyncio
async def test_the_agent_stream_thinks_before_every_answer_and_times_the_request_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        sessions_model.PROFILES,
        "agent",
        sessions_model.Profile(chunks=2, chars=38, interval_s=0.001, think_s=0.2),
    )
    model = SessionsFakeModel()
    port = model.start()
    tools = [{"type": "function", "function": {"name": "bash"}}]
    user = {"role": "user", "content": f"{marker('s001', 1, 'agent', tools=True)} go"}
    tool_turn = {"role": "assistant", "tool_calls": [{"id": "c"}]}
    try:
        started = time.perf_counter()
        shell = await _post(port, {"stream": True, "tools": tools, "messages": [user]})
        after_shell = time.perf_counter()
        text = await _post(
            port, {"stream": True, "tools": tools, "messages": [user, tool_turn]}
        )
        after_text = time.perf_counter()
    finally:
        model.stop()

    assert "sleep 0.5" in shell and "BENCHTS{" in text
    assert after_shell - started >= 0.2 and after_text - after_shell >= 0.2
    first, second = model.requests
    [tool_round] = model.tool_rounds
    assert tool_round.t_done - first.t >= 0.2
    assert second.t < after_text - 0.2


@pytest.mark.skipif(
    os.environ.get("VIBE_PERF_SMOKE") != "1",
    reason="starts a real app server for about three minutes; set VIBE_PERF_SMOKE=1",
)
@pytest.mark.timeout(480)
def test_a_small_sessions_run_completes_every_turn(tmp_path: Path) -> None:
    out = tmp_path / "sessions.json"
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.perf",
                "sessions",
                "run",
                str(VIBE_DIR),
                "--idle-counts",
                "1,3",
                "--sessions",
                "3",
                "--busy-counts",
                "1,3",
                "--peer-counts",
                "0,2",
                "--rounds",
                "2",
                "--probe-turns",
                "3",
                "--churn",
                "2",
                "--pause",
                "0,0.2",
                "--tools",
                "--mcp-servers",
                "1",
                "--out",
                str(out),
                "--python",
                sys.executable,
                "--lock",
                str(tmp_path / "lock"),
            ],
            cwd=VIBE_DIR,
            capture_output=True,
            text=True,
            timeout=450,  # under the test's own timeout, so a hang fails with the bench's stderr
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        pytest.fail(f"the bench did not finish in {exc.timeout:g} s:\n{stderr[-4000:]}")

    assert result.returncode == 0, result.stderr[-4000:]
    report = json.loads(out.read_text())
    scenarios = report["scenarios"]
    steps = [
        *(s["probe"] for s in scenarios["idle"]["steps"]),
        *scenarios["busy"]["steps"],
        *scenarios["paced"]["steps"],
        *scenarios["isolation"]["steps"],
    ]
    assert all(s["failed_turns"] == 0 for s in steps)
    assert all(s["first_model_request_ms"]["p50"] is not None for s in steps)
    assert all(s["tool_turnaround_ms"]["n"] > 0 for s in steps)
    assert all(not s["model_errors"] for s in steps)
    assert all(s["valid"] for s in scenarios["isolation"]["steps"])
    assert all(s["turns"] >= sessions.N_MIN for s in scenarios["busy"]["steps"])
    assert all(s["turns"] >= sessions.N_MIN for s in scenarios["paced"]["steps"])
    busy_kinds = scenarios["busy"]["steps"][-1]["processes_peak_by_kind"]
    assert busy_kinds.get("mcp", 0) >= 1 and busy_kinds.get("shell", 0) >= 1
    assert len(scenarios["churn"]["rounds"]) == 3
    for scenario in scenarios.values():
        assert set(scenario["after_close"]["processes_by_kind"]) <= {
            "app_server",
            "vibe-background",
        }


@pytest.mark.skipif(
    os.environ.get("VIBE_PERF_SMOKE") != "1" or sys.platform == "win32",
    reason="starts a real shared app server for about a minute; set VIBE_PERF_SMOKE=1",
)
@pytest.mark.timeout(300)
def test_a_small_run_over_the_shared_socket_completes_every_turn(
    tmp_path: Path,
) -> None:
    out = tmp_path / "sessions.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.perf",
            "sessions",
            "run",
            str(VIBE_DIR),
            "--transport",
            "shared-socket",
            "--scenarios",
            "idle,busy,churn",
            "--idle-counts",
            "1,3",
            "--sessions",
            "3",
            "--busy-counts",
            "1,3",
            "--rounds",
            "2",
            "--probe-turns",
            "3",
            "--churn",
            "1",
            "--tools",
            "--out",
            str(out),
            "--python",
            sys.executable,
            "--lock",
            str(tmp_path / "lock"),
        ],
        cwd=VIBE_DIR,
        capture_output=True,
        text=True,
        timeout=280,
        check=False,
    )

    assert result.returncode == 0, result.stderr[-4000:]
    report = json.loads(out.read_text())
    assert report["spec"]["transport"] == "shared-socket"
    scenarios = report["scenarios"]
    steps = [
        *(s["probe"] for s in scenarios["idle"]["steps"]),
        *scenarios["busy"]["steps"],
    ]
    assert all(s["failed_turns"] == 0 for s in steps)
    assert all(s["tool_turnaround_ms"]["n"] > 0 for s in steps)
    assert all(not s["model_errors"] for s in steps)
    for scenario in scenarios.values():
        assert set(scenario["after_close"]["processes_by_kind"]) <= {
            "app_server",
            "vibe-background",
        }
