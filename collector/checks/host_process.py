"""Linux process-presence check (host_process) — is one named process
currently running, per `/proc/<pid>/comm`.

One check instance monitors exactly one process name, mirroring the
one-instance-per-target shape of `net_icmp.py`/`net_tcp.py`/etc. — a bounded
process allow-list becomes however many instances a later registration claim
constructs, one per configured name.

Only the operator-assigned `target_id` may ever reach a metric label
(`docs/contracts/METRICS.md`): the configured process name is an operational
lookup value that stays in structured logs, never in `CheckResult.labels`.

A `found=False` scan is only reported as "not running" when every PID was
inspectable. If part of `/proc` could not be read, absence has not been
established, so the check degrades instead of asserting a false negative.

Emits `sentinel_collector_host_process_running` under `target_id`
(docs/contracts/METRICS.md, Phase 3 host families): 1 when seen, 0 only when
absence is proven, and nothing when the scan degraded. The reading is
exported only while current (`collector.checks.fresh_gauge`), so a degraded
scan ends the series instead of repeating the previous value.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import Callable
from typing import NamedTuple

import structlog
from opentelemetry.metrics import Meter

from collector.checks import BaseCheck, CheckResult, host_windows
from collector.checks.fresh_gauge import fresh_gauge
from collector.config import CollectorSettings
from collector.utils.thread_pool import run_in_thread
from collector.validation import validate_process_name, validate_target_id

log = structlog.get_logger()

DEFAULT_PROC_ROOT = "/proc"

class ProcessScan(NamedTuple):
    """Outcome of one `/proc` scan.

    `found=False` with `unreadable > 0` means the process was not seen *and*
    at least one PID could not be inspected, so absence is unproven.
    """

    found: bool
    unreadable: int


def _scan_for_process(proc_root: str, process_name: str) -> ProcessScan:
    """Scan `proc_root` for a PID whose `comm` equals `process_name`.

    A PID that vanishes between `listdir()` and the read is a normal race and
    is skipped silently. A PID that exists but cannot be read (permission,
    I/O error) is counted in `unreadable`, because it could be the process
    being looked for. Failure to list `proc_root` itself propagates.
    """
    unreadable = 0
    for entry in os.listdir(proc_root):
        if not entry.isdigit():
            continue
        comm_path = os.path.join(proc_root, entry, "comm")
        try:
            with open(comm_path, encoding="utf-8", errors="replace") as f:
                comm = f.read().strip()
        except (FileNotFoundError, NotADirectoryError, ProcessLookupError):
            continue  # the process exited mid-scan — a normal /proc race
        except OSError:
            unreadable += 1
            continue
        if comm == process_name:
            return ProcessScan(found=True, unreadable=unreadable)
    return ProcessScan(found=False, unreadable=unreadable)


class HostProcessCheck(BaseCheck):
    """Whether one named process is currently running."""

    name = "host_process"
    scan_level = 1
    interval_s = 60.0

    def __init__(
        self,
        config: CollectorSettings,
        meter: Meter | None,
        target_id: str,
        process_name: str,
        *,
        proc_root: str = DEFAULT_PROC_ROOT,
        monotonic: Callable[[], float] = time.monotonic,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        super().__init__(config, meter, semaphore=semaphore)
        self.target_id = validate_target_id(target_id)
        self._process_name = validate_process_name(process_name)
        self._proc_root = proc_root
        self._running = fresh_gauge(
            meter,
            "sentinel_collector_host_process_running",
            description="1 if the configured process is running, 0 if proven absent",
            unit="1",
            max_age_s=2 * self.interval_s,
            attributes={"target_id": self.target_id},
            monotonic=monotonic,
        )

    def is_enabled(self) -> bool:
        return super().is_enabled() and self.config.host.enabled

    def _record(self, value: float) -> None:
        self._running.record(value)

    async def run(self) -> CheckResult:
        labels = {"target_id": self.target_id}
        try:
            if sys.platform == "linux":
                scan = await run_in_thread(_scan_for_process, self._proc_root, self._process_name)
            elif sys.platform == "win32":
                found, unreadable = await run_in_thread(
                    host_windows.scan_for_process, self._process_name
                )
                scan = ProcessScan(found=found, unreadable=unreadable)
            else:
                self._running.clear()
                return CheckResult(ok=False, error=f"unsupported platform: {sys.platform}")
        except Exception as exc:  # BaseCheck.run() must never raise
            # `CancelledError` is a `BaseException`, so external cancellation
            # still propagates past this handler as the scheduler requires.
            self._running.clear()
            log.warning(
                "check.degraded",
                check=self.name,
                target_id=self.target_id,
                process=self._process_name,
                error=str(exc),
            )
            return CheckResult(
                ok=False, labels=labels, error=f"{self.target_id}: {type(exc).__name__}"
            )

        if scan.found:
            self._record(1.0)
            return CheckResult(ok=True, metrics={"process_running": 1.0}, labels=labels)

        if scan.unreadable:
            # Not observed, but not proven absent either: emit no
            # `process_running` sample rather than a possibly false zero.
            self._running.clear()
            log.warning(
                "check.degraded",
                check=self.name,
                target_id=self.target_id,
                process=self._process_name,
                unreadable_pids=scan.unreadable,
            )
            return CheckResult(
                ok=False,
                labels=labels,
                error=(
                    f"{self.target_id}: absence unproven — "
                    f"{scan.unreadable} PID(s) could not be inspected"
                ),
            )

        self._record(0.0)
        return CheckResult(
            ok=False,
            metrics={"process_running": 0.0},
            labels=labels,
            error=f"{self.target_id}: process not running",
        )
