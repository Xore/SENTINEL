"""Collector health score (#34): one 0.0-1.0 gauge an operator can alert on,
plus the components that explain it.

Each component maps one self-observed signal onto [0, 1] (1 = healthy):

* `heartbeat` — time since the scheduler last ran the heartbeat check,
  against its interval. 1 up to 2 intervals late, falling linearly to 0 at
  10 intervals. A wedged scheduler shows up here even though this gauge is
  computed on the SDK's collection thread, not the event loop.
* `cycle` — share of the last `CYCLE_WINDOW` scheduler cycles that took
  longer than the cycle period (an overrun delays every check).
* `export` — age of the oldest export waiting in the durable spool: 1 below
  5 minutes, falling linearly to 0 at the spool's maximum age (when data is
  about to be dropped). Absent when the spool is disabled.
* `certificate` — time left on the mTLS leaf: 1 outside the renewal window,
  falling linearly to 0 at expiry; 0 when there is no readable certificate.

`sentinel_collector_health_score` is the **minimum** of the components that
are present: one failing signal is enough to call the collector unhealthy,
and the component gauge names which one. eBPF capture is not part of the
collector yet; when it is, it joins as another component.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Iterable

from opentelemetry.metrics import CallbackOptions, Meter, Observation

COMPONENTS = ("heartbeat", "cycle", "export", "certificate")
CYCLE_WINDOW = 20
HEARTBEAT_OK_INTERVALS = 2.0
HEARTBEAT_DEAD_INTERVALS = 10.0
EXPORT_OK_AGE_S = 5 * 60.0


def _linear(value: float, good: float, bad: float) -> float:
    """1 at or below `good`, 0 at or beyond `bad`, linear between."""
    if value <= good:
        return 1.0
    if value >= bad:
        return 0.0
    return 1.0 - (value - good) / (bad - good)


class HealthMonitor:  # pylint: disable=too-many-instance-attributes
    """Collects the signals and computes the score. Thread-safe: the
    scheduler records into it on the event loop, the SDK reads it on its
    collection thread."""

    def __init__(
        self,
        *,
        heartbeat_interval_s: float,
        cycle_s: float,
        renew_before_s: float,
        certificate_remaining_s: Callable[[], float | None],
        spool_oldest_age_s: Callable[[], float | None] | None = None,
        spool_max_age_s: float = 24 * 60 * 60,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._monotonic = monotonic
        self._heartbeat_interval_s = heartbeat_interval_s
        self._cycle_s = cycle_s
        self._renew_before_s = renew_before_s
        self._certificate_remaining_s = certificate_remaining_s
        self._spool_oldest_age_s = spool_oldest_age_s
        self._spool_max_age_s = spool_max_age_s
        # Until the first heartbeat, measure the gap from start-up.
        self._last_heartbeat = monotonic()
        self._cycles: deque[bool] = deque(maxlen=CYCLE_WINDOW)

    # -------------------------------------------------------------- signals

    def mark_heartbeat(self) -> None:
        with self._lock:
            self._last_heartbeat = self._monotonic()

    def record_cycle(self, elapsed_s: float) -> None:
        with self._lock:
            self._cycles.append(elapsed_s > self._cycle_s)

    # -------------------------------------------------------------- score

    def components(self) -> dict[str, float]:
        with self._lock:
            gap = self._monotonic() - self._last_heartbeat
            overruns = sum(self._cycles)
            cycles = len(self._cycles)
        interval = self._heartbeat_interval_s
        result = {
            "heartbeat": _linear(
                gap, HEARTBEAT_OK_INTERVALS * interval, HEARTBEAT_DEAD_INTERVALS * interval
            ),
            "cycle": 1.0 - overruns / cycles if cycles else 1.0,
        }
        if self._spool_oldest_age_s is not None:
            try:
                age = self._spool_oldest_age_s()
            except Exception:  # pylint: disable=broad-exception-caught
                age = None  # an unreadable spool is not evidence of a backlog
            if age is not None:
                result["export"] = _linear(age, EXPORT_OK_AGE_S, self._spool_max_age_s)
        remaining = self._certificate_remaining_s()
        result["certificate"] = (
            0.0
            if remaining is None
            else min(1.0, max(0.0, remaining / self._renew_before_s))
        )
        return result

    def score(self) -> float:
        return min(self.components().values())

    # -------------------------------------------------------------- export

    def register_metrics(self, meter: Meter) -> None:
        def _score(_options: CallbackOptions) -> Iterable[Observation]:
            return [Observation(self.score())]

        def _components(_options: CallbackOptions) -> Iterable[Observation]:
            return [
                Observation(value, {"component": name})
                for name, value in self.components().items()
            ]

        def _expiry(_options: CallbackOptions) -> Iterable[Observation]:
            remaining = self._certificate_remaining_s()
            return [] if remaining is None else [Observation(remaining)]

        meter.create_observable_gauge(
            "sentinel_collector_health_score",
            callbacks=[_score],
            description="Collector self-assessed health, 0 (failing) to 1 (healthy)",
            unit="1",
        )
        meter.create_observable_gauge(
            "sentinel_collector_health_component_score",
            callbacks=[_components],
            description="Health score component, 0 (failing) to 1 (healthy)",
            unit="1",
        )
        meter.create_observable_gauge(
            "sentinel_collector_certificate_expiry_seconds",
            callbacks=[_expiry],
            description="Seconds until the mTLS client certificate expires",
            unit="s",
        )
