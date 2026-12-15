"""The fixed workload the budgets count: a real multiplexed app server, driven like Desktop.

The driver plays Desktop main over stdio (a catalogue channel with
``resumeLeftTurns``, one channel per session) against a scripted model with no
latency, in a temporary ``VIBE_HOME`` and git project. Every step waits for
its answer and the app server settles before each phase ends, so the counts
depend on the code, not on the machine's speed.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

from scripts.perf.budget.check import EXPECTED_NAMES, LEFT_TURNS_CLAIM_NAME
from scripts.perf.budget.fake_model import FakeModel
from scripts.perf.client import (
    CATALOGUE_CHANNEL,
    AppServer,
    JsonObject,
    NoAnswer,
    RpcError,
)

PERF_DIR = Path(__file__).resolve().parent.parent
ROLES = ("reader", "editor", "spawner", "shell")
TURNS_PER_SESSION = 2
VIEWS_PER_SESSION = 2
SIDEBAR_LISTINGS = 5
# Desktop's sidebar listing. The first one a server answers on the catalogue
# channel lets it take the left-turns claim and list the turns left at once.
SIDEBAR_LISTING = {"includeArchived": True, "includeStartedSessions": True, "limit": 50}
IN_FLIGHT_POLLS = 6
IDLE_SECONDS = 5.0
SETTLE_QUIET_SECONDS = 0.3
# The target runtime's settle window for a saved Session's record
# (`cold_history.SETTLE_NS`, 2 s), with a margin.
SAVED_RECORD_SETTLE_SECONDS = 2.5
SETTLE_LIMIT_SECONDS = 10.0
# How long a settle waits for work it expects that a runtime may never do. The
# left-turns claim comes STARTUP_GRACE_S (3 s, vibe/app_server/_left_turns.py)
# after the first sidebar listing is answered.
EXPECTED_WORK_SECONDS = 6.0
RPC_TIMEOUT_SECONDS = 120.0
INITIALIZE_TIMEOUT_SECONDS = 30.0
STOP_GRACE_SECONDS = 30.0
VIBE_ROOT = Path(__file__).resolve().parents[3]
UNSUPPORTED_REASON = "target_runtime_unsupported"

ACCOUNT = {
    "organizationId": "00000000-0000-4000-8000-000000000001",
    "workspaceId": "00000000-0000-4000-8000-000000000002",
    "userId": "00000000-0000-4000-8000-000000000003",
}
CLIENT_INFO = {
    "name": "vibe_desktop",
    "title": "Vibe Desktop",
    "version": "0.0.0-budget",
}
SESSION_CAPABILITIES = {
    "callbackKinds": ["approval", "user_input"],
    "clientTools": [],
    "sessionSpawn": True,
    "childSessionEvents": True,
    "agentWorktrees": True,
}
CONFIG = """active_model = "fake-model"
include_project_context = true
[experiments]
enable = false
enable_telemetry = false
[[providers]]
name = "fake"
api_base = "http://127.0.0.1:{port}/v1"
api_key_env_var = "BUDGET_FAKE_API_KEY"
api_style = "openai"
[[models]]
name = "fake-model"
provider = "fake"
alias = "fake-model"
thinking = "off"
"""
BOOT = (
    "import sys; sys.path.insert(0, {perf!r}); import counters; counters.install_from_env(); "
    "from vibe.app_server.stdio import main; main()"
)


class WorkloadStopped(RuntimeError):
    """A request the rest of the workload depends on was refused or failed."""


async def wait_until(
    event: asyncio.Event,
    what: str,
    *,
    timeout: float,
    why: Callable[[], str | None] = lambda: None,
) -> None:
    try:
        await asyncio.wait_for(event.wait(), timeout)
    except TimeoutError:
        reason = f" ({why()})" if why() else ""
        raise WorkloadStopped(f"{what}: nothing after {timeout:g} s{reason}") from None


def fresh_folder(path: Path) -> Path:
    """``path``, or ``path-2``, ``path-3``… when an earlier run left it behind."""
    candidate, number = path, 1
    while candidate.exists():
        number += 1
        candidate = path.with_name(f"{path.name}-{number}")
    return candidate


def is_unsupported(error: RpcError) -> bool:
    return (error.error.get("data") or {}).get("reason") == UNSUPPORTED_REASON


def left_turns_claimed(counts: dict[str, int]) -> bool:
    """Whether the server wrote its left-turns claim (runtimes with a store)."""
    return any(
        key.startswith(("open_write:", "replace:")) and "left-turns" in key
        for key in counts
    )


@dataclass(frozen=True)
class Expected:
    """Work a phase waits for; a report names what never came by ``name``."""

    name: str
    seen: Callable[[dict[str, int]], bool]

    def __post_init__(self) -> None:
        if self.name not in EXPECTED_NAMES:
            raise ValueError(
                f"expected work {self.name!r} is not in EXPECTED_NAMES (check.py), so"
                " runtimes.<runtime>.expects could not list it"
            )


LEFT_TURNS_CLAIM = Expected(LEFT_TURNS_CLAIM_NAME, left_turns_claimed)


def driver_counts(app: AppServer) -> dict[str, int]:
    """What the driver counted itself: the notifications ``app`` received, by
    method, and their bytes in all.
    """
    counts = {
        f"client:notifications:{method}": count
        for method, count in app.notifications.items()
    }
    if app.notification_bytes:
        counts["client:notification_bytes"] = app.notification_bytes.total()
    return counts


@dataclass
class ProbedServer:
    """An ``AppServer`` with the counters probe in it: its snapshots, with what
    the driver saw added, and the sessions whose turn completed.
    """

    app: AppServer
    control: Path
    model: FakeModel
    model_baseline: int
    completed: dict[str, asyncio.Event] = field(default_factory=dict)
    snapshots: int = 0
    probe_bytes: int = 0
    probe_writes: int = 0

    def __post_init__(self) -> None:
        self.app.on_notification.append(self._on_notification)

    def _on_notification(self, _channel: str, method: str, params: JsonObject) -> None:
        if method == "turn/completed" and params.get("sessionId"):
            self.completed.setdefault(params["sessionId"], asyncio.Event()).set()

    @property
    def callback_failure(self) -> str | None:
        return self.app.callback_failure

    async def channel(self) -> str:
        channel = self.app.new_channel()
        await self.app.initialize(channel, timeout=INITIALIZE_TIMEOUT_SECONDS)
        return channel

    async def _drain_stdout(self) -> None:
        """Let the reader catch up with what the server already wrote, so the
        bytes subtracted from ``wchar`` include it.
        """
        seen = -1
        for _ in range(20):
            if seen == self.app.stdout_bytes:
                return
            seen = self.app.stdout_bytes
            await asyncio.sleep(0.01)

    async def snapshot(self, *, tracemalloc: bool = False) -> dict[str, Any]:
        self.snapshots += 1
        pid = self.app.pid
        assert pid is not None
        request = self.control / f"request-{pid}-{self.snapshots:04d}.json"
        answer = request.with_name(request.name.replace("request-", "snapshot-"))
        pending = request.with_suffix(".pending")
        pending.write_text(
            json.dumps({"tracemalloc": "start" if tracemalloc else None})
        )
        os.replace(pending, request)
        deadline = time.monotonic() + RPC_TIMEOUT_SECONDS
        while not answer.exists():
            if not self.app.alive:
                raise NoAnswer.of(
                    "counters snapshot", ConnectionError("app server exited")
                )
            if time.monotonic() > deadline:
                raise NoAnswer.of("counters snapshot", TimeoutError("no snapshot"))
            await asyncio.sleep(0.02)
        answered = answer.read_bytes()
        self.probe_bytes += len(answered)
        self.probe_writes += 1
        snapshot = json.loads(answered)
        if "error" in snapshot:
            raise WorkloadStopped(f"counters snapshot failed: {snapshot['error']}")
        await self._drain_stdout()
        snapshot["counts"].update(driver_counts(self.app))
        model_bytes = self.model.received_bytes - self.model_baseline
        outside = outside_file_counts(
            outside_counts(pid),
            sent_to_driver=self.app.stdout_bytes + self.probe_bytes + model_bytes,
            probe_writes=self.probe_writes,
        )
        if "open_fds" not in outside and snapshot.get("open_fds") is not None:
            outside["open_fds"] = int(snapshot["open_fds"])
        if snapshot.get("cpu_ms") is not None:
            outside["cpu_ms"] = int(snapshot["cpu_ms"])
        snapshot["outside"] = outside
        return snapshot

    async def settled(self, *, expect: Expected | None = None) -> dict[str, Any]:
        """The first snapshot whose counts held still for ``SETTLE_QUIET_SECONDS``.
        With ``expect``, also one whose counts show it, for up to
        ``EXPECTED_WORK_SECONDS``; past that, the snapshot lists it under
        ``expected_missing``.
        """
        start = time.monotonic()
        deadline = start + SETTLE_LIMIT_SECONDS
        last = await self.snapshot()
        while True:
            await asyncio.sleep(SETTLE_QUIET_SECONDS)
            current = await self.snapshot()
            seen = expect is None or expect.seen(current["counts"])
            if expect is not None and not seen:
                current["expected_missing"] = [expect.name]
            waited = seen or time.monotonic() - start > EXPECTED_WORK_SECONDS
            if waited and current["counts"] == last["counts"]:
                return current
            if time.monotonic() > deadline:
                current["unsettled"] = True
                return current
            last = current

    async def stop(self, *, graceful: bool) -> None:
        """Stop the server and its whole process group.

        ``graceful`` first closes the server's stdin and gives it up to
        ``STOP_GRACE_SECONDS`` to exit on its own. If it still runs (or straight
        away without ``graceful``), the group gets SIGTERM, then SIGKILL
        ``STOP_GRACE_SECONDS`` later: at most twice that in all.
        """
        await self.app.stop(STOP_GRACE_SECONDS, close_first=graceful)


RUNTIMES = {
    "local": "experimental_local_runtime_session_api = true\nexperimental_target_runtime = false\n",
    "local-direct": "experimental_local_runtime_session_api = false\nexperimental_target_runtime = false\n",
    "target": "experimental_target_runtime = true\n",
}


_PROC_IO = {
    "rchar": "rchar",
    "wchar": "bytes_written",
    "syscr": "syscr",
    "syscw": "syscw",
}


def parse_proc_io(text: str) -> dict[str, int]:
    """Bytes the process read and wrote through syscalls, from ``/proc/<pid>/io``."""
    counts: dict[str, int] = {}
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if key in _PROC_IO:
            with suppress(ValueError):
                counts[_PROC_IO[key]] = int(value)
    return counts


def outside_file_counts(
    outside: dict[str, int], *, sent_to_driver: int, probe_writes: int
) -> dict[str, int]:
    """``outside`` without the bytes the process sent the driver and the model
    (RPC answers, counters snapshots, model requests): those are not its own
    work, and the probe's snapshots grow with the number of counters.
    """
    counts = dict(outside)
    if "bytes_written" in counts:
        left = counts["bytes_written"] - sent_to_driver
        counts["bytes_written"] = max(0, left)
        if left < 0:
            counts["unaccounted_bytes"] = -left
    if "syscw" in counts:
        counts["syscw"] = max(0, counts["syscw"] - probe_writes)
    return counts


_PS_TREE_COLUMNS = 3


def parse_ps_tree(text: str, root_pid: int) -> tuple[int | None, int | None]:
    """``(rss_kib, live_children)`` for ``root_pid`` from ``ps -A -o pid=,ppid=,rss=``."""
    rss_by_pid: dict[int, int] = {}
    children: dict[int, list[int]] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < _PS_TREE_COLUMNS:
            continue
        with suppress(ValueError):
            pid, ppid, rss = int(parts[0]), int(parts[1]), int(parts[2])
            rss_by_pid[pid] = rss
            children.setdefault(ppid, []).append(pid)
    if root_pid not in rss_by_pid:
        return None, None
    descendants = 0
    stack = list(children.get(root_pid, ()))
    seen = {root_pid}
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        descendants += 1
        stack.extend(children.get(pid, ()))
    return rss_by_pid[root_pid], descendants


def outside_counts(pid: int) -> dict[str, int]:
    """What the OS counted for the process: I/O (Linux), open FDs, RSS, and live children."""
    counts: dict[str, int] = {}
    with suppress(OSError):
        counts.update(parse_proc_io(Path(f"/proc/{pid}/io").read_text()))
    with suppress(OSError):
        counts["open_fds"] = len(os.listdir(f"/proc/{pid}/fd"))
    with suppress(OSError, ValueError, subprocess.SubprocessError):
        ps_out = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,rss="],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        rss_kib, live_children = parse_ps_tree(ps_out, pid)
        if rss_kib is not None:
            counts["rss_kib"] = rss_kib
        if live_children is not None:
            counts["live_children"] = live_children
    return counts


@dataclass
class Workload:
    root: Path
    python: str
    pythonpath: str | None
    runtime: str = "local"
    model: FakeModel = field(default_factory=FakeModel)
    phases: dict[str, dict[str, Any]] = field(default_factory=dict)
    requests: Counter[str] = field(default_factory=Counter)
    unsupported: Counter[str] = field(default_factory=Counter)
    errors: Counter[str] = field(default_factory=Counter)
    last_failure: dict[str, str] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def project(self) -> Path:
        return self.root / "project"

    def prepare(self) -> None:
        self.home.mkdir()
        (self.home / "config.toml").write_text(
            RUNTIMES[self.runtime] + CONFIG.format(port=self.model.port)
        )
        self.project.mkdir()
        (self.project / "README.md").write_text(
            "# Budget project\n\nA small repository.\n" * 20
        )
        (self.project / "src").mkdir()
        for index in range(10):
            (self.project / "src" / f"module_{index}.py").write_text(
                f"VALUE = {index}\n"
            )
        git = [
            "git",
            "-c",
            "user.name=budget",
            "-c",
            "user.email=budget@example.com",
            "-c",
            "commit.gpgsign=false",
        ]
        subprocess.run([*git, "init", "-q", "-b", "main"], cwd=self.project, check=True)
        subprocess.run([*git, "add", "."], cwd=self.project, check=True)
        subprocess.run(
            [*git, "commit", "-q", "-m", "initial"], cwd=self.project, check=True
        )

    def server_env(self, control: Path) -> dict[str, str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if "API_KEY" not in key
            and not key.startswith(("VIBE_", "MISTRAL_"))
            and key not in {"LOG_LEVEL", "PYTHONPATH"}
        }
        env.update({
            "VIBE_HOME": str(self.home),
            "BUDGET_FAKE_API_KEY": "fake",
            "VIBE_TEST_DISABLE_KEYRING": "1",
            "LOG_LEVEL": "WARNING",
            "PYTHONUNBUFFERED": "1",
            # __pycache__ writes would land in outside:bytes_written.
            "PYTHONDONTWRITEBYTECODE": "1",
            "SHELL": "/bin/bash",
            "VIBE_PERF_COUNTERS_DIR": str(control),
            "VIBE_PERF_ROOTS": f"home={self.home},project={self.project}",
        })
        env["PYTHONPATH"] = self.pythonpath or str(VIBE_ROOT)
        return env

    async def launch(self, label: str) -> ProbedServer:
        control = self.root / f"control-{label}"
        control.mkdir()
        app = AppServer(
            tag=label,
            command=[self.python, "-c", BOOT.format(perf=str(PERF_DIR)), "--multiplex"],
            env=self.server_env(control),
            cwd=self.root,
            stderr_path=self.root / f"server-{label}.stderr",
            client_info=CLIENT_INFO,
            account=ACCOUNT,
            capabilities=SESSION_CAPABILITIES,
        )
        server = ProbedServer(app, control, self.model, self.model.received_bytes)
        try:
            await app.start()
            try:
                await app.initialize(
                    CATALOGUE_CHANNEL,
                    resume_left_turns=True,
                    timeout=INITIALIZE_TIMEOUT_SECONDS,
                )
            except RpcError as error:
                raise WorkloadStopped(f"{label} server: {error}") from error
            for method, params in (
                ("config/subscribe", {}),
                ("projects/list", {}),
                (
                    "session/list",
                    {"owesReply": True, "includeArchived": True, "limit": 20},
                ),
            ):
                await self.rpc(server, CATALOGUE_CHANNEL, method, params)
        except BaseException:
            await server.stop(graceful=False)
            raise
        return server

    async def rpc(
        self, server: ProbedServer, channel: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        self.requests[method] += 1
        try:
            return await server.app.request(
                channel, method, params, timeout=RPC_TIMEOUT_SECONDS
            )
        except NoAnswer:
            raise
        except RpcError as error:
            refused = is_unsupported(error)
            key = method if refused else f"{method}:{error.error.get('code')}"
            (self.unsupported if refused else self.errors)[key] += 1
            self.last_failure[method] = (
                f"refused: {error.error.get('message')}"
                if refused
                else f"failed with {error.error.get('code')}: {error.error.get('message')}"
            )
            print(f"budget workload: {error}", file=sys.stderr)
            return {}

    def record(
        self,
        name: str,
        before: dict[str, Any] | None,
        after: dict[str, Any],
        **extra: Any,
    ) -> None:
        self.phases[name] = {
            "before": before,
            "after": after,
            "requests": dict(self.requests),
            "unsupported": dict(self.unsupported),
            "errors": dict(self.errors),
            **extra,
        }
        self.requests = Counter()
        self.unsupported = Counter()
        self.errors = Counter()
        self.last_failure = {}

    def _check_sources(self, sources: dict[str, str]) -> None:
        """Measure the tree this script belongs to unless told otherwise."""
        self.sources = sources
        if self.pythonpath is None:
            check_vibe_source(sources)

    async def turn(
        self, server: ProbedServer, channel: str, session_id: str, marker: str
    ) -> None:
        done = server.completed.setdefault(session_id, asyncio.Event())
        done.clear()
        started = await self.rpc(
            server,
            channel,
            "turn/start",
            {
                "sessionId": session_id,
                "message": [{"type": "text", "text": f"{marker} please carry on"}],
            },
        )
        if started:
            await wait_until(
                done,
                f"turn on {session_id} to complete",
                timeout=RPC_TIMEOUT_SECONDS,
                why=lambda: server.callback_failure,
            )

    async def view(self, server: ProbedServer, session_id: str) -> None:
        """What Desktop's catalogue channel asks while a session is on screen."""
        history = {
            "sessionId": session_id,
            "history": {"limit": 500, "direction": "backward"},
        }
        await self.rpc(server, CATALOGUE_CHANNEL, "session/read", history)
        await self.rpc(
            server,
            CATALOGUE_CHANNEL,
            "session/list",
            {
                "sessionIds": [session_id],
                "limit": 1,
                "includeArchived": True,
                "include": ["pullRequests"],
            },
        )
        await self.rpc(
            server, CATALOGUE_CHANNEL, "config/read", {"sessionId": session_id}
        )
        await self.rpc(
            server, CATALOGUE_CHANNEL, "artifacts/list", {"sessionId": session_id}
        )
        await self.rpc(
            server, CATALOGUE_CHANNEL, "session/markAsSeen", {"sessionId": session_id}
        )
        await self.rpc(server, CATALOGUE_CHANNEL, "session/read", history)

    async def run(self) -> dict[str, Any]:
        await self.model.start()
        self.prepare()
        stopped = None
        try:
            await self._both_servers()
        except (WorkloadStopped, NoAnswer) as reason:
            # NoAnswer: the server stopped answering (a timeout or a lost
            # connection), so nothing after it can be measured.
            stopped = str(reason)
            print(f"budget workload: stopped early: {reason}", file=sys.stderr)
        finally:
            await self.model.stop()
        return {
            "runtime": self.runtime,
            "stopped": stopped,
            "sources": self.sources,
            "phases": self.phases,
            "model_requests": self.model.requests,
        }

    async def _both_servers(self) -> None:
        first = await self.launch("first")
        try:
            sessions = await self._first_server(first)
        finally:
            await first.stop(graceful=False)
        second = await self.launch("second")
        try:
            await self._second_server(second, sessions)
        finally:
            await second.stop(graceful=True)

    async def _first_server(self, server: ProbedServer) -> list[tuple[str, str]]:
        await self.rpc(server, CATALOGUE_CHANNEL, "session/list", SIDEBAR_LISTING)
        start = await server.settled(expect=LEFT_TURNS_CLAIM)
        self._check_sources(start.get("sources", {}))
        self.record("start", None, start)

        sessions: list[tuple[str, str]] = []
        for role in ROLES:
            channel = await server.channel()
            started = await self.rpc(
                server,
                channel,
                "session/start",
                {
                    "agentConfig": {
                        "cwd": str(self.project),
                        "workspaceRoots": [str(self.project)],
                        "trustWorkspace": True,
                    },
                    "historyLimit": 500,
                },
            )
            session_id = session_id_of(started, self.last_failure.get("session/start"))
            sessions.append((role, session_id))
            for turn in range(1, TURNS_PER_SESSION + 1):
                await self.turn(server, channel, session_id, f"BUDGET:{role}:{turn}")
        # The target runtime caches a saved Session's catalog entry only once
        # its record has settled: before that, every listing and view reads
        # the subagents' summaries again, as many times as land in the window.
        # What runs meanwhile is the turns' work. Desktop lists Sessions right
        # after a turn, inside that window, so its users pay those reads; no
        # phase counts them.
        if self.runtime == "target":
            await asyncio.sleep(SAVED_RECORD_SETTLE_SECONDS)
        turns = await server.settled()
        self.record("turns", start, turns)

        for _ in range(SIDEBAR_LISTINGS):
            await self.rpc(server, CATALOGUE_CHANNEL, "session/list", SIDEBAR_LISTING)
            await self.rpc(server, CATALOGUE_CHANNEL, "projects/list", {})
        listings = await server.settled()
        self.record("listings", turns, listings)

        for _ in range(VIEWS_PER_SESSION):
            for _, session_id in sessions:
                await self.view(server, session_id)
        views = await server.settled()
        self.record("views", listings, views)

        for _ in range(IN_FLIGHT_POLLS):
            await self.rpc(server, CATALOGUE_CHANNEL, "session/turnsInFlight/read", {})
            await self.rpc(server, CATALOGUE_CHANNEL, "session/leftTurns/read", {})
            await asyncio.sleep(IDLE_SECONDS / IN_FLIGHT_POLLS)
        idle = await server.snapshot()
        self.record("idle", views, idle)

        channel = await server.channel()
        stalled = await self.rpc(
            server,
            channel,
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(self.project),
                    "workspaceRoots": [str(self.project)],
                    "trustWorkspace": True,
                }
            },
        )
        session_id = session_id_of(stalled, self.last_failure.get("session/start"))
        sessions.append(("stall", session_id))
        server.completed.setdefault(session_id, asyncio.Event())
        if await self.rpc(
            server,
            channel,
            "turn/start",
            {
                "sessionId": session_id,
                "message": [{"type": "text", "text": "BUDGET:stall:1 run and wait"}],
            },
        ):
            await wait_until(
                self.model.stalled,
                "the stalled turn to reach the model",
                timeout=RPC_TIMEOUT_SECONDS,
                why=lambda: server.callback_failure,
            )
        return sessions

    async def _second_server(
        self, server: ProbedServer, sessions: list[tuple[str, str]]
    ) -> None:
        _, stalled_id = sessions[-1]
        done = server.completed.setdefault(stalled_id, asyncio.Event())
        channel = await server.channel()
        resumed = await self.rpc(
            server,
            channel,
            "session/resume",
            {
                "agentConfig": {"cwd": str(self.project)},
                "historyLimit": 500,
                "sessionId": stalled_id,
            },
        )
        if resumed and _status(resumed) != "idle":
            await wait_until(
                done,
                f"resumed turn on {stalled_id} to complete",
                timeout=RPC_TIMEOUT_SECONDS,
                why=lambda: server.callback_failure,
            )
        # After the left turn is carried on here, so the server's own listing of
        # left turns finds none to race this resume for.
        await self.rpc(server, CATALOGUE_CHANNEL, "session/list", SIDEBAR_LISTING)
        relaunch = await server.settled(expect=LEFT_TURNS_CLAIM)
        self.record("relaunch", None, relaunch)

        for _ in range(VIEWS_PER_SESSION):
            for _, session_id in sessions[:-1]:
                await self.view(server, session_id)
        cold_views = await server.settled()
        self.record("cold-views", relaunch, cold_views)

        before = await server.snapshot(tracemalloc=True)
        for role, session_id in sessions[:-1]:
            await self.rpc(
                server,
                CATALOGUE_CHANNEL,
                "session/read",
                {
                    "sessionId": session_id,
                    "history": {"limit": 500, "direction": "backward"},
                },
            )
            channel = await server.channel()
            await self.rpc(
                server,
                channel,
                "session/resume",
                {
                    "agentConfig": {"cwd": str(self.project)},
                    "historyLimit": 500,
                    "sessionId": session_id,
                },
            )
            if role == "reader":
                await self.turn(server, channel, session_id, "BUDGET:reader:9")
        resume = await server.settled()
        self.record("resume", before, resume, held_sessions=len(sessions) - 1)


def session_id_of(started: dict[str, Any], failure: str | None) -> str:
    """The started session's id; ``failure`` says how ``session/start`` failed
    when there is none.
    """
    if not started:
        raise WorkloadStopped(f"session/start {failure or 'answered nothing'}")
    return started["state"]["session"]["id"]


def check_vibe_source(sources: dict[str, str]) -> None:
    vibe = sources.get("vibe")
    if vibe is None or not Path(vibe).is_relative_to(VIBE_ROOT):
        raise RuntimeError(f"The app server imported vibe from {vibe}, not {VIBE_ROOT}")


def _status(state: dict[str, Any]) -> str | None:
    status = ((state.get("state") or {}).get("session") or {}).get("status")
    return status.get("type") if isinstance(status, dict) else status


def run_workload(
    *,
    python: str = sys.executable,
    pythonpath: str | None = None,
    keep: Path | None = None,
    runtime: str = "local",
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="vibe-budget-") as directory:
        root = Path(os.path.realpath(fresh_folder(keep) if keep else directory))
        root.mkdir(parents=True, exist_ok=True)
        workload = Workload(root, python, pythonpath, runtime)
        try:
            report = asyncio.run(workload.run())
        except BaseException:
            _print_server_logs(root)
            raise
        if report["stopped"]:
            # A server that crashed or stopped answering says why in its logs,
            # and ``root`` goes away with this function.
            _print_server_logs(root)
        return report


def _print_server_logs(root: Path) -> None:
    for log in sorted(root.glob("server-*.stderr")):
        tail = log.read_text(errors="replace")[-4000:]
        if tail.strip():
            print(f"--- {log.name} ---\n{tail}", file=sys.stderr)
    vibe_log = root / "home" / "logs" / "vibe.log"
    if vibe_log.exists():
        lines = vibe_log.read_text(errors="replace").splitlines()
        errors = [line for line in lines if " ERROR " in line or "Traceback" in line]
        print(
            f"--- {vibe_log} ---", *(errors or lines)[-40:], sep="\n", file=sys.stderr
        )
