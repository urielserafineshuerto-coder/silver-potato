"""Real-time & historical telemetry, latency percentiles, and cross-platform metrics (Section 13)."""

from __future__ import annotations

import collections
import math
import os
import threading
import time
import tracemalloc
from typing import Any, Deque, Dict


class LatencyHistogram:
    """Bounded ring buffer computing exact p50 / p95 / p99 in milliseconds."""

    def __init__(self, max_samples: int = 4096) -> None:
        self._samples: Deque[float] = collections.deque(maxlen=max_samples)
        self._lock = threading.Lock()

    def record(self, value_ms: float) -> None:
        if not math.isfinite(value_ms):
            return
        clamped = 0.0 if value_ms < 0.0 else float(value_ms)
        with self._lock:
            self._samples.append(clamped)

    def percentiles(self) -> dict[str, float]:
        with self._lock:
            if not self._samples:
                return {"count": 0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}
            s = sorted(self._samples)
        n = len(s)
        def pct(p: float) -> float:
            idx = min(n - 1, max(0, int(round((p / 100.0) * (n - 1)))))
            return round(s[idx], 4)
        return {
            "count": n,
            "p50": pct(50.0),
            "p95": pct(95.0),
            "p99": pct(99.0),
            "max": round(s[-1], 4),
        }


class TelemetryRegistry:
    """Centralized counters, histograms, and process health snapshot."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.counters: Dict[str, int] = collections.defaultdict(int)
        self.by_classification: Dict[str, int] = collections.defaultdict(int)
        self.by_reason: Dict[str, int] = collections.defaultdict(int)
        self.gauges: Dict[str, float] = {}
        self.update_latency_ms = LatencyHistogram()
        self.detection_latency_ms = LatencyHistogram()
        self.started_at = time.time()

    def inc(self, name: str, delta: int = 1) -> None:
        with self._lock:
            self.counters[name] += delta

    def inc_classification(self, cls: str) -> None:
        with self._lock:
            self.by_classification[cls] += 1

    def inc_reason(self, reason: str) -> None:
        with self._lock:
            self.by_reason[reason] += 1

    def set_gauge(self, name: str, value: float) -> None:
        with self._lock:
            self.gauges[name] = value

    def snapshot(self) -> dict[str, Any]:
        mem_kb = 0.0
        if tracemalloc.is_tracing():
            current, _ = tracemalloc.get_traced_memory()
            mem_kb = round(current / 1024.0, 2)
        with self._lock:
            prefilter = self.counters.get("prefilter_runs", 0)
            full_val = self.counters.get("full_validation_runs", 0)
            ratio = (full_val / prefilter) if prefilter > 0 else 0.0
            return {
                "uptime_s": round(time.time() - self.started_at, 2),
                "counters": dict(self.counters),
                "by_classification": dict(self.by_classification),
                "by_reason": dict(self.by_reason),
                "gauges": dict(self.gauges),
                "filter_pass_rate": round(ratio, 4),
                "update_latency_ms": self.update_latency_ms.percentiles(),
                "detection_latency_ms": self.detection_latency_ms.percentiles(),
                "python_traced_mem_kb": mem_kb,
                "pid": os.getpid(),
            }
