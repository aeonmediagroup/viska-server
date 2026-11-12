"""Hourly aggregate counters; never includes audio, text or secrets."""
from __future__ import annotations

import logging
import resource
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone

log = logging.getLogger(__name__)


@dataclass
class Stats:
    sessions_total: int = 0
    errors_total: int = 0
    recent_errors: deque[dict[str, str]] = field(default_factory=lambda: deque(maxlen=5))

    def record_error(self, code: str) -> None:
        self.errors_total += 1
        self.recent_errors.appendleft({"code": code, "time": datetime.now(timezone.utc).isoformat()})

    def report(self, scheduler: object, sessions: int) -> None:
        models = getattr(scheduler, "models", {})
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        vram_proc = scheduler._nvml_process() if hasattr(scheduler, "_nvml_process") else None
        vram_free = scheduler.free_mb() if hasattr(scheduler, "free_mb") else None
        log.info("stats rss_mb=%s vram_proc_mb=%s vram_free_mb=%s gpu_models=%s parked=%s sessions_total=%s jobs_total=%s errors_total=%s queue_max=%s", round(rss / 1024 if __import__("sys").platform == "linux" else rss / 1048576), vram_proc, vram_free, sum(m.state == "gpu" for m in models.values()), sum(m.state == "cpu_parked" for m in models.values()), self.sessions_total, getattr(scheduler, "jobs_total", 0), self.errors_total, getattr(scheduler, "queue_max", 0))
