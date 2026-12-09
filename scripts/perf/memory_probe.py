"""Peak memory of one process over one action, measured the same way on macOS and Linux.

A 50 ms sampler misses a transient that comes and goes between two samples, and that is the
shape of a session's load: a huge read, a parse, and the allocator gives most of it back. So
both platforms use the kernel's own high-water mark, reset right before the action:

- macOS: ``proc_reset_footprint_interval`` and ``ri_interval_max_phys_footprint``
  (the physical footprint, what Activity Monitor shows);
- Linux: write ``5`` to ``/proc/<pid>/clear_refs`` and read ``VmHWM`` (the peak resident set).

``calibrate`` allocates and frees a block in a child between two samples and checks that the
meter saw all of it; a guard that cannot see a transient must fail, not pass with low numbers.

    uv run python -m scripts.perf.memory_probe          # prints the calibration
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import ctypes
from pathlib import Path
import platform
import subprocess
import sys
from typing import Protocol

from scripts.perf.probe import _osinfo

MIB = 1 << 20
CALIBRATION_MIB = 24
CALIBRATION_TOLERANCE_MIB = 3.0
RESET_TOLERANCE_MIB = 8.0
_CHILD = """
import mmap, sys
print("ready", flush=True)
sys.stdin.readline()
size = int(sys.argv[1]) << 20
block = mmap.mmap(-1, size)
for offset in range(0, size, 4096):
    block[offset] = 1
block.close()
print("done", flush=True)
sys.stdin.readline()
"""


class MeterUnavailable(RuntimeError):
    """This platform or container does not let us read or reset the peak."""


def parse_status_kib(text: str, field: str) -> int:
    """The value of a ``/proc/<pid>/status`` line such as ``VmHWM:   123 kB``, in KiB."""
    for line in text.splitlines():
        if line.startswith(f"{field}:"):
            return int(line.split()[1])
    raise MeterUnavailable(f"/proc status has no {field} line")


class _LinuxMeter:
    method = "linux_vmhwm"

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self._status = Path(f"/proc/{pid}/status")
        self._clear_refs = Path(f"/proc/{pid}/clear_refs")

    def current_mib(self) -> float:
        return parse_status_kib(self._status.read_text(), "VmRSS") / 1024

    def peak_mib(self) -> float:
        return parse_status_kib(self._status.read_text(), "VmHWM") / 1024

    def reset_peak(self) -> None:
        try:
            self._clear_refs.write_text("5")
        except OSError as error:
            raise MeterUnavailable(
                f"cannot reset VmHWM through {self._clear_refs}: {error}"
            ) from error


class _DarwinMeter:
    method = "darwin_footprint_interval"

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self._lib = ctypes.CDLL("/usr/lib/libproc.dylib")
        self._lib.proc_pid_rusage.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(_osinfo._RusageInfoV4),
        ]
        self._lib.proc_reset_footprint_interval.argtypes = [ctypes.c_int]
        self._lib.proc_reset_footprint_interval.restype = ctypes.c_int

    def _read(self, field: str) -> float:
        usage = _osinfo._RusageInfoV4()
        if (
            self._lib.proc_pid_rusage(
                self.pid, _osinfo._RUSAGE_INFO_V4, ctypes.byref(usage)
            )
            != 0
        ):
            raise MeterUnavailable(f"proc_pid_rusage failed for pid {self.pid}")
        return getattr(usage, field) / MIB

    def current_mib(self) -> float:
        return self._read("phys_footprint")

    def peak_mib(self) -> float:
        return self._read("interval_max_phys_footprint")

    def reset_peak(self) -> None:
        if self._lib.proc_reset_footprint_interval(self.pid) != 0:
            raise MeterUnavailable(
                f"proc_reset_footprint_interval failed for pid {self.pid}"
            )


class Meter(Protocol):
    method: str

    def current_mib(self) -> float: ...

    def peak_mib(self) -> float: ...

    def reset_peak(self) -> None: ...


def meter_for(pid: int) -> Meter:
    system = platform.system()
    if system == "Darwin":
        return _DarwinMeter(pid)
    if system == "Linux":
        return _LinuxMeter(pid)
    raise MeterUnavailable(f"no peak-memory meter for {system}")


async def steady_mib(meter: Meter, *, samples: int = 5, gap_s: float = 0.2) -> float:
    """The median of a few readings of the current level, so one stray page does not count."""
    values: list[float] = []
    for index in range(samples):
        if index:
            await asyncio.sleep(gap_s)
        values.append(meter.current_mib())
    return sorted(values)[len(values) // 2]


def calibrate(
    mib: int = CALIBRATION_MIB, meter_factory: Callable[[int], Meter] | None = None
) -> dict[str, float | str]:
    """Allocate and free ``mib`` MiB in a child between two samples; report what the meter saw."""
    child = subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(mib)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert child.stdin is not None
    assert child.stdout is not None
    try:
        if child.stdout.readline().strip() != "ready":
            raise MeterUnavailable("the calibration child did not start")
        meter = (meter_factory or meter_for)(child.pid)
        meter.reset_peak()
        before = meter.current_mib()
        child.stdin.write("go\n")
        child.stdin.flush()
        if child.stdout.readline().strip() != "done":
            raise MeterUnavailable("the calibration child did not finish")
        peak = meter.peak_mib() - before
        after = meter.current_mib() - before
        return {
            "method": meter.method,
            "allocated_mib": float(mib),
            "peak_mib": round(peak, 2),
            "after_free_mib": round(after, 2),
        }
    finally:
        child.kill()
        child.wait()


def check_reset(meter: Meter, *, tolerance_mib: float = RESET_TOLERANCE_MIB) -> None:
    """Fail when the peak did not drop to the current level after ``reset_peak``.

    The calibration proves the reset on a fresh child; this proves it on the long-lived server,
    whose earlier, bigger phase would otherwise hide a regression in a later one.
    """
    gap = meter.peak_mib() - meter.current_mib()
    if gap > tolerance_mib:
        raise MeterUnavailable(
            f"the {meter.method} peak is still {gap:.1f} MiB above the current level after a "
            "reset: the meter cannot tell this phase's peak from an earlier one"
        )


def check_calibration(result: dict[str, float | str]) -> None:
    peak = float(result["peak_mib"])
    expected = float(result["allocated_mib"])
    if abs(peak - expected) > CALIBRATION_TOLERANCE_MIB:
        raise MeterUnavailable(
            f"the {result['method']} meter saw {peak} MiB of a {expected} MiB transient "
            f"(tolerance {CALIBRATION_TOLERANCE_MIB}): it cannot be trusted here"
        )


def main() -> int:
    result = calibrate()
    print(result)
    check_calibration(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
