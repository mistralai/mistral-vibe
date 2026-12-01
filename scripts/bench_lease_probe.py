"""How long reading which sessions are open takes, by lease count.

uv run python scripts/bench_lease_probe.py [--sizes 10 100 1000 5000]

Each size gets a temporary store with N lease files, of which 5 are held by
a child process through the Runtime's ``SessionLease``, as live sessions are;
the rest are unheld leftovers, as crashed sessions leave.
It times ``held_session_ids`` over every lease, then with ``only=`` naming
three sessions (what a bulk delete probes per session), and prints the
median of 50 runs of each, in milliseconds.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

from vibe.core.session.session_lease import held_session_ids

_RUNS = 50
_HELD = 5

_HOLDER = """
import sys
from pathlib import Path
from mistralai_vibe_local_harness.vibe._storage import SessionLease
leases = [SessionLease(Path(sys.argv[1]), name).acquire() for name in sys.argv[2:]]
print("held", flush=True)
sys.stdin.read()
"""


def _median_ms(run: Callable[[], object]) -> float:
    timings: list[float] = []
    for _ in range(_RUNS):
        started = time.perf_counter()
        run()
        timings.append((time.perf_counter() - started) * 1000)
    return statistics.median(timings)


def _bench(size: int) -> tuple[float, float]:
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        active = root / "active"
        active.mkdir()
        names = [f"session-{index:05d}" for index in range(size)]
        held = names[:_HELD]
        holder = subprocess.Popen(
            [sys.executable, "-c", _HOLDER, str(root), *held],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout is not None
            if holder.stdout.readline().strip() != "held":
                raise RuntimeError("the lease holder did not start")
            # After the holder: the Runtime's acquire deletes unheld leases.
            for name in names[_HELD:]:
                (active / f"{name}.lock").write_bytes(b"\0")
            listed = sum(1 for name in os.listdir(active) if name.endswith(".lock"))
            if listed != size:
                raise RuntimeError(f"expected {size} lease files, found {listed}")
            found = held_session_ids(root)
            if found != frozenset(held):
                raise RuntimeError(f"expected {sorted(held)}, read {sorted(found)}")
            only = {names[0], names[size // 2], names[-1]}
            every = _median_ms(lambda: held_session_ids(root))
            some = _median_ms(lambda: held_session_ids(root, only=only))
        finally:
            assert holder.stdin is not None
            holder.stdin.close()
            holder.wait(timeout=30)
    return every, some


def main() -> None:
    parser = argparse.ArgumentParser(
        description="How long reading which sessions are open takes."
    )
    parser.add_argument("--sizes", type=int, nargs="+", default=[10, 100, 1000, 5000])
    sizes = parser.parse_args().sizes
    print(f"{'leases':>7} {'held':>5} {'every (ms)':>11} {'only=3 (ms)':>12}")
    for size in sizes:
        every, some = _bench(size)
        print(f"{size:>7} {min(_HELD, size):>5} {every:>11.3f} {some:>12.3f}")


if __name__ == "__main__":
    main()
