"""Linux memory utilization check (host_memory) — reads `/proc/meminfo` for
an instantaneous used-ratio snapshot (no delta needed, unlike CPU jiffies).

Emits `sentinel_collector_host_memory_used_ratio` (docs/contracts/METRICS.md,
Phase 3 host families) only while the latest reading is current
(`collector.checks.fresh_gauge`): a failed read ends the series instead of
repeating the previous value.
"""
from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Callable

import structlog
from opentelemetry.metrics import Meter

from collector.checks import BaseCheck, CheckResult, host_windows
from collector.checks.fresh_gauge import fresh_gauge
from collector.config import CollectorSettings
from collector.utils.thread_pool import run_in_thread

log = structlog.get_logger()

DEFAULT_MEMINFO_PATH = "/proc/meminfo"


def _parse_meminfo(text: str) -> dict[str, int]:
    """Parse `/proc/meminfo` into a `{field: kB}` mapping.

    Fails closed: raises `ValueError` if a line's value isn't a leading integer
    or is negative. A memory quantity cannot be negative, so accepting one
    would only serve to produce a believable-looking ratio from broken input.
    """
    fields: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        parts = rest.split()
        if not parts:
            continue
        try:
            value = int(parts[0])
        except ValueError as exc:
            raise ValueError(f"non-integer /proc/meminfo value: {line!r}") from exc
        if value < 0:
            raise ValueError(f"negative /proc/meminfo value: {line!r}")
        fields[key.strip()] = value
    return fields


def _read_meminfo(path: str) -> dict[str, int]:
    with open(path, encoding="ascii") as f:
        return _parse_meminfo(f.read())


def _total_and_available(fields: dict[str, int]) -> tuple[int, int]:
    """`(MemTotal, available)` in kB from parsed `/proc/meminfo`, falling
    back to Free+Buffers+Cached on kernels without `MemAvailable`."""
    if "MemTotal" not in fields:
        raise ValueError("/proc/meminfo missing MemTotal")
    if "MemAvailable" in fields:
        return fields["MemTotal"], fields["MemAvailable"]
    available = fields.get("MemFree", 0) + fields.get("Buffers", 0) + fields.get("Cached", 0)
    return fields["MemTotal"], available


class HostMemoryCheck(BaseCheck):
    """Memory used-ratio from `/proc/meminfo`.

    Prefers the kernel's own `MemAvailable` estimate (accounts for
    reclaimable cache, unlike a naive `MemFree` reading); falls back to
    `MemFree + Buffers + Cached` on kernels too old to report it.
    """

    name = "host_memory"
    scan_level = 1
    interval_s = 30.0

    def __init__(
        self,
        config: CollectorSettings,
        meter: Meter | None,
        *,
        meminfo_path: str = DEFAULT_MEMINFO_PATH,
        monotonic: Callable[[], float] = time.monotonic,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        super().__init__(config, meter, semaphore=semaphore)
        self._meminfo_path = meminfo_path
        self._used_ratio = fresh_gauge(
            meter,
            "sentinel_collector_host_memory_used_ratio",
            description="Host memory used ratio (1 - MemAvailable/MemTotal)",
            unit="1",
            max_age_s=2 * self.interval_s,
            monotonic=monotonic,
        )

    def is_enabled(self) -> bool:
        return super().is_enabled() and self.config.host.enabled and self.config.host.memory

    async def run(self) -> CheckResult:
        try:
            if sys.platform == "linux":
                total, available = _total_and_available(
                    await run_in_thread(_read_meminfo, self._meminfo_path)
                )
            elif sys.platform == "win32":
                total, available = await run_in_thread(host_windows.read_memory)
            else:
                self._used_ratio.clear()
                return CheckResult(ok=False, error=f"unsupported platform: {sys.platform}")
            if total <= 0:
                raise ValueError(f"non-positive total memory: {total}")
            if available > total:
                # Impossible on a healthy host; clamping it to a 0.0 used
                # ratio would report a comfortably idle host instead of a
                # broken reading.
                raise ValueError(f"available memory {available} exceeds total {total}")
        except Exception as exc:  # BaseCheck.run() must never raise
            # `CancelledError` is a `BaseException`, so external cancellation
            # still propagates past this handler as the scheduler requires.
            self._used_ratio.clear()
            log.warning("check.degraded", check=self.name, error=str(exc))
            # The full message can embed the configured path and raw file
            # content, so it stays in the structured log; the result carries
            # only the bounded exception type.
            return CheckResult(ok=False, error=type(exc).__name__)

        used_ratio = 1.0 - (available / total)
        self._used_ratio.record(used_ratio)
        return CheckResult(ok=True, metrics={"memory_used_ratio": used_ratio}, labels={})
