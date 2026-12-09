"""Generate a synthetic Vibe store by driving a real app server through its public protocol.

    python -m scripts.perf.store_gen --out DIR [--seed S] [--idle N] [--loops N] [--big-mb N]
        [--python "INTERPRETER COMMAND"] [--env KEY=VALUE ...]

``DIR/home`` becomes a ``VIBE_HOME`` (``home.write_config``) and ``DIR/project`` the synthetic
project (``project.make_project``) every session works in. The fake model (``fake_model``, sped up)
plays the sessions' turns:

- ``idle`` sessions: 1 to 5 ``reader`` or ``shell_quick`` turns each, so their sizes vary;
- ``loop`` sessions: one or two ``shell_quick`` turns, then a scheduled loop (``loops/create``,
  every ``loop_interval``), created last so none fires during generation;
- one ``big`` session: ``bulk`` turns, each writing a distinct ``workload.BULK_BYTES`` file under
  ``DIR/project/data/`` (ignored by git), until its directory, journal left out, reaches
  ``big_mb``, or exactly ``big_turns`` turns when that is set (the same turns always give the same
  size at rest, the same bytes grown to ``big_mb`` do not). The content travels in the tool calls'
  arguments, so it lands in the session's history (``chunks/``), as in a long-lived real
  session. A large tool *output* would not: it is capped (about 512 KB for ``bash``), kept
  beside the history in ``tool-results/`` and only an excerpt reaches the history. The ``journal/`` holds the latest turn's records and shrinks once
  the server stops, so it is not counted while growing.

A loop's next run is stored as an absolute time (``loops/create`` sets it to now + interval). For a
loop due a few minutes after the store is reopened, call ``make_loops_due`` on the (cloned) home
right before launching the server on it.

Session ids come from the server, so they differ between runs. The project, each session's role
and turn count and the big session's files follow the seed; the model's text is seeded by the turn
markers, which hold the session ids, so it differs between runs (lengths and timings too).

The manifest, returned and written to ``<home>/perf-store.json``:

    {"format": "vibe-perf-store/1", "seed": 1, "spec": {...}, "project": "/abs/project",
     "idle": [id, ...], "loops": [id, ...], "loop_ids": {id: loop id}, "big": id or null,
     "sizes": {id: bytes}, "turns": {id: turns}, "generated_s": 61.2, "big_s": 40.3,
     "warnings": [server warning messages, deduplicated]}

``sizes`` are the apparent sizes of the sessions' directories under
``<home>/logs/session/unified/`` once the server has stopped.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping
from dataclasses import asdict, dataclass
import json
import math
import os
from pathlib import Path
import random
import sys
import time
from typing import Any
import uuid

from scripts.perf import fake_model, home as perf_home
from scripts.perf.client import AppServer
from scripts.perf.launch import Launcher, Variant, repo_root, resolve_sha
from scripts.perf.project import make_project
from scripts.perf.workload import user_message

BIG_BYTES_PER_TURN = 280 * 1024
MANIFEST = "perf-store.json"
FORMAT = "vibe-perf-store/1"
IDLE_ROLES = ("reader", "shell_quick", "reader", "shell_quick", "reader")
LOOP_PROMPT = (
    "Status check\nCheck the git status and the latest commits of the project."
)
TURN_TIMEOUT_S = 600.0
PARALLEL_SESSIONS = 4


@dataclass(frozen=True)
class StoreSpec:
    seed: int = 1
    idle: int = 26
    loops: int = 4
    big_mb: float = 90.0
    big_turns: int | None = None
    loop_interval: str = "10m"
    project_files: int = 200
    model_speed: float = 20.0


def sessions_root(home: Path) -> Path:
    return home / "logs" / "session" / "unified"


def dir_bytes(path: Path, *, skip: str | None = None) -> int:
    """Apparent size of the files under ``path``, leaving out its ``skip`` subdirectory."""
    total = 0
    for root, dirs, files in os.walk(path):
        if skip is not None and Path(root) == path and skip in dirs:
            dirs.remove(skip)
        for name in files:
            try:
                total += (Path(root) / name).lstat().st_size
            except FileNotFoundError:
                continue
    return total


def _status(result: Mapping[str, Any]) -> str | None:
    status = ((result.get("state") or {}).get("session") or {}).get("status")
    return status.get("type") if isinstance(status, dict) else status


class _Driver:
    def __init__(self, server: AppServer, project: Path) -> None:
        self.server = server
        self.project = project
        self.done: dict[str, asyncio.Event] = {}
        self.warnings: list[Mapping[str, Any]] = []
        server.on_notification.append(self._on_notification)

    def _on_notification(
        self, _channel: str, method: str, params: dict[str, Any]
    ) -> None:
        if method == "turn/completed":
            event = self.done.get(str(params.get("sessionId")))
            if event is not None:
                event.set()
        elif method == "warning":
            self.warnings.append(params)

    async def start_session(self) -> tuple[str, str]:
        channel = self.server.new_channel()
        await self.server.initialize(channel)
        result = await self.server.request(
            channel,
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(self.project),
                    "workspaceRoots": [str(self.project)],
                    "trustWorkspace": True,
                }
            },
            kind="session/start",
        )
        session_id = str(result["state"]["session"]["id"])
        self.done[session_id] = asyncio.Event()
        return channel, session_id

    async def turn(self, channel: str, session_id: str, role: str, turn: int) -> None:
        event = self.done[session_id]
        event.clear()
        key = str(uuid.uuid4())
        await self.server.request(
            channel,
            "turn/start",
            {
                "sessionId": session_id,
                "idempotencyKey": key,
                "clientUserMessageId": key,
                "message": [
                    {"type": "text", "text": user_message(role, session_id[:8], turn)}
                ],
            },
            kind="turn/start",
        )
        deadline = time.monotonic() + TURN_TIMEOUT_S
        while time.monotonic() < deadline:
            try:
                await asyncio.wait_for(event.wait(), 30)
                return
            except TimeoutError:
                result = await self.server.request(
                    "1",
                    "session/read",
                    {
                        "sessionId": session_id,
                        "history": {"limit": 1, "direction": "backward"},
                    },
                    kind="session/read",
                )
                if _status(result) == "idle":
                    return
        raise TimeoutError(f"turn {turn} of {session_id} did not end")


class _Builder:
    def __init__(
        self, home: Path, project: Path, spec: StoreSpec, server: AppServer
    ) -> None:
        self.home = home
        self.project = project
        self.spec = spec
        self.server = server
        self.driver = _Driver(server, project)
        self.gate = asyncio.Semaphore(PARALLEL_SESSIONS)
        self.manifest: dict[str, Any] = {
            "format": FORMAT,
            "seed": spec.seed,
            "spec": asdict(spec),
            "project": str(project),
            "idle": [],
            "loops": [],
            "loop_ids": {},
            "big": None,
            "sizes": {},
            "turns": {},
        }

    async def play(self, role: str, turns: int) -> tuple[str, str]:
        async with self.gate:
            channel, session_id = await self.driver.start_session()
            for turn in range(1, turns + 1):
                await self.driver.turn(channel, session_id, role, turn)
            self.manifest["turns"][session_id] = turns
            return channel, session_id

    async def grow_big(self) -> None:
        t_big = time.time()
        channel, session_id = await self.driver.start_session()
        self.manifest["big"] = session_id
        if self.spec.big_turns is not None:
            for turn in range(1, self.spec.big_turns + 1):
                await self.driver.turn(channel, session_id, "bulk", turn)
            self.manifest["big_sized_by"] = "turns"
            self.manifest["turns"][session_id] = self.spec.big_turns
            self.manifest["big_s"] = round(time.time() - t_big, 1)
            return
        target = int(self.spec.big_mb * 1024 * 1024)
        session_dir = sessions_root(self.home) / session_id
        # About 280 KB a turn at rest on the local runtime; a store whose layout the generator does
        # not know (another runtime, a moved directory) is sized by this estimate instead of on disk.
        estimate = max(1, math.ceil(target / BIG_BYTES_PER_TURN))
        turn = 0
        while turn < 2 * estimate:
            if session_dir.is_dir():
                if dir_bytes(session_dir, skip="journal") >= target:
                    break
            elif turn >= estimate:
                break
            turn += 1
            await self.driver.turn(channel, session_id, "bulk", turn)
        if not session_dir.is_dir():
            self.manifest["big_sized_by"] = "turns"
        elif dir_bytes(session_dir, skip="journal") < target:
            self.manifest["big_sized_by"] = "cap"
        else:
            self.manifest["big_sized_by"] = "disk"
        if session_dir.is_dir():
            self.manifest["big_bytes"] = dir_bytes(session_dir, skip="journal")
        self.manifest["turns"][session_id] = turn
        self.manifest["big_s"] = round(time.time() - t_big, 1)

    async def run(self) -> None:
        rng = random.Random(f"store|{self.spec.seed}")
        idle_turns = [
            (IDLE_ROLES[i % len(IDLE_ROLES)], rng.randint(1, 5))
            for i in range(self.spec.idle)
        ]
        loop_turns = [rng.randint(1, 2) for _ in range(self.spec.loops)]
        await self.server.initialize("1")
        big = (
            asyncio.create_task(self.grow_big())
            if self.spec.big_mb > 0 or self.spec.big_turns
            else None
        )
        try:
            idle = await asyncio.gather(*(self.play(r, n) for r, n in idle_turns))
            loops = await asyncio.gather(
                *(self.play("shell_quick", n) for n in loop_turns)
            )
            if big is not None:
                await big
        finally:
            if big is not None and not big.done():
                big.cancel()
        self.manifest["idle"] = [session_id for _, session_id in idle]
        self.manifest["loops"] = [session_id for _, session_id in loops]
        for channel, session_id in loops:
            result = await self.server.request(
                channel,
                "loops/create",
                {
                    "sessionId": session_id,
                    "interval": self.spec.loop_interval,
                    "prompt": LOOP_PROMPT,
                },
                kind="loops/create",
            )
            self.manifest["loop_ids"][session_id] = result["loop"]["id"]


async def generate(
    home: Path,
    project: Path,
    launcher: Launcher,
    spec: StoreSpec,
    *,
    port: int,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build the store in ``home`` (replaced) for sessions in ``project`` (created or reset).

    ``port`` is the fake model's (0 picks a free one); ``env`` is added to the server's environment.
    """
    t_start = time.time()
    home = home.resolve()
    project = project.resolve()
    make_project(project, spec.seed, files=spec.project_files)
    perf_home.remove_tree(home)
    home.mkdir(parents=True)
    model = await fake_model.serve(
        "127.0.0.1",
        port,
        home / "perf-store-model.jsonl",
        spec.seed,
        speed=spec.model_speed,
    )
    perf_home.write_config(home, fake_model.bound_port(model))
    server = AppServer(
        "store",
        launcher.command(),
        launcher.env(home, extra=env),
        home.parent,
        home / "perf-store-server.stderr",
    )
    builder = _Builder(home, project, spec, server)
    await server.start()
    try:
        await builder.run()
    finally:
        await server.stop(30)
        model.close()
        await model.wait_closed()
    manifest = builder.manifest
    for session_id in [*manifest["idle"], *manifest["loops"], manifest["big"]]:
        if session_id is not None:
            manifest["sizes"][session_id] = dir_bytes(sessions_root(home) / session_id)
    manifest["generated_s"] = round(time.time() - t_start, 1)
    warnings = {
        str((w.get("warning") or {}).get("message")) for w in builder.driver.warnings
    }
    if warnings:
        manifest["warnings"] = sorted(warnings)
    (home / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def make_loops_due(
    home: Path,
    seed: int,
    *,
    within_s: tuple[float, float] = (60.0, 240.0),
    now: float | None = None,
) -> dict[str, float]:
    """Make the manifest's loops due ``within_s`` seconds from ``now`` (seeded); returns the times.

    Rewrites each loop session's ``scheduled-loops.json`` (the local runtime's loop store); call it
    while no server runs on ``home``.
    """
    if not (home / MANIFEST).exists():
        return {}
    manifest = json.loads((home / MANIFEST).read_text())
    rng = random.Random(f"loops-due|{seed}")
    base = time.time() if now is None else now
    due: dict[str, float] = {}
    for session_id in manifest["loops"]:
        path = sessions_root(home) / session_id / "scheduled-loops.json"
        if not path.exists():
            continue
        stored = json.loads(path.read_text())
        for loop in stored.get("loops", []):
            loop["next_fire_at"] = base + rng.uniform(*within_s)
            due[session_id] = loop["next_fire_at"]
        path.write_text(json.dumps(stored, indent=2) + "\n")
    if manifest["loops"] and not due:
        print(
            f"warning: none of the store's {len(manifest['loops'])} loop sessions has a loop file; "
            "no scheduled loop will fire in this run",
            file=sys.stderr,
        )
    return due


def _launcher(python: str | None) -> Launcher:
    tree = repo_root(Path(__file__).resolve().parent)
    sha = resolve_sha(tree, "HEAD")
    if python is None:
        return Launcher(Variant("HEAD"), tree, sha)
    return Launcher(Variant("HEAD"), tree, sha, python=python)


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=StoreSpec.seed)
    parser.add_argument("--idle", type=int, default=StoreSpec.idle)
    parser.add_argument("--loops", type=int, default=StoreSpec.loops)
    parser.add_argument("--big-mb", type=float, default=StoreSpec.big_mb)
    parser.add_argument("--loop-interval", default=StoreSpec.loop_interval)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument(
        "--python",
        default=None,
        help="interpreter command for the server, e.g. 'uv run --project {vibe} python'",
    )
    parser.add_argument(
        "--env", action="append", default=[], metavar="KEY=VALUE", help="server env"
    )
    args = parser.parse_args()
    spec = StoreSpec(
        seed=args.seed,
        idle=args.idle,
        loops=args.loops,
        big_mb=args.big_mb,
        loop_interval=args.loop_interval,
    )
    env = dict(item.split("=", 1) for item in args.env)
    out = args.out.resolve()
    manifest = asyncio.run(
        generate(
            out / "home",
            out / "project",
            _launcher(args.python),
            spec,
            port=args.port,
            env=env,
        )
    )
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
