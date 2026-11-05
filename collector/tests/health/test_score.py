"""Tests for collector.health.score — the collector health score (#34)."""
from __future__ import annotations

import pytest
from collector.health.score import CYCLE_WINDOW, HealthMonitor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

DAY = 24 * 60 * 60.0


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _monitor(clock=None, *, remaining=60 * DAY, spool_age=None, **kwargs):
    values = {
        "heartbeat_interval_s": 30.0,
        "cycle_s": 30.0,
        "renew_before_s": 14 * DAY,
        "certificate_remaining_s": lambda: remaining,
        "spool_oldest_age_s": (lambda: spool_age) if spool_age is not None else None,
        "monotonic": clock or _Clock(),
    }
    values.update(kwargs)
    return HealthMonitor(**values)


def test_healthy_collector_scores_one():
    monitor = _monitor(spool_age=0.0)
    assert monitor.components() == {
        "heartbeat": 1.0,
        "cycle": 1.0,
        "export": 1.0,
        "certificate": 1.0,
    }
    assert monitor.score() == 1.0


@pytest.mark.parametrize(
    ("gap", "expected"),
    [(0, 1.0), (60, 1.0), (180, 0.5), (240, 0.25), (300, 0.0), (10_000, 0.0)],
)
def test_heartbeat_gap(gap, expected):
    clock = _Clock()
    monitor = _monitor(clock)
    monitor.mark_heartbeat()
    clock.now += gap
    assert monitor.components()["heartbeat"] == pytest.approx(expected)


def test_heartbeat_gap_counts_from_start_until_the_first_beat():
    clock = _Clock()
    monitor = _monitor(clock)
    clock.now += 600
    assert monitor.components()["heartbeat"] == 0.0
    monitor.mark_heartbeat()
    assert monitor.components()["heartbeat"] == 1.0


def test_cycle_overruns_over_a_sliding_window():
    monitor = _monitor()
    for _ in range(CYCLE_WINDOW // 2):
        monitor.record_cycle(31.0)
    for _ in range(CYCLE_WINDOW // 2):
        monitor.record_cycle(1.0)
    assert monitor.components()["cycle"] == pytest.approx(0.5)
    for _ in range(CYCLE_WINDOW):
        monitor.record_cycle(1.0)
    assert monitor.components()["cycle"] == 1.0


@pytest.mark.parametrize(
    ("age", "expected"),
    [(0.0, 1.0), (300.0, 1.0), (DAY / 2 + 150, 0.5), (DAY, 0.0)],
)
def test_export_backlog_age(age, expected):
    assert _monitor(spool_age=age).components()["export"] == pytest.approx(expected, abs=1e-6)


def test_export_component_is_absent_without_a_spool():
    assert "export" not in _monitor().components()


def test_unreadable_spool_is_not_a_backlog():
    def broken():
        raise RuntimeError("closed")

    monitor = _monitor(spool_oldest_age_s=broken)
    assert "export" not in monitor.components()


@pytest.mark.parametrize(
    ("remaining", "expected"),
    [(60 * DAY, 1.0), (14 * DAY, 1.0), (7 * DAY, 0.5), (0.0, 0.0), (-DAY, 0.0), (None, 0.0)],
)
def test_certificate_remaining(remaining, expected):
    assert _monitor(remaining=remaining).components()["certificate"] == pytest.approx(expected)


def test_score_is_the_worst_component():
    clock = _Clock()
    monitor = _monitor(clock, remaining=7 * DAY, spool_age=0.0)
    monitor.mark_heartbeat()
    assert monitor.score() == pytest.approx(0.5)


def test_metrics_are_exported_with_bounded_labels():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monitor = _monitor(remaining=7 * DAY, spool_age=0.0)
    monitor.register_metrics(provider.get_meter("test"))
    data = reader.get_metrics_data()
    provider.shutdown()

    points = {
        metric.name: list(metric.data.data_points)
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
    }
    assert points["sentinel_collector_health_score"][0].value == pytest.approx(0.5)
    components = {
        dict(p.attributes)["component"]: p.value
        for p in points["sentinel_collector_health_component_score"]
    }
    assert set(components) == {"heartbeat", "cycle", "export", "certificate"}
    assert points["sentinel_collector_certificate_expiry_seconds"][0].value == pytest.approx(
        7 * DAY
    )


def test_missing_certificate_reports_no_expiry_point():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    _monitor(remaining=None).register_metrics(provider.get_meter("test"))
    data = reader.get_metrics_data()
    provider.shutdown()
    names = {
        metric.name
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
        if list(metric.data.data_points)
    }
    assert "sentinel_collector_certificate_expiry_seconds" not in names
    assert "sentinel_collector_health_score" in names
