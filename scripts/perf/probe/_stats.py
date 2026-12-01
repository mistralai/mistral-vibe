"""Percentiles of one interval's samples and a log histogram for whole-run percentiles."""

from __future__ import annotations

from collections.abc import Sequence
import math


def pct(sorted_values: Sequence[float], p: float) -> float | None:
    if not sorted_values:
        return None
    return round(
        sorted_values[min(len(sorted_values) - 1, int(len(sorted_values) * p))], 3
    )


class Histogram:
    """Millisecond values in log buckets (about 5% wide) from 0.01 ms up; for whole-run p50/p99."""

    _LOW = 0.01
    _RATIO = 1.05

    def __init__(self) -> None:
        self.counts: dict[int, int] = {}
        self.n = 0
        self.max = 0.0
        self.total = 0.0

    def add_all(self, values: Sequence[float]) -> None:
        counts = self.counts
        scale = 1 / math.log(self._RATIO)
        for v in values:
            b = int(math.log(v / self._LOW) * scale) if v > self._LOW else -1
            counts[b] = counts.get(b, 0) + 1
            self.total += v
            self.max = max(self.max, v)
        self.n += len(values)

    def quantile(self, p: float) -> float | None:
        if not self.n:
            return None
        rank = p * self.n
        seen = 0
        for b in sorted(self.counts):
            seen += self.counts[b]
            if seen > rank:
                return round(0.0 if b < 0 else self._LOW * self._RATIO ** (b + 0.5), 3)
        return round(self.max, 3)

    def summary(self) -> dict[str, float | int | None]:
        return {
            "n": self.n,
            "p50_ms": self.quantile(0.5),
            "p99_ms": self.quantile(0.99),
            "max_ms": round(self.max, 3),
            "mean_ms": round(self.total / self.n, 3) if self.n else None,
        }
