"""Tests for collector.store.hot — the recent-sample hot ring buffer (#35)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    InMemoryMetricReader,
    MetricExporter,
    MetricExportResult,
)

from collector.store.hot import (
    HotBuffer,
    HotBufferExporter,
    Sample,
    main,
    register_metrics,
    samples_from,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
T0 = 1_800_000_000.0  # seconds


class _Clock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _sample(seconds: float, name: str = "sentinel_collector_icmp_loss_ratio", **attrs) -> Sample:
    return Sample(
        time_unix_nano=int(seconds * 1e9),
        name=name,
        unit="1",
        kind="gauge",
        attributes=attrs or {"target_id": "gw"},
        value=0.25,
    )


def _buffer(tmp_path, clock=None, **kwargs) -> HotBuffer:
    return HotBuffer.open_or_rebuild(str(tmp_path / "hot.lmdb"), clock=clock or _Clock(), **kwargs)


def _real_batch():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    meter = provider.get_meter("test")
    meter.create_counter("sentinel_collector_check_runs_total").add(
        3, {"check": "icmp", "outcome": "ok"}
    )
    meter.create_gauge("sentinel_collector_icmp_loss_ratio", unit="1").set(0.5, {"target_id": "gw"})
    meter.create_histogram("sentinel_collector_icmp_rtt_seconds", unit="s").record(
        0.012, {"target_id": "gw"}
    )
    data = reader.get_metrics_data()
    provider.shutdown()
    return data


# ------------------------------------------------------------------ store


def test_real_export_batch_round_trips(tmp_path):
    batch = _real_batch()
    samples = list(samples_from(batch))
    stamp = samples[0].time_unix_nano / 1e9
    buffer = _buffer(tmp_path, _Clock(stamp))

    assert buffer.append(samples) == 3

    by_name = {s.name: s for s in buffer.query()}
    assert by_name["sentinel_collector_check_runs_total"].kind == "sum"
    assert by_name["sentinel_collector_check_runs_total"].value == 3
    assert by_name["sentinel_collector_check_runs_total"].attributes == {
        "check": "icmp",
        "outcome": "ok",
    }
    assert by_name["sentinel_collector_icmp_loss_ratio"].value == 0.5
    histogram = by_name["sentinel_collector_icmp_rtt_seconds"]
    assert (histogram.kind, histogram.count, histogram.sum) == ("histogram", 1, 0.012)
    assert histogram.unit == "s"


def test_records_outside_the_window_are_pruned(tmp_path):
    clock = _Clock()
    buffer = _buffer(tmp_path, clock, window_s=1800)
    buffer.append([_sample(T0 - 2000), _sample(T0 - 100)])
    assert buffer.count() == 1

    clock.now += 1800
    buffer.append([_sample(clock.now)])
    assert [s.time_unix_nano for s in buffer.query(since_ns=0)] == [int(clock.now * 1e9)]


def test_record_cap_evicts_oldest(tmp_path):
    buffer = _buffer(tmp_path, max_records=5)
    buffer.append([_sample(T0 - 60 + i) for i in range(12)])
    times = [s.time_unix_nano for s in buffer.query()]
    assert len(times) == 5
    assert times == sorted(times)
    assert times[0] == int((T0 - 60 + 7) * 1e9)


def test_full_map_drops_old_data_instead_of_failing(tmp_path):
    buffer = _buffer(tmp_path, map_size_bytes=1024 * 1024, max_records=10_000_000)
    long_label = "x" * 300
    for batch in range(40):
        buffer.append(
            [_sample(T0 - 1000 + batch, target_id=f"{long_label}{i}") for i in range(200)]
        )
    assert 0 < buffer.count() < 40 * 200
    newest = buffer.query()[-1]
    assert newest.time_unix_nano == int((T0 - 1000 + 39) * 1e9)


def test_oversize_record_is_skipped(tmp_path):
    buffer = _buffer(tmp_path)
    assert buffer.append([_sample(T0, target_id="y" * 5000), _sample(T0)]) == 1


def test_query_filters_and_latest(tmp_path):
    buffer = _buffer(tmp_path)
    buffer.append(
        [
            _sample(T0 - 30, target_id="a"),
            _sample(T0 - 20, target_id="a"),
            _sample(T0 - 10, target_id="b"),
            _sample(T0 - 5, name="sentinel_collector_heartbeat_total", check="hb"),
        ]
    )
    assert len(buffer.query(name="sentinel_collector_icmp_loss_ratio")) == 3
    assert len(buffer.query(since_ns=int((T0 - 15) * 1e9))) == 2
    assert len(buffer.query(limit=2)) == 2
    latest = buffer.latest()
    assert len(latest) == 3
    assert latest[("sentinel_collector_icmp_loss_ratio", (("target_id", "a"),))].time_unix_nano == (
        int((T0 - 20) * 1e9)
    )


def test_buffer_survives_a_restart(tmp_path):
    buffer = _buffer(tmp_path)
    buffer.append([_sample(T0 - 1)])
    buffer.close()
    assert _buffer(tmp_path).count() == 1


def test_corrupt_buffer_is_rebuilt(tmp_path):
    path = tmp_path / "hot.lmdb"
    path.mkdir()
    (path / "data.mdb").write_bytes(b"\x00garbage" * 1000)
    (path / "unrelated.txt").write_text("keep me")

    buffer = HotBuffer.open_or_rebuild(str(path), clock=_Clock())

    assert buffer.count() == 0
    buffer.append([_sample(T0)])
    assert buffer.count() == 1
    assert (path / "unrelated.txt").read_text() == "keep me"


def test_unreadable_record_is_skipped(tmp_path):
    import lmdb  # pylint: disable=import-outside-toplevel

    buffer = _buffer(tmp_path)
    buffer.append([_sample(T0 - 2)])
    buffer.close()
    env = lmdb.open(str(tmp_path / "hot.lmdb"))
    with env.begin(write=True) as txn:
        txn.put(b"short", b"not json")
    env.close()
    assert len(_buffer(tmp_path).query(since_ns=0)) == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission semantics required")
def test_buffer_lives_in_a_private_directory(tmp_path):
    path = tmp_path / "data" / "hot.lmdb"
    HotBuffer.open_or_rebuild(str(path), clock=_Clock()).close()
    assert (path.parent.stat().st_mode & 0o777) == 0o700


# ------------------------------------------------------------------ exporter


class _Inner(MetricExporter):
    def __init__(self, result=MetricExportResult.SUCCESS):
        super().__init__()
        self.result = result
        self.calls = 0

    def export(self, metrics_data, timeout_millis=10_000, **kwargs):
        self.calls += 1
        return self.result

    def force_flush(self, timeout_millis=10_000):
        return True

    def shutdown(self, timeout_millis=30_000, **kwargs):
        return None


@pytest.mark.parametrize("result", [MetricExportResult.SUCCESS, MetricExportResult.FAILURE])
def test_exporter_records_then_delegates(tmp_path, result):
    batch = _real_batch()
    stamp = next(samples_from(batch)).time_unix_nano / 1e9
    buffer = _buffer(tmp_path, _Clock(stamp))
    inner = _Inner(result)

    assert HotBufferExporter(inner, buffer).export(batch) is result
    assert inner.calls == 1
    assert buffer.count() == 3


def test_broken_buffer_never_fails_the_export(tmp_path):
    buffer = _buffer(tmp_path)
    buffer.close()
    inner = _Inner()
    exporter = HotBufferExporter(inner, buffer)

    assert exporter.export(_real_batch()) is MetricExportResult.SUCCESS
    assert inner.calls == 1
    assert exporter.write_failures == 1


def test_gauges_are_registered(tmp_path):
    buffer = _buffer(tmp_path)
    buffer.append([_sample(T0 - 1)])
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    register_metrics(provider.get_meter("test"), buffer)
    data = reader.get_metrics_data()
    provider.shutdown()
    values = {
        m.name: m.data.data_points[0].value
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for m in sm.metrics
    }
    assert values["sentinel_collector_hot_buffer_records"] == 1
    assert values["sentinel_collector_hot_buffer_bytes"] > 0


# ------------------------------------------------------------------ CLI


def test_cli_reads_while_the_collector_writes(tmp_path):
    """A separate process reads the live buffer read-only."""
    import time  # pylint: disable=import-outside-toplevel

    writer = HotBuffer.open_or_rebuild(str(tmp_path / "hot.lmdb"))
    now = time.time()
    writer.append([_sample(now - 30, target_id="gw"), _sample(now - 10, target_id="gw")])

    completed = subprocess.run(
        [sys.executable, "-m", "collector.store.hot", "--path", str(tmp_path / "hot.lmdb"),
         "--json", "--latest"],
        capture_output=True, text=True, check=False, timeout=60,
        cwd=REPO_ROOT, env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )
    writer.close()

    assert completed.returncode == 0, completed.stderr
    [line] = completed.stdout.strip().splitlines()
    record = json.loads(line)
    assert record["name"] == "sentinel_collector_icmp_loss_ratio"
    assert record["attributes"] == {"target_id": "gw"}


def test_cli_human_output_and_filters(tmp_path, capsys):
    import time  # pylint: disable=import-outside-toplevel

    writer = HotBuffer.open_or_rebuild(str(tmp_path / "hot.lmdb"))
    now = time.time()
    writer.append(
        [_sample(now - 600), _sample(now - 30, name="sentinel_collector_heartbeat_total")]
    )
    writer.close()

    assert main(["--path", str(tmp_path / "hot.lmdb"), "--minutes", "5"]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and "sentinel_collector_heartbeat_total" in out[0]


def test_cli_without_a_buffer_fails_cleanly(tmp_path, capsys):
    assert main(["--path", str(tmp_path / "missing")]) == 1
    assert "no hot buffer" in capsys.readouterr().err
