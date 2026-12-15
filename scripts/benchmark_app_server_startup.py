"""Measure spawn to initialize and first use with only localhost fixture responses.

Run with uv from vibe. --baseline-root selects an unchanged source snapshot;
paired runs alternate order and use the same interpreter and installed runtime.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
from typing import Any

CONFIG = """active_model = "fake-model"
include_project_context = false
enable_telemetry = TELEMETRY
enable_connectors = false
experimental_target_runtime = TARGET
[experiments]
enable = false
[[providers]]
name = "fake"
api_base = "http://127.0.0.1:PORT/v1"
api_key_env_var = "TEST_FAKE_API_KEY"
api_style = "openai"
[[providers]]
name = "mistral"
backend = "mistral"
api_base = "http://127.0.0.1:PORT/v1"
api_key_env_var = "MISTRAL_API_KEY"
[[models]]
name = "fake-model"
provider = "fake"
alias = "fake-model"
thinking = "off"
"""


async def fixture_request(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    events: list[dict[str, Any]],
) -> None:
    try:
        headers = await reader.readuntil(b"\r\n\r\n")
        length = next(
            (
                int(line.split(b":", 1)[1])
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            ),
            0,
        )
        body = await reader.readexactly(length)
        path = headers.split(b" ")[1].decode()
        if b"chat/completions" in headers:
            result = {
                "choices": [
                    {
                        "delta": {"role": "assistant", "content": "fixture reply"},
                        "index": 0,
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            }
            payload = ("data: " + json.dumps(result) + "\n\ndata: [DONE]\n\n").encode()
            content_type = "text/event-stream"
        else:
            if "/events" in path and body:
                events.append(json.loads(body))
            payload = b"{}"
            content_type = "application/json"
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
            + payload
        )
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


async def sample(  # noqa: PLR0914, PLR0915 - one sequential startup/first-use workload
    source: Path,
    port: int,
    telemetry: bool,
    *,
    credentials: bool = True,
    runtime: str = "local",
) -> dict[str, float]:
    with tempfile.TemporaryDirectory(prefix="vibe-startup-") as directory:
        home = Path(directory)
        vibe_home = home / "vibe"
        vibe_home.mkdir(mode=0o700)
        config = CONFIG.replace("PORT", str(port))
        config = config.replace("TELEMETRY", str(telemetry).lower())
        config = config.replace("TARGET", str(runtime == "target").lower())
        (vibe_home / "config.toml").write_text(config)
        env = {
            **{
                key: value
                for key, value in os.environ.items()
                if not key.startswith(("VIBE_", "MISTRAL_", "EXPERIMENTS_"))
            },
            "HOME": directory,
            "VIBE_HOME": str(vibe_home),
            "PYTHONPATH": str(source),
            "MISTRAL_API_KEY": "fixture-key" if telemetry and credentials else "",
            "TEST_FAKE_API_KEY": "fixture-key",
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
            "VIBE_TEST_DISABLE_KEYRING": "1",
            "VIBE_TEST_DISABLE_MODEL_PROBE": "1",
        }
        started = time.perf_counter()
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "from vibe.app_server.stdio import main; main()",
            cwd=directory,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
        )
        assert child.stdin and child.stdout and child.stderr
        errors = asyncio.create_task(child.stderr.read())
        sequence = 0
        completed: set[str] = set()

        async def read() -> dict[str, Any]:
            assert child.stdout
            line = await asyncio.wait_for(child.stdout.readline(), 30)
            if not line:
                raise RuntimeError((await errors).decode())
            frame = json.loads(line)
            if frame.get("method") == "turn/completed":
                completed.add(frame["params"]["turn"]["id"])
            return frame

        async def send(frame: dict[str, Any]) -> None:
            assert child.stdin
            child.stdin.write((json.dumps(frame) + "\n").encode())
            await child.stdin.drain()

        async def rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal sequence
            sequence += 1
            await send({
                "jsonrpc": "2.0",
                "id": sequence,
                "method": method,
                "params": params,
            })
            while True:
                frame = await read()
                if frame.get("id") == sequence:
                    if "error" in frame:
                        raise RuntimeError(str(frame["error"]))
                    return frame["result"]

        try:
            initialized = await rpc(
                "initialize",
                {
                    "clientInfo": {"name": "benchmark", "version": "1"},
                    "capabilities": {},
                },
            )
            assert initialized["serverInfo"]["name"] == "vibe-app-server"
            assert initialized["processId"] == child.pid
            result = {"initialize_ms": (time.perf_counter() - started) * 1000}
            await send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            phase = time.perf_counter()
            session = await rpc("session/start", {"agentConfig": {"cwd": directory}})
            session_id = session["state"]["session"]["id"]
            await rpc("session/ready/wait", {"sessionId": session_id})
            result["session_ready_ms"] = (time.perf_counter() - phase) * 1000
            result["spawn_to_ready_ms"] = (time.perf_counter() - started) * 1000
            phase = time.perf_counter()
            await rpc(
                "loops/create",
                {
                    "sessionId": session_id,
                    "interval": "30s",
                    "prompt": "fixture interval",
                },
            )
            result["first_interval_ms"] = (time.perf_counter() - phase) * 1000
            phase = time.perf_counter()
            cron = await rpc(
                "loops/create",
                {
                    "sessionId": session_id,
                    "cron": "0 9 * * *",
                    "prompt": "fixture calendar",
                },
            )
            assert cron["loop"]["cron"] == "0 9 * * *"
            result["first_cron_ms"] = (time.perf_counter() - phase) * 1000
            result["spawn_to_first_cron_ms"] = (time.perf_counter() - started) * 1000
            phase = time.perf_counter()
            turn = await rpc(
                "turn/start",
                {
                    "sessionId": session_id,
                    "message": [{"type": "text", "text": "fixture prompt"}],
                },
            )
            while turn["turn"]["id"] not in completed:
                await read()
            state = await rpc("session/read", {"sessionId": session_id})
            assert (
                next(
                    item
                    for item in state["state"]["turns"]
                    if item["id"] == turn["turn"]["id"]
                )["status"]
                == "completed"
            )
            result["first_turn_ms"] = (time.perf_counter() - phase) * 1000
            # meta.json omits ``runtime`` for a local Session.
            saved = [
                meta.get("runtime") or "local"
                for path in (vibe_home / "logs" / "session").rglob("meta.json")
                if (meta := json.loads(path.read_text()))["session_id"] == session_id
            ]
            if saved != [runtime]:
                raise RuntimeError(
                    f"expected a {runtime} Session, meta.json has {saved}"
                )
            return result
        finally:
            child.stdin.close()
            try:
                await asyncio.wait_for(child.wait(), 15)
            except TimeoutError:
                child.kill()
                await child.wait()
                raise
            stderr = (await errors).decode()
            if child.returncode:
                raise RuntimeError(stderr)


def summarize(rows: list[dict[str, float]]) -> dict[str, dict[str, float]]:
    return {
        key: {
            "median": statistics.median(row[key] for row in rows),
            "p95": sorted(row[key] for row in rows)[max(0, int(len(rows) * 0.95) - 1)],
        }
        for key in rows[0]
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-root", type=Path)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--telemetry", action="store_true")
    parser.add_argument("--runtime", choices=("local", "target"), default="local")
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[1]
    events: list[dict[str, Any]] = []
    server = await asyncio.start_server(
        lambda r, w: fixture_request(r, w, events), "127.0.0.1", 0
    )
    port = server.sockets[0].getsockname()[1]
    roots = {"candidate": source}
    if args.baseline_root:
        roots = {"base": args.baseline_root.resolve(), **roots}
    rows: dict[str, list[dict[str, float]]] = {label: [] for label in roots}
    async with server:
        for root in roots.values():
            await sample(root, port, args.telemetry, runtime=args.runtime)
        for index in range(args.runs):
            labels = list(roots) if index % 2 == 0 else list(reversed(roots))
            for label in labels:
                row = await sample(
                    roots[label], port, args.telemetry, runtime=args.runtime
                )
                rows[label].append(row)
                print(
                    json.dumps({"sample": index, "variant": label, **row}), flush=True
                )
    print(
        json.dumps({
            "python": sys.version,
            "runtime": args.runtime,
            "summary": {label: summarize(values) for label, values in rows.items()},
            "events": events if args.telemetry else [],
            "samples": rows,
        }),
        flush=True,
    )


if __name__ == "__main__":
    asyncio.run(main())
