"""Fixtures for asserting on what a check actually exports.

`exported` is a real SDK `MeterProvider` read by an `InMemoryMetricReader`,
so tests see the points a collection would send to the hub (including that an
observable gauge whose callback returns nothing exports no point), not the
calls a check made on a fake instrument.
"""
from __future__ import annotations

from collections.abc import Iterator

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint


class ExportedMetrics:
    """A meter plus a way to run one collection and read its points."""

    def __init__(self) -> None:
        self.reader = InMemoryMetricReader()
        self.provider = MeterProvider(metric_readers=[self.reader])
        self.meter = self.provider.get_meter("test")
        self.units: dict[str, str] = {}

    def collect(self) -> dict[str, list[tuple[float, dict[str, str]]]]:
        """Run one collection: `{metric name: [(value, attributes), ...]}`.

        A metric with no point in this collection is absent from the result.
        """
        data = self.reader.get_metrics_data()
        out: dict[str, list[tuple[float, dict[str, str]]]] = {}
        if data is None:
            return out
        for resource_metrics in data.resource_metrics:
            for scope_metrics in resource_metrics.scope_metrics:
                for metric in scope_metrics.metrics:
                    points = [
                        (point.value, {k: str(v) for k, v in (point.attributes or {}).items()})
                        for point in metric.data.data_points
                        if isinstance(point, NumberDataPoint)
                    ]
                    if points:
                        self.units[metric.name] = metric.unit or ""
                        out[metric.name] = points
        return out

    def points(self, name: str) -> list[tuple[float, dict[str, str]]]:
        """One collection's points for `name`; `[]` if it exported none."""
        return self.collect().get(name, [])


class Clock:
    """A settable monotonic clock for freshness tests."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture(name="exported")
def _exported() -> Iterator[ExportedMetrics]:
    metrics = ExportedMetrics()
    yield metrics
    metrics.provider.shutdown()


@pytest.fixture(name="clock")
def _clock() -> Clock:
    return Clock()
