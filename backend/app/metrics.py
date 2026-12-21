"""Bounded, process-local HTTP measurements; no URLs or query strings stored."""
import math
import statistics
import threading
import time
from collections import defaultdict, deque


class Metrics:
    def __init__(self, max_samples: int = 1000):
        self.max_samples = max_samples
        self.values = defaultdict(lambda: deque(maxlen=max_samples))
        self.lock = threading.Lock()

    def observe(self, route: str, elapsed_ms: float, response_bytes: int, status: int):
        with self.lock:
            self.values[route].append((elapsed_ms, response_bytes, status))

    def snapshot(self):
        with self.lock:
            data = {key: list(values) for key, values in self.values.items()}
        result = {}
        for route, samples in data.items():
            times = sorted(sample[0] for sample in samples)
            sizes = sorted(sample[1] for sample in samples)
            result[route] = {"samples": len(samples), "p50_ms": round(statistics.median(times), 2), "p95_ms": round(times[math.ceil(len(times) * .95) - 1], 2), "p50_response_bytes": statistics.median(sizes), "p95_response_bytes": sizes[math.ceil(len(sizes) * .95) - 1], "errors_5xx": sum(status >= 500 for _, _, status in samples)}
        return {"scope": "per-process rolling window; resets on restart", "max_samples_per_route": self.max_samples, "routes": result}


metrics = Metrics()


class RequestMetricsMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started, size, status = time.perf_counter(), 0, 500

        async def measured_send(message):
            nonlocal size, status
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                size += len(message.get("body", b""))
            await send(message)

        try:
            await self.app(scope, receive, measured_send)
        finally:
            route_path = getattr(scope.get("route"), "path", "unmatched")
            method = scope["method"] if scope["method"] in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"} else "OTHER"
            metrics.observe(f"{method} {route_path}", (time.perf_counter() - started) * 1000, size, status)
