"""Subagent scenarios for the shared-resources benchmark (opt-in: ``--scenarios``).

``subagent_memory`` measures what idle subagents hold and what waking them costs, per
history size and child count, each on a fresh app server: footprint, objects and live
Sessions with every child loaded, after an idle phase, and after a follow-up round (restore
latency, history intact, child events delivered to the client).

``subagent_cycles`` plays ``subagent_memory``'s root, from open to close, several times in one
app server, and reports whether the objects left after each close keep growing.

``subagent_busy`` runs N subagents at once, each streaming a long answer: CPU per active
subagent, event-loop lag and GIL wait from the perf probe.

All run on either runtime. The idle delay of the local runtime is set through the probe
(``VIBE_SHARED_PROBE_SUBAGENT_IDLE_UNLOAD_S``) because the app server has no setting for it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import random
import re
import shutil
import statistics
import sys
import time
from typing import Any

from scripts.perf import metrics, shared
from scripts.perf.budget.fake_model import _chunk
from scripts.perf.client import CATALOGUE_CHANNEL, JsonObject
from scripts.perf.launch import Launcher

MEMORY = "subagent_memory"
BUSY = "subagent_busy"
CYCLES = "subagent_cycles"
LARGE_HISTORIES = ("large", "tools")
SMALL_REPLY_BYTES = 1_000
SMALL_ROUNDS = 1
SETTLE_QUIET_S = 1.0
ROUND_TIMEOUT_S = 240.0
CHUNK_BYTES = 8192
BUSY_CHUNK_BYTES = 200
BUSY_CHUNK_S = 0.05
BUSY_EDGE_S = 1.5
BUSY_STREAM_FLOOR = 0.8
MAX_CHILDREN = 32
MIN_PROBE_ROWS = 2
FOLLOWUP_SETTLE_S = 2.0
TARGET_IDLE_RELEASE_S = 60.0
IDLE_RELEASE_MARGIN_S = 5.0
# subagent_cycles' pass rule (README, "subagent_cycles"): it judges the target runtime's
# combos at these settings only, since its cap covers the roots from the second to the fifth.
RULE_CYCLES = 5
RULE_CHILDREN = 5
RULE_HISTORIES = ("small", "large")
RULE_LARGE_ROUNDS = 6
RULE_LARGE_REPLY_BYTES = 100_000
RULE_MAX_GC_OBJECTS_GROWTH = 500
RULE_MAX_TRACKED_CLASSES_GROWN = 0
OVER_LIMIT_SPAWNS = 2
_LOG_PREFIX = re.compile(r"^\S+ \d+ \d+ (WARNING|ERROR) (channel=\S+ )?")
_WORDS: list[str] = []


def _words() -> list[str]:
    if not _WORDS:
        rnd = random.Random(7)
        letters = "abcdefghijklmnopqrstuvwxyz"
        _WORDS.extend(
            "".join(rnd.choice(letters) for _ in range(rnd.randint(3, 10)))
            for _ in range(4000)
        )
    return _WORDS


def _text_of(size: int, rnd: random.Random) -> str:
    words, out, total = _words(), [], 0
    while total < size:
        word = rnd.choice(words)
        out.append(word)
        total += len(word) + 1
    return " ".join(out)


class SubagentModel(shared.SharedFakeModel):
    """Plays a root that spawns and messages children, and children that answer at length.

    A root's user message names the step: ``SPAWN_SUBAGENTS``, ``SPAWN_MORE`` or
    ``FOLLOWUPS <round>``. Every child message starts ``Child <name> of R``, and its answer
    is ``reply_bytes`` of text, streamed over ``stream_s`` when that is set.
    """

    def __init__(
        self,
        *,
        children: int,
        reply_bytes: int,
        stream_s: float = 0.0,
        child_tool: bool = False,
    ) -> None:
        super().__init__(subagents=children)
        self.children = children
        self.reply_bytes = reply_bytes
        self.stream_s = stream_s
        self.child_tool = child_tool
        self.requests_per_child_turn = 2 if child_tool else 1
        self.child_requests: dict[str, list[dict[str, Any]]] = {}
        self.marks: dict[str, float] = {}
        self.first_child_request: dict[str, float] = {}
        self.last_child_request: dict[str, float] = {}
        self.running_children = 0
        self.request_count_expected = 0
        self._rnd = random.Random(11)

    @staticmethod
    def _spawn_code(names: list[str]) -> str:
        spawns = ", ".join(
            f"tools.agents.spawn({{name: '{name}', "
            f"message: 'Child {name} of R: read the README and report.', "
            "instructions: 'Answer briefly.'})"
            for name in names
        )
        return f"async function main() {{ return await Promise.all([{spawns}]); }}"

    def _followup_code(self, round_: str) -> str:
        sends = ", ".join(
            f"tools.agents.send_message({{agent_path: 'child-{i}', "
            f"message: 'Child child-{i} of R FOLLOWUP {round_}: continue and report.'}})"
            for i in range(1, self.children + 1)
        )
        return f"async function main() {{ return await Promise.all([{sends}]); }}"

    async def _write_text(self, writer: Any, size: int) -> None:
        text = _text_of(size, self._rnd)
        step = BUSY_CHUNK_BYTES if self.stream_s else CHUNK_BYTES
        pieces = [text[i : i + step] for i in range(0, len(text), step)]
        stream_s = self.stream_s * (
            BUSY_STREAM_FLOOR + (1 - BUSY_STREAM_FLOOR) * self._rnd.random()
        )
        pause = stream_s / len(pieces) if self.stream_s else 0.0
        for piece in pieces:
            delta = {"choices": [{"delta": {"content": piece}, "index": 0}]}
            _chunk(writer, f"data: {json.dumps(delta)}\n\n".encode())
            if pause:
                await writer.drain()
                await asyncio.sleep(pause)
        done = {
            "choices": [{"delta": {}, "index": 0, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 90},
        }
        _chunk(writer, f"data: {json.dumps(done)}\n\ndata: [DONE]\n\n".encode())
        _chunk(writer, b"")
        await writer.drain()

    async def _respond(self, writer: Any, body: dict[str, Any]) -> None:
        if not body.get("stream"):
            return await super()._respond(writer, body)
        messages = body.get("messages") or []
        last = messages[-1] if messages else {}
        text = json.dumps(last) if last.get("role") == "user" else ""
        now = time.monotonic()
        code: str | None = None
        child: str | None = None
        if "SPAWN_SUBAGENTS" in text:
            code = self._spawn_code([f"child-{i}" for i in range(1, self.children + 1)])
        elif "SPAWN_MORE" in text:
            code = self._spawn_code([
                f"extra-{i}" for i in range(1, OVER_LIMIT_SPAWNS + 1)
            ])
        elif "FOLLOWUPS" in text:
            code = self._followup_code(
                text.split("FOLLOWUPS ")[1].split('"')[0].strip()
            )
        elif (child := self._child_of(messages)) is not None:
            self.child_requests.setdefault(child, []).append({
                "t": now,
                "assistant_messages": sum(
                    1 for m in messages if m.get("role") == "assistant"
                ),
            })
            for key, mark in self.marks.items():
                if now >= mark:
                    self.first_child_request.setdefault(key, now)
                    self.last_child_request[key] = now
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
        )
        if child is not None and self.child_tool and last.get("role") == "user":
            code = "async function main() { return 'ok'; }"
        if code is not None:
            await self._write_code_response(writer, code)
        elif child is not None:
            self.running_children += 1
            try:
                await self._write_text(writer, self.reply_bytes)
            finally:
                self.running_children -= 1
        else:
            await self._write_text_response(writer)

    @staticmethod
    def _child_of(messages: list[dict[str, Any]]) -> str | None:
        """The child a request belongs to, named by its task message; None for the root."""
        for message in reversed(messages):
            if message.get("role") != "user":
                continue
            text = json.dumps(message)
            if "Child " in text and " of R" in text:
                return text.split("Child ")[1].split(" of R")[0]
            return None
        return None

    def new_root(self) -> None:
        """Forget the children of the last root; the request counts go on."""
        self.child_requests = {}
        self.first_child_request = {}
        self.last_child_request = {}

    def history_intact(self) -> bool:
        """Each child saw one more of its own answers on every request it made."""
        return bool(self.child_requests) and all(
            [r["assistant_messages"] for r in requests] == list(range(len(requests)))
            for requests in self.child_requests.values()
        )


async def _settle(model: SubagentModel, expected: int) -> None:
    deadline = time.monotonic() + ROUND_TIMEOUT_S
    while (
        model.request_count < expected
        or model.in_flight
        or time.monotonic() - model.last_activity < SETTLE_QUIET_S
    ):
        if time.monotonic() > deadline:
            raise TimeoutError(f"{model.request_count} of {expected} model requests")
        await asyncio.sleep(0.05)


class _Notifications:
    """The notifications a client saw, to tell which concern which child."""

    def __init__(self, driver: shared._SharedDriver) -> None:
        self.items: list[tuple[float, str, str]] = []
        self._handlers = driver.app.on_notification
        self._handlers.append(self._on)

    def close(self) -> None:
        with suppress(ValueError):
            self._handlers.remove(self._on)

    def _on(self, _channel: str, method: str, params: JsonObject) -> None:
        self.items.append((time.monotonic(), method, json.dumps(params)))

    def count(self, method: str, child_ids: set[str], since: float) -> int:
        """Distinct children with a ``method`` notification after ``since``."""
        return len({
            cid
            for t, m, raw in self.items
            if t >= since and m == method
            for cid in child_ids
            if cid in raw
        })


def _log_warnings(vibe_home: Path) -> dict[str, int]:
    """The app server's warnings and errors, counted by message."""
    log = vibe_home / "logs" / "vibe.log"
    counts: dict[str, int] = {}
    for line in log.read_text(errors="replace").splitlines() if log.exists() else []:
        if " WARNING " in line or " ERROR " in line:
            key = _LOG_PREFIX.sub("", line)[:100]
            counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: -item[1])[:8])


def _med(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def _child_sessions(listing: JsonObject) -> list[str]:
    ids: list[str] = []
    for sub in listing.get("subagents") or []:
        session = sub.get("session") if isinstance(sub.get("session"), dict) else sub
        ids.append(str(session.get("id") or session.get("sessionId")))
    return ids


def _live_children_of(
    snapshot: dict[str, Any], *, local: bool, root_open: bool = True
) -> int | None:
    """Loaded child Sessions: the local backends in the process, less the root's if it is open.

    The probe lists only classes that have instances, so none means zero. A snapshot that drops
    the cancelled timers counts them from before the drop: a child that only such a timer keeps
    alive stays loaded for minutes. The target runtime has no such backend: its count is not
    measured.
    """
    if not local:
        return None
    before_drain = snapshot.get("class_counts_before_drain")
    counts = before_drain if before_drain is not None else snapshot.get("class_counts")
    count = (counts or {}).get("UnifiedHarnessSessionBackend", 0)
    return max(0, count - (1 if root_open else 0))


def _view(
    snapshot: dict[str, Any], *, local: bool, root_open: bool = True
) -> dict[str, Any]:
    keep = (
        "phys_footprint_mib",
        "phys_footprint_after_relief_mib",
        "resident_mib",
        "traced_mib",
        "gc_objects",
        "threads",
        "open_fds",
        "idle_unload_applied",
        "timers_drained",
        "gc_objects_held_by_timers",
    )
    view = {key: snapshot.get(key) for key in keep}
    view["loaded_children"] = _live_children_of(
        snapshot, local=local, root_open=root_open
    )
    view["os_children"] = snapshot["os_tree"].get("live_children")
    view["class_counts"] = snapshot.get("class_counts", {})
    return view


async def _start_server(
    launcher: Launcher,
    spec: shared.SharedSpec,
    scratch: Path,
    model: SubagentModel,
    workdir: Path,
    *,
    perf_probe: bool = False,
    concurrent_children: int | None = None,
) -> shared._SharedDriver:
    vibe_home, control = scratch / "vibe_home", scratch / "control"
    vibe_home.mkdir(parents=True)
    control.mkdir(parents=True)
    port = await model.start()
    limits = (
        f"max_concurrent_subagents = {concurrent_children}\n"
        if concurrent_children
        else ""
    )
    (vibe_home / "config.toml").write_text(limits + shared.make_config(port))
    sub = spec.subagent_load
    extra = {}
    if sub.idle_unload_s is not None:
        extra["VIBE_SHARED_PROBE_SUBAGENT_IDLE_UNLOAD_S"] = str(sub.idle_unload_s)
    driver = await shared._spawn_driver(
        launcher,
        vibe_home,
        workdir,
        scratch / "server.stderr",
        control_dir=control,
        traced=spec.traced,
        extra_env=extra,
        perf_probe_dir=scratch / "probe" if perf_probe else None,
    )
    await driver.init_channel(CATALOGUE_CHANNEL)
    await asyncio.sleep(shared.SETTLE_DELAY_S)
    return driver


async def _open_root(driver: shared._SharedDriver, workdir: Path) -> tuple[str, str]:
    channel = driver.app.new_channel()
    await driver.init_channel(channel)
    res = await driver.app.request(
        channel,
        "session/start",
        {"agentConfig": {"cwd": str(workdir), "autoApprove": True}},
        timeout=shared.RPC_TIMEOUT_S,
    )
    return channel, str(res["state"]["session"]["id"])


@dataclass
class _MemoryRun:
    """What one subagent_memory combo observed, before it becomes a report."""

    snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    child_ids: list[str] = field(default_factory=list)
    t_followup: float = 0.0
    read_ms: list[float] = field(default_factory=list)
    reads_ok: bool = True
    over_limit_ok: bool | None = None
    log_warnings: dict[str, int] = field(default_factory=dict)
    child_turns_seen: int = 0
    idle_window: tuple[float, float] = (0.0, 0.0)


async def _play_memory(
    driver: shared._SharedDriver,
    model: SubagentModel,
    workdir: Path,
    sub: shared.SubagentLoadSpec,
    rounds: int,
    *,
    local: bool,
    names: dict[str, str] | None = None,
) -> _MemoryRun:
    """One root from open to close. ``names`` maps the snapshots to take to the keys they are
    reported under (default: all, under their own). The closed snapshot drops the cancelled
    timers first and gives memory back to the OS (relief), whatever ``sub.relief``.
    """
    run = _MemoryRun()
    seen = _Notifications(driver)

    async def snap(key: str, *, root_open: bool = True) -> None:
        if names is not None and key not in names:
            return
        closed = key == "5_closed"
        snapshot = await driver.snapshot(
            relief=sub.relief or closed, drain_timers=closed
        )
        name = key if names is None else names[key]
        run.snapshots[name] = _view(snapshot, local=local, root_open=root_open)

    async def turn(channel: str, root: str, text: str, requests: int) -> None:
        await driver.run_turn(channel, root, text)
        await _settle(model, model.request_count_expected + requests)
        model.request_count_expected += requests

    try:
        children = model.children
        await snap("0_empty")
        channel, root = await _open_root(driver, workdir)
        await snap("1_root")
        per_round = 2 + children * model.requests_per_child_turn
        await turn(channel, root, "SPAWN_SUBAGENTS", per_round)
        for round_ in range(1, rounds):
            await turn(channel, root, f"FOLLOWUPS {round_}", per_round)
        await snap("2_loaded")
        listing = await driver.app.request(
            channel, "session/subagents/read", {"sessionId": root}, timeout=60
        )
        run.child_ids = _child_sessions(listing)
        idle_from = time.time()
        await asyncio.sleep(sub.idle_s)
        run.idle_window = (idle_from, time.time())
        await snap("3_idle")

        await _read_first_child(driver, channel, run)
        run.t_followup = model.marks["followup"] = time.monotonic()
        await turn(channel, root, f"FOLLOWUPS {rounds}", per_round)
        await asyncio.sleep(FOLLOWUP_SETTLE_S)
        del model.marks["followup"]
        run.child_turns_seen = seen.count(
            "turn/completed", set(run.child_ids), run.t_followup
        )
        await snap("4_restored")
        if children >= MAX_CHILDREN:
            before = model.request_count
            extra = 2 + OVER_LIMIT_SPAWNS * model.requests_per_child_turn
            run.over_limit_ok = False
            with suppress(TimeoutError):
                await turn(channel, root, "SPAWN_MORE", extra)
                run.over_limit_ok = model.request_count - before == extra
        await driver.close_channel(channel)
        await asyncio.sleep(shared.POST_CLOSE_DELAY_S)
        await snap("5_closed", root_open=False)
    finally:
        seen.close()
    return run


async def _read_first_child(
    driver: shared._SharedDriver, channel: str, run: _MemoryRun
) -> None:
    if not run.child_ids:
        return
    t_read = time.monotonic()
    try:
        await driver.app.request(
            channel, "session/read", {"sessionId": run.child_ids[0]}, timeout=120
        )
        run.read_ms.append((time.monotonic() - t_read) * 1000)
    except Exception:
        run.reads_ok = False


def _memory_result(
    run: _MemoryRun,
    model: SubagentModel,
    spec: shared.SharedSpec,
    history: str,
    rounds: int,
) -> dict[str, Any]:
    sub = spec.subagent_load
    snaps = run.snapshots
    loaded, idle, restored = snaps["2_loaded"], snaps["3_idle"], snaps["4_restored"]
    base, root_only, closed = snaps["0_empty"], snaps["1_root"], snaps["5_closed"]
    per = float(model.children)
    foot = "phys_footprint_after_relief_mib" if sub.relief else "phys_footprint_mib"

    def mib(snapshot: dict[str, Any], other: dict[str, Any]) -> float | None:
        return _per(snapshot, other, foot, per)

    all_loaded = loaded["loaded_children"] in {None, model.children}
    t0 = run.t_followup
    return {
        "history": history,
        "children": model.children,
        "rounds": rounds,
        "snapshots": snaps,
        "followup": {
            "to_first_child_request_ms": _ms_since(
                t0, model.first_child_request.get("followup")
            ),
            "to_last_child_request_ms": _ms_since(
                t0, model.last_child_request.get("followup")
            ),
            "child_read_ms": _med(run.read_ms),
            "child_read_ok": run.reads_ok,
        },
        "checks": {
            "children_listed": len(run.child_ids),
            "history_intact": model.history_intact(),
            "all_children_loaded_after_settle": all_loaded,
            "child_turns_seen_after_followup": run.child_turns_seen,
            "over_limit_spawn_ok": run.over_limit_ok,
            "idle_unload_applied": idle.get("idle_unload_applied"),
            "log_warnings": run.log_warnings,
        },
        "summary": {
            "loaded_mib_per_child": mib(loaded, root_only) if all_loaded else None,
            "idle_mib_per_child": mib(idle, root_only),
            "idle_reclaimed_mib": _per(loaded, idle, foot, 1.0),
            "baseline_mib": base.get(foot),
            "loaded_footprint_mib": loaded.get(foot),
            "idle_footprint_mib": idle.get(foot),
            "restored_footprint_mib": restored.get(foot),
            "children_loaded_after_settle": loaded["loaded_children"],
            "children_loaded_after_idle": idle["loaded_children"],
            "children_loaded_after_followup": restored["loaded_children"],
            "gc_objects_per_child_loaded": (
                round((loaded["gc_objects"] - root_only["gc_objects"]) / per)
                if all_loaded
                else None
            ),
            "gc_objects_per_child_idle": round(
                (idle["gc_objects"] - root_only["gc_objects"]) / per
            ),
            "traced_mib_per_child_loaded": _per(loaded, root_only, "traced_mib", per),
            "traced_mib_per_child_idle": _per(idle, root_only, "traced_mib", per),
            "open_fds_per_child_loaded": (
                _per(loaded, root_only, "open_fds", per) if all_loaded else None
            ),
            "open_fds_per_child_idle": _per(idle, root_only, "open_fds", per),
            "children_loaded_after_close": closed["loaded_children"],
            "gc_objects_after_close": closed["gc_objects"] - root_only["gc_objects"],
            "gc_objects_after_close_from_empty": (
                closed["gc_objects"] - base["gc_objects"]
            ),
            "open_fds_after_close": _per(closed, root_only, "open_fds", 1.0),
            "gc_objects_held_by_timers_after_close": closed.get(
                "gc_objects_held_by_timers"
            ),
        },
    }


async def _memory_combo(
    launcher: Launcher,
    workdir: Path,
    spec: shared.SharedSpec,
    history: str,
    children: int,
    scratch: Path,
) -> dict[str, Any]:
    sub = spec.subagent_load
    large = history in LARGE_HISTORIES
    model = SubagentModel(
        children=children,
        reply_bytes=sub.large_reply_bytes if large else SMALL_REPLY_BYTES,
        child_tool=history == "tools",
    )
    rounds = sub.large_rounds if large else SMALL_ROUNDS
    driver: shared._SharedDriver | None = None
    try:
        driver = await _start_server(
            launcher, spec, scratch, model, workdir, perf_probe=True
        )
        run = await _play_memory(
            driver,
            model,
            workdir,
            sub,
            rounds,
            local=launcher.variant.runtime != "target",
        )
        run.log_warnings = _log_warnings(scratch / "vibe_home")
    finally:
        if driver is not None:
            await driver.app.stop(close_first=True)
        await model.close()
    result = _memory_result(run, model, spec, history, rounds)
    result["summary"].update(_idle_probe(scratch / "probe", run.idle_window))
    result["summary"].update(
        _peak_probe(scratch / "probe", result["summary"], children)
    )
    return result


def _peak_probe(
    probe_dir: Path, summary: dict[str, Any], children: int
) -> dict[str, Any]:
    """The highest footprint the process reached, which the settled snapshots miss."""
    rows = metrics.load(probe_dir / "metrics-*.jsonl")
    peak = max(_column(rows, "process", "footprint_peak_mb"), default=None)
    baseline = summary.get("baseline_mib")
    return {
        "peak_footprint_mib": peak,
        "peak_mib_per_child": (
            round((peak - baseline) / children, 2)
            if peak is not None and baseline is not None
            else None
        ),
    }


def _idle_probe(probe_dir: Path, window: tuple[float, float]) -> dict[str, Any]:
    """What the server did during the idle phase, which is when settled children unload.

    Only the probe intervals that lie wholly inside the phase count: the snapshots on either
    side run a full ``gc.collect()``, whose pause and loop lag are the probe's, not the server's.
    """
    rows = _rows_within(probe_dir, *window)
    with_cpu = [r for r in rows if _column([r], "process", "cpu_interval_s")]
    cpu = _column(with_cpu, "process", "cpu_interval_s")
    cpu_span_s = sum(float(r.get("dt") or 0.0) for r in with_cpu)
    measured = len(cpu) >= MIN_PROBE_ROWS and cpu_span_s > 0
    return {
        "idle_window_s": (
            round(sum(float(r.get("dt") or 0.0) for r in rows), 1) if rows else None
        ),
        "idle_cpu_ms_per_s": (
            round(1000 * sum(cpu) / cpu_span_s, 2) if measured else None
        ),
        "idle_loop_lag_max_ms": max(_column(rows, "loop", "lag_max_ms"), default=None),
        "idle_gc_pause_max_ms": max(_column(rows, "gc", "max_ms"), default=None),
    }


def _ms_since(start: float, mark: float | None) -> int | None:
    """Milliseconds from ``start`` to ``mark``; None when the mark never fired."""
    return None if mark is None else round((mark - start) * 1000)


def _per(a: dict[str, Any], b: dict[str, Any], key: str, n: float) -> float | None:
    if a.get(key) is None or b.get(key) is None:
        return None
    return round((float(a[key]) - float(b[key])) / n, 2)


def _combo_metrics(combo: dict[str, Any]) -> dict[str, Any]:
    """A combo's summary with its follow-up latencies and checks."""
    return {
        **combo["summary"],
        "followup_first_child_request_ms": combo["followup"][
            "to_first_child_request_ms"
        ],
        "followup_last_child_request_ms": combo["followup"]["to_last_child_request_ms"],
        "history_intact": int(combo["checks"]["history_intact"]),
        "child_turns_seen_after_followup": combo["checks"][
            "child_turns_seen_after_followup"
        ],
    }


def _flatten(
    combos: dict[str, dict[str, Any]],
    combo_metrics: Callable[[dict[str, Any]], dict[str, Any]] = _combo_metrics,
) -> dict[str, Any]:
    """The summary every combo adds up to, keyed ``<history>_<n>_<metric>``."""
    return {
        f"{name}_{key}": value
        for name, combo in combos.items()
        for key, value in combo_metrics(combo).items()
    }


async def run_memory(
    launcher: Launcher, workdir: Path, spec: shared.SharedSpec, *, scratch_root: Path
) -> dict[str, Any]:
    sub = spec.subagent_load
    _warn_short_idle(MEMORY, sub)
    if launcher.variant.runtime == "target":
        sub = replace(sub, idle_unload_s=None)
        spec = replace(spec, subagent_load=sub)
    combos: dict[str, dict[str, Any]] = {}
    for history in sub.histories:
        for children in sub.memory_counts:
            name = f"{history}_{children}"
            scratch = scratch_root / name
            combos[name] = await _memory_combo(
                launcher, workdir, spec, history, children, scratch
            )
            shutil.rmtree(scratch, ignore_errors=True)
    return {
        "name": MEMORY,
        "kind": MEMORY,
        "status": "ok",
        "histories": list(sub.histories),
        "counts": list(sub.memory_counts),
        "idle_s": sub.idle_s,
        "idle_unload_s": sub.idle_unload_s,
        "idle_unload_applied": (
            None
            if sub.idle_unload_s is None
            else all(c["checks"].get("idle_unload_applied") for c in combos.values())
        ),
        "relief": sub.relief,
        "large_rounds": sub.large_rounds,
        "large_reply_bytes": sub.large_reply_bytes,
        "combos": combos,
        "summary": _flatten(combos),
    }


def _cycle_names(cycle: int) -> dict[str, str]:
    names = {"1_root": f"c{cycle}_root", "5_closed": f"c{cycle}_closed"}
    return {"0_empty": "0_empty", **names} if cycle == 1 else names


async def _play_cycles(
    driver: shared._SharedDriver,
    model: SubagentModel,
    workdir: Path,
    sub: shared.SubagentLoadSpec,
    rounds: int,
    *,
    local: bool,
) -> tuple[dict[str, dict[str, Any]], list[bool], list[int], _MemoryRun]:
    """``sub.cycles`` roots one after another; the snapshots, each root's history check, each
    root's child turns seen after the follow-up, and the last root's run.
    """
    snapshots: dict[str, dict[str, Any]] = {}
    intact: list[bool] = []
    seen: list[int] = []
    run = _MemoryRun()
    for cycle in range(1, sub.cycles + 1):
        model.new_root()
        run = await _play_memory(
            driver, model, workdir, sub, rounds, local=local, names=_cycle_names(cycle)
        )
        snapshots.update(run.snapshots)
        intact.append(model.history_intact())
        seen.append(run.child_turns_seen)
    return snapshots, intact, seen, run


def _cycles_result(
    snapshots: dict[str, dict[str, Any]],
    intact: list[bool],
    seen: list[int],
    last_run: _MemoryRun,
    *,
    history: str,
    children: int,
    cycles: int,
) -> dict[str, Any]:
    closed = [snapshots[f"c{k}_closed"] for k in range(1, cycles + 1)]
    second, last = closed[1], closed[-1]
    counts_2, counts_n = second["class_counts"], last["class_counts"]
    grown = sorted(c for c in counts_n if counts_n[c] > counts_2.get(c, 0))
    drained = [snap.get("timers_drained") for snap in closed]
    held = [snap.get("gc_objects_held_by_timers") for snap in closed]
    # An undrained close still holds the contexts of cancelled timers: its count is no
    # measure of what the roots left.
    clean = second.get("timers_drained") is not None and (
        last.get("timers_drained") is not None
    )
    return {
        "history": history,
        "children": children,
        "snapshots": snapshots,
        "cycle_gc_objects_after_close": [snap["gc_objects"] for snap in closed],
        "checks": {
            "gc_objects_held_by_timers_per_cycle": held,
            "history_intact_per_cycle": intact,
            "child_turns_seen_per_cycle": seen,
            "tracked_classes_grown": grown,
            "growth_drained": clean,
            "child_ids_last_cycle": len(last_run.child_ids),
            "over_limit_spawn_ok": last_run.over_limit_ok,
            "log_warnings": last_run.log_warnings,
        },
        "summary": {
            "cycle_gc_objects_growth": (
                last["gc_objects"] - second["gc_objects"] if clean else None
            ),
            "cycle_tracked_classes_grown": len(grown) if clean else None,
            "cycle_open_fds_growth": _per(last, second, "open_fds", 1.0),
            "cold_gc_objects_after_close": (
                closed[0]["gc_objects"] - snapshots["c1_root"]["gc_objects"]
            ),
            "cycle_timers_drained": (
                None if None in drained else sum(d or 0 for d in drained)
            ),
            "cycle_gc_objects_held_by_timers": max(
                (h for h in held if h is not None), default=None
            ),
            "cycle_footprint_growth_mib": _per(
                last, second, "phys_footprint_after_relief_mib", 1.0
            ),
            "cycle_traced_growth_mib": _per(last, second, "traced_mib", 1.0),
            "history_intact": int(all(intact)),
            "child_turns_seen_after_followup": min(seen),
        },
    }


async def _cycles_combo(
    launcher: Launcher,
    workdir: Path,
    spec: shared.SharedSpec,
    history: str,
    children: int,
    scratch: Path,
) -> dict[str, Any]:
    sub = spec.subagent_load
    large = history in LARGE_HISTORIES
    model = SubagentModel(
        children=children,
        reply_bytes=sub.large_reply_bytes if large else SMALL_REPLY_BYTES,
        child_tool=history == "tools",
    )
    rounds = sub.large_rounds if large else SMALL_ROUNDS
    driver: shared._SharedDriver | None = None
    try:
        driver = await _start_server(
            launcher, spec, scratch, model, workdir, perf_probe=True
        )
        snapshots, intact, seen, last_run = await _play_cycles(
            driver,
            model,
            workdir,
            sub,
            rounds,
            local=launcher.variant.runtime != "target",
        )
        last_run.log_warnings = _log_warnings(scratch / "vibe_home")
    finally:
        if driver is not None:
            await driver.app.stop(close_first=True)
        await model.close()
    return _cycles_result(
        snapshots,
        intact,
        seen,
        last_run,
        history=history,
        children=children,
        cycles=sub.cycles,
    )


def cycles_rule(
    sc: dict[str, Any], combo: dict[str, Any], runtime: str
) -> tuple[str, str]:
    """The pass rule's result for one combo, ``pass``, ``fail`` or ``n/a``, and why."""
    if runtime != "target":
        return "n/a", "the rule judges the target runtime; this one shows the noise"
    other = _rule_settings_differ(sc, combo)
    if other:
        return "n/a", other
    summary = combo["summary"]
    problems = _workload_problems(summary, combo["children"])
    growth = summary.get("cycle_gc_objects_growth")
    grown = summary.get("cycle_tracked_classes_grown")
    if growth is None or grown is None:
        problems.append("not measured: a timer drop failed at the second or last close")
    else:
        if growth > RULE_MAX_GC_OBJECTS_GROWTH:
            problems.append(
                f"cycle_gc_objects_growth {growth} > {RULE_MAX_GC_OBJECTS_GROWTH}"
            )
        if grown > RULE_MAX_TRACKED_CLASSES_GROWN:
            problems.append(
                f"cycle_tracked_classes_grown {grown} > {RULE_MAX_TRACKED_CLASSES_GROWN}"
            )
    return ("fail", "; ".join(problems)) if problems else ("pass", "")


def _large_size(rounds: int, reply_bytes: int) -> str:
    return f"{rounds} rounds of {reply_bytes}-byte replies"


def _rule_settings_differ(sc: dict[str, Any], combo: dict[str, Any]) -> str:
    """Why the combo ran at other settings than the rule's, or ``""`` when it did not."""
    history = combo["history"]
    large = history == "large"
    size = (sc["large_rounds"], sc["large_reply_bytes"]) if large else None
    if (
        sc["cycles"] == RULE_CYCLES
        and combo["children"] == RULE_CHILDREN
        and history in RULE_HISTORIES
        and size in {None, (RULE_LARGE_ROUNDS, RULE_LARGE_REPLY_BYTES)}
        and not _short_idle(sc["idle_s"])
    ):
        return ""
    ran = f"{history} ({_large_size(*size)})" if size else history
    return (
        f"the rule is for {RULE_CYCLES} cycles of {RULE_CHILDREN} children, "
        f"{'/'.join(RULE_HISTORIES)} history (large: "
        f"{_large_size(RULE_LARGE_ROUNDS, RULE_LARGE_REPLY_BYTES)}), an idle phase of "
        f"{TARGET_IDLE_RELEASE_S + IDLE_RELEASE_MARGIN_S:.0f} s or more; "
        f"this ran {sc['cycles']} cycles, {combo['children']} children, {ran}, "
        f"{sc['idle_s']} s"
    )


def _workload_problems(summary: dict[str, Any], children: int) -> list[str]:
    """What kept the roots from doing their work: a growth over less work says nothing."""
    problems = []
    if summary.get("history_intact") != 1:
        problems.append("history not intact in every root")
    seen = summary.get("child_turns_seen_after_followup")
    if seen is None or seen < children:
        problems.append(f"child turns seen after the follow-up {seen} < {children}")
    return problems


async def run_cycles(
    launcher: Launcher, workdir: Path, spec: shared.SharedSpec, *, scratch_root: Path
) -> dict[str, Any]:
    sub = spec.subagent_load
    _warn_short_idle(CYCLES, sub)
    if launcher.variant.runtime == "target":
        sub = replace(sub, idle_unload_s=None)
        spec = replace(spec, subagent_load=sub)
    combos: dict[str, dict[str, Any]] = {}
    for history in sub.histories:
        for children in sub.memory_counts:
            name = f"{history}_{children}"
            scratch = scratch_root / name
            combos[name] = await _cycles_combo(
                launcher, workdir, spec, history, children, scratch
            )
            shutil.rmtree(scratch, ignore_errors=True)
    report = {
        "name": CYCLES,
        "kind": CYCLES,
        "status": "ok",
        "histories": list(sub.histories),
        "counts": list(sub.memory_counts),
        "cycles": sub.cycles,
        "idle_s": sub.idle_s,
        "idle_unload_s": sub.idle_unload_s,
        "relief": sub.relief,
        "large_rounds": sub.large_rounds,
        "large_reply_bytes": sub.large_reply_bytes,
        "combos": combos,
        "summary": _flatten(combos, combo_metrics=lambda combo: combo["summary"]),
    }
    for combo in report["combos"].values():
        combo.setdefault("checks", {})["rule"] = list(
            cycles_rule(report, combo, launcher.variant.runtime)
        )
    return report


def _window_rows(probe_dir: Path, lo: float, hi: float) -> list[dict[str, Any]]:
    rows = metrics.load(probe_dir / "metrics-*.jsonl")
    return [r for r in rows if lo <= float(r.get("t", 0)) <= hi and "error" not in r]


def _rows_within(probe_dir: Path, lo: float, hi: float) -> list[dict[str, Any]]:
    """The probe rows whose whole interval (``t - dt`` to ``t``) lies between ``lo`` and ``hi``."""
    return [
        r
        for r in _window_rows(probe_dir, lo, hi)
        if float(r["t"]) - float(r.get("dt") or 0.0) >= lo
    ]


async def _busy_count(
    launcher: Launcher,
    workdir: Path,
    spec: shared.SharedSpec,
    children: int,
    scratch: Path,
) -> dict[str, Any]:
    sub = spec.subagent_load
    model = SubagentModel(
        children=children,
        reply_bytes=int(sub.busy_s / BUSY_CHUNK_S * BUSY_CHUNK_BYTES),
        stream_s=sub.busy_s,
    )
    driver: shared._SharedDriver | None = None
    try:
        driver = await _start_server(
            launcher,
            spec,
            scratch,
            model,
            workdir,
            perf_probe=True,
            concurrent_children=children,
        )
        channel, root = await _open_root(driver, workdir)
        turn = asyncio.create_task(driver.run_turn(channel, root, "SPAWN_SUBAGENTS"))
        deadline = time.monotonic() + 120
        while model.running_children < children:
            if time.monotonic() > deadline:
                raise TimeoutError(f"{model.running_children} of {children} running")
            await asyncio.sleep(0.05)
        await asyncio.sleep(BUSY_EDGE_S)
        w0 = time.time()
        await asyncio.sleep(max(1.0, BUSY_STREAM_FLOOR * sub.busy_s - 2 * BUSY_EDGE_S))
        w1 = time.time()
        running = model.running_children
        last = await driver.snapshot()
        await turn
        await _settle(model, 2 + children)
    finally:
        if driver is not None:
            await driver.app.stop(close_first=True)
        await model.close()
    return _busy_result(
        _window_rows(scratch / "probe", w0, w1),
        children,
        running,
        last,
        local=launcher.variant.runtime != "target",
    )


def _column(rows: list[dict[str, Any]], group: str, key: str) -> list[float]:
    return [r[group][key] for r in rows if (r.get(group) or {}).get(key) is not None]


def _busy_result(
    rows: list[dict[str, Any]],
    children: int,
    running: int,
    last: dict[str, Any],
    *,
    local: bool,
) -> dict[str, Any]:
    cpu = _column(rows, "process", "cpu_s")
    wall_s = (rows[-1]["t"] - rows[0]["t"]) if len(rows) >= MIN_PROBE_ROWS else 0.0
    if wall_s <= 0 or len(cpu) < MIN_PROBE_ROWS:
        raise RuntimeError(f"the perf probe wrote {len(rows)} rows in the busy window")
    cpu_s = cpu[-1] - cpu[0]
    return {
        "children": children,
        "window_s": round(wall_s, 2),
        "running_children": running,
        "cpu_s": round(cpu_s, 3),
        "snapshots": {"end": _view(last, local=local)},
        "summary": {
            "cpu_pct_of_core": round(100 * cpu_s / wall_s, 1),
            "children_streaming_at_window_end": running,
            "cpu_ms_per_active_child_s": round(
                1000 * cpu_s / wall_s / max(1, running), 2
            ),
            "loop_lag_p95_ms": metrics.pct(_column(rows, "loop", "lag_p99_ms"), 0.95),
            "loop_lag_max_ms": max(_column(rows, "loop", "lag_max_ms"), default=None),
            "gil_wait_p95_ms": metrics.pct(_column(rows, "gil", "p99_ms"), 0.95),
            "gil_wait_max_ms": max(_column(rows, "gil", "max_ms"), default=None),
            "footprint_mib": last.get("phys_footprint_mib"),
            "probe_seconds": len(rows),
        },
    }


async def run_busy(
    launcher: Launcher, workdir: Path, spec: shared.SharedSpec, *, scratch_root: Path
) -> dict[str, Any]:
    sub = spec.subagent_load
    combos: dict[str, dict[str, Any]] = {}
    for children in sub.busy_counts:
        scratch = scratch_root / f"busy_{children}"
        combos[f"n{children}"] = await _busy_count(
            launcher, workdir, spec, children, scratch
        )
        shutil.rmtree(scratch, ignore_errors=True)
    flat = {
        f"n{count}_{key}": value
        for count in sub.busy_counts
        for key, value in combos[f"n{count}"]["summary"].items()
    }
    return {
        "name": BUSY,
        "kind": BUSY,
        "status": "ok",
        "counts": list(sub.busy_counts),
        "busy_s": sub.busy_s,
        "combos": combos,
        "summary": flat,
    }


_MEMORY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("loaded_mib_per_child", "loaded MiB/child"),
    ("idle_mib_per_child", "idle MiB/child"),
    ("children_loaded_after_settle", "loaded after settle"),
    ("children_loaded_after_idle", "loaded after idle"),
    ("gc_objects_per_child_loaded", "objs/child"),
    ("gc_objects_per_child_idle", "objs/child idle"),
    ("gc_objects_after_close", "objs after close"),
    ("gc_objects_held_by_timers_after_close", "objs held by timers"),
    ("idle_cpu_ms_per_s", "idle CPU ms/s"),
    ("idle_gc_pause_max_ms", "idle GC max ms"),
    ("idle_loop_lag_max_ms", "idle lag max ms"),
    ("followup_first_child_request_ms", "follow-up first ms"),
    ("followup_last_child_request_ms", "follow-up last ms"),
    ("history_intact", "history intact"),
    ("child_turns_seen_after_followup", "child turns seen"),
)


_CYCLES_COLUMNS: tuple[tuple[str, str], ...] = (
    ("cycle_gc_objects_growth", "objs growth"),
    ("cycle_tracked_classes_grown", "tracked classes grown"),
    ("cycle_open_fds_growth", "fds growth"),
    ("cold_gc_objects_after_close", "cold objs after close"),
    ("cycle_timers_drained", "timers drained"),
    ("cycle_gc_objects_held_by_timers", "objs held by timers"),
    ("cycle_footprint_growth_mib", "footprint growth MiB"),
    ("cycle_traced_growth_mib", "traced growth MiB"),
    ("history_intact", "history intact"),
    ("child_turns_seen_after_followup", "child turns seen"),
)


def _cell(value: Any) -> str:
    return shared._fmt_num(value)


def _render_cycles(sc: dict[str, Any]) -> list[str]:
    lines = [
        f"{sc['cycles']} roots one after another in one app server per combo, idle phase "
        f"{sc['idle_s']} s per root; closed snapshots drop cancelled timers. Growth is from the "
        "second root's close to the last one's.",
        *([f"Warning: {_SHORT_IDLE}."] if _short_idle(sc["idle_s"]) else []),
        "",
        "| history | children | "
        + " | ".join(h for _, h in _CYCLES_COLUMNS)
        + " | objs after each close | pass rule |",
        "|---|---:|" + "---:|" * len(_CYCLES_COLUMNS) + "---|---|",
    ]
    for combo in sc["combos"].values():
        cells = " | ".join(_cell(combo["summary"].get(k)) for k, _ in _CYCLES_COLUMNS)
        after = ", ".join(str(n) for n in combo["cycle_gc_objects_after_close"])
        verdict, why = combo.get("checks", {}).get("rule") or ("–", "")
        rule = f"{verdict}: {why}" if why else verdict
        lines.append(
            f"| {combo['history']} | {combo['children']} | {cells} | {after} | {rule} |"
        )
    return [*lines, ""]


_SHORT_IDLE = (
    f"the idle phase ends before the target runtime releases idle Sessions "
    f"({TARGET_IDLE_RELEASE_S:.0f} s): pass --subagent-idle-s "
    f"{TARGET_IDLE_RELEASE_S + IDLE_RELEASE_MARGIN_S:.0f} or more to measure the release"
)


def _short_idle(idle_s: float) -> bool:
    return idle_s < TARGET_IDLE_RELEASE_S + IDLE_RELEASE_MARGIN_S


def _warn_short_idle(scenario: str, sub: shared.SubagentLoadSpec) -> None:
    if _short_idle(sub.idle_s):
        print(f"{scenario}: {_SHORT_IDLE}", file=sys.stderr)


def _unload_delay(sc: dict[str, Any]) -> str:
    if sc["idle_unload_s"] is None:
        return "n/a"
    if sc.get("idle_unload_applied") is False:
        return f"{sc['idle_unload_s']} s, not applied: this build does not unload idle subagents"
    return f"{sc['idle_unload_s']} s"


def render_section(name: str, sc: dict[str, Any]) -> list[str]:
    lines = [f"### Scenario: `{name}`", ""]
    if sc["kind"] == CYCLES:
        return [*lines, *_render_cycles(sc)]
    if sc["kind"] == MEMORY:
        short = _short_idle(sc["idle_s"])
        lines += [
            f"Idle phase {sc['idle_s']} s (unload delay {_unload_delay(sc)}); footprint "
            f"{'after relief' if sc['relief'] else 'as the OS reports it'}.",
            *([f"Warning: {_SHORT_IDLE}."] if short else []),
            "",
            "| history | children | "
            + " | ".join(h for _, h in _MEMORY_COLUMNS)
            + " |",
            "|---|---:|" + "---:|" * len(_MEMORY_COLUMNS),
        ]
        for combo in sc["combos"].values():
            summary = _combo_metrics(combo)
            cells = " | ".join(_cell(summary.get(k)) for k, _ in _MEMORY_COLUMNS)
            lines.append(f"| {combo['history']} | {combo['children']} | {cells} |")
        return [*lines, ""]
    lines += [
        f"Every child streams for {sc['busy_s']} s.",
        "",
        "| children | CPU % of a core | CPU ms / active child / s | loop lag p95 ms | "
        "loop lag max ms | GIL wait p95 ms | footprint MiB |",
        "|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for combo in sc["combos"].values():
        s = combo["summary"]
        lines.append(
            f"| {combo['children']} | {_cell(s['cpu_pct_of_core'])} | "
            f"{_cell(s['cpu_ms_per_active_child_s'])} | {_cell(s['loop_lag_p95_ms'])} | "
            f"{_cell(s['loop_lag_max_ms'])} | {_cell(s['gil_wait_p95_ms'])} | "
            f"{_cell(s['footprint_mib'])} |"
        )
    return [*lines, ""]


# A follow-up should wake every child and the client should see it, so fewer of these is a
# regression; the loaded counts at other moments are memory held, where fewer is better.
HIGHER_IS_BETTER = (
    "history_intact",
    "child_turns_seen_after_followup",
    "children_loaded_after_followup",
    "children_streaming_at_window_end",
)
_COMPARE_THRESHOLDS = {
    "footprint": 0.05,
    "mib": 0.10,
    "objs": 0.05,
    "ms": 0.30,
    "cpu": 0.10,
    "default": 0.01,
}


def _threshold(metric: str) -> float:
    if "cpu" in metric:
        return _COMPARE_THRESHOLDS["cpu"]
    if metric.endswith("_ms") or "_ms_" in metric:
        return _COMPARE_THRESHOLDS["ms"]
    if "mib" in metric:
        return _COMPARE_THRESHOLDS["mib"]
    if "objects" in metric:
        return _COMPARE_THRESHOLDS["objs"]
    return _COMPARE_THRESHOLDS["default"]


# A growth is near zero, so a percentage of it says nothing: its change is judged against the
# snapshot noise, in absolute terms.
GROWTH_NOISE = {"_gc_objects_growth": 250, "_open_fds_growth": 1}


def _growth_mark(metric: str, value_a: Any, value_b: Any) -> tuple[str, str] | None:
    noise = next((n for k, n in GROWTH_NOISE.items() if metric.endswith(k)), None)
    if noise is None or value_a is None or value_b is None:
        return None
    change = value_b - value_a
    if abs(change) <= noise:
        return f"{change:+}", "≈"
    return f"{change:+}", "🔺" if change > 0 else "✅"


# Reported for reading the others, not as a change to judge. The footprint after relief still
# moves with how the allocator lays out what is left, so a change of a few MiB says nothing.
INFORMATION_ONLY = (
    "_cycle_timers_drained",
    "_cycle_gc_objects_held_by_timers",
    "_gc_objects_held_by_timers_after_close",
    "_cycle_footprint_growth_mib",
    "_cycle_traced_growth_mib",
)


def _compare_mark(metric: str, value_a: Any, value_b: Any) -> tuple[str, str]:
    if metric.endswith(INFORMATION_ONLY):
        return shared._delta_cell(value_a, value_b, _threshold(metric))[0], ""
    growth = _growth_mark(metric, value_a, value_b)
    if growth is not None:
        return growth
    pct, mark = shared._delta_cell(value_a, value_b, _threshold(metric))
    if metric.endswith(HIGHER_IS_BETTER) and mark in {"✅", "🔺"}:
        mark = "🔺" if mark == "✅" else "✅"
    return pct, mark


def render_compare(
    name: str, name_a: str, name_b: str, sc_a: dict[str, Any], sc_b: dict[str, Any]
) -> list[str]:
    lines = [
        f"### Scenario: `{name}`",
        "",
        f"| Metric | {name_a} | {name_b} | Change | |",
        "|---|---:|---:|---:|---|",
    ]
    for key, value_a in sc_a["summary"].items():
        value_b = sc_b["summary"].get(key)
        if value_a is None and value_b is None:
            continue
        pct, mark = _compare_mark(key, value_a, value_b)
        lines.append(
            f"| {key} | {_cell(value_a)} | {_cell(value_b)} | {pct} | {mark} |"
        )
    return [*lines, ""]


async def run_scenario(
    name: str,
    launcher: Launcher,
    workdir: Path,
    spec: shared.SharedSpec,
    *,
    scratch_root: Path,
) -> dict[str, Any]:
    with suppress(FileExistsError):
        scratch_root.mkdir(parents=True)
    if name == MEMORY:
        return await run_memory(launcher, workdir, spec, scratch_root=scratch_root)
    if name == CYCLES:
        return await run_cycles(launcher, workdir, spec, scratch_root=scratch_root)
    return await run_busy(launcher, workdir, spec, scratch_root=scratch_root)
