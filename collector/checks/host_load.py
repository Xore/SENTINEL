"""System load average check (host_load) — wraps `os.getloadavg()`.

Not routed through the bounded executor: `getloadavg()` reads an
already-computed kernel average, not a blocking file/subprocess call.
`os.getloadavg` is POSIX-only — it doesn't exist as an attribute on Windows
Python builds (`AttributeError`) and can raise `OSError` if the load average
is otherwise unobtainable, both handled as a normal failed run.

Emits `sentinel_collector_host_load1`, `_load5` and `_load15`
(docs/contracts/METRICS.md, Phase 3 host families) only for a plausible
reading, and only while it is current (`collector.checks.fresh_gauge`): a
failed or implausible reading ends the series instead of repeating the
previous value.
"""

from __future__ import annotations

import asyncio
import math
import os
import time
from collections.abc import Callable

import structlog
from opentelemetry.metrics import Meter

from collector.checks import BaseCheck, CheckResult
from collector.checks.fresh_gauge import fresh_gauge
from collector.config import CollectorSettings

log = structlog.get_logger()


class HostLoadCheck(BaseCheck):
    """1/5/15-minute load averages."""

    name = "host_load"
    scan_level = 1
    interval_s = 30.0

    def __init__(
        self,
        config: CollectorSettings,
        meter: Meter | None,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        super().__init__(config, meter, semaphore=semaphore)
        self._gauges = tuple(
            fresh_gauge(
                meter,
                f"sentinel_collector_host_load{window}",
                description=f"{window}-minute system load average",
                unit="1",
                max_age_s=2 * self.interval_s,
                monotonic=monotonic,
            )
            for window in (1, 5, 15)
        )

    def _clear(self) -> None:
        for gauge in self._gauges:
            gauge.clear()

    def is_enabled(self) -> bool:
        return super().is_enabled() and self.config.host.enabled and self.config.host.load

    async def run(self) -> CheckResult:
        getloadavg = getattr(os, "getloadavg", None)
        if not callable(getloadavg):
            error = "os.getloadavg is unavailable on this platform"
            self._clear()
            log.warning("check.degraded", check=self.name, error=error)
            return CheckResult(ok=False, error=error)
        try:
            # Astroid resolves the Windows `os` surface, where the dynamic
            # callable is absent, despite the explicit runtime guard above.
            load1, load5, load15 = getloadavg()  # pylint: disable=not-callable
            averages = (float(load1), float(load5), float(load15))
        except Exception as exc:  # BaseCheck.run() must never raise
            # Broader than `OSError` on purpose: this is a dynamically resolved
            # callable, and an unpacking or conversion failure must still become
            # a failed run rather than escaping into the scheduler.
            self._clear()
            log.warning("check.degraded", check=self.name, error=str(exc))
            return CheckResult(ok=False, error=str(exc))

        for value in averages:
            # A load average is a non-negative finite number. NaN would silently
            # poison every downstream aggregate, so fail closed instead.
            if not math.isfinite(value) or value < 0:
                error = f"implausible load average: {value!r}"
                self._clear()
                log.warning("check.degraded", check=self.name, error=error)
                return CheckResult(ok=False, error=error)

        for gauge, value in zip(self._gauges, averages, strict=True):
            gauge.record(value)
        return CheckResult(
            ok=True,
            metrics={"load1": averages[0], "load5": averages[1], "load15": averages[2]},
            labels={},
        )
