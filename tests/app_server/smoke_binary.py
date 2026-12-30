#!/usr/bin/env python3

from __future__ import annotations

import argparse
import asyncio
import asyncio.subprocess as aio_subprocess
from collections.abc import Mapping
import contextlib
import json
import os
from pathlib import Path
import platform
import sys
import tempfile
import time


def fail(message: str) -> None:
    print(f"FAIL: {message}", file=sys.stderr)
    raise SystemExit(1)


async def terminate(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5)
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
            await proc.wait()


async def send_message(
    proc: asyncio.subprocess.Process, message: dict[str, object]
) -> None:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(message).encode() + b"\n")
    await proc.stdin.drain()


async def read_response(
    proc: asyncio.subprocess.Process, request_id: str
) -> dict[str, object]:
    assert proc.stdout is not None
    while True:
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=15)
        if not line:
            raise RuntimeError(f"{request_id} returned no response")
        response = json.loads(line)
        if not isinstance(response, dict) or response.get("id") != request_id:
            continue
        if "error" in response:
            raise RuntimeError(f"{request_id} returned an error: {response['error']}")
        return response


def shell_probe_command() -> str:
    # Works under the manual shell's POSIX shell, Git Bash, and cmd.
    if platform.system() == "Windows":
        return "echo vibe-smoke"
    return "printf vibe-smoke"


async def smoke_binary(binary: Path) -> None:
    # On Windows a child of the binary can still hold files under the home after it stops.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        # VIBE_HOME alone leaves ~/.agents and other user folders visible, so
        # the binary read the developer's skills. Path.home() reads
        # USERPROFILE on Windows and HOME elsewhere.
        home = Path(tmp) / "home"
        home.mkdir()
        env = os.environ.copy()
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
        env["VIBE_HOME"] = str(home / ".vibe")
        env["VIBE_TEST_DISABLE_KEYRING"] = "1"
        env["MISTRAL_API_KEY"] = "smoke-test"
        # A SOCKS proxy the binary must be able to build a transport for: a
        # bundle without socksio fails session/start here (VIBE-5416), and one
        # that ships it starts the session, with the catalogue fetch failing
        # to connect through the dead proxy and degrading as any failed
        # fetch does.
        env["all_proxy"] = "socks5h://127.0.0.1:9"
        proc = await asyncio.create_subprocess_exec(
            str(binary),
            stdin=aio_subprocess.PIPE,
            stdout=aio_subprocess.PIPE,
            stderr=aio_subprocess.PIPE,
            env=env,
            # The bundled skill prompts make runtime/updated longer than the
            # 64 KiB default. Accept what the Rust TUI accepts (MAX_FRAME);
            # skills/local/list still catches a leak from the user's home.
            limit=16 * 1024 * 1024,
        )
        failure: str | None = None
        session_id: str = ""
        try:
            await send_message(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": "initialize",
                    "method": "initialize",
                    "params": {
                        "clientInfo": {
                            "name": "smoke-test",
                            "version": "0.0.0",
                            # The bundle check needs the interactive self-help plugin.
                            "entrypoint": "cli",
                        },
                        "capabilities": {},
                    },
                },
            )
            response = await read_response(proc, "initialize")
            result = response.get("result")
            if not isinstance(result, dict):
                failure = f"unexpected initialize response: {response}"
            else:
                server_info = result.get("serverInfo", {})
                if server_info.get("name") != "vibe-app-server":
                    failure = f"unexpected server info: {server_info}"
                else:
                    print("PASS: app-server initialize")

            if failure is None:
                await send_message(
                    proc, {"jsonrpc": "2.0", "method": "initialized", "params": {}}
                )
                # The only check that sees a leak from the user's home: the
                # session would load the user's skills silently.
                await send_message(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": "skills",
                        "method": "skills/local/list",
                        "params": {},
                    },
                )
                response = await read_response(proc, "skills")
                result = response.get("result")
                skills = result.get("skills") if isinstance(result, dict) else None
                if skills != []:
                    failure = (
                        "the binary found global skills outside its temporary "
                        f"home, so it reads the user's files: {skills}"
                    )
                else:
                    print("PASS: app-server is isolated from the user's home")

            if failure is None:
                await send_message(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": "session-start",
                        "method": "session/start",
                        "params": {"agentConfig": {"cwd": tmp}},
                    },
                )
                response = await read_response(proc, "session-start")
                result = response.get("result")
                state = result.get("state") if isinstance(result, dict) else None
                session = state.get("session") if isinstance(state, dict) else None
                raw_session_id = (
                    session.get("id") if isinstance(session, dict) else None
                )
                if not isinstance(raw_session_id, str) or not raw_session_id:
                    failure = f"unexpected session/start response: {response}"
                else:
                    session_id = raw_session_id
                    print("PASS: Unified Harness session/start")

            if failure is None:
                await send_message(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": "runtime",
                        "method": "runtime/read",
                        "params": {"sessionId": session_id},
                    },
                )
                response = await read_response(proc, "runtime")
                result = response.get("result")
                runtime = result.get("runtime") if isinstance(result, dict) else None
                if not isinstance(runtime, dict):
                    failure = f"unexpected runtime/read response: {response}"
                else:
                    skills = [skill.get("name") for skill in runtime.get("skills", [])]
                    if "vibe:vibe" not in skills:
                        failure = (
                            "the built-in vibe plugin is missing from the bundle: "
                            f"skills={skills}, issues={runtime.get('issues')}"
                        )
                    else:
                        print("PASS: built-in plugin skills are bundled")

            if failure is None:
                assert proc.stdout is not None
                await send_message(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": "shell-command",
                        "method": "session/shellCommand",
                        "params": {
                            "sessionId": session_id,
                            "command": shell_probe_command(),
                            "action": "run",
                            "cwd": tmp,
                        },
                    },
                )
                # The output streams via history/entryUpdated notifications,
                # not the response. The command text is echoed in the
                # entryAdded detail and the terminal state's display, so only
                # an append to /state/outputText proves the shell ran.
                probe_seen = False
                while True:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=60)
                    if not line:
                        raise RuntimeError("shell-command returned no response")
                    message = json.loads(line)
                    if (
                        isinstance(message, dict)
                        and message.get("method") == "history/entryUpdated"
                    ):
                        for operation in message.get("params", {}).get("patch", []):
                            if operation.get(
                                "path"
                            ) == "/state/outputText" and "vibe-smoke" in str(
                                operation.get("value")
                            ):
                                probe_seen = True
                    if (
                        isinstance(message, dict)
                        and message.get("id") == "shell-command"
                    ):
                        if "error" in message:
                            raise RuntimeError(
                                f"shell-command returned an error: {message['error']}"
                            )
                        break
                if not probe_seen:
                    failure = "session/shellCommand produced no shell output"
                else:
                    print("PASS: session/shellCommand ran the host shell")
        except (TimeoutError, json.JSONDecodeError, RuntimeError) as error:
            failure = f"binary smoke test failed: {error}"
        finally:
            await terminate(proc)
        if failure is not None:
            assert proc.stderr is not None
            stderr = (await proc.stderr.read()).decode(errors="replace")
            fail(f"{failure}\nstderr: {stderr}")


def smoke_frozen_process_helper(binary: Path) -> None:
    try:
        from mistralai.vibe.harness.sandbox_helpers import processes
    except ModuleNotFoundError as exc:
        if os.environ.get("VIBE_SMOKE_ALLOW_NO_HARNESS") != "1" or exc.name not in {
            "mistralai",
            "mistralai.vibe",
            "mistralai.vibe.harness",
        }:
            raise
        print("SKIP: frozen process helper (harness package not installed)")
        return

    cmd_env, cmd = (
        ("powershell", "Write-Output vibe-frozen-smoke")
        if platform.system() == "Windows"
        else ("unix", "printf vibe-frozen-smoke")
    )
    had_frozen = "frozen" in sys.__dict__
    prev_frozen = sys.__dict__.get("frozen")
    prev_executable = sys.executable
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        base: dict[str, object] = {
            "session_id": "smoke",
            "limit": 4,
            "state_root": Path(tmp) / "state",
        }
        disposed = False

        def call(op: str, **req: object) -> Mapping[str, object]:
            reply = processes.execute(op, {**base, **req})
            if reply.get("ok") is True and isinstance(
                result := reply.get("result"), dict
            ):
                return result
            raise RuntimeError(f"{op} failed: {reply!r}")

        sys.executable = str(binary.resolve())
        sys.__dict__["frozen"] = True
        try:
            pid = str(
                call(
                    "process_start",
                    action_id="smoke",
                    call_id="smoke",
                    command=cmd,
                    command_environment=cmd_env,
                    cwd=tmp,
                )["processId"]
            )
            out, cursor, status, deadline = "", 0, None, time.monotonic() + 60.0
            while "vibe-frozen-smoke" not in out and time.monotonic() < deadline:
                page = call(
                    "process_output", process_id=pid, cursor=cursor, wait_ms=2000
                )
                out += str(page.get("output", ""))
                cursor = int(str(page.get("nextCursor", cursor)))
                status = page.get("status")
                if status != "running" and not page.get("hasMore"):
                    break
            if "vibe-frozen-smoke" not in out:
                raise RuntimeError(f"unexpected output (status={status!r}): {out!r}")
            dispose_result = call("process_dispose", targets={})
            disposed = True
            if dispose_result.get("shutdownConfirmed") is not True:
                raise RuntimeError("process_dispose did not confirm shutdown")
            print("PASS: frozen process helper lifecycle")
        except Exception as error:
            fail(f"frozen process helper smoke test failed: {error}")
        finally:
            try:
                if not disposed:
                    with contextlib.suppress(Exception):
                        processes.execute("process_dispose", {**base, "targets": {}})
            finally:
                if had_frozen:
                    sys.__dict__["frozen"] = prev_frozen
                else:
                    sys.__dict__.pop("frozen", None)
                sys.executable = prev_executable


def require_bundled_winpty(binary_dir: Path) -> None:
    winpty_dir = binary_dir / "_internal" / "winpty"
    has_extension = any(winpty_dir.glob("_winpty*.pyd"))
    has_conpty = (winpty_dir / "conpty.dll").is_file()
    if not (has_extension and has_conpty):
        fail(
            f"winpty is not bundled under {winpty_dir}; the Windows shell would "
            "silently fall back to the non-PTY backend"
        )
    print("PASS: winpty bundled")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("binary_dir", type=Path)
    args = parser.parse_args()

    binary_dir = args.binary_dir
    binary_name = (
        "vibe-app-server.exe" if platform.system() == "Windows" else "vibe-app-server"
    )
    binary = binary_dir / binary_name
    if not binary.exists():
        fail(f"binary not found at {binary}")
    if platform.system() == "Windows":
        require_bundled_winpty(binary_dir)
    else:
        binary.chmod(0o755)

    asyncio.run(smoke_binary(binary))
    smoke_frozen_process_helper(binary)


if __name__ == "__main__":
    main()
