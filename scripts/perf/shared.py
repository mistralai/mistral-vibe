"""Shared-resources benchmark for ``vibe-app-server --multiplex``.

Drives ``empty``, ``history``, and ``stdio_mcp`` scenarios across local and target
runtimes in an isolated temporary ``VIBE_HOME`` and git repo (never touching ``~/.vibe``),
capturing OS footprint, tree RSS, live children, open FDs, threads, GC pause/objects,
CPU/wall per session, HTTP client creations, key object class multiplicities, and
optional ``--traced`` allocation retainers.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

from scripts.perf import home as home_mod
from scripts.perf.budget.fake_model import _chunk, _read_request, _send_json
from scripts.perf.client import CATALOGUE_CHANNEL, AppServer, JsonObject
from scripts.perf.launch import Launcher

PERF_DIR = Path(__file__).resolve().parent
FAKE_MCP_PATH = PERF_DIR / "fake_mcp.py"

SCENARIOS = ("empty", "history", "stdio_mcp")
DEFAULT_COUNTS = (1, 10, 20)
DEFAULT_MCP_COUNTS = (1, 10)
DEFAULT_TURNS = 200
DEFAULT_MCP_SERVERS = 3
SNAPSHOT_TIMEOUT_S = 60.0
RPC_TIMEOUT_S = 180.0
CLOSE_TIMEOUT_S = 30.0
SETTLE_DELAY_S = 0.2
POST_CLOSE_DELAY_S = 0.5

_BOOT = (
    "import sys; sys.path.insert(0, {perf!r}); "
    "import shared_probe; shared_probe.install_from_env(); "
    "from vibe.app_server.stdio import main; main()"
)


@dataclass(frozen=True)
class SharedSpec:
    scenarios: tuple[str, ...] = SCENARIOS
    counts: tuple[int, ...] = DEFAULT_COUNTS
    mcp_counts: tuple[int, ...] = DEFAULT_MCP_COUNTS
    turns: int = DEFAULT_TURNS
    mcp_servers: int = DEFAULT_MCP_SERVERS
    traced: bool = False

    def __post_init__(self) -> None:
        if self.turns <= 0:
            raise ValueError(f"turns must be positive, got {self.turns}")
        if self.mcp_servers <= 0:
            raise ValueError(f"mcp_servers must be positive, got {self.mcp_servers}")


def parse_counts(text: str) -> tuple[int, ...]:
    values = tuple(int(part.strip()) for part in text.split(",") if part.strip())
    if not values or any(v <= 0 for v in values):
        raise ValueError(f"counts must be positive integers, got {text!r}")
    return tuple(sorted(set(values)))


def parse_scenarios(text: str | None) -> tuple[str, ...]:
    if not text:
        return SCENARIOS
    chosen = tuple(part.strip() for part in text.split(",") if part.strip())
    unknown = [name for name in chosen if name not in SCENARIOS]
    if unknown:
        raise ValueError(f"unknown scenario(s) {unknown}; pick from {list(SCENARIOS)}")
    return tuple(dict.fromkeys(chosen))


_PS_COMM_COLUMNS = 4


def parse_ps_tree_with_comm(text: str, root_pid: int) -> dict[str, Any]:
    rows: list[tuple[int, int, int, str]] = []
    for line in text.splitlines():
        parts = line.strip().split(None, _PS_COMM_COLUMNS - 1)
        if len(parts) < _PS_COMM_COLUMNS:
            continue
        with suppress(ValueError):
            rows.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3]))
    pids = {root_pid}
    while True:
        kids = {pid for pid, ppid, _, _ in rows if ppid in pids}
        if kids <= pids:
            break
        pids |= kids
    root_rss_kib = 0
    desc_rss_kib = 0
    by_comm: Counter[str] = Counter()
    found_root = False
    for pid, _, rss, comm in rows:
        if pid not in pids:
            continue
        if pid == root_pid:
            root_rss_kib = rss
            found_root = True
        else:
            desc_rss_kib += rss
            by_comm[os.path.basename(comm)] += 1
    if not found_root:
        return {
            "root_rss_mib": None,
            "descendant_rss_mib": None,
            "tree_rss_mib": None,
            "live_children": None,
            "descendants_by_comm": {},
        }
    total_kib = root_rss_kib + desc_rss_kib
    return {
        "root_rss_mib": round(root_rss_kib / 1024, 2),
        "descendant_rss_mib": round(desc_rss_kib / 1024, 2),
        "tree_rss_mib": round(total_kib / 1024, 2),
        "live_children": max(0, len(pids) - 1),
        "descendants_by_comm": dict(sorted(by_comm.items())),
    }


def parse_lsof_fds(text: str) -> tuple[int, dict[str, int]]:
    fd_types: Counter[str] = Counter()
    total = 0
    cur_fd: str | None = None
    for line in text.splitlines():
        if line.startswith("f"):
            cur_fd = line[1:]
        elif line.startswith("t") and cur_fd is not None:
            if cur_fd.isdigit():
                fd_types[line[1:]] += 1
                total += 1
            cur_fd = None
    return total, dict(sorted(fd_types.items()))


def classify_linux_fd_target(target: str) -> str:
    if target.startswith("pipe:["):
        return "PIPE"
    if target.startswith("socket:["):
        return "SOCKET"
    if target.startswith("anon_inode:"):
        return "ANON"
    if target.startswith("/"):
        return "REG"
    return "OTHER"


def sample_open_fds(pid: int) -> tuple[int | None, dict[str, int]]:
    proc_fd = Path(f"/proc/{pid}/fd")
    if proc_fd.is_dir():
        fd_types: Counter[str] = Counter()
        total = 0
        with suppress(OSError):
            for entry in os.listdir(proc_fd):
                if not entry.isdigit():
                    continue
                total += 1
                try:
                    target = os.readlink(proc_fd / entry)
                except OSError:
                    fd_types["OTHER"] += 1
                else:
                    fd_types[classify_linux_fd_target(target)] += 1
            return total, dict(sorted(fd_types.items()))
    with suppress(OSError, subprocess.SubprocessError):
        out = subprocess.run(
            ["lsof", "-n", "-P", "-p", str(pid), "-F", "ft"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        ).stdout
        if out:
            return parse_lsof_fds(out)
    return None, {}


def sample_threads(pid: int) -> int | None:
    status = Path(f"/proc/{pid}/status")
    if status.is_file():
        with suppress(OSError, ValueError):
            for line in status.read_text().splitlines():
                if line.startswith("Threads:"):
                    return int(line.split(":", 1)[1].strip())
    with suppress(OSError, subprocess.SubprocessError):
        out = subprocess.run(
            ["ps", "-M", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout
        lines = out.splitlines()
        if len(lines) > 1:
            return len(lines) - 1
    return None


def sample_os_tree(pid: int) -> dict[str, Any]:
    with suppress(OSError, subprocess.SubprocessError):
        out = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,rss=,comm="],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout
        return parse_ps_tree_with_comm(out, pid)
    return {
        "root_rss_mib": None,
        "descendant_rss_mib": None,
        "tree_rss_mib": None,
        "live_children": None,
        "descendants_by_comm": {},
    }


def make_config(
    port: int, *, stdio_mcps: int = 0, mcp_python: str = sys.executable
) -> str:
    extra_lines: list[str] = []
    for index in range(1, stdio_mcps + 1):
        name = f"fake_mcp_{index}"
        extra_lines.extend([
            "",
            "[[mcp_servers]]",
            f'name = "{name}"',
            'transport = "stdio"',
            f"command = {json.dumps(mcp_python)}",
            f"args = [{json.dumps(str(FAKE_MCP_PATH))}, {json.dumps(name)}]",
        ])
    return home_mod.CONFIG.format(port=port) + "\n".join(extra_lines) + "\n"


def make_scratch_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "README.md").write_text("# Shared Resources Benchmark Repo\n")
    git = [
        "git",
        "-c",
        "user.name=bench",
        "-c",
        "user.email=bench@example.com",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.hooksPath=/dev/null",
    ]
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run([*git, "init", "-q", "-b", "main"], cwd=path, env=env, check=True)
    subprocess.run([*git, "add", "."], cwd=path, env=env, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=path, env=env, check=True)


class SharedFakeModel:
    def __init__(self, *, mcp_tool_calls: tuple[str, ...] = ()) -> None:
        self.mcp_tool_calls = mcp_tool_calls
        self.request_count = 0
        self.port = 0
        self._server: asyncio.Server | None = None

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self.port

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _write_mcp_response(self, writer: asyncio.StreamWriter) -> None:
        ts_calls = ", ".join(
            f"tools.mcp_{name}.{name}_echo({{text: 'ping'}})"
            for name in self.mcp_tool_calls
        )
        code = f"async function main() {{ return await Promise.all([{ts_calls}]); }}"
        call = {
            "index": 0,
            "id": f"call_{self.request_count}_0",
            "type": "function",
            "function": {
                "name": "run_typescript",
                "arguments": json.dumps({"code": code}),
            },
        }
        chunk = {
            "choices": [
                {
                    "delta": {"role": "assistant", "tool_calls": [call]},
                    "index": 0,
                    "finish_reason": None,
                }
            ]
        }
        done = {
            "choices": [{"delta": {}, "index": 0, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20},
        }
        _chunk(writer, f"data: {json.dumps(chunk)}\n\n".encode())
        _chunk(writer, f"data: {json.dumps(done)}\n\ndata: [DONE]\n\n".encode())
        _chunk(writer, b"")
        await writer.drain()

    async def _write_text_response(self, writer: asyncio.StreamWriter) -> None:
        reply = (
            f"Turn response #{self.request_count}. "
            + "Analyzing shared resource boundaries across multiplexed channels. " * 4
        )
        for idx in range(0, len(reply), 120):
            chunk = {
                "choices": [
                    {
                        "delta": {"content": reply[idx : idx + 120]},
                        "index": 0,
                        "finish_reason": None,
                    }
                ]
            }
            _chunk(writer, f"data: {json.dumps(chunk)}\n\n".encode())
        done = {
            "choices": [{"delta": {}, "index": 0, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 90},
        }
        _chunk(writer, f"data: {json.dumps(done)}\n\ndata: [DONE]\n\n".encode())
        _chunk(writer, b"")
        await writer.drain()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while request := await _read_request(reader):
                method, path, body_raw, _ = request
                if not (
                    method == "POST" and path.rstrip("/").endswith("chat/completions")
                ):
                    _send_json(writer, {"object": "list", "data": []})
                    await writer.drain()
                    continue

                body = json.loads(body_raw.decode("utf-8", errors="replace") or "{}")
                self.request_count += 1
                if not body.get("stream"):
                    reply = f"Turn response #{self.request_count}."
                    _send_json(
                        writer,
                        {
                            "id": f"chatcmpl-shared-{self.request_count}",
                            "object": "chat.completion",
                            "created": 0,
                            "model": "perf-model",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": reply},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 120, "completion_tokens": 20},
                        },
                    )
                    await writer.drain()
                    continue

                messages = body.get("messages") or []
                last_msg = messages[-1] if messages else {}
                want_mcp = (
                    bool(self.mcp_tool_calls)
                    and last_msg.get("role") == "user"
                    and "CALL_MCPS" in json.dumps(last_msg)
                )
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                )
                if want_mcp:
                    await self._write_mcp_response(writer)
                else:
                    await self._write_text_response(writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception as error:
            print(f"shared fake model error: {error}", file=sys.stderr)
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()


class _SharedDriver:
    def __init__(self, app: AppServer, control_dir: Path | None) -> None:
        self.app = app
        self.control_dir = control_dir
        self._step = 0
        self._turn_done: dict[tuple[str, str], asyncio.Event] = {}
        self._turn_errors: dict[tuple[str, str], JsonObject] = {}
        self.app.on_notification.append(self._on_notification)

    def _on_notification(self, channel: str, method: str, params: JsonObject) -> None:
        if method != "turn/completed":
            return
        turn = params.get("turn") or {}
        turn_id = turn.get("id")
        if not turn_id:
            return
        key = (channel, str(turn_id))
        if turn.get("status") == "failed":
            self._turn_errors[key] = turn
        self._turn_done.setdefault(key, asyncio.Event()).set()

    async def init_channel(self, channel: str) -> None:
        await self.app.initialize(channel, timeout=RPC_TIMEOUT_S)

    async def _wait_or_exit(
        self, event: asyncio.Event, *, timeout: float, what: str
    ) -> None:
        process = self.app.process
        if process is None:
            await asyncio.wait_for(event.wait(), timeout=timeout)
            return
        event_task = asyncio.create_task(event.wait())
        exit_task = asyncio.create_task(process.wait())
        finished, pending = await asyncio.wait(
            {event_task, exit_task},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if not finished:
            raise TimeoutError(f"{what} timed out after {timeout}s")
        if exit_task in finished and not event.is_set():
            raise RuntimeError(
                f"app server exited (rc={process.returncode}) while waiting for {what}"
            )

    async def close_channel(self, channel: str) -> None:
        closed = self.app._closed.get(channel)
        await self.app.close_channel(channel)
        if closed is not None:
            await self._wait_or_exit(
                closed, timeout=CLOSE_TIMEOUT_S, what=f"channel {channel} close"
            )

    async def run_turn(self, channel: str, session_id: str, text: str) -> None:
        res = await self.app.request(
            channel,
            "turn/start",
            {"sessionId": session_id, "message": [{"type": "text", "text": text}]},
            timeout=RPC_TIMEOUT_S,
        )
        turn_id = str(res["turn"]["id"])
        key = (channel, turn_id)
        done = self._turn_done.setdefault(key, asyncio.Event())
        await self._wait_or_exit(
            done, timeout=RPC_TIMEOUT_S, what=f"turn {turn_id} on ch={channel}"
        )
        if key in self._turn_errors:
            raise RuntimeError(f"turn failed on ch={channel}: {self._turn_errors[key]}")

    async def snapshot(self) -> dict[str, Any]:
        assert self.control_dir is not None
        pid = self.app.pid
        assert pid is not None
        self._step += 1
        req = self.control_dir / f"request-{pid}-{self._step:04d}.json"
        ans = req.with_name(req.name.replace("request-", "snapshot-"))
        part = req.with_suffix(".pending")
        part.write_text("{}")
        os.replace(part, req)
        deadline = time.monotonic() + SNAPSHOT_TIMEOUT_S
        while not ans.exists():
            if not self.app.alive:
                raise RuntimeError("app server exited before answering snapshot")
            if time.monotonic() > deadline:
                raise TimeoutError(f"timed out waiting for {ans.name}")
            await asyncio.sleep(0.02)
        probe = json.loads(ans.read_text())
        if "error" in probe:
            raise RuntimeError(f"shared probe error: {probe['error']}")
        os_tree = sample_os_tree(pid)
        fd_total, fd_types = sample_open_fds(pid)
        if fd_total is not None:
            probe["open_fds"] = fd_total
        probe["open_fd_types"] = fd_types
        if probe.get("threads") is None:
            probe["threads"] = sample_threads(pid)
        probe["os_tree"] = os_tree
        return probe


async def _spawn_driver(
    launcher: Launcher,
    vibe_home: Path,
    workdir: Path,
    stderr_path: Path,
    *,
    control_dir: Path | None,
    traced: bool,
) -> _SharedDriver:
    base_cmd = launcher.command()
    if control_dir is not None:
        # Replace `-c SERVER_MAIN` with `_BOOT` so shared_probe installs before main().
        c_idx = base_cmd.index("-c")
        cmd = [
            *base_cmd[: c_idx + 1],
            _BOOT.format(perf=str(PERF_DIR)),
            *base_cmd[c_idx + 2 :],
        ]
    else:
        cmd = base_cmd

    extra: dict[str, str] = {"HOME": str(vibe_home.parent)}
    if control_dir is not None:
        extra["VIBE_SHARED_PROBE_DIR"] = str(control_dir)
        extra["VIBE_SHARED_PROBE_TRACED"] = "1" if traced else "0"
    env = launcher.env(vibe_home, extra=extra)
    app = AppServer(
        tag=launcher.variant.label,
        command=cmd,
        env=env,
        cwd=workdir,
        stderr_path=stderr_path,
    )
    await app.start()
    return _SharedDriver(app, control_dir)


def _compute_steps(
    counts: tuple[int, ...],
    snapshots: dict[str, dict[str, Any]],
    step_walls: dict[str, float],
) -> dict[str, dict[str, Any]]:
    steps: dict[str, dict[str, Any]] = {}
    prev_key = "0_sessions"
    prev_n = 0
    for count in counts:
        key = f"{count}_sessions"
        delta_n = count - prev_n
        wall_s = round(step_walls.get(key, 0.0), 3)
        cpu_delta_s = max(
            0.0,
            float(snapshots[key]["cpu_total_s"])
            - float(snapshots[prev_key]["cpu_total_s"]),
        )
        steps[key] = {
            "delta_sessions": delta_n,
            "wall_s": wall_s,
            "wall_ms_per_session": round((wall_s * 1000) / delta_n, 1),
            "cpu_delta_s": round(cpu_delta_s, 4),
            "cpu_ms_per_session": round((cpu_delta_s * 1000) / delta_n, 1),
        }
        prev_key = key
        prev_n = count
    return steps


def _steady_delta(
    peak: dict[str, Any],
    prev: dict[str, Any],
    field: str,
    delta_n: int,
    *,
    scale: float = 1.0,
    digits: int = 2,
) -> float | None:
    if peak.get(field) is None or prev.get(field) is None:
        return None
    return round((float(peak[field]) - float(prev[field])) * scale / delta_n, digits)


def finalize_scenario(
    *,
    name: str,
    counts: tuple[int, ...],
    snapshots: dict[str, dict[str, Any]],
    step_walls: dict[str, float],
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    steps = _compute_steps(counts, snapshots, step_walls)
    peak_n = counts[-1]
    peak_key = f"{peak_n}_sessions"
    peak = snapshots[peak_key]
    post = snapshots["after_close"]
    steady_prev_n = counts[-2] if len(counts) > 1 else 0
    steady_prev = snapshots[
        f"{steady_prev_n}_sessions" if steady_prev_n else "0_sessions"
    ]
    steady_delta_n = peak_n - steady_prev_n
    peak_tree = peak["os_tree"]
    post_tree = post["os_tree"]
    summary: dict[str, Any] = {
        "peak_sessions": peak_n,
        "peak_phys_footprint_mib": peak.get("phys_footprint_mib"),
        "steady_phys_footprint_mib_per_session": _steady_delta(
            peak, steady_prev, "phys_footprint_mib", steady_delta_n
        ),
        "post_close_phys_footprint_mib": post.get("phys_footprint_mib"),
        "peak_resident_mib": peak.get("resident_mib"),
        "peak_root_rss_mib": peak_tree.get("root_rss_mib"),
        "peak_descendant_rss_mib": peak_tree.get("descendant_rss_mib"),
        "peak_tree_rss_mib": peak_tree.get("tree_rss_mib"),
        "peak_live_children": peak_tree.get("live_children"),
        "post_close_live_children": post_tree.get("live_children"),
        "peak_open_fds": peak.get("open_fds"),
        "post_close_open_fds": post.get("open_fds"),
        "peak_threads": peak.get("threads"),
        "post_close_threads": post.get("threads"),
        "peak_gc_objects": peak.get("gc_objects"),
        "post_close_gc_objects": post.get("gc_objects"),
        "peak_gc_collect_ms": peak.get("gc_collect_ms"),
        "steady_cpu_ms_per_session": steps[peak_key]["cpu_ms_per_session"],
        "steady_wall_ms_per_session": steps[peak_key]["wall_ms_per_session"],
        "total_http_clients": sum(peak.get("http_client_creations", {}).values()),
        "peak_traced_mib": peak.get("traced_mib"),
        "steady_traced_kib_per_session": _steady_delta(
            peak, steady_prev, "traced_mib", steady_delta_n, scale=1024.0, digits=1
        ),
    }
    return {
        "name": name,
        "status": "ok",
        "counts": list(counts),
        "snapshots": snapshots,
        "steps": steps,
        "summary": summary,
        **(extra or {}),
    }


async def run_scenario_empty(
    launcher: Launcher, workdir: Path, spec: SharedSpec, *, scratch_root: Path
) -> dict[str, Any]:
    vibe_home = scratch_root / "vibe_home"
    control = scratch_root / "control"
    vibe_home.mkdir(parents=True)
    control.mkdir(parents=True)

    model = SharedFakeModel()
    driver: _SharedDriver | None = None
    snapshots: dict[str, dict[str, Any]] = {}
    step_walls: dict[str, float] = {}
    try:
        port = await model.start()
        (vibe_home / "config.toml").write_text(make_config(port))
        driver = await _spawn_driver(
            launcher,
            vibe_home,
            workdir,
            scratch_root / "server.stderr",
            control_dir=control,
            traced=spec.traced,
        )
        await driver.init_channel(CATALOGUE_CHANNEL)
        await asyncio.sleep(SETTLE_DELAY_S)
        snapshots["0_sessions"] = await driver.snapshot()

        open_channels: list[str] = []
        for target_n in spec.counts:
            t0 = time.monotonic()
            while len(open_channels) < target_n:
                idx = len(open_channels) + 1
                ch = driver.app.new_channel()
                await driver.init_channel(ch)
                res = await driver.app.request(
                    ch,
                    "session/start",
                    {"agentConfig": {"cwd": str(workdir), "autoApprove": True}},
                    timeout=RPC_TIMEOUT_S,
                )
                sid = str(res["state"]["session"]["id"])
                await driver.run_turn(ch, sid, f"Hello session {idx}")
                open_channels.append(ch)
            step_walls[f"{target_n}_sessions"] = time.monotonic() - t0
            await asyncio.sleep(SETTLE_DELAY_S)
            snapshots[f"{target_n}_sessions"] = await driver.snapshot()

        t_close = time.monotonic()
        for ch in open_channels:
            await driver.close_channel(ch)
        await asyncio.sleep(POST_CLOSE_DELAY_S)
        snapshots["after_close"] = await driver.snapshot()
        return finalize_scenario(
            name="empty",
            counts=spec.counts,
            snapshots=snapshots,
            step_walls=step_walls,
            extra={
                "close_wall_s": round(time.monotonic() - t_close, 3),
                "model_requests": model.request_count,
            },
        )
    finally:
        if driver is not None:
            await driver.app.stop(close_first=True)
        await model.close()


async def _populate_history_sessions(
    launcher: Launcher,
    vibe_home: Path,
    workdir: Path,
    stderr_path: Path,
    *,
    count: int,
    turns: int,
) -> tuple[list[str], float]:
    gen_t0 = time.monotonic()
    gen_driver = await _spawn_driver(
        launcher, vibe_home, workdir, stderr_path, control_dir=None, traced=False
    )
    session_ids: list[str] = []
    try:

        async def _populate(idx: int) -> str:
            ch = gen_driver.app.new_channel()
            await gen_driver.init_channel(ch)
            res = await gen_driver.app.request(
                ch,
                "session/start",
                {"agentConfig": {"cwd": str(workdir), "autoApprove": True}},
                timeout=RPC_TIMEOUT_S,
            )
            sid = str(res["state"]["session"]["id"])
            for turn in range(1, turns + 1):
                await gen_driver.run_turn(
                    ch,
                    sid,
                    f"Session {idx} turn {turn}: summarize shared resource pooling.",
                )
            await gen_driver.close_channel(ch)
            return sid

        for batch_start in range(1, count + 1, 5):
            batch = await asyncio.gather(*[
                _populate(idx)
                for idx in range(batch_start, min(batch_start + 5, count + 1))
            ])
            session_ids.extend(batch)
    finally:
        await gen_driver.app.stop(close_first=True)
    return session_ids, round(time.monotonic() - gen_t0, 2)


async def run_scenario_history(
    launcher: Launcher, workdir: Path, spec: SharedSpec, *, scratch_root: Path
) -> dict[str, Any]:
    vibe_home = scratch_root / "vibe_home"
    control = scratch_root / "control"
    vibe_home.mkdir(parents=True)
    control.mkdir(parents=True)

    model = SharedFakeModel()
    driver: _SharedDriver | None = None
    snapshots: dict[str, dict[str, Any]] = {}
    step_walls: dict[str, float] = {}
    history_limit = max(500, spec.turns * 2 + 50)
    try:
        port = await model.start()
        (vibe_home / "config.toml").write_text(make_config(port))
        session_ids, gen_wall_s = await _populate_history_sessions(
            launcher,
            vibe_home,
            workdir,
            scratch_root / "gen.stderr",
            count=spec.counts[-1],
            turns=spec.turns,
        )
        driver = await _spawn_driver(
            launcher,
            vibe_home,
            workdir,
            scratch_root / "server.stderr",
            control_dir=control,
            traced=spec.traced,
        )
        await driver.init_channel(CATALOGUE_CHANNEL)
        await asyncio.sleep(SETTLE_DELAY_S)
        snapshots["0_sessions"] = await driver.snapshot()

        open_channels: list[str] = []
        for target_n in spec.counts:
            t0 = time.monotonic()
            while len(open_channels) < target_n:
                idx = len(open_channels)
                ch = driver.app.new_channel()
                await driver.init_channel(ch)
                await driver.app.request(
                    ch,
                    "session/resume",
                    {"sessionId": session_ids[idx], "historyLimit": history_limit},
                    timeout=RPC_TIMEOUT_S,
                )
                open_channels.append(ch)
            step_walls[f"{target_n}_sessions"] = time.monotonic() - t0
            await asyncio.sleep(SETTLE_DELAY_S)
            snapshots[f"{target_n}_sessions"] = await driver.snapshot()

        t_close = time.monotonic()
        for ch in open_channels:
            await driver.close_channel(ch)
        await asyncio.sleep(POST_CLOSE_DELAY_S)
        snapshots["after_close"] = await driver.snapshot()
        return finalize_scenario(
            name="history",
            counts=spec.counts,
            snapshots=snapshots,
            step_walls=step_walls,
            extra={
                "turns": spec.turns,
                "gen_wall_s": gen_wall_s,
                "close_wall_s": round(time.monotonic() - t_close, 3),
            },
        )
    finally:
        if driver is not None:
            await driver.app.stop(close_first=True)
        await model.close()


async def run_scenario_stdio_mcp(
    launcher: Launcher, workdir: Path, spec: SharedSpec, *, scratch_root: Path
) -> dict[str, Any]:
    vibe_home = scratch_root / "vibe_home"
    control = scratch_root / "control"
    vibe_home.mkdir(parents=True)
    control.mkdir(parents=True)

    mcp_names = tuple(f"fake_mcp_{i}" for i in range(1, spec.mcp_servers + 1))
    model = SharedFakeModel(mcp_tool_calls=mcp_names)
    driver: _SharedDriver | None = None
    snapshots: dict[str, dict[str, Any]] = {}
    step_walls: dict[str, float] = {}
    try:
        port = await model.start()
        (vibe_home / "config.toml").write_text(
            make_config(port, stdio_mcps=spec.mcp_servers, mcp_python=sys.executable)
        )
        driver = await _spawn_driver(
            launcher,
            vibe_home,
            workdir,
            scratch_root / "server.stderr",
            control_dir=control,
            traced=spec.traced,
        )
        await driver.init_channel(CATALOGUE_CHANNEL)
        await asyncio.sleep(SETTLE_DELAY_S)
        snapshots["0_sessions"] = await driver.snapshot()

        open_channels: list[str] = []
        for target_n in spec.mcp_counts:
            t0 = time.monotonic()
            while len(open_channels) < target_n:
                idx = len(open_channels) + 1
                ch = driver.app.new_channel()
                await driver.init_channel(ch)
                res = await driver.app.request(
                    ch,
                    "session/start",
                    {"agentConfig": {"cwd": str(workdir), "autoApprove": True}},
                    timeout=RPC_TIMEOUT_S,
                )
                sid = str(res["state"]["session"]["id"])
                await driver.run_turn(ch, sid, f"CALL_MCPS session {idx}")
                open_channels.append(ch)
            step_walls[f"{target_n}_sessions"] = time.monotonic() - t0
            await asyncio.sleep(SETTLE_DELAY_S)
            snapshots[f"{target_n}_sessions"] = await driver.snapshot()

        t_close = time.monotonic()
        for ch in open_channels:
            await driver.close_channel(ch)
        await asyncio.sleep(POST_CLOSE_DELAY_S)
        snapshots["after_close"] = await driver.snapshot()
        return finalize_scenario(
            name="stdio_mcp",
            counts=spec.mcp_counts,
            snapshots=snapshots,
            step_walls=step_walls,
            extra={
                "mcp_servers": spec.mcp_servers,
                "close_wall_s": round(time.monotonic() - t_close, 3),
                "model_requests": model.request_count,
            },
        )
    finally:
        if driver is not None:
            await driver.app.stop(close_first=True)
        await model.close()


def _dump_scratch_logs(scratch: Path) -> None:
    for log in sorted(scratch.rglob("*.stderr")):
        tail = log.read_text(errors="replace")[-4000:]
        if tail.strip():
            print(f"--- {log.relative_to(scratch)} ---\n{tail}", file=sys.stderr)
    for vibe_log in sorted(scratch.rglob("vibe.log")):
        lines = vibe_log.read_text(errors="replace").splitlines()
        errors = [line for line in lines if " ERROR " in line or "Traceback" in line]
        selected = (errors or lines)[-40:]
        if selected:
            print(
                f"--- {vibe_log.relative_to(scratch)} ---",
                *selected,
                sep="\n",
                file=sys.stderr,
            )


async def run_variant(launcher: Launcher, spec: SharedSpec) -> dict[str, Any]:
    scratch = Path(tempfile.mkdtemp(prefix="vibe-shared-bench-"))
    try:
        workdir = scratch / "repo"
        make_scratch_repo(workdir)
        scenarios: dict[str, dict[str, Any]] = {}
        for name in spec.scenarios:
            if name == "stdio_mcp" and launcher.variant.runtime == "target":
                scenarios[name] = {
                    "name": name,
                    "status": "skipped",
                    "skip_reason": "target runtime does not support stdio MCP servers in Vibe yet",
                }
                continue
            sc_root = scratch / f"run_{name}"
            if name == "empty":
                scenarios[name] = await run_scenario_empty(
                    launcher, workdir, spec, scratch_root=sc_root
                )
            elif name == "history":
                scenarios[name] = await run_scenario_history(
                    launcher, workdir, spec, scratch_root=sc_root
                )
            elif name == "stdio_mcp":
                scenarios[name] = await run_scenario_stdio_mcp(
                    launcher, workdir, spec, scratch_root=sc_root
                )
        return {
            "variant": launcher.variant.label,
            "runtime": launcher.variant.runtime,
            "sha": launcher.sha,
            "traced": spec.traced,
            "scenarios": scenarios,
        }
    except BaseException:
        _dump_scratch_logs(scratch)
        raise
    finally:
        home_mod.remove_tree(scratch)


def _fmt_num(val: float | int | None, suffix: str = "", digits: int = 1) -> str:
    if val is None:
        return "–"
    if isinstance(val, int) and not isinstance(val, bool):
        text = str(val)
    elif digits == 0:
        text = f"{val:.0f}"
    else:
        text = f"{val:.{digits}f}".rstrip("0").rstrip(".")
    return f"{text} {suffix}".strip() if suffix else text


def _fmt_http(creations: dict[str, int]) -> str:
    total = sum(creations.values())
    if not total:
        return "0"
    parts = ", ".join(f"{k}={v}" for k, v in sorted(creations.items()))
    return f"{total} ({parts})"


def _render_scenario_section(
    name: str, sc: dict[str, Any], *, traced: bool
) -> list[str]:
    lines = [f"### Scenario: `{name}`", ""]
    if sc.get("status") == "skipped":
        return [*lines, f"_Skipped: {sc.get('skip_reason', 'unsupported')}_", ""]

    headers = [
        "Snapshot",
        "Footprint (MiB)",
        "Tree RSS (root+desc MiB)",
        "GC Objs (ms)",
        "Children",
        "Threads",
        "FDs",
        "CPU/sess (ms)",
        "Wall/sess (ms)",
        "HTTP Clients",
    ]
    if traced:
        headers.insert(3, "Traced (MiB)")
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("|" + "---|" * len(headers))

    snapshots = sc["snapshots"]
    steps = sc.get("steps", {})
    for key in ["0_sessions", *(f"{n}_sessions" for n in sc["counts"]), "after_close"]:
        snap = snapshots[key]
        tree = snap["os_tree"]
        step = steps.get(key)
        tree_cell = (
            f"{_fmt_num(tree.get('tree_rss_mib'))} "
            f"({_fmt_num(tree.get('root_rss_mib'))}+{_fmt_num(tree.get('descendant_rss_mib'))})"
        )
        gc_cell = (
            f"{snap.get('gc_objects', 0):,} ({_fmt_num(snap.get('gc_collect_ms'))})"
        )
        row = [
            f"`{key}`",
            _fmt_num(snap.get("phys_footprint_mib")),
            tree_cell,
            gc_cell,
            _fmt_num(tree.get("live_children"), digits=0),
            _fmt_num(snap.get("threads"), digits=0),
            _fmt_num(snap.get("open_fds"), digits=0),
            _fmt_num(step["cpu_ms_per_session"]) if step else "–",
            _fmt_num(step["wall_ms_per_session"]) if step else "–",
            _fmt_http(snap.get("http_client_creations", {})),
        ]
        if traced:
            row.insert(3, _fmt_num(snap.get("traced_mib")))
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")

    peak_key = f"{sc['counts'][-1]}_sessions"
    peak = snapshots[peak_key]
    if class_counts := peak.get("class_counts"):
        lines.extend([
            f"Object multiplicity at `{peak_key}`:",
            "",
            "| Class | Count |",
            "|---|---:|",
            *(f"| `{cls}` | {cnt} |" for cls, cnt in sorted(class_counts.items())),
            "",
        ])
    if traced and (top_diff := peak.get("top_traced_diff_prev")):
        lines.extend([
            f"Top traced retainers into `{peak_key}`:",
            "",
            "| Location | Size Diff (KiB) | Count Diff |",
            "|---|---:|---:|",
            *(
                f"| `{item['loc']}` | {item['size_diff_kib']:+.1f} | {item['count_diff']:+d} |"
                for item in top_diff[:20]
            ),
            "",
        ])
    return lines


def render_run_markdown(report_data: dict[str, Any]) -> str:
    lines = [
        f"## Shared Resources: `{report_data['variant']}` (`{report_data.get('sha', '')[:12]}`)",
        "",
    ]
    traced = bool(report_data.get("traced"))
    for name, sc in report_data.get("scenarios", {}).items():
        lines.extend(_render_scenario_section(name, sc, traced=traced))
    return "\n".join(lines).rstrip() + "\n"


_COMPARE_ROWS: tuple[tuple[str, str, str, float], ...] = (
    ("peak_phys_footprint_mib", "peak footprint", "MiB", 0.05),
    (
        "steady_phys_footprint_mib_per_session",
        "steady footprint / session",
        "MiB",
        0.10,
    ),
    ("post_close_phys_footprint_mib", "post-close footprint", "MiB", 0.05),
    ("peak_tree_rss_mib", "peak tree RSS", "MiB", 0.05),
    ("peak_descendant_rss_mib", "peak descendant RSS", "MiB", 0.10),
    ("peak_live_children", "peak live children", "", 0.01),
    ("post_close_live_children", "post-close live children", "", 0.01),
    ("peak_open_fds", "peak open FDs", "", 0.05),
    ("post_close_open_fds", "post-close open FDs", "", 0.05),
    ("peak_threads", "peak OS threads", "", 0.05),
    ("peak_gc_objects", "peak GC objects", "", 0.05),
    ("peak_gc_collect_ms", "peak gc.collect", "ms", 0.15),
    ("steady_cpu_ms_per_session", "steady CPU / session", "ms", 0.10),
    ("steady_wall_ms_per_session", "steady wall / session", "ms", 0.20),
    ("total_http_clients", "HTTP clients created", "", 0.01),
    ("peak_traced_mib", "peak traced heap", "MiB", 0.05),
    ("steady_traced_kib_per_session", "steady traced / session", "KiB", 0.10),
)


def _delta_cell(
    before: float | int | None, after: float | int | None, threshold: float
) -> tuple[str, str]:
    if before is None or after is None:
        return "–", ""
    if before == 0:
        if after == 0:
            return "0%", "≈"
        return ("-∞", "✅") if after < 0 else ("+∞", "🔺")
    ratio = (after - before) / abs(before)
    pct = f"{ratio:+.0%}"
    if abs(ratio) < threshold:
        return pct, "≈"
    return pct, "✅" if ratio < 0 else "🔺"


def _render_compare_section(
    name: str,
    name_a: str,
    name_b: str,
    sc_a: dict[str, Any] | None,
    sc_b: dict[str, Any] | None,
) -> list[str]:
    lines = [f"### Scenario: `{name}`", ""]
    if not sc_a or not sc_b:
        return [*lines, "_Present on only one side._", ""]
    if sc_a.get("status") == "skipped" or sc_b.get("status") == "skipped":
        reason = sc_a.get("skip_reason") or sc_b.get("skip_reason") or "skipped"
        return [*lines, f"_Skipped on at least one side: {reason}_", ""]

    sum_a, sum_b = sc_a["summary"], sc_b["summary"]
    lines.extend([
        f"| Metric | {name_a} | {name_b} | Change | |",
        "|---|---:|---:|---:|---|",
    ])
    for key, label, unit, threshold in _COMPARE_ROWS:
        va, vb = sum_a.get(key), sum_b.get(key)
        if va is None and vb is None:
            continue
        pct, mark = _delta_cell(va, vb, threshold)
        lines.append(
            f"| {label} | {_fmt_num(va, unit)} | {_fmt_num(vb, unit)} | {pct} | {mark} |"
        )
    lines.append("")

    peak_a = sc_a["snapshots"][f"{sc_a['counts'][-1]}_sessions"].get("class_counts", {})
    peak_b = sc_b["snapshots"][f"{sc_b['counts'][-1]}_sessions"].get("class_counts", {})
    all_classes = sorted(set(peak_a) | set(peak_b))
    if all_classes:
        lines.extend([
            f"| Class (peak) | {name_a} | {name_b} | Delta |",
            "|---|---:|---:|---:|",
            *(
                f"| `{cls}` | {int(peak_a.get(cls, 0))} | {int(peak_b.get(cls, 0))} "
                f"| {int(peak_b.get(cls, 0)) - int(peak_a.get(cls, 0)):+d} |"
                for cls in all_classes
            ),
            "",
        ])
    return lines


def render_compare_markdown(report_a: dict[str, Any], report_b: dict[str, Any]) -> str:
    name_a = str(report_a["variant"])
    name_b = str(report_b["variant"])
    lines = [f"## Compare: `{name_a}` vs `{name_b}`", ""]
    scenario_names = list(
        dict.fromkeys([*report_a.get("scenarios", {}), *report_b.get("scenarios", {})])
    )
    for name in scenario_names:
        lines.extend(
            _render_compare_section(
                name,
                name_a,
                name_b,
                report_a.get("scenarios", {}).get(name),
                report_b.get("scenarios", {}).get(name),
            )
        )
    return "\n".join(lines).rstrip() + "\n"
