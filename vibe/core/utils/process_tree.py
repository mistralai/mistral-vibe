from __future__ import annotations

import contextlib
import os
from pathlib import Path
import signal
import subprocess
from typing import Any

from vibe.utils.platform import is_windows

_KILL_TIMEOUT_SECONDS = 2.0


def kill_process_tree(
    process: subprocess.Popen[Any], *, process_group: bool = False
) -> None:
    """Kill ``process`` and the processes it started, then reap it.

    A child such as ssh or a credential helper inherits the output pipes, so
    killing only ``process`` leaves reads blocked until that child exits. On
    POSIX the children are reached through the process group: pass
    ``process_group=True`` only for a process started with
    ``start_new_session=True``, otherwise the group may be the caller's. The
    wait for the pipes is bounded either way.
    """
    if is_windows():
        # Git for Windows' git.exe is a launcher whose child holds the pipes.
        # taskkill is addressed absolutely: a bare name would also be searched
        # for in the working directory, which may be an untrusted repo.
        system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [
                    str(system_root / "System32" / "taskkill.exe"),
                    "/PID",
                    str(process.pid),
                    "/T",
                    "/F",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_KILL_TIMEOUT_SECONDS,
                check=False,
            )
    elif process_group and process.returncode is None:
        # Not reaped yet, so the PID still names the group, even once its
        # leader has exited.
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
    process.kill()
    try:
        process.communicate(timeout=_KILL_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        process.wait()
