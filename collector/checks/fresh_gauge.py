"""Observable gauges that export only a *current* reading (Phase 3 host
families, docs/contracts/METRICS.md).

A synchronous OpenTelemetry gauge keeps exporting its last `set()` value on
every collection, even when nothing new was set. A check that loses its data
source would then keep publishing a stale reading that looks live. Instead,
each check keeps its latest real reading here, with the monotonic time it was
taken, and an observable gauge reports it only while it is current: recorded,
not cleared by a failed or degraded run since, and no older than `max_age_s`
(two check intervals). An observable gauge whose callback returns nothing
stops that series, so a lost reading ends the series rather than repeating.
`collector/checks/net_wifi.py` follows the same rule.

Several check instances share one metric name (one disk, interface, process
or service per instance). The SDK keeps only the first registration's
callbacks for a repeated instrument name, so each name gets one observable
gauge per meter, whose callback reports every live series registered under it.
"""
from __future__ import annotations

import math
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Mapping

from opentelemetry.metrics import CallbackOptions, Meter, Observation


class FreshReading:
    """The latest real reading of one series, reported only while current.

    `record()` runs on the event loop and the export callback on the metric
    reader's thread, so the reading and its timestamp are kept as one tuple
    that is replaced in a single assignment.
    """

    def __init__(
        self,
        *,
        max_age_s: float,
        attributes: Mapping[str, str] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if not math.isfinite(max_age_s) or max_age_s <= 0:
            raise ValueError(f"max_age_s must be a positive finite number: got {max_age_s!r}")
        self.max_age_s = float(max_age_s)
        self.attributes = dict(attributes or {})
        self._monotonic = monotonic
        self._reading: tuple[float, float] | None = None

    def record(self, value: float) -> None:
        """Store a real measurement taken now."""
        self._reading = (float(value), self._monotonic())

    def clear(self) -> None:
        """Forget the stored reading: the latest run produced no real sample."""
        self._reading = None

    def current(self) -> float | None:
        """The stored value if it is still current, else `None`."""
        reading = self._reading
        if reading is None:
            return None
        value, taken_at = reading
        if self._monotonic() - taken_at > self.max_age_s:
            return None  # stale: the check has stopped producing readings
        return value

    def observe(self) -> list[Observation]:
        value = self.current()
        return [] if value is None else [Observation(value, self.attributes)]


class _Family:
    """Every live series registered under one metric name on one meter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # Held strongly: checks are built once per process. A series whose
        # check is discarded still stops reporting once its reading ages out.
        self._series: list[FreshReading] = []

    def add(self, series: FreshReading) -> None:
        with self._lock:
            self._series.append(series)

    def callback(self, _options: CallbackOptions) -> Iterable[Observation]:
        with self._lock:
            series = tuple(self._series)
        return [observation for one in series for observation in one.observe()]


_FAMILIES: weakref.WeakKeyDictionary[Meter, dict[str, _Family]] = weakref.WeakKeyDictionary()
_FAMILIES_LOCK = threading.Lock()


def fresh_gauge(
    meter: Meter | None,
    name: str,
    *,
    description: str,
    unit: str,
    max_age_s: float,
    attributes: Mapping[str, str] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> FreshReading:
    """A new series of the observable gauge `name` on `meter`.

    The instrument is created on the first call for a given meter and name;
    later calls add their series to it. With no meter the reading is still
    kept (and testable through `current()`) but nothing is exported.
    """
    series = FreshReading(max_age_s=max_age_s, attributes=attributes, monotonic=monotonic)
    if meter is None:
        return series
    with _FAMILIES_LOCK:
        families = _FAMILIES.setdefault(meter, {})
        family = families.get(name)
        if family is None:
            family = families[name] = _Family()
            meter.create_observable_gauge(
                name, callbacks=[family.callback], description=description, unit=unit
            )
    family.add(series)
    return series
