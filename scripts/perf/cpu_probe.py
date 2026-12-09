"""CPU seconds a process has used (user + system, every thread), on macOS and Linux.

- Linux: ``utime`` and ``stime`` of ``/proc/<pid>/stat``, in clock ticks of 10 ms;
- macOS: ``ri_user_time`` and ``ri_system_time`` of ``proc_pid_rusage``, which are Mach
  absolute-time ticks, not nanoseconds: ``mach_timebase_info`` converts them (125/3 on an M5).

``calibrate`` makes a child burn a known amount of CPU and checks the meter reads it back,
so a unit mistake (ticks taken for nanoseconds) fails the run instead of scaling every limit.

    uv run python -m scripts.perf.cpu_probe          # prints the calibration
"""

from __future__ import annotations

import ctypes
import os
import platform
import subprocess
import sys
import time
from typing import ClassVar

from scripts.perf.memory_probe import MeterUnavailable
from scripts.perf.probe import _osinfo

CALIBRATION_S = 0.4
CALIBRATION_TOLERANCE = 0.15
_BURN = """
import sys, time
target = float(sys.argv[1])
while time.process_time() < target:
    pass
print(time.process_time(), flush=True)
sys.stdin.readline()
"""


class _TimebaseInfo(ctypes.Structure):
    _fields_: ClassVar = [
        ("numerator", ctypes.c_uint32),
        ("denominator", ctypes.c_uint32),
    ]


def parse_stat_ticks(text: str) -> int:
    """``utime + stime`` of a ``/proc/<pid>/stat`` line, in clock ticks."""
    fields = text.rsplit(")", 1)[1].split()
    return int(fields[11]) + int(fields[12])


def _linux_cpu_seconds(pid: int) -> float:
    try:
        with open(f"/proc/{pid}/stat") as stat:
            ticks = parse_stat_ticks(stat.read())
    except OSError as error:
        raise MeterUnavailable(f"cannot read /proc/{pid}/stat: {error}") from error
    return ticks / os.sysconf("SC_CLK_TCK")


def _darwin_cpu_seconds(pid: int) -> float:
    lib = ctypes.CDLL("/usr/lib/libproc.dylib")
    lib.proc_pid_rusage.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(_osinfo._RusageInfoV4),
    ]
    usage = _osinfo._RusageInfoV4()
    if lib.proc_pid_rusage(pid, _osinfo._RUSAGE_INFO_V4, ctypes.byref(usage)) != 0:
        raise MeterUnavailable(f"proc_pid_rusage failed for pid {pid}")
    timebase = _TimebaseInfo()
    ctypes.CDLL("/usr/lib/libSystem.dylib").mach_timebase_info(ctypes.byref(timebase))
    ticks = usage.user_time + usage.system_time
    return ticks * timebase.numerator / timebase.denominator / 1e9


def cpu_seconds(pid: int) -> float:
    system = platform.system()
    if system == "Linux":
        return _linux_cpu_seconds(pid)
    if system == "Darwin":
        return _darwin_cpu_seconds(pid)
    raise MeterUnavailable(f"no CPU meter for {system}")


def calibrate(seconds: float = CALIBRATION_S) -> dict[str, float | str]:
    """A child burns ``seconds`` of CPU; report what the meter reads for it."""
    child = subprocess.Popen(
        [sys.executable, "-c", _BURN, str(seconds)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert child.stdin is not None
    assert child.stdout is not None
    try:
        burned = float(child.stdout.readline())
        time.sleep(0.05)
        seen = cpu_seconds(child.pid)
        return {
            "method": "linux_proc_stat"
            if platform.system() == "Linux"
            else "darwin_rusage",
            "burned_s": round(burned, 3),
            "seen_s": round(seen, 3),
        }
    finally:
        child.kill()
        child.wait()


def check_calibration(result: dict[str, float | str]) -> None:
    burned = float(result["burned_s"])
    seen = float(result["seen_s"])
    if abs(seen - burned) > max(0.05, CALIBRATION_TOLERANCE * burned):
        raise MeterUnavailable(
            f"the {result['method']} CPU meter read {seen} s of a child that burned "
            f"{burned} s: it cannot be trusted here"
        )


def main() -> int:
    result = calibrate()
    print(result)
    check_calibration(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
