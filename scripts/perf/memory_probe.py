"""Peak memory of one process over one action, measured the same way on macOS and Linux.

A 50 ms sampler misses a transient that comes and goes between two samples, and that is the
shape of a session's load: a huge read, a parse, and the allocator gives most of it back. So
both platforms use the kernel's own high-water mark, reset right before the action:

- macOS: ``proc_reset_footprint_interval`` and ``ri_interval_max_phys_footprint``
  (the physical footprint, what Activity Monitor shows);
- Linux: write ``5`` to ``/proc/<pid>/clear_refs`` and read ``VmHWM`` (the peak resident set),
  and a 2 ms sampler of ``VmRSS``; the peak is the higher of the two.

Why both on Linux: since kernel 6.2 the resident-set counters are per-CPU, and ``VmHWM`` is
updated from their approximate sum, which leaves out each CPU's unflushed remainder (up to
``max(32, 2 x CPUs)`` pages per CPU the process ran on). A transient that comes and goes while
the process hops across CPUs reads low (20.5 of 24 MiB on CI nodes, 22.9 on an 18-CPU VM), and
the shortfall depends on the node. ``VmRSS`` is the exact sum, so it is right at every sample; the
high-water mark still catches what a 2 ms sampler misses, to within that per-CPU remainder.

``calibrate`` allocates and frees a block in a child between two samples and checks that the
meter saw all of it; a guard that cannot see a transient must fail, not pass with low numbers.

    uv run python -m scripts.perf.memory_probe          # prints the calibration
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import ctypes
import os
from pathlib import Path
import platform
import random
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Protocol

from scripts.perf.probe import _osinfo

MIB = 1 << 20
# 2: peaks over the level before the session was touched; 3: held levels after a full collection;
# 4: and after the free heap is given back (glibc's malloc_trim, `shared_probe.release_free_heap`).
MEMORY_METER = 4
CALIBRATION_MIB = 24
CALIBRATION_TOLERANCE_MIB = 3.0
RESET_TOLERANCE_MIB = 8.0
SAMPLE_INTERVAL_S = 0.002
HOLD_S = 0.03
MIN_SAMPLES = 2
THREAD_SAMPLES_PER_S = 10
LOOK_S = 0.05
BURSTS = 5
_CHILD = """
import mmap, sys, time
print("ready", flush=True)
sys.stdin.readline()
size = int(sys.argv[1]) << 20
hold = float(sys.argv[2])
block = mmap.mmap(-1, size)
for offset in range(0, size, 4096):
    block[offset] = 1
time.sleep(hold)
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


class _Sampler:
    """The highest value ``read`` returned since ``reset``, polled by a background thread.

    A read is in flight without the lock, so a reset can land in the middle of one: each sample
    remembers the generation it started in and is dropped when a reset has happened since.
    """

    def __init__(
        self, read: Callable[[], float], interval_s: float = SAMPLE_INTERVAL_S
    ) -> None:
        self._read = read
        self._interval_s = interval_s
        self._lock = threading.Lock()
        self._generation = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.peak = 0.0
        self.samples = 0
        self.thread_samples = 0

    def sample(self) -> bool:
        generation = self._generation
        try:
            value = self._read()
        except (OSError, MeterUnavailable):
            return False
        with self._lock:
            if generation != self._generation:
                return False
            self.peak = max(self.peak, value)
            self.samples += 1
            return True

    def reset(self) -> None:
        with self._lock:
            self._generation += 1
            self.peak = 0.0
            self.samples = 0
            self.thread_samples = 0
        self.sample()
        if self._thread is None:
            self._stop = threading.Event()
            self._thread = threading.Thread(
                target=self._run, args=(self._stop,), daemon=True
            )
            self._thread.start()

    def _run(self, stop: threading.Event) -> None:
        while not stop.wait(self._interval_s):
            try:
                stored = self.sample()
            except Exception:
                return
            if stored:
                with self._lock:
                    self.thread_samples += 1

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


class _LinuxMeter:
    method = "linux_vmhwm_sampled"

    def __init__(
        self, pid: int, status_reader: Callable[[], str] | None = None
    ) -> None:
        self.pid = pid
        self._status = Path(f"/proc/{pid}/status")
        self._clear_refs = Path(f"/proc/{pid}/clear_refs")
        self._read_status = status_reader or self._status.read_text
        self._sampler = _Sampler(self.current_mib)

    def current_mib(self) -> float:
        return parse_status_kib(self._read_status(), "VmRSS") / 1024

    def hwm_mib(self) -> float:
        return parse_status_kib(self._read_status(), "VmHWM") / 1024

    def sampled_mib(self) -> float:
        self._sampler.sample()
        return self._sampler.peak

    def peak_mib(self) -> float:
        return max(self.hwm_mib(), self.sampled_mib())

    def sample_count(self) -> int:
        return self._sampler.samples

    def thread_sample_count(self) -> int:
        return self._sampler.thread_samples

    def reset_peak(self) -> None:
        try:
            self._clear_refs.write_text("5")
        except OSError as error:
            raise MeterUnavailable(
                f"cannot reset VmHWM through {self._clear_refs}: {error}"
            ) from error
        self._sampler.reset()

    def close(self) -> None:
        self._sampler.close()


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

    def hwm_mib(self) -> float:
        return self.peak_mib()

    def close(self) -> None:
        return None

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


def close(meter: object) -> None:
    """Stop the sampler of a meter that has one."""
    closer = getattr(meter, "close", None)
    if closer is not None:
        closer()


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


def _count_cpu_list(text: str) -> int:
    """The number of CPUs in a kernel list such as ``0-3,8,10-11``."""
    total = 0
    for part in text.strip().split(","):
        if not part:
            continue
        low, _, high = part.partition("-")
        total += int(high or low) - int(low) + 1
    return total


def _read_text(path: str) -> str | None:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def _cpu_times() -> str:
    return Path("/proc/stat").read_text()


def _idle_times(text: str) -> dict[int, int]:
    idle: dict[int, int] = {}
    for line in text.splitlines():
        name, _, rest = line.partition(" ")
        if name.startswith("cpu") and name[3:].isdigit():
            fields = [int(x) for x in rest.split()]
            idle[int(name[3:])] = sum(fields[3:5])
    return idle


def _idlest_cpu(
    before: str,
    after: str,
    candidates: set[int],
    choose: Callable[[list[int]], int] = random.choice,
) -> int:
    """A candidate that was idle the longest between two readings of ``/proc/stat``.

    A tick is 10 ms, so on a quiet node most CPUs tie: one of them is chosen at random, not the
    lowest (CPU 0 takes the interrupts).
    """
    first, second = _idle_times(before), _idle_times(after)
    idle = {cpu: second.get(cpu, 0) - first.get(cpu, 0) for cpu in candidates}
    best = max(idle.values())
    return choose(sorted(cpu for cpu, value in idle.items() if value == best))


def pick_cpu() -> int | None:
    """A CPU to pin the measured process to, or None where the platform cannot do it.

    One CPU keeps the kernel's per-CPU resident-set counters to a single flush batch of error
    (``error_bound_mib``); a process free to hop across 160 CPUs can be 18 MiB off. The pinned
    process cannot move away from a busy neighbour, so the CPU is the idlest of a 100 ms look.
    """
    affinity = getattr(os, "sched_getaffinity", None)
    if affinity is None or shutil.which("taskset") is None:
        return None
    cpus = set(affinity(0))
    if not cpus:
        return None
    try:
        before = _cpu_times()
        time.sleep(LOOK_S)
        return _idlest_cpu(before, _cpu_times(), cpus)
    except (OSError, ValueError):
        return sorted(cpus)[len(cpus) // 2]


def check_sampled(meter: object, elapsed_s: float) -> None:
    """Fail when the sampler thread did not poll about ``THREAD_SAMPLES_PER_S`` times a second.

    The reads of the main thread (the reset and each ``peak_mib``) do not count: a thread that
    died or never ran leaves the peak to ``VmHWM`` alone, which is what this meter replaces.
    """
    count = getattr(meter, "thread_sample_count", None)
    if count is None:
        return
    needed = max(MIN_SAMPLES, int(elapsed_s * THREAD_SAMPLES_PER_S))
    if count() < needed:
        raise MeterUnavailable(
            f"the sampler thread read {count()} times in {elapsed_s:.1f} s (at least {needed}): "
            "is /proc/<pid>/status readable? the peak would be the high-water mark alone"
        )


def pin_prefix(cpu: int | None) -> list[str]:
    return [] if cpu is None else ["taskset", "-c", str(cpu)]


def error_bound_mib(online_cpus: int, cpus_used: int = 1) -> float:
    """How far a resident-set reading can be off for anonymous memory, which is what a phase
    allocates: one flush batch (``max(32, 2 x CPUs)`` pages) per CPU used.

    The file-backed and shared counters have a batch each too (up to three in all), but their pages
    are mapped at warm-up and move by less than one batch in a phase. The calibration's burst
    reading checks the figure against the real kernel instead of trusting it.
    """
    pages = max(32, 2 * online_cpus) - 1
    return round(pages * cpus_used * 4 / 1024, 2)


def diagnostics(pin: int | None = None) -> dict[str, Any]:
    """What decides how far ``VmHWM`` can undercount on this node, for the report.

    The per-CPU resident-set counters flush every ``max(32, 2 x online CPUs)`` pages, so the
    shortfall of a transient is up to that many pages for each CPU the process ran on.
    """
    info: dict[str, Any] = {"kernel": platform.release(), "cpu_count": os.cpu_count()}
    if (affinity := getattr(os, "sched_getaffinity", None)) is not None:
        info["affinity_cpus"] = len(affinity(0))
    online = _read_text("/sys/devices/system/cpu/online")
    if online:
        info["online_cpus"] = _count_cpu_list(online)
        batch = max(32, 2 * info["online_cpus"])
        info["rss_flush_pages"] = batch
        info["undercount_mib_per_cpu"] = error_bound_mib(info["online_cpus"])
        used = 1 if pin is not None else info.get("affinity_cpus", info["online_cpus"])
        info["pinned_cpu"] = pin
        info["error_bound_mib"] = error_bound_mib(info["online_cpus"], used)
    if (cpu_max := _read_text("/sys/fs/cgroup/cpu.max")) is not None:
        info["cpu_max"] = cpu_max
    peak = "/sys/fs/cgroup/memory.peak"
    info["cgroup_memory_peak"] = (
        "writable"
        if os.access(peak, os.W_OK)
        else "readable"
        if os.access(peak, os.R_OK)
        else "absent"
    )
    return info


def _calibrate_once(
    mib: int,
    hold_s: float,
    meter_factory: Callable[[int], Meter] | None,
    pin: int | None = None,
) -> dict[str, float | str]:
    child = subprocess.Popen(
        [*pin_prefix(pin), sys.executable, "-c", _CHILD, str(mib), str(hold_s)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert child.stdin is not None
    assert child.stdout is not None
    meter: Meter | None = None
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
        hwm_of = getattr(meter, "hwm_mib", meter.peak_mib)
        return {
            "method": meter.method,
            "peak_mib": round(meter.peak_mib() - before, 2),
            "hwm_mib": round(hwm_of() - before, 2),
            "after_free_mib": round(meter.current_mib() - before, 2),
        }
    finally:
        if meter is not None:
            close(meter)
        child.kill()
        child.wait()


def calibrate(
    mib: int = CALIBRATION_MIB,
    meter_factory: Callable[[int], Meter] | None = None,
    pin: int | None = None,
) -> dict[str, Any]:
    """Allocate and free ``mib`` MiB in a child; report what the meter saw.

    ``peak_mib`` is for a transient that lives ``HOLD_S`` (what the sampler is for) and must read
    ``mib`` within the tolerance. ``burst_*`` is for ``BURSTS`` transients freed at once: the
    lowest reading is the one reported, because the high-water mark alone reads low on a many-CPU
    kernel, by an amount that moves from one child to the next.
    """
    held = _calibrate_once(mib, HOLD_S, meter_factory, pin)
    bursts = [_calibrate_once(mib, 0.0, meter_factory, pin) for _ in range(BURSTS)]
    burst = min(bursts, key=lambda b: float(b["hwm_mib"]))
    return {
        "method": held["method"],
        "allocated_mib": float(mib),
        "peak_mib": held["peak_mib"],
        "after_free_mib": held["after_free_mib"],
        "held_hwm_mib": held["hwm_mib"],
        "burst_peak_mib": min(float(b["peak_mib"]) for b in bursts),
        "burst_hwm_mib": burst["hwm_mib"],
        "burst_hwm_all_mib": [b["hwm_mib"] for b in bursts],
        "diagnostics": diagnostics(pin),
    }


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


def check_calibration(result: Mapping[str, Any]) -> None:
    bound = (result.get("diagnostics") or {}).get("error_bound_mib")
    if bound is not None and bound > CALIBRATION_TOLERANCE_MIB:
        raise MeterUnavailable(
            f"on this node the high-water mark can be off by up to {bound} MiB (one flush batch of "
            f"the per-CPU counters per CPU used): error bound {bound} MiB is over the "
            f"{CALIBRATION_TOLERANCE_MIB} MiB tolerance, so the meter cannot be trusted here"
        )
    peak = float(result["peak_mib"])
    expected = float(result["allocated_mib"])
    burst = result.get("burst_hwm_mib")
    if burst is not None and abs(float(burst) - expected) > CALIBRATION_TOLERANCE_MIB:
        raise MeterUnavailable(
            f"the {result['method']} meter saw {burst} MiB of a {expected} MiB burst freed at "
            f"once (tolerance {CALIBRATION_TOLERANCE_MIB}): the kernel's per-CPU counters are "
            "off by more than the bound, or the process was not pinned to one CPU"
        )
    if abs(peak - expected) > CALIBRATION_TOLERANCE_MIB:
        raise MeterUnavailable(
            f"the {result['method']} meter saw {peak} MiB of a {expected} MiB transient "
            f"(tolerance {CALIBRATION_TOLERANCE_MIB}): it cannot be trusted here"
        )


def main() -> int:
    result = calibrate(pin=pick_cpu())
    print(result)
    check_calibration(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
