"""Disk usage check (host_disk) — `shutil.disk_usage` used-ratio for one
configured mount path. Portable (works on Linux/Windows/macOS), unlike the
other host checks in this claim that read Linux-specific `/proc` files.

Emits `sentinel_collector_host_disk_used_ratio` with the operator-assigned
`target_id` (docs/contracts/METRICS.md, Phase 3 host families; issue #50)
only while the latest reading is current (`collector.checks.fresh_gauge`): a
failed read ends the series instead of repeating the previous value.
"""
from __future__ import annotations

import asyncio
import shutil
import time
from collections.abc import Callable

import structlog
from opentelemetry.metrics import Meter

from collector.checks import BaseCheck, CheckResult
from collector.checks.fresh_gauge import fresh_gauge
from collector.config import CollectorSettings
from collector.utils.thread_pool import run_in_thread
from collector.validation import validate_mount_path, validate_target_id

log = structlog.get_logger()

DEFAULT_DISK_PATH = "/"
DEFAULT_DISK_TARGET_ID = "root"


def _disk_used_ratio(path: str) -> float:
    """Used ratio for `path`, failing closed on impossible usage figures.

    `shutil.disk_usage` is a `statvfs`/`GetDiskFreeSpaceEx` wrapper, so bad
    values mean a broken filesystem or a lying container runtime — not a
    number worth clamping into range.
    """
    usage = shutil.disk_usage(path)
    if usage.total <= 0:
        raise ValueError(f"non-positive disk total: {usage.total}")
    if usage.used < 0:
        raise ValueError(f"negative disk used: {usage.used}")
    if usage.used > usage.total:
        raise ValueError(f"disk used {usage.used} exceeds total {usage.total}")
    return usage.used / usage.total


class HostDiskCheck(BaseCheck):
    """Disk used-ratio for one configured mount path, labelled by the
    operator-assigned `target_id` (issue #50) — never by the path."""

    name = "host_disk"
    scan_level = 1
    interval_s = 60.0

    def __init__(
        self,
        config: CollectorSettings,
        meter: Meter | None,
        *,
        path: str = DEFAULT_DISK_PATH,
        target_id: str = DEFAULT_DISK_TARGET_ID,
        monotonic: Callable[[], float] = time.monotonic,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        super().__init__(config, meter, semaphore=semaphore)
        self.path = validate_mount_path(path)
        self.target_id = validate_target_id(target_id)
        self._used_ratio = fresh_gauge(
            meter,
            "sentinel_collector_host_disk_used_ratio",
            description="Filesystem used ratio for one configured mount",
            unit="1",
            max_age_s=2 * self.interval_s,
            attributes={"target_id": self.target_id},
            monotonic=monotonic,
        )

    def is_enabled(self) -> bool:
        return super().is_enabled() and self.config.host.enabled

    async def run(self) -> CheckResult:
        try:
            used_ratio = await run_in_thread(_disk_used_ratio, self.path)
        except Exception as exc:  # BaseCheck.run() must never raise
            # `CancelledError` is a `BaseException`, so external cancellation
            # still propagates past this handler as the scheduler requires.
            self._used_ratio.clear()
            log.warning("check.degraded", check=self.name, path=self.path, error=str(exc))
            # The full message (which may embed the mount path) stays in the
            # structured log; the result carries only the exception type.
            return CheckResult(ok=False, error=type(exc).__name__)

        self._used_ratio.record(used_ratio)
        return CheckResult(
            ok=True,
            metrics={"disk_used_ratio": used_ratio},
            labels={"target_id": self.target_id},
        )
