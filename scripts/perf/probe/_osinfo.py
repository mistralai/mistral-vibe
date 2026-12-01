"""Per-thread CPU and process resource usage, read from the OS (macOS and Linux; else empty)."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
import os
from pathlib import Path
import resource
import sys
import time

_MiB = 1 << 20


class _ThreadExtendedInfo(ctypes.Structure):
    _fields_ = (
        ("user", ctypes.c_uint64),
        ("system", ctypes.c_uint64),
        ("cpu_usage", ctypes.c_int32),
        ("policy", ctypes.c_int32),
        ("run_state", ctypes.c_int32),
        ("flags", ctypes.c_int32),
        ("sleep_time", ctypes.c_int32),
        ("curpri", ctypes.c_int32),
        ("priority", ctypes.c_int32),
        ("maxpriority", ctypes.c_int32),
        ("name", ctypes.c_char * 64),
    )


class _ThreadIdentifierInfo(ctypes.Structure):
    _fields_ = (
        ("thread_id", ctypes.c_uint64),
        ("thread_handle", ctypes.c_uint64),
        ("dispatch_qaddr", ctypes.c_uint64),
    )


_RUSAGE_V4_FIELDS = (
    "user_time system_time pkg_idle_wkups interrupt_wkups pageins wired_size resident_size"
    " phys_footprint proc_start_abstime proc_exit_abstime child_user_time child_system_time"
    " child_pkg_idle_wkups child_interrupt_wkups child_pageins child_elapsed_abstime"
    " diskio_bytesread diskio_byteswritten cpu_time_qos_default cpu_time_qos_maintenance"
    " cpu_time_qos_background cpu_time_qos_utility cpu_time_qos_legacy"
    " cpu_time_qos_user_initiated cpu_time_qos_user_interactive billed_system_time"
    " serviced_system_time logical_writes lifetime_max_phys_footprint instructions cycles"
    " billed_energy serviced_energy interval_max_phys_footprint runnable_time"
).split()


class _RusageInfoV4(ctypes.Structure):
    _fields_ = (
        ("uuid", ctypes.c_uint8 * 16),
        *((n, ctypes.c_uint64) for n in _RUSAGE_V4_FIELDS),
    )


_RUSAGE_INFO_V4 = 4
_THREAD_BASIC_INFO = 3
_THREAD_IDENTIFIER_INFO = 4
_THREAD_EXTENDED_INFO = 5


class _Mach:
    def __init__(self) -> None:
        libc = ctypes.CDLL("/usr/lib/libSystem.dylib")
        self.task = ctypes.c_uint.in_dll(libc, "mach_task_self_").value
        libc.task_threads.argtypes = [
            ctypes.c_uint,
            ctypes.POINTER(ctypes.POINTER(ctypes.c_uint)),
            ctypes.POINTER(ctypes.c_uint),
        ]
        libc.thread_info.argtypes = [
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint),
        ]
        libc.mach_port_deallocate.argtypes = [ctypes.c_uint, ctypes.c_uint]
        libc.vm_deallocate.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t]
        libc.pthread_mach_thread_np.restype = ctypes.c_uint
        libc.pthread_mach_thread_np.argtypes = [ctypes.c_void_p]
        self.libc = libc
        self.libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        self.libproc.proc_pid_rusage.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
        ]

    def threads(self) -> dict[int, tuple[str, float]]:
        libc = self.libc
        ports = ctypes.POINTER(ctypes.c_uint)()
        count = ctypes.c_uint()
        if libc.task_threads(self.task, ctypes.byref(ports), ctypes.byref(count)) != 0:
            return {}
        out: dict[int, tuple[str, float]] = {}
        try:
            for i in range(count.value):
                port = ports[i]
                info = _ThreadExtendedInfo()
                n = ctypes.c_uint(ctypes.sizeof(info) // 4)
                ident = _ThreadIdentifierInfo()
                m = ctypes.c_uint(ctypes.sizeof(ident) // 4)
                if (
                    libc.thread_info(
                        port, _THREAD_EXTENDED_INFO, ctypes.byref(info), ctypes.byref(n)
                    )
                    == 0
                    and libc.thread_info(
                        port,
                        _THREAD_IDENTIFIER_INFO,
                        ctypes.byref(ident),
                        ctypes.byref(m),
                    )
                    == 0
                ):
                    out[ident.thread_id] = (
                        info.name.decode(errors="replace"),
                        (info.user + info.system) / 1e9,
                    )
                libc.mach_port_deallocate(self.task, port)
        finally:
            libc.vm_deallocate(
                self.task,
                ctypes.cast(ports, ctypes.c_void_p),
                count.value * ctypes.sizeof(ctypes.c_uint),
            )
        return out

    def thread_clock(self, ident: int) -> Callable[[], float]:
        thread_info = self.libc.thread_info
        port = self.libc.pthread_mach_thread_np(ident)
        buf = (ctypes.c_int * 10)()
        count = ctypes.c_uint()

        def read() -> float:
            count.value = 10
            if thread_info(port, _THREAD_BASIC_INFO, buf, ctypes.byref(count)) != 0:
                return float("nan")
            return buf[0] + buf[1] / 1e6 + buf[2] + buf[3] / 1e6

        return read

    def rusage(self) -> _RusageInfoV4 | None:
        info = _RusageInfoV4()
        if (
            self.libproc.proc_pid_rusage(
                os.getpid(), _RUSAGE_INFO_V4, ctypes.byref(info)
            )
            != 0
        ):
            return None
        return info


_mach: _Mach | None = None
if sys.platform == "darwin":
    try:
        _mach = _Mach()
    except (OSError, AttributeError, ValueError):
        _mach = None

_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def _linux_threads() -> dict[int, tuple[str, float]]:
    out: dict[int, tuple[str, float]] = {}
    try:
        tids = os.listdir("/proc/self/task")
    except OSError:
        return out
    for tid in tids:
        try:
            with open(f"/proc/self/task/{tid}/stat", "rb") as f:
                stat = f.read().decode(errors="replace")
        except OSError:
            continue
        name = stat[stat.find("(") + 1 : stat.rfind(")")]
        fields = stat[stat.rfind(")") + 2 :].split()
        out[int(tid)] = (name, (int(fields[11]) + int(fields[12])) / _CLK_TCK)
    return out


def thread_cpu() -> dict[int, tuple[str, float]] | None:
    """Every OS thread of this process: native id -> (OS thread name, CPU seconds so far).

    The native id is ``threading.Thread.native_id``. ``None`` when the platform is unsupported.
    """
    if _mach is not None:
        return _mach.threads()
    if sys.platform.startswith("linux"):
        return _linux_threads()
    return None


def thread_cpu_clock(ident: int) -> Callable[[], float] | None:
    """A function any thread can call for the CPU seconds of thread ``ident`` (a
    ``threading.get_ident()``); ``None`` when the platform cannot read another thread's CPU.
    """
    getcpuclockid = getattr(time, "pthread_getcpuclockid", None)
    if getcpuclockid is not None:
        try:
            clock = getcpuclockid(ident)
            time.clock_gettime(clock)
        except OSError:
            pass
        else:
            return lambda: time.clock_gettime(clock)
    if _mach is not None:
        return _mach.thread_clock(ident)
    return None


def _proc_kv(path: str) -> dict[str, int]:
    out: dict[str, int] = {}
    try:
        text = Path(path).read_text()
    except OSError:
        return out
    for line in text.splitlines():
        key, _, value = line.partition(":")
        parts = value.split()
        if parts and parts[0].isdigit():
            out[key.strip()] = int(parts[0])
    return out


def process_stats() -> dict[str, float | int | None]:
    """Cumulative process CPU and disk I/O, and current memory.

    Keys: cpu_s, rss_mb, footprint_mb, footprint_peak_mb, disk_read_bytes, disk_write_bytes.
    Disk bytes are what reached the storage layer (native code included); ``None`` when unknown.
    """
    ru = resource.getrusage(resource.RUSAGE_SELF)
    out: dict[str, float | int | None] = {
        "cpu_s": round(ru.ru_utime + ru.ru_stime, 3),
        "rss_mb": None,
        "footprint_mb": None,
        "footprint_peak_mb": None,
        "disk_read_bytes": None,
        "disk_write_bytes": None,
    }
    if _mach is not None:
        info = _mach.rusage()
        if info is not None:
            out.update(
                rss_mb=round(info.resident_size / _MiB, 1),
                footprint_mb=round(info.phys_footprint / _MiB, 1),
                footprint_peak_mb=round(info.lifetime_max_phys_footprint / _MiB, 1),
                disk_read_bytes=info.diskio_bytesread,
                disk_write_bytes=info.diskio_byteswritten,
            )
    elif sys.platform.startswith("linux"):
        status = _proc_kv("/proc/self/status")
        if "VmRSS" in status:
            out["rss_mb"] = round(status["VmRSS"] / 1024, 1)
        if "RssAnon" in status:
            out["footprint_mb"] = round(
                (status["RssAnon"] + status.get("VmSwap", 0)) / 1024, 1
            )
        if "VmHWM" in status:
            out["footprint_peak_mb"] = round(status["VmHWM"] / 1024, 1)
        io = _proc_kv("/proc/self/io")
        out["disk_read_bytes"] = io.get("read_bytes")
        out["disk_write_bytes"] = io.get("write_bytes")
    else:
        out["rss_mb"] = round(ru.ru_maxrss / 1024, 1)
    return out
