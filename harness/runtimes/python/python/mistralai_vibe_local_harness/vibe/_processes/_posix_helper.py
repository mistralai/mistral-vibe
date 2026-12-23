"""Exec trampoline that creates a POSIX controlling terminal without preexec_fn."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import signal
import struct
import sys
import termios
from typing import Literal, TypedDict, cast

_MAX_REQUEST_BYTES = 16 * 1024 * 1024
# As _sandbox_helper.COMMAND_OOM_SCORE_ADJ: the most a process can have, so under
# memory pressure the kernel kills a runaway command before the Host.
_COMMAND_OOM_SCORE_ADJ = 1_000


class PosixLaunchRequest(TypedDict):
    version: Literal[1]
    shell: str
    argv: list[str]
    cwd: str
    env: dict[str, str]


def run(request_fd: int, status_fd: int, slave_fd: int) -> None:
    stage = "request"
    try:
        request = _read_request(request_fd)
        os.close(request_fd)
        stage = "setsid"
        os.setsid()
        _raise_oom_score()
        stage = "controlling_terminal"
        fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
        stage = "chdir"
        os.chdir(request["cwd"])
        stage = "stdio"
        for descriptor in (0, 1, 2):
            os.dup2(slave_fd, descriptor)
        if slave_fd > 2:  # noqa: PLR2004 - stdio descriptors
            os.close(slave_fd)
        if hasattr(signal, "pthread_sigmask"):
            signal.pthread_sigmask(signal.SIG_SETMASK, [])
        for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
            if sig := getattr(signal, name, None):
                signal.signal(sig, signal.SIG_DFL)
        flags = fcntl.fcntl(status_fd, fcntl.F_GETFD)
        fcntl.fcntl(status_fd, fcntl.F_SETFD, flags | fcntl.FD_CLOEXEC)
        os.write(status_fd, b"R")
        stage = "exec"
        os.execve(request["shell"], request["argv"], request["env"])
    except BaseException as error:
        _write_error(status_fd, stage, getattr(error, "errno", None))
        raise SystemExit(127) from None


def _raise_oom_score() -> None:
    """On Linux, make this process, soon the command, the OOM killer's first
    pick. Best effort: a kernel without the file leaves the score as it is.
    """
    if not sys.platform.startswith("linux"):
        return
    try:
        with open("/proc/self/oom_score_adj", "w") as oom_score_adj:
            oom_score_adj.write(str(_COMMAND_OOM_SCORE_ADJ))
    except OSError:
        pass


def _read_request(descriptor: int) -> PosixLaunchRequest:
    size = struct.unpack(">I", _read_exact(descriptor, 4))[0]
    if size == 0 or size > _MAX_REQUEST_BYTES:
        raise ValueError("invalid launch request size")
    raw = json.loads(_read_exact(descriptor, size))
    if not isinstance(raw, dict) or set(raw) != {
        "version",
        "shell",
        "argv",
        "cwd",
        "env",
    }:
        raise ValueError("invalid launch request fields")
    if raw.get("version") != 1:
        raise ValueError("unsupported launch request version")
    shell = raw.get("shell")
    argv = raw.get("argv")
    cwd = raw.get("cwd")
    env = raw.get("env")
    if not isinstance(shell, str) or not shell:
        raise ValueError("invalid launch shell")
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(item, str) for item in argv)
    ):
        raise ValueError("invalid launch argv")
    if argv[0] != shell:
        raise ValueError("launch argv does not begin with shell")
    if not isinstance(cwd, str) or not cwd:
        raise ValueError("invalid launch cwd")
    if not isinstance(env, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in env.items()
    ):
        raise ValueError("invalid launch environment")
    return cast(PosixLaunchRequest, raw)


def _read_exact(descriptor: int, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = os.read(descriptor, remaining)
        if not chunk:
            raise EOFError("launch request ended early")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _write_error(descriptor: int, stage: str, error_number: int | None) -> None:
    try:
        payload = json.dumps(
            {"version": 1, "stage": stage, "errno": error_number}, separators=(",", ":")
        ).encode()
        os.write(descriptor, b"E" + struct.pack(">I", len(payload)) + payload)
    except BaseException:
        pass


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments == ["drain"]:
        try:
            while os.read(0, 64 * 1024):
                pass
        except OSError as error:
            if error.errno != errno.EIO:  # Linux PTYs signal EOF with EIO.
                raise
        return 0
    if len(arguments) != 3:  # noqa: PLR2004 - argv arity
        return 2
    try:
        descriptors = [int(value) for value in arguments]
    except ValueError:
        return 2
    run(*descriptors)
    return 127


if __name__ == "__main__":
    raise SystemExit(main())
