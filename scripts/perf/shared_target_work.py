"""The work pass of ``target_memory``: what the app server does in each phase, counted.

Memory and CPU are noisy on a shared runner; the work that produces them is not. A second app
server per shape, with ``work_probe`` and ``counters`` installed, goes through the same phases
and the pass reports, per phase, counts that are exact for a given build: the bytes and
number of times the saved session is read and rewritten, the ``fsync`` calls, the Core and
the Session restores, the JSON serialized and parsed in Python. A phase that starts doing more
of it (a second restore, a record rewritten twice) moves a count at once, whatever the load of
the machine. The probes slow the server down, so this pass never feeds the memory or CPU rows.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any

from scripts.perf import fake_model, home as home_mod, shared, store_gen, work_probe
from scripts.perf.client import CATALOGUE_CHANNEL, AppServer
from scripts.perf.launch import Launcher

MIB = 1 << 20
SNAPSHOT_TIMEOUT_S = 30.0
QUIET_GAP_S = 0.2
QUIET_TRIES = 6
SAVED_SESSION = re.compile(
    r"home:logs/session/unified/\{id\}/target/session(\.record)?\.json"
)
METRICS = (
    "store_read_mib",
    "store_written_mib",
    "store_writes",
    "fsyncs",
    "json_dump_kib",
    "core_restores",
    "worker_restores",
)
# Reported for diagnosis; budgets protect saved bytes and serialized volume, not call counts.
INFO_METRICS = ("store_reads", "spawns", "json_dumps", "json_loads")
# What an attach of a saved session cannot avoid (it reads the record and restores the Core and
# the Session): a probe that counts none of it is blind. Writes and fsyncs are what the memory
# PRs remove from an attach, so they are not required.
ATTACH_MUST_COUNT = ("store_read_mib", "core_restores", "worker_restores")


class WorkProbeMissing(RuntimeError):
    pass


class WorkNotQuiet(RuntimeError):
    pass


class TextStreamAcks:
    def __init__(self, timeout_s: float = 10.0) -> None:
        self.timeout_s = timeout_s
        self.error: TimeoutError | None = None
        self._match: Callable[[str, str, dict[str, Any]], None] | None = None
        self._entry: tuple[str, str, str, str] | None = None

    def notify(self, channel: str, method: str, params: dict[str, Any]) -> None:
        if self._match is not None:
            self._match(channel, method, params)

    @asynccontextmanager
    async def expect(
        self, kind: str, text: str, append: bool
    ) -> AsyncGenerator[None, None]:
        reason = kind == "reasoning_content"
        method = "history/entryUpdated" if append else "history/entryAdded"
        done = asyncio.Event()

        def match(channel: str, name: str, params: dict[str, Any]) -> None:
            if name != method or done.is_set():
                return
            scope = (channel, params["sessionId"], params["turnId"])
            if append:
                if (*scope, params["entryId"]) != self._entry:
                    return
                path = "/text" if reason else "/content/0/text"
                if not any(
                    op["op"] == "append"
                    and op["path"] == path
                    and op.get("value") == text
                    for op in params["patch"]
                ):
                    return
            else:
                entry = params["entry"]
                if entry.get("generationStatus") != "in_progress":
                    return
                if reason:
                    if entry["type"] != "reasoning" or entry["text"] != text:
                        return
                elif (
                    entry["type"] != "message"
                    or entry["role"] != "assistant"
                    or entry["content"] != [{"type": "text", "text": text}]
                ):
                    return
                self._entry = (*scope, entry["id"])
            done.set()

        self._match = match
        try:
            yield
            await asyncio.wait_for(done.wait(), self.timeout_s)
        except TimeoutError as error:
            self.error = TimeoutError(f"work stream: no matching {method} for {kind}")
            raise self.error from error
        finally:
            self._match = None


def _sum(
    counts: dict[str, int], kind: str, pattern: re.Pattern[str] | None = None
) -> int:
    total = 0
    for key, value in counts.items():
        head, _, rest = key.partition(":")
        if head != kind:
            continue
        if pattern is None or pattern.fullmatch(rest):
            total += value
    return total


def _mib(size: int) -> float:
    """MiB of the saved session rounded up to a tenth: any byte at all makes a zero limit fail."""
    return math.ceil(size / MIB * 10) / 10


def work_of(counts: dict[str, int]) -> dict[str, float]:
    """The work metrics of one phase from the counter deltas of its app server."""

    def count(kind: str) -> int:
        return _sum(counts, kind, SAVED_SESSION)

    return {
        "store_read_mib": _mib(count("bytes_opened_read")),
        "store_reads": count("open_read"),
        "store_written_mib": _mib(count("bytes_replaced")),
        "store_writes": count("replace"),
        "fsyncs": _sum(counts, "fsync"),
        "spawns": _sum(counts, "spawn"),
        "json_dumps": counts.get("probe:json_dumps", 0),
        "json_dump_kib": round(counts.get("probe:json_dump_chars", 0) / 1024),
        "json_loads": counts.get("probe:json_loads", 0),
        "core_restores": counts.get("probe:core_restores", 0),
        "worker_restores": counts.get("probe:worker_restores", 0),
    }


def check_probes(counts: dict[str, int]) -> None:
    """Fail when a probe target is gone: its count would be 0 and every limit would pass."""
    missing = sorted(
        key.partition(":work_probe_missing:")[2]
        for key in counts
        if key.startswith("probe:work_probe_missing:")
    )
    if missing:
        raise WorkProbeMissing(
            f"the work probe found nothing to count for {', '.join(missing)}: "
            "a function it patches was renamed or moved (scripts/perf/work_probe.py)"
        )


def check_counted(attach: Mapping[str, float]) -> None:
    """Fail when the attach of a saved session counted nothing of what it must do.

    ``check_probes`` sees a patched name that is gone; this sees a probe that is in place and
    counts nothing (a restore moved to a module the probe does not patch, counters that stopped).
    """
    blind = [metric for metric in ATTACH_MUST_COUNT if not attach.get(metric)]
    if blind:
        raise WorkProbeMissing(
            f"the work pass counted no {', '.join(blind)} on the attach of a saved session: "
            "a probe is blind (scripts/perf/work_probe.py, counters.py)"
        )


def delta(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    keys = set(before) | set(after)
    changed = {key: after.get(key, 0) - before.get(key, 0) for key in keys}
    return {key: value for key, value in changed.items() if value}


def tracked(counts: dict[str, int]) -> dict[str, int]:
    """The counts a row is made of: quiet means these stop moving, whatever else the server does."""
    keep = ("probe:json_dump_chars", "probe:core_restores", "probe:worker_restores")
    return {
        key: value
        for key, value in counts.items()
        if key in keep
        or key.startswith("fsync:")
        or (
            key.partition(":")[0]
            in {"bytes_opened_read", "open_read", "bytes_replaced", "replace"}
            and SAVED_SESSION.fullmatch(key.partition(":")[2])
        )
    }


class _Snapshots:
    def __init__(self, control: Path, app: AppServer) -> None:
        self._control = control
        self._app = app
        self._n = 0

    async def counts(self) -> dict[str, int]:
        self._n += 1
        request = self._control / f"request-{self._n:04d}.json"
        answer = self._control / f"snapshot-{self._n:04d}.json"
        pending = request.with_suffix(".pending")
        pending.write_text("{}")
        os.replace(pending, request)
        deadline = time.monotonic() + SNAPSHOT_TIMEOUT_S
        while not answer.exists():
            if not self._app.alive:
                raise RuntimeError(
                    "app server exited before answering a counters snapshot"
                )
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"no answer to {request.name} in {SNAPSHOT_TIMEOUT_S} s"
                )
            await asyncio.sleep(0.02)
        snapshot = json.loads(answer.read_text())
        if "error" in snapshot:
            raise RuntimeError(f"counters error: {snapshot['error']}")
        return {key: int(value) for key, value in snapshot["counts"].items()}

    async def quiet_counts(self) -> dict[str, int]:
        """The counts once two snapshots in a row agree: work still running is not cut off."""
        previous = await self.counts()
        for _ in range(QUIET_TRIES):
            await asyncio.sleep(QUIET_GAP_S)
            current = await self.counts()
            if tracked(current) == tracked(previous):
                return current
            previous = current
        raise WorkNotQuiet(
            f"the server kept changing the counts of a row for {QUIET_TRIES} snapshots "
            f"{QUIET_GAP_S:g} s apart after a phase: the phase cannot be cut at a fixed point"
        )


async def measure(
    launcher: Launcher,
    spec: shared.TargetMemorySpec,
    store: Path,
    scratch: Path,
    *,
    drive: Callable[..., Awaitable[dict[str, Any]]],
    warm_up: Callable[..., Awaitable[None]],
    seed: int,
    settle_s: float,
    port: int,
) -> dict[str, dict[str, float]]:
    """The work metrics of each phase of one fresh, instrumented app server."""
    manifest = json.loads((store / "home" / store_gen.MANIFEST).read_text())
    session_id = str(manifest["big"])
    project = Path(manifest["project"])
    vibe_home = scratch / "vibe_home"
    home_mod.clone_tree(store / "home", vibe_home)
    control = scratch / "control"
    control.mkdir(parents=True)
    acks = TextStreamAcks()

    def text_ack_for(role: str | None, has_tools: bool) -> fake_model.TextAck | None:
        # Utility calls (e.g. compaction) can stream but never publish live text.
        return acks.expect if role == "bigout" and has_tools else None

    model = await fake_model.serve_on(
        "127.0.0.1",
        port,
        scratch / "model.jsonl",
        seed,
        speed=spec.model_speed,
        text_ack_for=text_ack_for,
    )
    try:
        home_mod.set_port(vibe_home, fake_model.bound_port(model))
        base = launcher.command()
        c_idx = base.index("-c")
        command = [
            *base[: c_idx + 1],
            shared._BOOT.format(perf=str(shared.PERF_DIR)),
            *base[c_idx + 2 :],
        ]
        env = launcher.env(
            vibe_home,
            extra={
                "HOME": str(scratch),
                work_probe.ENV: "1",
                "VIBE_PERF_COUNTERS_DIR": str(control),
                "VIBE_PERF_ROOTS": f"home={vibe_home},project={project}",
            },
        )
        app = AppServer(
            tag=launcher.variant.label,
            command=command,
            env=env,
            cwd=project,
            stderr_path=scratch / "server.stderr",
        )
        await app.start()
        app.on_notification.append(acks.notify)
        try:
            driver = shared._SharedDriver(app, None)
            snapshots = _Snapshots(control, app)
            await driver.init_channel(CATALOGUE_CHANNEL)
            await warm_up(driver, project)
            await asyncio.sleep(settle_s)
            check_probes(await snapshots.counts())

            async def run_phase(
                name: str, action: Callable[[], Awaitable[object]], wait: float
            ) -> dict[str, float]:
                before = await snapshots.quiet_counts()
                await action()
                await asyncio.sleep(wait)
                # The idle window stays what it is: one snapshot right after it.
                after = await (
                    snapshots.counts() if name == "idle" else snapshots.quiet_counts()
                )
                work = work_of(delta(before, after))
                if name == "attach":
                    check_counted(work)
                return work

            return await drive(driver, session_id, project, spec, run_phase)
        finally:
            await app.stop(close_first=True)
            if acks.error is not None:
                raise acks.error
    finally:
        model.close()
        await model.wait_closed()
