"""Sessions benchmark: how one app-server process behaves with many sessions.

    uv run python -m scripts.perf sessions run <variant> [--scenarios idle,busy,paced,...] ...

It answers the questions the shared app server raises: how many sessions one process holds, how
many of them can work at once, whether a busy session slows the others down, and whether the
number of processes stays bounded. Each scenario runs in a scratch ``VIBE_HOME`` and git repo
(never ``~/.vibe``), against the fake model in ``sessions_model.py``:

- ``idle``: open 1, 10, 30, ... sessions (``--idle-counts``); at each step, measure idle CPU and
  memory, then time ``--probe-turns`` turns of the newest session among the idle ones.
- ``busy``: open ``--sessions`` sessions (each with ``--history`` untimed turns first), then for
  each K in ``--busy-counts`` run ``--rounds`` rounds of K sessions turning at once. Every round
  starts its K turns in the same instant, right after the last round ended: a stress test.
- ``paced``: the same sessions and K, working the way people and agents do. Each of the K
  sessions starts at a random moment, waits a random pause (``--pause``, 2 to 10 s) between its
  turns, and every turn is agent-like: the model thinks 1 s before each answer (the ``agent``
  stream), calls a shell (``sleep 0.5``, and the MCP servers with ``--mcp-servers``), then
  answers. It reports how many sessions were in a turn when each turn started.
- ``isolation``: a probe session runs ``--probe-turns`` turns alone, then a fresh probe each
  step while 1, 5, ... peers (``--peer-counts``, each with ``--history`` untimed turns first)
  stream ``--peer-stream`` answers without pause. The ratios of the probe's p50 and p95
  latencies to its latencies alone say how much peers slow it down.
- ``churn``: open ``--sessions`` sessions, then ``--churn`` times close them all and open as many
  new ones; memory and processes after each round show what a closed session leaves behind.

Every session's first turn is a warm-up with the same tools as the measured turns, so lazily
started MCP servers are already running when the measurement starts. Every scenario ends by
closing every session and checking what is left: processes by kind and memory. ``--tools``
adds one shell tool call (``sleep 0.5``) to every turn and, with ``--mcp-servers M``, one
``run_typescript`` call to each of the session's M stdio MCP servers, so the process count
covers both.

All latencies use ``time.perf_counter()``: the fake model runs in this process, so it is one
clock for the driver and the model.

Sessions reach the server through a transport (``--transport``):

- ``stdio-multiplex`` (the default): one ``vibe-app-server --multiplex`` process, one channel
  per session, the way Vibe Desktop connects. ``--processes P`` spreads the sessions over P
  processes, to compare one process with Desktop's pool; CPU is then reported per process too.
- ``shared-socket``: the shared app server (``--shared``), started as the CLI starts it, with
  one connection to its socket per session, the way each ``vibe`` CLI connects
  (``socket_client``). It sends the bench's environment in ``initialize``, as the CLI does,
  so its sessions run on the local runtime. One process only, on a source checkout only.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field
import itertools
import json
import math
import os
from pathlib import Path
import platform
import random
import re
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any, Protocol

from scripts.perf import home as home_mod, shared
from scripts.perf.client import (
    CATALOGUE_CHANNEL,
    AppServer,
    JsonObject,
    NotificationHandler,
)
from scripts.perf.launch import Launcher
from scripts.perf.sessions_model import (
    PROFILES,
    ModelRequest,
    SessionsFakeModel,
    ToolRound,
    marker,
)
from scripts.perf.socket_client import TEST_CLI_ENV, SocketAppServer, this_program

SCENARIOS = ("idle", "busy", "paced", "isolation", "churn")
STREAMS = tuple(PROFILES)
RPC_TIMEOUT_S = 180.0
TURN_TIMEOUT_S = 300.0
TURN_POLL_S = 1.0
PEER_DRAIN_S = 10.0
SAMPLE_EVERY_S = 0.5
CONTROL_EVERY_S = 0.5
DRIVER_TICK_S = 0.1
IDLE_WINDOW_S = 5.0
SETTLE_S = 1.0
OPEN_BATCH = 10
LAG_WARN_MS = 20.0
PACE_WARN_RATIO = 1.5
N_MIN = 20
"""Values per step the p95 of a step is judged on: probe turns, and busy rounds × K."""
MIN_N_FOR_P95 = 10
"""Under this many values, a table prints p50 / max instead of a p95."""
LEFTOVER_WAIT_S = 30.0
MIN_OPEN_FILES = 4096
OPEN_FILES_CAP = 65536  # an unlimited soft limit is lowered to this
OPEN_FILES_FALLBACK = 10240  # macOS refuses more than kern.maxfilesperproc
STAMP_RE = re.compile(r"BENCHTS\{([0-9.]+)\|([^}]+)\}")
SHELLS = frozenset({"sleep", "bash", "sh", "zsh", "dash"})
RATIO_METRICS = ("first_model_request_ms", "first_event_ms", "turn_ms")
PACED_STREAM = "agent"
PACED_SEED = 6482


# ---- transport


class Connection(Protocol):
    """What the benchmark needs from one connection to an app-server process."""

    pid: int | None
    on_notification: list[NotificationHandler]

    @property
    def alive(self) -> bool: ...

    def new_channel(self) -> str: ...

    async def initialize(self, channel: str, *, timeout: float = ...) -> JsonObject: ...

    async def request(
        self,
        channel: str,
        method: str,
        params: JsonObject,
        *,
        kind: str | None = ...,
        timeout: float = ...,
    ) -> JsonObject: ...

    async def close_channel(self, channel: str) -> None: ...

    async def stop(
        self, grace: float = ..., *, close_first: bool = ...
    ) -> int | None: ...


Connector = Callable[[Launcher, Path, Path, Path], Awaitable[Connection]]


async def stdio_multiplex(
    launcher: Launcher, home: Path, cwd: Path, stderr_path: Path
) -> Connection:
    """One ``vibe-app-server --multiplex`` process; every session gets its own channel."""
    server = AppServer(
        tag=launcher.variant.label,
        command=launcher.command(),
        env=launcher.env(home, extra={"HOME": str(home.parent)}),
        cwd=cwd,
        stderr_path=stderr_path,
    )
    await server.start()
    try:
        await server.initialize(CATALOGUE_CHANNEL, timeout=RPC_TIMEOUT_S)
    except BaseException:
        # The server runs in its own session group: nothing else would ever stop it.
        await server.stop()
        raise
    return server


async def shared_socket(
    launcher: Launcher, home: Path, cwd: Path, stderr_path: Path
) -> Connection:
    """One shared app server (``--shared``), started as the CLI starts it; every session gets a
    connection of its own to its socket, as every ``vibe`` CLI does.
    """
    if launcher.variant.runtime == "target":
        raise ValueError(
            "the shared app server keeps the sessions of a client that sends its environment, "
            "as the CLI does, on the local runtime: pick a local runtime"
        )
    env = launcher.env(
        home, extra={"HOME": str(home.parent), TEST_CLI_ENV: str(this_program())}
    )
    build = await asyncio.to_thread(launcher.build_id, env)
    if "+dev." not in build:
        raise ValueError(
            f"the shared transport needs a source checkout's build, got {build!r}: a release "
            f"takes connects from its own vibe-rs only and ignores {TEST_CLI_ENV}"
        )
    # Short and under /tmp: a socket path must fit in 104 bytes on macOS.
    run_dir = Path(tempfile.mkdtemp(prefix="vsb-", dir="/tmp"))
    # The CLI sends its environment minus the server's private variables; sessions read the
    # fake provider's key from it, never from the keyring.
    session_env = {k: v for k, v in env.items() if not k.startswith(PRIVATE_PREFIXES)}
    server = SocketAppServer(
        tag=launcher.variant.label,
        command=launcher.command([
            "--shared",
            "--build",
            build,
            "--run-dir",
            str(run_dir),
        ]),
        env=env,
        cwd=cwd,
        stderr_path=stderr_path,
        initialize_params={"environment": {"vars": session_env, "cwd": str(cwd)}},
        build=build,
        run_dir=run_dir,
    )
    try:
        await server.start()
        await server.initialize(CATALOGUE_CHANNEL, timeout=RPC_TIMEOUT_S)
    except BaseException:
        # The server leads its own session: nothing else would ever stop it.
        await server.stop()
        raise
    return server


TRANSPORTS: dict[str, Connector] = {
    "stdio-multiplex": stdio_multiplex,
    "shared-socket": shared_socket,
}
SINGLE_PROCESS_TRANSPORTS = frozenset({"shared-socket"})
"""One server per Vibe home and build: a second one would lose the election and exit."""
PRIVATE_PREFIXES = ("VIBE_APP_SERVER_", "VIBE_SHARED_")


# ---- spec and records


@dataclass(frozen=True)
class SessionsSpec:
    scenarios: tuple[str, ...] = SCENARIOS
    sessions: int = 30
    busy_counts: tuple[int, ...] = (1, 5, 10, 20, 30)
    idle_counts: tuple[int, ...] = (1, 10, 30, 60, 100)
    peer_counts: tuple[int, ...] = (0, 1, 5, 9)
    history: int = 0
    stream: str = "normal"
    peer_stream: str = "saturated"
    rounds: int = 3
    probe_turns: int = N_MIN
    churn: int = 5
    tools: bool = False
    mcp_servers: int = 0
    processes: int = 1
    transport: str = "stdio-multiplex"
    pause_s: tuple[float, float] = (2.0, 10.0)
    """Shortest and longest pause between two turns of a session in ``paced``."""

    def __post_init__(self) -> None:
        if not self.scenarios:
            raise ValueError(f"--scenarios is empty; pick from {SCENARIOS}")
        unknown = set(self.scenarios) - set(SCENARIOS)
        if unknown:
            raise ValueError(
                f"unknown scenarios {sorted(unknown)}; pick from {SCENARIOS}"
            )
        if self.stream not in STREAMS or self.peer_stream not in STREAMS:
            raise ValueError(f"streams are {STREAMS}")
        if self.transport not in TRANSPORTS:
            raise ValueError(f"transports are {sorted(TRANSPORTS)}")
        if self.transport in SINGLE_PROCESS_TRANSPORTS and self.processes != 1:
            raise ValueError(
                f"--transport {self.transport} runs one server process: --processes must be 1"
            )
        if min(self.processes, self.rounds, self.sessions, self.probe_turns) < 1:
            raise ValueError(
                "--processes, --rounds, --sessions and --probe-turns must be at least 1"
            )
        if self.churn < 0 or self.history < 0 or self.mcp_servers < 0:
            raise ValueError("--churn, --history and --mcp-servers cannot be negative")
        if not 0 <= self.pause_s[0] <= self.pause_s[1]:
            raise ValueError("--pause must be MIN,MAX with 0 <= MIN <= MAX")
        if any(not 1 <= k <= self.sessions for k in self.busy_counts):
            raise ValueError("every --busy-counts value must be from 1 to --sessions")
        if any(n < 1 for n in self.idle_counts) or list(self.idle_counts) != sorted(
            set(self.idle_counts)
        ):
            raise ValueError("--idle-counts must be increasing and at least 1")
        if self.peer_counts[:1] != (0,) or list(self.peer_counts) != sorted(
            set(self.peer_counts)
        ):
            raise ValueError(
                "--peer-counts must start with 0 (the probe alone, the baseline of every "
                "ratio) and increase"
            )


@dataclass
class Session:
    conn: Connection
    channel: str
    session_id: str
    label: str
    turns: int = 0


@dataclass
class TurnRecord:
    """One turn, with ``perf_counter`` times."""

    label: str
    turn: int
    t_send: float
    t_done: float | None = None
    status: str | None = None
    error: str | None = None
    t_first_event: float | None = None
    event_ms: list[float] = field(default_factory=list)


@dataclass
class Sample:
    t: float
    cpu_s: dict[int, float]
    """CPU seconds per app-server process; a child's time vanishes when it exits."""
    root_rss_mib: float
    tree_rss_mib: float
    kinds: dict[str, int]


@dataclass
class PeerStats:
    turns: int = 0
    failed: int = 0
    stopped: int = 0
    cancelled: int = 0
    errors: list[str] = field(default_factory=list)


# ---- process sampling


def _cpu_seconds(text: str) -> float:
    """``ps`` ``time``: ``[[dd-]hh:]mm:ss[.cc]``."""
    days, _, rest = text.rpartition("-")
    total = 0.0
    for part in rest.split(":"):
        total = total * 60 + float(part)
    return total + (int(days) * 86400 if days else 0)


def process_kind(args: str) -> str:
    """A descendant's kind from its command line: ``mcp``, ``shell``, ``git`` or its program."""
    if args.startswith("(") or args.rstrip().endswith("<defunct>"):
        # Exited, not yet reaped: macOS ps shows "(name)", Linux procps "[name] <defunct>".
        return "defunct"
    if "fake_mcp" in args:
        return "mcp"
    program = os.path.basename(args.split(None, 1)[0]) if args.strip() else "?"
    if program.lstrip("-") in SHELLS:
        return "shell"
    if program.startswith("git"):
        return "git"
    if program.startswith("python"):
        return "python"
    return program


def parse_ps(
    text: str, roots: Sequence[int]
) -> tuple[dict[int, float], float, float, dict[str, int]]:
    """CPU seconds per root, the roots' RSS, their trees' RSS (MiB) and processes by kind."""
    rows: list[tuple[int, int, int, float, str]] = []
    for line in text.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 4:  # noqa: PLR2004 - pid, ppid, rss, time[, args]
            continue
        with suppress(ValueError):
            rows.append((
                int(parts[0]),
                int(parts[1]),
                int(parts[2]),
                _cpu_seconds(parts[3]),
                parts[4] if len(parts) > 4 else "",  # noqa: PLR2004
            ))
    root_set = set(roots)
    pids = set(root_set)
    while True:
        kids = {pid for pid, ppid, *_ in rows if ppid in pids}
        if kids <= pids:
            break
        pids |= kids
    cpu: dict[int, float] = {}
    root_rss = tree_rss = 0.0
    kinds: Counter[str] = Counter()
    for pid, _ppid, rss, seconds, args in rows:
        if pid not in pids:
            continue
        tree_rss += rss
        if pid in root_set:
            cpu[pid] = seconds
            root_rss += rss
            kinds["app_server"] += 1
        else:
            kinds[process_kind(args)] += 1
    return cpu, root_rss / 1024, tree_rss / 1024, dict(sorted(kinds.items()))


def _proc_cpu_seconds(pid: int) -> float | None:
    """User plus system time from ``/proc/<pid>/stat`` (fields 14 and 15)."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError, ValueError):
        return None


def sample_tree(roots: Sequence[int]) -> Sample:
    out = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,rss=,time=,args="],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    ).stdout
    cpu, root_rss, tree_rss, kinds = parse_ps(out, roots)
    if sys.platform == "linux":
        # procps prints whole seconds; /proc has clock ticks.
        for pid in list(cpu):
            precise = _proc_cpu_seconds(pid)
            if precise is not None:
                cpu[pid] = precise
    return Sample(
        time.perf_counter(), cpu, round(root_rss, 1), round(tree_rss, 1), kinds
    )


# ---- statistics


def _require_completed(records: Sequence[TurnRecord], what: str) -> None:
    """Fail the run when an untimed turn did not complete: it would not count as history."""
    failed = [r for r in records if r.status != "completed"]
    if failed:
        first = failed[0]
        raise RuntimeError(
            f"{len(failed)} {what} turn(s) did not complete, "
            f"first {first.label} turn {first.turn}: {first.status}: {first.error}"
        )


def summary(values: Sequence[float]) -> dict[str, float | int | None]:
    """Count, interpolated p50 and p95, and max."""
    ordered = sorted(values)
    if not ordered:
        return {"n": 0, "p50": None, "p95": None, "max": None}
    if len(ordered) == 1:
        p50 = p95 = ordered[0]
    else:
        cuts = statistics.quantiles(ordered, n=100, method="inclusive")
        p50, p95 = cuts[49], cuts[94]
    return {
        "n": len(ordered),
        "p50": round(p50, 3),
        "p95": round(p95, 3),
        "max": round(ordered[-1], 1),
    }


def resources(samples: Sequence[Sample]) -> dict[str, Any]:
    if not samples:
        return {}
    first, last = samples[0], samples[-1]
    wall = last.t - first.t
    per_process = [
        round(100 * (last.cpu_s[pid] - first.cpu_s[pid]) / wall, 1)
        for pid in last.cpu_s
        if pid in first.cpu_s and wall > 0
    ]
    kinds: dict[str, int] = {}
    for s in samples:
        for kind, count in s.kinds.items():
            kinds[kind] = max(kinds.get(kind, 0), count)
    return {
        "cpu_pct_of_core": round(sum(per_process), 1) if per_process else None,
        "cpu_pct_max_process": max(per_process) if per_process else None,
        "cpu_pct_per_process": per_process,
        "root_rss_mib": last.root_rss_mib,
        "tree_rss_peak_mib": max(s.tree_rss_mib for s in samples),
        "processes_peak": max(sum(s.kinds.values()) for s in samples),
        "processes_peak_by_kind": dict(sorted(kinds.items())),
    }


def _ratio(value: Any, base: Any) -> float | None:
    if (
        not isinstance(value, int | float)
        or not isinstance(base, int | float)
        or not base
    ):
        return None
    return round(value / base, 2)


# ---- the run


class SessionsRun:
    """One scenario: its scratch home, fake model, connections, sessions and measurements."""

    def __init__(
        self, launcher: Launcher, spec: SessionsSpec, scratch: Path, name: str
    ) -> None:
        self.launcher = launcher
        self.spec = spec
        self.name = name
        self.root = scratch / f"run_{name}"
        self.home = self.root / "vibe_home"
        self.repo = scratch / "repo"
        self.model = SessionsFakeModel(
            tuple(f"fake_mcp_{i}" for i in range(1, spec.mcp_servers + 1))
        )
        self.warm_up_tools = spec.tools or name == "paced"
        """Whether warm-up turns use tools, as the measured turns do (``paced`` always does)."""
        self.conns: list[Connection] = []
        self.sessions: list[Session] = []
        self.opened = 0
        self._turn_done: dict[tuple[int, str, str], asyncio.Event] = {}
        self._turn_status: dict[tuple[int, str, str], tuple[str, str | None]] = {}
        self._active: dict[tuple[int, str], TurnRecord] = {}
        self._seen_stamps: set[tuple[int, str, str]] = set()
        self._driver_lag: list[float] = []
        self._control_ms: list[float] = []
        self._control_errors = 0
        self._samples: list[Sample] = []
        self._inflight: set[tuple[int, str, str]] = set()
        self.unconfirmed_starts = 0
        """Turns cancelled before ``turn/start`` answered: the server may still run them."""

    # -- lifecycle

    async def start(self) -> None:
        self.home.mkdir(parents=True)
        port = self.model.start()
        (self.home / "config.toml").write_text(
            shared.make_config(port, stdio_mcps=self.spec.mcp_servers)
        )
        connect = TRANSPORTS[self.spec.transport]
        for index in range(self.spec.processes):
            conn = await connect(
                self.launcher,
                self.home,
                self.repo,
                self.root / f"server-{index}.stderr",
            )
            conn.on_notification.append(self._handler(conn))
            self.conns.append(conn)

    async def stop(self) -> None:
        await asyncio.gather(
            *(conn.stop(close_first=True) for conn in self.conns),
            return_exceptions=True,
        )
        self.model.stop()

    def roots(self) -> list[int]:
        return [conn.pid for conn in self.conns if conn.pid is not None]

    # -- notifications

    def _handler(self, conn: Connection) -> NotificationHandler:
        cid = id(conn)

        def handle(channel: str, method: str, params: JsonObject) -> None:
            now = time.perf_counter()
            if method == "turn/completed":
                turn = params.get("turn") or {}
                key = (cid, channel, str(turn.get("id")))
                error = turn.get("error")
                self._turn_status[key] = (
                    str(turn.get("status")),
                    json.dumps(error)[:300] if error else None,
                )
                self._turn_done.setdefault(key, asyncio.Event()).set()
                return
            text = json.dumps(params)
            if "BENCHTS{" not in text:
                return
            record = self._active.get((cid, channel))
            for found in STAMP_RE.finditer(text):
                key = (cid, channel, found.group(2))
                if key in self._seen_stamps:
                    continue
                self._seen_stamps.add(key)
                t_stamp = float(found.group(1))
                if record is None or t_stamp < record.t_send:
                    continue
                record.event_ms.append((now - t_stamp) * 1000)
                if record.t_first_event is None:
                    record.t_first_event = now

        return handle

    # -- sessions and turns

    async def open_sessions(self, count: int) -> None:
        """Open sessions until ``count`` are open, ``OPEN_BATCH`` at a time.

        Each gets a warm-up turn with the measured turns' tools, so lazily started MCP servers
        run before anything is measured.
        """

        async def open_one(index: int) -> Session:
            conn = self.conns[index % len(self.conns)]
            channel = conn.new_channel()
            await conn.initialize(channel, timeout=RPC_TIMEOUT_S)
            result = await conn.request(
                channel,
                "session/start",
                {"agentConfig": {"cwd": str(self.repo), "autoApprove": True}},
                timeout=RPC_TIMEOUT_S,
            )
            session = Session(
                conn, channel, str(result["state"]["session"]["id"]), f"s{index:03d}"
            )
            _require_completed(
                [await self.turn(session, "fast", tools=self.warm_up_tools)], "warm-up"
            )
            return session

        while len(self.sessions) < count:
            batch = range(
                self.opened, self.opened + min(OPEN_BATCH, count - len(self.sessions))
            )
            self.opened += len(batch)
            self.sessions.extend(await asyncio.gather(*(open_one(i) for i in batch)))

    async def close_sessions(self) -> None:
        for session in self.sessions:
            with suppress(Exception):
                await session.conn.close_channel(session.channel)
        self.sessions = []
        await asyncio.sleep(SETTLE_S)

    async def build_history(self, sessions: Sequence[Session], turns: int) -> None:
        for _ in range(turns):
            _require_completed(
                await asyncio.gather(
                    *(self.turn(s, "fast", tools=False) for s in sessions)
                ),
                "history",
            )

    async def turn(self, session: Session, stream: str, *, tools: bool) -> TurnRecord:
        session.turns += 1
        conn, cid = session.conn, id(session.conn)
        text = (
            f"{marker(session.label, session.turns, stream, tools=tools)} "
            "Stream the benchmark answer."
        )
        record = TurnRecord(session.label, session.turns, time.perf_counter())
        self._active[cid, session.channel] = record
        try:
            result = await conn.request(
                session.channel,
                "turn/start",
                {
                    "sessionId": session.session_id,
                    "message": [{"type": "text", "text": text}],
                },
                timeout=RPC_TIMEOUT_S,
            )
        except asyncio.CancelledError:
            self.unconfirmed_starts += 1
            raise
        key = (cid, session.channel, str(result["turn"]["id"]))
        done = self._turn_done.setdefault(key, asyncio.Event())
        # Stays in flight if this wait is cancelled: the server still runs the turn.
        self._inflight.add(key)
        await _wait_turn(conn, done, f"{session.label} turn {session.turns}")
        self._inflight.discard(key)
        record.t_done = time.perf_counter()
        record.status, record.error = self._turn_status.pop(key, (None, None))
        self._turn_done.pop(key, None)
        return record

    # -- background measurements

    async def _sampler(self) -> None:
        roots = self.roots()
        while True:
            self._samples.append(await asyncio.to_thread(sample_tree, roots))
            await asyncio.sleep(SAMPLE_EVERY_S)

    async def _driver_lag_monitor(self) -> None:
        while True:
            start = time.perf_counter()
            await asyncio.sleep(DRIVER_TICK_S)
            self._driver_lag.append(
                (time.perf_counter() - start - DRIVER_TICK_S) * 1000
            )

    async def _control_probe(self, target: Session | None) -> None:
        """A cheap request every ``CONTROL_EVERY_S`` on a session that is not turning."""
        conn = target.conn if target else self.conns[0]
        channel = target.channel if target else CATALOGUE_CHANNEL
        method, params = (
            ("session/read", {"sessionId": target.session_id})
            if target
            else ("session/list", {"limit": 20})
        )
        while True:
            start = time.perf_counter()
            try:
                await conn.request(channel, method, params, timeout=RPC_TIMEOUT_S)
                self._control_ms.append((time.perf_counter() - start) * 1000)
            except Exception:
                self._control_errors += 1
            await asyncio.sleep(CONTROL_EVERY_S)

    async def snapshot(self) -> dict[str, Any]:
        sample = await asyncio.to_thread(sample_tree, self.roots())
        return {
            "root_rss_mib": sample.root_rss_mib,
            "tree_rss_mib": sample.tree_rss_mib,
            "processes": sum(sample.kinds.values()),
            "processes_by_kind": sample.kinds,
        }

    async def measured(
        self,
        work: Awaitable[list[TurnRecord]],
        *,
        control: Session | None | bool = False,
        stream_groups: dict[str, set[str]] | None = None,
    ) -> tuple[list[TurnRecord], dict[str, Any]]:
        """Run ``work`` with the samplers (and the control probe when asked)."""
        self._samples, self._driver_lag, self._control_ms = [], [], []
        self._control_errors = 0
        errors_before = len(self.model.errors)
        self._samples.append(await asyncio.to_thread(sample_tree, self.roots()))
        t_start = time.perf_counter()
        background = [
            asyncio.create_task(self._sampler()),
            asyncio.create_task(self._driver_lag_monitor()),
        ]
        if control is not False:
            target = control if isinstance(control, Session) else None
            background.append(asyncio.create_task(self._control_probe(target)))
        try:
            records = await work
        finally:
            for task in background:
                task.cancel()
            for task in background:
                with suppress(asyncio.CancelledError):
                    await task
        t_end = time.perf_counter()
        self._samples.append(await asyncio.to_thread(sample_tree, self.roots()))
        result = self._measurements(records)
        result.update(self._model_health(t_start, t_end, stream_groups))
        result["model_errors"] = self.model.errors[errors_before:][:5]
        return records, result

    def _model_health(
        self, t_start: float, t_end: float, stream_groups: dict[str, set[str]] | None
    ) -> dict[str, Any]:
        """Whether the fake model kept up: its loop lag, and each stream's achieved chunk
        interval divided by the interval asked, by group of sessions (all of them by default).
        """
        lag = summary([ms for t, ms in list(self.model.lag) if t_start <= t <= t_end])
        paced = [s for s in list(self.model.streams) if t_start <= s.t_done <= t_end]
        groups = stream_groups or {"all": {s.label for s in paced}}
        pacing = {
            name: summary([
                s.achieved_interval_ms / s.target_interval_ms
                for s in paced
                if s.label in labels
            ])
            for name, labels in groups.items()
        }
        slow = [
            name
            for name, ratio in pacing.items()
            if (ratio["p50"] or 0) > PACE_WARN_RATIO
        ]
        return {
            "model_lag_ms": lag,
            "model_pacing_ratio": pacing,
            "model_slow_streams": slow,
            "model_saturated": (lag["p95"] or 0) > LAG_WARN_MS or bool(slow),
        }

    def _measurements(self, records: Sequence[TurnRecord]) -> dict[str, Any]:
        requests: dict[tuple[str, int, int], ModelRequest] = {}
        for request in list(self.model.requests):
            requests.setdefault((request.label, request.turn, request.round), request)
        tool_rounds: dict[tuple[str, int], list[ToolRound]] = {}
        for tool_round in list(self.model.tool_rounds):
            tool_rounds.setdefault((tool_round.label, tool_round.turn), []).append(
                tool_round
            )
        first_model, first_event, turn_ms, events, tool_ms = [], [], [], [], []
        failures: list[str] = []
        for r in records:
            if r.status != "completed":
                failures.append(f"{r.label}#{r.turn} {r.status}: {r.error}")
            first = requests.get((r.label, r.turn, 0))
            if first is not None:
                first_model.append((first.t - r.t_send) * 1000)
            if r.t_first_event is not None:
                first_event.append((r.t_first_event - r.t_send) * 1000)
            if r.t_done is not None:
                turn_ms.append((r.t_done - r.t_send) * 1000)
            events.extend(r.event_ms)
            for tool in tool_rounds.get((r.label, r.turn), []):
                after = requests.get((r.label, r.turn, tool.round + 1))
                if after is not None:
                    tool_ms.append((after.t - tool.t_done - tool.tool_s) * 1000)
        lag = summary(self._driver_lag)
        result: dict[str, Any] = {
            "turns": len(records),
            "failed_turns": len(failures),
            "failures": failures[:5],
            "first_model_request_ms": summary(first_model),
            "first_event_ms": summary(first_event),
            "event_latency_ms": summary(events),
            "turn_ms": summary(turn_ms),
            "control_rpc_ms": summary(self._control_ms),
            "control_rpc_errors": self._control_errors,
            "driver_lag_ms": lag,
            "driver_saturated": (lag["p95"] or 0) > LAG_WARN_MS,
            "load_avg_1m": round(os.getloadavg()[0], 1),
            **resources(self._samples),
        }
        if tool_ms:
            result["tool_turnaround_ms"] = summary(tool_ms)
        return result

    async def idle_window(self) -> dict[str, Any]:
        async def wait() -> list[TurnRecord]:
            await asyncio.sleep(IDLE_WINDOW_S)
            return []

        _, measured = await self.measured(wait())
        return {
            key: measured.get(key)
            for key in (
                "cpu_pct_of_core",
                "cpu_pct_max_process",
                "cpu_pct_per_process",
                "root_rss_mib",
                "tree_rss_peak_mib",
                "processes_peak",
                "processes_peak_by_kind",
            )
        }

    async def settle_leftovers(self, timeout: float = LEFTOVER_WAIT_S) -> int:
        """Wait for turns whose client gave up to complete; return how many still may run."""
        deadline = time.monotonic() + timeout
        while self._inflight and time.monotonic() < deadline:
            for key in [k for k in self._inflight if self._turn_done[k].is_set()]:
                self._inflight.discard(key)
                self._turn_done.pop(key, None)
                self._turn_status.pop(key, None)
            if self._inflight:
                await asyncio.sleep(0.1)
        unknown, self.unconfirmed_starts = self.unconfirmed_starts, 0
        return len(self._inflight) + unknown

    async def probe_turns(self, probe: Session) -> list[TurnRecord]:
        return [
            await self.turn(probe, self.spec.stream, tools=self.spec.tools)
            for _ in range(self.spec.probe_turns)
        ]

    async def after_close(self) -> dict[str, Any]:
        """Close every session's channel and report what stays: processes by kind and memory."""
        await self.close_sessions()
        return await self.snapshot()


async def _wait_turn(conn: Connection, done: asyncio.Event, what: str) -> None:
    """Wait for ``done``; fail at once if the server exits, else after ``TURN_TIMEOUT_S``."""
    deadline = time.monotonic() + TURN_TIMEOUT_S
    while not done.is_set():
        if not conn.alive:
            raise RuntimeError(f"the app server exited during {what}")
        if time.monotonic() > deadline:
            raise TimeoutError(f"{what} did not complete in {TURN_TIMEOUT_S:g} s")
        with suppress(TimeoutError):
            await asyncio.wait_for(done.wait(), TURN_POLL_S)


# ---- scenarios


async def scenario_idle(run: SessionsRun) -> dict[str, Any]:
    steps = []
    for count in run.spec.idle_counts:
        await run.open_sessions(count)
        await asyncio.sleep(SETTLE_S)
        idle = await run.idle_window()
        # The newest session: a probe reused across steps would carry the earlier steps' turns.
        _, measured = await run.measured(run.probe_turns(run.sessions[count - 1]))
        steps.append({"open_sessions": count, "idle": idle, "probe": measured})
    return {"steps": steps}


async def scenario_busy(run: SessionsRun) -> dict[str, Any]:
    spec, steps = run.spec, []
    await run.open_sessions(spec.sessions)
    t0 = time.monotonic()
    await run.build_history(run.sessions, spec.history)
    history_s = round(time.monotonic() - t0, 1)
    for busy in spec.busy_counts:
        workers = run.sessions[:busy]
        idle = run.sessions[busy] if busy < len(run.sessions) else None

        count = max(spec.rounds, math.ceil(N_MIN / busy))

        async def rounds(
            workers: Sequence[Session] = workers, count: int = count
        ) -> list[TurnRecord]:
            records: list[TurnRecord] = []
            for _ in range(count):
                records.extend(
                    await asyncio.gather(
                        *(run.turn(s, spec.stream, tools=spec.tools) for s in workers)
                    )
                )
            return records

        _, measured = await run.measured(rounds(), control=idle if idle else True)
        steps.append({
            "open_sessions": len(run.sessions),
            "busy": busy,
            "rounds": count,
            **measured,
        })
    return {"history_turns": spec.history, "history_build_s": history_s, "steps": steps}


def paced_plan(
    sessions: int, turns: int, pause_s: tuple[float, float], seed: str
) -> list[list[float]]:
    """For each session, the wait before each of its ``turns`` turns, in seconds.

    The first wait spreads the sessions' starts over one longest pause; the next ones are the
    pauses between turns. The same seed gives the same plan, so runs compare.
    """
    rng = random.Random(seed)
    low, high = pause_s
    return [
        [rng.uniform(0, high), *(rng.uniform(low, high) for _ in range(turns - 1))]
        for _ in range(sessions)
    ]


def working_at_once(records: Sequence[TurnRecord]) -> list[int]:
    """For each turn, how many turns were running when it was sent, itself included."""
    return [
        1
        + sum(
            1
            for other in records
            if other is not record
            and other.t_send <= record.t_send
            and (other.t_done is None or other.t_done > record.t_send)
        )
        for record in records
    ]


async def scenario_paced(run: SessionsRun) -> dict[str, Any]:
    spec, steps = run.spec, []
    await run.open_sessions(spec.sessions)
    t0 = time.monotonic()
    await run.build_history(run.sessions, spec.history)
    history_s = round(time.monotonic() - t0, 1)
    for busy in spec.busy_counts:
        workers = run.sessions[:busy]
        idle = run.sessions[busy] if busy < len(run.sessions) else None
        count = max(spec.rounds, math.ceil(N_MIN / busy))
        plan = paced_plan(busy, count, spec.pause_s, f"{PACED_SEED}:{busy}")

        async def session_turns(
            session: Session, waits: Sequence[float]
        ) -> list[TurnRecord]:
            records: list[TurnRecord] = []
            for wait in waits:
                await asyncio.sleep(wait)
                records.append(await run.turn(session, PACED_STREAM, tools=True))
            return records

        async def work(
            workers: Sequence[Session] = workers, plan: list[list[float]] = plan
        ) -> list[TurnRecord]:
            per_session = await asyncio.gather(
                *(session_turns(s, w) for s, w in zip(workers, plan, strict=True))
            )
            return [record for records in per_session for record in records]

        records, measured = await run.measured(work(), control=idle if idle else True)
        steps.append({
            "open_sessions": len(run.sessions),
            "busy": busy,
            "turns_per_session": count,
            "working_at_once": summary(working_at_once(records)),
            **measured,
        })
    return {
        "history_turns": spec.history,
        "history_build_s": history_s,
        "pause_s": list(spec.pause_s),
        "steps": steps,
    }


async def _stop_peers(peers: Sequence[asyncio.Task[None]], *, drain_s: float) -> int:
    """Let in-flight peer turns finish for up to ``drain_s``, then cancel; return how many."""
    pending: set[asyncio.Task[None]] = set()
    if peers and drain_s > 0:
        _, pending = await asyncio.wait(peers, timeout=drain_s)
    else:
        pending = {p for p in peers if not p.done()}
    for task in pending:
        task.cancel()
    await asyncio.gather(*peers, return_exceptions=True)
    return len(pending)


async def _peer_loop(
    run: SessionsRun, peer: Session, stop: asyncio.Event, stats: PeerStats
) -> None:
    """Turn ``peer`` without pause until ``stop``; count its turns, failures and errors."""
    while not stop.is_set():
        try:
            record = await run.turn(peer, run.spec.peer_stream, tools=run.spec.tools)
        except Exception as error:
            stats.stopped += 1
            stats.errors.append(f"{peer.label}: {type(error).__name__}: {error}")
            return
        stats.turns += 1
        if record.status != "completed":
            stats.failed += 1
            stats.errors.append(f"{peer.label}: {record.status}: {record.error}")


async def _isolation_step(
    run: SessionsRun, probe: Session, peers: Sequence[Session]
) -> tuple[dict[str, Any], PeerStats, int]:
    """The probe's turns next to ``peers``; its measures, the peers' stats and leftovers."""
    stop, stats = asyncio.Event(), PeerStats()
    tasks = [asyncio.create_task(_peer_loop(run, p, stop, stats)) for p in peers]
    await asyncio.sleep(0.5 if tasks else 0)
    groups = {"probe": {probe.label}, "peers": {p.label for p in peers}}
    drain_s = 0.0
    try:
        _, measured = await run.measured(run.probe_turns(probe), stream_groups=groups)
        drain_s = PEER_DRAIN_S
    finally:
        stop.set()
        stats.cancelled = await _stop_peers(tasks, drain_s=drain_s)
    # A peer that stopped on an error can leave its turn running on the server, too.
    leftover = await run.settle_leftovers() if stats.cancelled or stats.stopped else 0
    return measured, stats, leftover


def _split(items: Sequence[Session], counts: Sequence[int]) -> list[Sequence[Session]]:
    """Consecutive, disjoint slices of ``items``, one of each length in ``counts``."""
    starts = itertools.accumulate(counts, initial=0)  # one more start than counts
    return [
        items[start : start + count]
        for start, count in zip(starts, counts, strict=False)
    ]


async def scenario_isolation(run: SessionsRun) -> dict[str, Any]:
    spec, steps = run.spec, []
    # A fresh probe and fresh peers per step, so no step's sessions carry an earlier step's
    # turns: every step's peers have exactly ``spec.history`` turns when it starts.
    steps_n = len(spec.peer_counts)
    await run.open_sessions(steps_n + sum(spec.peer_counts))
    probes, peers_all = run.sessions[:steps_n], run.sessions[steps_n:]
    t0 = time.monotonic()
    await run.build_history(peers_all, spec.history)
    history_s = round(time.monotonic() - t0, 1)
    baseline: dict[str, Any] | None = None
    leftover_before = 0
    peer_sets = _split(peers_all, spec.peer_counts)
    for probe, count, peers in zip(probes, spec.peer_counts, peer_sets, strict=True):
        measured, stats, leftover = await _isolation_step(run, probe, peers)
        baseline = measured if count == 0 else baseline
        reasons = _invalid_reasons(stats, count, leftover_before)
        step: dict[str, Any] = {
            "peers": count,
            "peer_stream": spec.peer_stream,
            **measured,
            "peer_turns": stats.turns,
            "peer_failed": stats.failed,
            "peers_stopped": stats.stopped,
            "peers_cancelled": stats.cancelled,
            "peer_errors": stats.errors[:5],
            "leftover_peer_turns": leftover,
            "leftover_turns_before": leftover_before,
            "invalid_reasons": reasons,
            "valid": not reasons,
        }
        leftover_before = leftover
        if baseline is not None and count:
            step["slowdown_vs_alone"] = {
                metric: {
                    q: _ratio(measured[metric][q], baseline[metric][q])
                    for q in ("p50", "p95")
                }
                for metric in RATIO_METRICS
            }
        steps.append(step)
    return {
        "peer_history_turns": spec.history,
        "history_build_s": history_s,
        "steps": steps,
    }


async def scenario_churn(run: SessionsRun) -> dict[str, Any]:
    spec = run.spec
    await run.open_sessions(spec.sessions)
    rounds = [{"round": 0, "created": run.opened, **await run.snapshot()}]
    for index in range(1, spec.churn + 1):
        await run.close_sessions()
        await run.open_sessions(spec.sessions)
        await asyncio.sleep(SETTLE_S)
        rounds.append({"round": index, "created": run.opened, **await run.snapshot()})
    return {"sessions": spec.sessions, "rounds": rounds}


def _invalid_reasons(stats: PeerStats, count: int, leftover_before: int) -> list[str]:
    reasons = []
    if stats.stopped:
        reasons.append(f"peers stopped {stats.stopped}")
    if stats.failed:
        reasons.append(f"peer turns failed {stats.failed}")
    if count and not stats.turns:
        reasons.append("no peer turn completed")
    if leftover_before:
        reasons.append(f"{leftover_before} earlier peer turns may still run")
    return reasons


RUNNERS: dict[str, Callable[[SessionsRun], Awaitable[dict[str, Any]]]] = {
    "idle": scenario_idle,
    "busy": scenario_busy,
    "paced": scenario_paced,
    "isolation": scenario_isolation,
    "churn": scenario_churn,
}


def ensure_open_files(minimum: int = MIN_OPEN_FILES) -> dict[str, Any]:
    """Set a high, finite open-file soft limit; refuse to run below ``minimum``.

    A finite soft limit is raised toward the hard one; an unlimited one is lowered to
    ``OPEN_FILES_CAP`` (or ``OPEN_FILES_FALLBACK``), since a child that closes every descriptor
    up to its limit at startup would be slow.

    Every session holds pipes and sockets, and its MCP servers more; a low limit would make the
    server fail in a way that looks like a performance problem. Child processes inherit it.
    """
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    before = soft
    if soft == resource.RLIM_INFINITY:
        for cap in (OPEN_FILES_CAP, OPEN_FILES_FALLBACK):
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (cap, hard))
            except (ValueError, OSError):
                continue
            soft = cap
            break
    # An unlimited soft limit comes last: a child that closes every descriptor up to its
    # limit at startup would be slow.
    targets: tuple[int, ...]
    if before == resource.RLIM_INFINITY:
        targets = ()  # lowered above: never raise it back
    elif hard == resource.RLIM_INFINITY:
        targets = (OPEN_FILES_CAP, OPEN_FILES_FALLBACK, hard)
    else:
        targets = (hard, OPEN_FILES_CAP, OPEN_FILES_FALLBACK)
    for target in targets:
        if target == resource.RLIM_INFINITY and soft >= minimum:
            break  # a finite limit that is high enough beats an unlimited one
        if target != resource.RLIM_INFINITY and target <= soft:
            continue
        if hard != resource.RLIM_INFINITY and target > hard:
            continue
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (ValueError, OSError):
            continue
        soft = target
        break
    if soft != resource.RLIM_INFINITY and soft < minimum:
        raise RuntimeError(
            f"open-file limit {soft} is under {minimum}: raise it (ulimit -n) and run again"
        )
    return {
        "open_files_soft_before": before,
        "open_files_soft": soft,
        "open_files_hard": hard,
    }


def machine_info() -> dict[str, Any]:
    return {
        "platform": sys.platform,
        "machine": platform.machine(),
        "cpus": os.cpu_count(),
        "python": platform.python_version(),
        "load_avg": [round(x, 1) for x in os.getloadavg()],
    }


async def run_variant(launcher: Launcher, spec: SessionsSpec) -> dict[str, Any]:
    # Before the scratch directory: a refused open-file limit would leak it.
    machine = {**machine_info(), **ensure_open_files()}
    scratch = Path(tempfile.mkdtemp(prefix="vibe-sessions-bench-"))
    started = time.monotonic()
    scenarios: dict[str, Any] = {}
    try:
        shared.make_scratch_repo(scratch / "repo")
        for name in spec.scenarios:
            run = SessionsRun(launcher, spec, scratch, name)
            t0 = time.monotonic()
            try:
                await run.start()
                result = await RUNNERS[name](run)
                result["after_close"] = await run.after_close()
                if run.model.errors:
                    result["model_errors"] = run.model.errors[:10]
            finally:
                await run.stop()
            result["wall_s"] = round(time.monotonic() - t0, 1)
            scenarios[name] = result
    except BaseException:
        shared._dump_scratch_logs(scratch)
        raise
    finally:
        home_mod.remove_tree(scratch)
    return {
        "variant": launcher.variant.label,
        "runtime": launcher.variant.runtime,
        "sha": launcher.sha,
        "spec": asdict(spec),
        "machine": {**machine, "load_avg_end": machine_info()["load_avg"]},
        "wall_s": round(time.monotonic() - started, 1),
        "scenarios": scenarios,
    }


# ---- report


def _num(value: Any) -> str:
    return f"{value:.0f}" if isinstance(value, int | float) else "–"


def _pair(stats: Any) -> str:
    """``p50 / p95``, or ``p50 / max`` when there are too few values for a p95."""
    if not isinstance(stats, dict) or not stats.get("n"):
        return "–"
    if stats["n"] < MIN_N_FOR_P95:
        return f"{_num(stats.get('p50'))} / max {_num(stats.get('max'))}"
    return f"{_num(stats.get('p50'))} / {_num(stats.get('p95'))}"


def _kinds(kinds: Any) -> str:
    if not isinstance(kinds, dict) or not kinds:
        return "–"
    return ", ".join(f"{k} {v}" for k, v in kinds.items())


def _cpu(step: dict[str, Any]) -> str:
    total, top = step.get("cpu_pct_of_core"), step.get("cpu_pct_max_process")
    if len(step.get("cpu_pct_per_process") or []) > 1:
        return f"{total} (max {top})"
    return str(total) if total is not None else "–"


def _flags(step: dict[str, Any]) -> str:
    flags = [f"{step['failed_turns']} failed"] if step.get("failed_turns") else []
    if step.get("driver_saturated"):
        flags.append("⚠ driver")
    if step.get("model_saturated"):
        slow = ", ".join(step.get("model_slow_streams") or [])
        flags.append(f"⚠ model ({slow})" if slow else "⚠ model")
    if step.get("model_errors"):
        flags.append("⚠ model errors")
    flags += [f"⚠ {reason}" for reason in step.get("invalid_reasons") or []]
    if step.get("peers_cancelled"):
        flags.append(f"peers cancelled {step['peers_cancelled']}")
    return ", ".join(flags) or "ok"


TURN_HEAD = (
    "| n | first model request | first event | event latency | turn | tool turnaround "
    "| control RPC | CPU % | tree RSS MiB | processes (peak) | flags |"
)
TURN_SEP = "| --- " * 11 + "|"


def _turn_cells(s: dict[str, Any]) -> str:
    return (
        f"| {s.get('turns', 0)} | {_pair(s.get('first_model_request_ms'))} "
        f"| {_pair(s.get('first_event_ms'))} | {_pair(s.get('event_latency_ms'))} "
        f"| {_pair(s.get('turn_ms'))} | {_pair(s.get('tool_turnaround_ms'))} "
        f"| {_pair(s.get('control_rpc_ms'))} | {_cpu(s)} "
        f"| {s.get('tree_rss_peak_mib', '–')} | {_kinds(s.get('processes_peak_by_kind'))} "
        f"| {_flags(s)} |"
    )


def _slowdown(ratios: Any) -> str:
    if not isinstance(ratios, dict) or not ratios:
        return "baseline"
    parts = []
    for metric in RATIO_METRICS:
        values = ratios.get(metric) or {}
        cells = [
            f"×{values[q]}" if values.get(q) is not None else "–"
            for q in ("p50", "p95")
        ]
        parts.append(" / ".join(cells))
    return " · ".join(parts)


def _render_idle(result: dict[str, Any]) -> list[str]:
    lines = [
        "",
        "## Idle sessions, then one probe session's turns",
        "",
        "| open | idle CPU % | idle tree RSS MiB " + TURN_HEAD,
        "| --- | --- | --- " + TURN_SEP,
    ]
    for step in result["steps"]:
        idle = step["idle"]
        lines.append(
            f"| {step['open_sessions']} | {_cpu(idle)} "
            f"| {idle.get('tree_rss_peak_mib', '–')} " + _turn_cells(step["probe"])
        )
    return lines


def _render_busy(result: dict[str, Any]) -> list[str]:
    lines = [
        "",
        f"## Sessions working at once, every round starting together: a stress test "
        f"(history {result['history_turns']} turns, built in {result['history_build_s']} s)",
        "",
        "| open | busy " + TURN_HEAD,
        "| --- | --- " + TURN_SEP,
    ]
    lines += [
        f"| {step['open_sessions']} | {step['busy']} " + _turn_cells(step)
        for step in result["steps"]
    ]
    return lines


def _render_paced(result: dict[str, Any]) -> list[str]:
    low, high = result["pause_s"]
    lines = [
        "",
        f"## Sessions working at their own pace (history {result['history_turns']} turns, "
        f"pauses {low:g}-{high:g} s between turns, agent turns with a shell call)",
        "",
        "| open | sessions | working at once when a turn starts (p50 / max) "
        + TURN_HEAD,
        "| --- | --- | --- " + TURN_SEP,
    ]
    for step in result["steps"]:
        at_once = step.get("working_at_once") or {}
        lines.append(
            f"| {step['open_sessions']} | {step['busy']} "
            f"| {_num(at_once.get('p50'))} / {_num(at_once.get('max'))} "
            + _turn_cells(step)
        )
    return lines


def _render_isolation(result: dict[str, Any], peer_stream: str) -> list[str]:
    lines = [
        "",
        f"## One probe session next to busy peers ({peer_stream} streams, peers with "
        f"{result['peer_history_turns']} turns of history)",
        "",
        "Slowdown: probe ÷ probe alone, p50 / p95, for first model request · first event · turn.",
        "",
        "| peers | peer turns (failed) | slowdown " + TURN_HEAD,
        "| --- | --- | --- " + TURN_SEP,
    ]
    lines += [
        f"| {step['peers']} | {step.get('peer_turns', 0)} ({step.get('peer_failed', 0)}) "
        f"| {_slowdown(step.get('slowdown_vs_alone'))} " + _turn_cells(step)
        for step in result["steps"]
    ]
    return lines


def _render_churn(result: dict[str, Any]) -> list[str]:
    lines = [
        "",
        f"## Churn: close and reopen {result['sessions']} sessions",
        "",
        "| round | sessions created | app-server RSS MiB | tree RSS MiB | processes |",
        "| --- | --- | --- | --- | --- |",
    ]
    lines += [
        f"| {r['round']} | {r['created']} | {r['root_rss_mib']} | {r['tree_rss_mib']} "
        f"| {_kinds(r['processes_by_kind'])} |"
        for r in result["rounds"]
    ]
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    spec, m = report["spec"], report["machine"]
    lines = [
        f"# Sessions benchmark: {report['variant']} ({str(report['sha'])[:12]})",
        "",
        f"{m['platform']} {m['machine']}, {m['cpus']} CPUs, Python {m['python']}, "
        f"load {m['load_avg']} at start, {m.get('load_avg_end', '?')} at end; "
        f"transport {spec['transport']}, {spec['processes']} process(es), "
        f"stream {spec['stream']}, tools {spec['tools']}, MCP servers per session "
        f"{spec['mcp_servers']}. Took {report['wall_s']} s.",
        "",
        "Latencies in ms, p50 / p95 (p50 / max under "
        f"{MIN_N_FOR_P95} values). CPU in % of one core over the step.",
    ]
    scenarios = report["scenarios"]
    if "idle" in scenarios:
        lines += _render_idle(scenarios["idle"])
    if "busy" in scenarios:
        lines += _render_busy(scenarios["busy"])
    if "paced" in scenarios:
        lines += _render_paced(scenarios["paced"])
    if "isolation" in scenarios:
        lines += _render_isolation(scenarios["isolation"], spec["peer_stream"])
    if "churn" in scenarios:
        lines += _render_churn(scenarios["churn"])
    lines += [
        "",
        "## After closing every session",
        "",
        "| scenario | processes | RSS MiB (tree) | model errors |",
        "| --- | --- | --- | --- |",
    ]
    for name, result in scenarios.items():
        after = result.get("after_close") or {}
        errors = len(result.get("model_errors") or [])
        lines.append(
            f"| {name} | {_kinds(after.get('processes_by_kind'))} "
            f"| {after.get('tree_rss_mib', '–')} | {errors} |"
        )
    return "\n".join(lines) + "\n"


def parse_counts(text: str) -> tuple[int, ...]:
    counts = tuple(int(part) for part in text.split(",") if part.strip())
    if not counts or any(c < 0 for c in counts):
        raise ValueError(f"not a list of counts: {text!r}")
    return counts
