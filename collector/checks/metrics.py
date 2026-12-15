"""Keep the collector's gauge instruments bound to the active check set."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from threading import Lock
from typing import Any, cast

from opentelemetry.metrics import CallbackOptions, Meter, Observation

_GaugeCallback = Callable[[CallbackOptions], Iterable[Observation]]


class _LastValueGauge:
    """Keep the same last-value behavior as an SDK gauge within one check set."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._observations: dict[tuple[tuple[str, str], ...], Observation] = {}

    def set(self, amount: float, attributes: Mapping[str, str] | None = None) -> None:
        labels = dict(attributes or {})
        with self._lock:
            self._observations[tuple(sorted(labels.items()))] = Observation(amount, labels)

    def observe(self, _options: CallbackOptions) -> Iterable[Observation]:
        with self._lock:
            return tuple(self._observations.values())


class _CheckMeter:
    """Stage callbacks for a check set and delegate counters and histograms."""

    def __init__(self, owner: CheckMetrics) -> None:
        self._owner = owner
        self.callbacks: dict[str, list[_GaugeCallback]] = defaultdict(list)
        self._gauges: dict[str, _LastValueGauge] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._owner.meter, name)

    def create_observable_gauge(
        self,
        name: str,
        callbacks: Sequence[_GaugeCallback] = (),
        unit: str = "",
        description: str = "",
    ) -> None:
        self._owner.register(name, unit, description)
        self.callbacks[name].extend(callbacks)

    def create_gauge(self, name: str, unit: str = "", description: str = "") -> _LastValueGauge:
        if name not in self._gauges:
            gauge = _LastValueGauge()
            self.create_observable_gauge(name, [gauge.observe], unit, description)
            self._gauges[name] = gauge
        return self._gauges[name]

    @property
    def meter(self) -> Meter:
        # Checks use the Meter protocol above. They don't access the SDK type
        # or use the return value of create_observable_gauge().
        return cast(Meter, self)


class CheckMetrics:
    """Register a gauge once and dispatch to every active target's callback.

    The SDK keeps the first registered observable callback for each name.
    Switching the whole mapping also drops readings for removed targets.
    Its export thread sees one complete mapping per callback invocation.
    """

    def __init__(self, meter: Meter) -> None:
        self.meter = meter
        self._registered: set[str] = set()
        self._active: dict[str, list[_GaugeCallback]] = {}

    def stage(self) -> _CheckMeter:
        return _CheckMeter(self)

    def activate(self, staged: _CheckMeter) -> None:
        self._active = staged.callbacks

    def register(self, name: str, unit: str, description: str) -> None:
        if name in self._registered:
            return

        def observe(options: CallbackOptions) -> Iterable[Observation]:
            callbacks = self._active.get(name, ())
            return [point for callback in callbacks for point in callback(options)]

        self.meter.create_observable_gauge(
            name, callbacks=[observe], description=description, unit=unit
        )
        self._registered.add(name)
