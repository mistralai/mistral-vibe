"""The realistic scenario: many scripted sessions on one or more app-server processes, like a busy
Vibe Desktop, then a restart, a quiet phase, and a few user-facing probes.

Phases (``phase`` field of every record):

- ``A`` busy: the catalogue process starts (``resumeLeftTurns``), the client's background traffic
  runs (``projects/list`` kept in flight, a sidebar ``session/list`` every 30 s,
  ``session/leftTurns/read`` every 3 s, ``session/turnsInFlight/read`` every few seconds), and
  ``sessions`` scripted actors start over the first minute, each looping: user turn, scripted tool
  rounds, answer, think time. Held sessions from the store are viewed, then attached by one send.
  Sessions are placed on ``processes`` processes of at most ``per_process`` sessions each, the
  way Vibe Desktop's pool places them (the catalogue process first, then the fullest with room).
- ``quit``: every process gets SIGTERM with turns still running (a client quitting mid-turn).
- ``B`` restart: one process relaunches on the same store with ``resumeLeftTurns``; the actors
  come back a little later and carry on. The big session is viewed (``session/read``) and then
  gets its first send after the restart (``session/resume`` + ``turn/start``).
- ``Q`` quiet: most actors stop; a few keep working slowly while the polling goes on.

Every phase also runs the user probes every ``probe_every`` s: ``projects/list``, ``session/list``
and a view (``session/read``) of an idle session, each timed alone.

Records land in ``<run dir>/<stream>.jsonl``: ``meta`` (phase boundaries, processes),
``requests`` (every request: method, kind, ms, error), ``actors`` (session opens and turns),
``user`` (probes), ``ps`` (process CPU and RSS every 2 s, children included), ``model.jsonl``
(the fake model's log). ``metrics.py`` reads them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import random
import signal
import subprocess
import time
import traceback
from typing import Any, TextIO
import uuid

from scripts.perf import fake_model, home as home_mod, workload
from scripts.perf.client import CATALOGUE_CHANNEL, AppServer, RequestLog, RpcError
from scripts.perf.launch import Launcher


@dataclass
class ScenarioSpec:
    seed: int = 1
    sessions: int = 30
    processes: int = 1
    per_process: int = 30
    busy_s: float = 420.0
    restart: bool = True
    after_s: float = 150.0
    quiet_s: float = 300.0
    quiet_active: int = 3
    held: int = 26
    probe_every: float = 3.0
    turns_in_flight_every: float = 5.0
    think_s: tuple[float, float] = (3.0, 10.0)
    big_first_send_after_s: float = 45.0
    mark_seen: bool = True
    probe_features: str = ""

    @property
    def placement(self) -> str:
        return f"{self.processes}x{self.per_process}"


@dataclass
class Actor:
    name: str
    role: str
    session_id: str | None = None
    quiet_active: bool = False
    turn: int = 0


def now() -> float:
    return time.time()


def within(rnd: random.Random, lo: float, hi: float, budget: float) -> float:
    """A delay in [lo, hi], shrunk so it fits in ``budget`` seconds (short runs such as the smoke)."""
    scale = min(1.0, budget / hi) if hi > 0 else 1.0
    return rnd.uniform(lo * scale, hi * scale)


def session_status(state: dict[str, Any]) -> str | None:
    session = (state.get("state") or {}).get("session") or {}
    status = session.get("status")
    return status.get("type") if isinstance(status, dict) else status


@dataclass
class Scenario:
    spec: ScenarioSpec
    launcher: Launcher
    run_dir: Path
    home: Path
    project: Path
    port: int
    store: dict[str, Any] = field(default_factory=dict)
    probe_path: Path | None = None
    phase: str = "setup"
    pool: list[AppServer] = field(default_factory=list)
    pool_sessions: dict[str, int] = field(default_factory=dict)
    server: AppServer | None = None
    _files: dict[str, TextIO] = field(default_factory=dict)
    _turn_done: dict[str, asyncio.Event] = field(default_factory=dict)
    _pool_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    # ---- records

    def log(self, stream: str, **record: Any) -> None:
        handle = self._files.get(stream)
        if handle is None:
            handle = self._files[stream] = (self.run_dir / f"{stream}.jsonl").open(
                "a", buffering=1
            )
        record.setdefault("t", round(now(), 4))
        record.setdefault("phase", self.phase)
        handle.write(json.dumps(record) + "\n")

    def _log_request(self, entry: RequestLog) -> None:
        self.log("requests", **asdict(entry))

    def _on_notification(
        self, server: AppServer
    ) -> Callable[[str, str, dict[str, Any]], None]:
        def handle(_channel: str, method: str, params: dict[str, Any]) -> None:
            session_id = params.get("sessionId")
            if method == "turn/completed" and session_id:
                event = self._turn_done.get(session_id)
                if event is not None:
                    event.set()
                self.log(
                    "turns", server=server.tag, event="completed", session=session_id
                )
            elif method == "turn/started" and session_id:
                self.log(
                    "turns", server=server.tag, event="started", session=session_id
                )

        return handle

    # ---- processes

    def _new_server(self, tag: str) -> AppServer:
        probe_dir = self.run_dir / f"probe-{tag}"
        extra = {"PERF_RUN_DIR": str(self.run_dir)}
        if self.spec.probe_features:
            extra["VIBE_PERF_PROBE_FEATURES"] = self.spec.probe_features
        env = self.launcher.env(
            self.home,
            probe_dir=probe_dir if self.probe_path else None,
            probe_path=self.probe_path,
            extra=extra,
        )
        server = AppServer(
            tag=tag,
            command=self.launcher.command(),
            env=env,
            cwd=self.run_dir,
            stderr_path=self.run_dir / f"server-{tag}.stderr",
            on_request=self._log_request,
        )
        server.on_notification.append(self._on_notification(server))
        return server

    async def _launch_catalogue(self, tag: str) -> AppServer:
        self.phase = tag
        server = self._new_server(tag)
        await server.start()
        self.log("meta", event="server_spawned", tag=tag, pid=server.pid)
        t0 = now()
        await server.initialize(CATALOGUE_CHANNEL, resume_left_turns=True)
        self.log(
            "meta",
            event="catalogue_ready",
            tag=tag,
            ms=round((now() - t0) * 1000),
            since_spawn_ms=round((now() - server.t_spawn) * 1000),
        )
        for method, params in (
            ("projects/list", {}),
            ("session/list", {"includeArchived": True, "limit": 20}),
        ):
            await self._try(
                server.request(
                    CATALOGUE_CHANNEL, method, params, kind=f"{method}(setup)"
                )
            )
        self.server = server
        return server

    async def _pick_process(self) -> AppServer:
        async with self._pool_lock:
            live = [s for s in self.pool if s.alive]
            held = self.pool_sessions
            room = sorted(
                (s for s in live if held.get(s.tag, 0) < self.spec.per_process),
                key=lambda s: (s is not self.pool[0], -held.get(s.tag, 0)),
            )
            if room:
                server = room[0]
            elif len(live) >= self.spec.processes:
                server = min(live, key=lambda s: held.get(s.tag, 0))
            else:
                server = self._new_server(f"A{len(self.pool)}")
                await server.start()
                self.log("meta", event="server_spawned", tag=server.tag, pid=server.pid)
                self.pool.append(server)
            held[server.tag] = held.get(server.tag, 0) + 1
            self.log(
                "meta", event="assigned", tag=server.tag, sessions=held[server.tag]
            )
            return server

    async def _try(self, awaitable: Awaitable[Any]) -> Any:
        try:
            return await awaitable
        except RpcError:
            return None

    # ---- background traffic

    def _background(self, server: AppServer) -> list[asyncio.Task[None]]:
        catalogue = CATALOGUE_CHANNEL

        async def every(
            period: float, method: str, params: dict[str, Any], kind: str
        ) -> None:
            while server.alive:
                await self._try(
                    server.request(catalogue, method, params, kind=kind, timeout=60)
                )
                await asyncio.sleep(period)

        jobs = [
            every(0.25, "projects/list", {}, "bg projects/list"),
            every(
                30,
                "session/list",
                {"includeArchived": True, "limit": 50},
                "bg session/list",
            ),
            every(3, "session/leftTurns/read", {}, "bg session/leftTurns/read"),
        ]
        if self.spec.turns_in_flight_every > 0:
            jobs.append(
                every(
                    self.spec.turns_in_flight_every,
                    "session/turnsInFlight/read",
                    {},
                    "bg session/turnsInFlight/read",
                )
            )
        jobs.append(self._user_probes(server))
        return [asyncio.create_task(job) for job in jobs]

    async def _user_probes(self, server: AppServer) -> None:
        idle = list(self.store.get("idle", []))
        i = 0
        while server.alive:
            t0 = now()
            for probe, method, params in (
                ("projects/list", "projects/list", {}),
                ("session/list", "session/list", {"limit": 50}),
            ):
                await self._probe(server, probe, method, params)
            if idle:
                await self._probe(
                    server,
                    "session view",
                    "session/read",
                    {
                        "sessionId": idle[i % len(idle)],
                        "history": {"limit": 500, "direction": "backward"},
                    },
                )
            i += 1
            await asyncio.sleep(max(0.0, self.spec.probe_every - (now() - t0)))

    async def _probe(
        self, server: AppServer, probe: str, method: str, params: dict[str, Any]
    ) -> None:
        t0 = now()
        try:
            await server.request(
                CATALOGUE_CHANNEL, method, params, kind=f"user {probe}", timeout=60
            )
            error = None
        except RpcError as exc:
            error = exc.code
        self.log(
            "user",
            server=server.tag,
            probe=probe,
            ms=None if error else round((now() - t0) * 1000, 1),
            error=error,
        )

    async def _ps_loop(self) -> None:
        while True:
            live = [
                s for s in (self.pool or [self.server]) if s is not None and s.alive
            ]
            if live:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(self._ps_sample, live)
            await asyncio.sleep(2)

    def _ps_sample(self, live: list[AppServer]) -> None:
        out = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,%cpu=,rss=,time="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
        rows: dict[int, tuple[float, int, str]] = {}
        children: dict[int, list[int]] = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < len(("pid", "ppid", "cpu", "rss", "time")):
                continue
            pid, ppid = int(parts[0]), int(parts[1])
            rows[pid] = (float(parts[2]), int(parts[3]), parts[4])
            children.setdefault(ppid, []).append(pid)
        for server in live:
            root = server.pid
            if root is None or root not in rows:
                continue
            descendants, stack = [], list(children.get(root, []))
            while stack:
                pid = stack.pop()
                descendants.append(pid)
                stack.extend(children.get(pid, []))
            cpu, rss, cputime = rows[root]
            self.log(
                "ps",
                server=server.tag,
                pid=root,
                cpu=cpu,
                rss_mb=rss // 1024,
                cputime=cputime,
                kids_cpu=round(sum(rows[p][0] for p in descendants if p in rows), 1),
                kids_n=len(descendants),
                sessions=self.pool_sessions.get(server.tag),
                load=round(os.getloadavg()[0], 2),
            )

    # ---- sessions

    async def _attach(
        self, server: AppServer, session_id: str, kind: str
    ) -> tuple[str, dict[str, Any]]:
        """A client's first action on a session it shows: a channel of its own that resumes it."""
        channel = server.new_channel()
        await server.initialize(channel)
        result = await server.request(
            channel,
            "session/resume",
            {
                "agentConfig": {"cwd": str(self.project)},
                "historyLimit": 500,
                "sessionId": session_id,
            },
            kind=kind,
        )
        return channel, result

    async def _send(
        self,
        server: AppServer,
        channel: str,
        session_id: str,
        text: str,
        kind: str = "turn/start",
    ) -> None:
        key = str(uuid.uuid4())
        await server.request(
            channel,
            "turn/start",
            {
                "sessionId": session_id,
                "idempotencyKey": key,
                "clientUserMessageId": key,
                "message": [{"type": "text", "text": text}],
            },
            kind=kind,
        )

    async def _wait_idle(
        self, server: AppServer, session_id: str, event: asyncio.Event, timeout: float
    ) -> bool:
        end = now() + timeout
        while now() < end and server.alive:
            try:
                await asyncio.wait_for(event.wait(), 30)
                return True
            except TimeoutError:
                state = await self._try(
                    (self.server or server).request(
                        CATALOGUE_CHANNEL,
                        "session/read",
                        {
                            "sessionId": session_id,
                            "history": {"limit": 1, "direction": "backward"},
                        },
                        kind="actor session/read(poll)",
                        timeout=60,
                    )
                )
                if state and session_status(state) == "idle":
                    return True
        return False

    async def _actor(self, actor: Actor, start_delay: float, deadline_a: float) -> None:
        try:
            await self._actor_body(actor, start_delay, deadline_a)
        except asyncio.CancelledError:
            raise
        except BaseException:
            self.log(
                "actors",
                name=actor.name,
                event="crashed",
                error=traceback.format_exc()[-1500:],
            )

    async def _actor_body(  # noqa: PLR0912, PLR0915
        self, actor: Actor, start_delay: float, deadline_a: float
    ) -> None:
        rnd = random.Random(f"{self.spec.seed}-{actor.name}")
        await asyncio.sleep(start_delay)
        for phase in ("A", "B"):
            if phase == "B" and not self.spec.restart:
                return
            while self.server is None or self.server.tag != phase:
                await asyncio.sleep(0.5)
            if phase == "B":
                await asyncio.sleep(within(rnd, 10, 40, self.spec.after_s / 3))
                server = self.server
            elif now() >= deadline_a or self.phase != "A":
                continue
            else:
                server = await self._pick_process()
            t0 = now()
            if actor.session_id is None:
                channel = server.new_channel()
                await server.initialize(channel)
                try:
                    started = await server.request(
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
                        kind=f"session/start({actor.role})",
                    )
                except RpcError as exc:
                    self.log(
                        "actors", name=actor.name, event="start_failed", error=exc.code
                    )
                    return
                actor.session_id = started["state"]["session"]["id"]
                status: str | None = "idle"
            else:
                try:
                    channel, resumed = await self._attach(
                        server, actor.session_id, f"session/resume({actor.role})"
                    )
                except RpcError as exc:
                    self.log(
                        "actors", name=actor.name, event="open_failed", error=exc.code
                    )
                    continue
                status = session_status(resumed)
            session_id = actor.session_id
            assert session_id is not None
            done = self._turn_done.setdefault(session_id, asyncio.Event())
            self.log(
                "actors",
                name=actor.name,
                session=session_id,
                role=actor.role,
                event="opened",
                ms=round((now() - t0) * 1000),
                status=status,
                server=server.tag,
            )
            if status not in {None, "idle"}:
                done.clear()
                t_wait = now()
                await self._wait_idle(server, session_id, done, 300)
                self.log(
                    "actors",
                    name=actor.name,
                    session=session_id,
                    event="left_turn_ended",
                    waited_ms=round((now() - t_wait) * 1000),
                )
            while server.alive and (phase == "B" or now() < deadline_a):
                actor.turn += 1
                done.clear()
                text = workload.user_message(actor.role, session_id[:8], actor.turn)
                t1 = now()
                try:
                    await self._send(server, channel, session_id, text)
                except RpcError as exc:
                    self.log(
                        "actors",
                        name=actor.name,
                        session=session_id,
                        event="turn_start_failed",
                        error=exc.code,
                        turn=actor.turn,
                    )
                    if not server.alive:
                        break
                    await asyncio.sleep(5)
                    continue
                self.log(
                    "actors",
                    name=actor.name,
                    session=session_id,
                    role=actor.role,
                    event="sent",
                    turn=actor.turn,
                    t_send=round(t1, 4),
                    server=server.tag,
                )
                completed = await self._wait_idle(server, session_id, done, 400)
                self.log(
                    "actors",
                    name=actor.name,
                    session=session_id,
                    role=actor.role,
                    event="turn",
                    turn=actor.turn,
                    wall_ms=round((now() - t1) * 1000),
                    completed=completed,
                    server=server.tag,
                )
                if self.spec.mark_seen:
                    await self._try(
                        server.request(
                            channel,
                            "session/markAsSeen",
                            {"sessionId": session_id},
                            kind="session/markAsSeen",
                            timeout=60,
                        )
                    )
                await asyncio.sleep(rnd.uniform(*self.spec.think_s))
                while self.phase == "Q" and not actor.quiet_active and server.alive:
                    await asyncio.sleep(5)
                if self.phase == "Q" and actor.quiet_active:
                    await asyncio.sleep(rnd.uniform(60, 180))

    async def _holder(self, session_id: str, delay_a: float, delay_b: float) -> None:
        """A session open in a client tab: viewed, then attached by one quick send, then left."""
        for phase, delay in (("A", delay_a), ("B", delay_b)):
            if phase == "B" and not self.spec.restart:
                return
            while self.server is None or self.server.tag != phase:
                await asyncio.sleep(0.5)
            server = self.server
            await asyncio.sleep(delay)
            await self._try(
                server.request(
                    CATALOGUE_CHANNEL,
                    "session/read",
                    {
                        "sessionId": session_id,
                        "history": {"limit": 500, "direction": "backward"},
                    },
                    kind="session/read(view hold)",
                )
            )
            await asyncio.sleep(
                within(
                    random.Random(f"{session_id}{phase}"),
                    20,
                    90,
                    (self.spec.busy_s if phase == "A" else self.spec.after_s) / 4,
                )
            )
            try:
                t0 = now()
                channel, _ = await self._attach(
                    server, session_id, "session/resume(hold)"
                )
                self.log(
                    "actors",
                    name=f"hold-{session_id[:8]}",
                    session=session_id,
                    role="hold",
                    event="opened",
                    ms=round((now() - t0) * 1000),
                    server=server.tag,
                )
                done = self._turn_done.setdefault(session_id, asyncio.Event())
                done.clear()
                await self._send(
                    server,
                    channel,
                    session_id,
                    workload.user_message("shell_quick", session_id[:8], 1),
                    kind="turn/start(hold)",
                )
                await self._wait_idle(server, session_id, done, 300)
            except RpcError as exc:
                self.log(
                    "actors",
                    name=f"hold-{session_id[:8]}",
                    event="open_failed",
                    error=exc.code,
                )
            while server.alive:
                await asyncio.sleep(2)

    async def _big_first_send(self, server: AppServer) -> None:
        """The big session after the restart: a view, then the first send that attaches it."""
        big = self.store.get("big")
        if not big:
            return
        await asyncio.sleep(
            min(self.spec.big_first_send_after_s, self.spec.after_s / 3)
        )
        t0 = now()
        try:
            await server.request(
                CATALOGUE_CHANNEL,
                "session/read",
                {"sessionId": big, "history": {"limit": 500, "direction": "backward"}},
                kind="big view",
            )
            t_view = now()
            channel, _ = await self._attach(server, big, "big attach")
            t_attach = now()
            done = self._turn_done.setdefault(big, asyncio.Event())
            done.clear()
            await self._send(
                server,
                channel,
                big,
                workload.user_message("shell_quick", big[:8], 1),
                kind="big turn/start",
            )
            t_sent = now()
            await self._wait_idle(server, big, done, 300)
            self.log(
                "big",
                event="first_send",
                view_ms=round((t_view - t0) * 1000),
                attach_ms=round((t_attach - t_view) * 1000),
                send_ms=round((t_sent - t_attach) * 1000),
                t_click=round(t_view, 4),
                marker=f"{big[:8]}:1",
            )
        except RpcError as exc:
            self.log("big", event="first_send_failed", error=exc.code)

    # ---- the run

    async def run(self) -> None:  # noqa: PLR0915
        spec = self.spec
        self.run_dir.mkdir(parents=True, exist_ok=True)
        home_mod.set_port(self.home, self.port)
        model = await fake_model.serve(
            "127.0.0.1", self.port, self.run_dir / "model.jsonl", spec.seed
        )
        self.log(
            "meta",
            event="start",
            spec=asdict(spec),
            variant=self.launcher.variant.label,
            sha=self.launcher.sha,
            load=os.getloadavg(),
        )
        ps_task = asyncio.create_task(self._ps_loop())
        tasks: list[asyncio.Task[None]] = []
        try:
            roles = workload.role_mix(spec.sessions, spec.seed)
            actors = [
                Actor(f"s{i:02d}-{role}", role, quiet_active=i < spec.quiet_active)
                for i, role in enumerate(roles)
            ]
            rnd = random.Random(spec.seed)
            server = await self._launch_catalogue("A")
            self.pool = [server]
            background = self._background(server)
            tasks += background
            deadline = now() + spec.busy_s
            tasks += [
                asyncio.create_task(
                    self._actor(a, within(rnd, 1, 60, spec.busy_s / 3), deadline - 5)
                )
                for a in actors
            ]
            tasks += [
                asyncio.create_task(
                    self._holder(
                        h,
                        within(rnd, 5, 90, spec.busy_s / 3),
                        within(rnd, 5, 120, spec.after_s / 3),
                    )
                )
                for h in list(self.store.get("idle", []))[: spec.held]
            ]
            await asyncio.sleep(max(0.0, deadline - now()))
            self.phase = "quit"
            self.log("meta", event="quit")
            for task in background if spec.restart else tasks:
                task.cancel()
            await asyncio.gather(*(s.stop() for s in self.pool))
            for s in self.pool:
                self.log("meta", event="server_stopped", tag=s.tag, pid=s.pid)
            if not spec.restart:
                return
            self.pool = []
            await asyncio.sleep(2)
            server_b = await self._launch_catalogue("B")
            self.pool = [server_b]
            tasks += self._background(server_b)
            tasks.append(asyncio.create_task(self._big_first_send(server_b)))
            await asyncio.sleep(spec.after_s)
            if spec.quiet_s > 0:
                self.phase = "Q"
                self.log("meta", event="quiet")
                await asyncio.sleep(spec.quiet_s)
            self.phase = "end"
            await server_b.stop(grace=10, close_first=True)
            self.log("meta", event="server_stopped", tag="B", pid=server_b.pid)
        finally:
            for task in tasks:
                task.cancel()
            ps_task.cancel()
            for s in {*self.pool, *([self.server] if self.server else [])}:
                if s.alive and s.pid is not None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(s.pid, signal.SIGKILL)
            model.close()
            await model.wait_closed()
            self.log("meta", event="end", load=os.getloadavg())
            kill_run_processes(self.run_dir)
            for handle in self._files.values():
                handle.close()


def _processes_with_env(marker: str) -> list[int]:
    if Path("/proc").is_dir():
        found = []
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                with contextlib.suppress(OSError):
                    if marker.encode() in (entry / "environ").read_bytes():
                        found.append(int(entry.name))
        return found
    out = subprocess.run(
        ["ps", "-A", "-E", "-o", "pid=,command="],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return [int(line.split(None, 1)[0]) for line in out.splitlines() if marker in line]


def kill_run_processes(run_dir: Path) -> list[int]:
    """Kill processes left by this run (tool commands, MCP servers): those whose environment names it."""
    killed = []
    for pid in _processes_with_env(f"PERF_RUN_DIR={run_dir}"):
        if pid != os.getpid():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
                killed.append(pid)
    return killed
