"""`collector.checks.fresh_gauge`: observable gauges that export only a
current reading (Phase 3 host families, docs/contracts/METRICS.md)."""
from __future__ import annotations

import math

import pytest
from collector.checks.fresh_gauge import FreshReading, fresh_gauge


def _gauge(meter, clock, *, attributes=None, max_age_s=60.0, name="g"):
    return fresh_gauge(
        meter,
        name,
        description="test gauge",
        unit="1",
        max_age_s=max_age_s,
        attributes=attributes,
        monotonic=clock,
    )


class TestFreshReading:
    def test_nothing_until_recorded(self, clock):
        assert FreshReading(max_age_s=10, monotonic=clock).current() is None

    def test_record_clear_and_age(self, clock):
        series = FreshReading(max_age_s=10, monotonic=clock)
        series.record(3)
        assert series.current() == 3.0
        clock.now += 10
        assert series.current() == 3.0  # exactly max_age_s old is still current
        clock.now += 0.001
        assert series.current() is None
        series.record(4)
        assert series.current() == 4.0
        series.clear()
        assert series.current() is None

    @pytest.mark.parametrize("max_age_s", [0, -1, math.inf, math.nan])
    def test_rejects_unusable_max_age(self, max_age_s):
        with pytest.raises(ValueError, match="max_age_s"):
            FreshReading(max_age_s=max_age_s)


class TestFreshGauge:
    def test_without_a_meter_the_reading_is_still_kept(self, clock):
        series = _gauge(None, clock)
        series.record(1)
        assert series.current() == 1.0

    def test_exports_only_a_current_reading(self, exported, clock):
        series = _gauge(exported.meter, clock, attributes={"target_id": "a"})
        assert not exported.points("g")

        series.record(5)
        assert exported.points("g") == [(5.0, {"target_id": "a"})]
        assert exported.points("g") == [(5.0, {"target_id": "a"})]
        assert exported.units["g"] == "1"

        series.clear()
        assert not exported.points("g")

        series.record(6)
        clock.now += 61
        assert not exported.points("g")

    def test_series_on_one_name_share_one_instrument(self, exported, clock):
        """The SDK keeps only the first callback registered under a repeated
        instrument name, so every series must reach the hub through one."""
        first = _gauge(exported.meter, clock, attributes={"target_id": "a"})
        second = _gauge(exported.meter, clock, attributes={"target_id": "b"})
        first.record(1)
        second.record(2)
        assert sorted(exported.points("g"), key=lambda p: p[0]) == [
            (1.0, {"target_id": "a"}),
            (2.0, {"target_id": "b"}),
        ]

        first.clear()
        assert exported.points("g") == [(2.0, {"target_id": "b"})]

    def test_instrument_is_created_once_per_meter_and_name(self, clock):
        created: list[str] = []

        class _Meter:
            # pylint: disable-next=unused-argument
            def create_observable_gauge(self, name, callbacks=None, description=None, unit=None):
                created.append(name)

        meter = _Meter()
        for _ in range(3):
            _gauge(meter, clock)
        _gauge(meter, clock, name="other")
        _gauge(_Meter(), clock)
        assert created == ["g", "other", "g"]

    def test_a_discarded_series_still_ages_out(self, exported, clock):
        series = _gauge(exported.meter, clock)
        series.record(1)
        del series
        assert exported.points("g") == [(1.0, {})]
        clock.now += 61
        assert not exported.points("g")
