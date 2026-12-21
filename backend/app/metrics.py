"""Small dependency-free instrumentation for truthful before/after reports."""
from __future__ import annotations

import statistics
import time
from collections import defaultdict
from contextlib import contextmanager


class Metrics:
    def __init__(self) -> None:
        self.values: dict[str, list[float]] = defaultdict(list)

    @contextmanager
    def timer(self, name: str):
        start = time.perf_counter()
        try:
            yield
        finally:
            self.values[name].append((time.perf_counter() - start) * 1000)

    def snapshot(self) -> dict[str, dict[str, float | int]]:
        report = {}
        for name, samples in self.values.items():
            ordered = sorted(samples)
            report[name] = {"count": len(samples), "p50_ms": round(statistics.median(ordered), 2), "p95_ms": round(ordered[max(0, int(len(ordered) * .95) - 1)], 2)}
        return report


metrics = Metrics()
