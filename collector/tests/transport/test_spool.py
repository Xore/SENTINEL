"""Tests for collector.transport.spool — the durable export spool (issue #32).

Replay is exercised over a real in-process gRPC server speaking the OTLP
metrics service, so the stored bytes are proven to be a request the hub
accepts — not just bytes that round-trip through SQLite.
"""
from __future__ import annotations

import asyncio
import dataclasses
import os
import threading
from concurrent import futures
from datetime import UTC, datetime, timedelta

import grpc
import pytest
from collector.store.sqlite_queue import SqliteQueue
from collector.transport.spool import (
    CONTENT_TYPE,
    GrpcSender,
    MetricSpool,
    Outcome,
    Replayer,
    ReplayPolicy,
    SpoolingMetricExporter,
    backoff_delay,
    grpc_target,
    open_spool_queue,
)
from opentelemetry.exporter.otlp.proto.common.metrics_encoder import encode_metrics
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.proto.collector.metrics.v1 import (
    metrics_service_pb2,
    metrics_service_pb2_grpc,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    InMemoryMetricReader,
    MetricExporter,
    MetricExportResult,
)

SECRET_MARKER = "payload_marker_must_not_be_logged"
T0 = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)


# ------------------------------------------------------------------ helpers


def _metrics_data(value: int = 1, name: str = SECRET_MARKER):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    provider.get_meter("test").create_counter(name).add(value, {"target_id": "gw"})
    data = reader.get_metrics_data()
    provider.shutdown()
    return data


def _payload(value: int = 1) -> bytes:
    return encode_metrics(_metrics_data(value)).SerializeToString()


def _spool(tmp_path, *, clock=lambda: T0, max_age_s: float = 3600, name="spool.sqlite3"):
    queue = SqliteQueue(str(tmp_path / name))
    return MetricSpool(
        queue, site_id="site-a", collector_id="node-1", max_age_s=max_age_s, clock=clock
    )


def _policy(**overrides) -> ReplayPolicy:
    base = ReplayPolicy(
        batch_size=10,
        poll_interval_s=0.01,
        initial_backoff_s=0.01,
        max_backoff_s=0.05,
        max_attempts=3,
    )
    return dataclasses.replace(base, **overrides)


def _replayer(spool, send, **policy) -> Replayer:
    return Replayer(spool, send, _policy(**policy), rng=lambda: 1.0, now=lambda: T0)


class _Hub(metrics_service_pb2_grpc.MetricsServiceServicer):
    """A fake OTLP receiver: records requests; `fail_with` aborts calls."""

    def __init__(self) -> None:
        self.requests: list[metrics_service_pb2.ExportMetricsServiceRequest] = []
        self.fail_with: list[grpc.StatusCode] = []
        self.lock = threading.Lock()

    def Export(self, request, context):  # noqa: N802 — gRPC method name
        with self.lock:
            if self.fail_with:
                code = self.fail_with.pop(0)
                context.abort(code, f"server detail {SECRET_MARKER}")
            self.requests.append(request)
        return metrics_service_pb2.ExportMetricsServiceResponse()


@pytest.fixture
def hub():
    servicer = _Hub()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    metrics_service_pb2_grpc.add_MetricsServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    sender = GrpcSender(f"http://127.0.0.1:{port}", None, timeout_s=5)
    yield servicer, sender, port
    sender.close()
    server.stop(grace=None)


def _closed_port_sender() -> GrpcSender:
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=1))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    server.stop(grace=None).wait()
    return GrpcSender(f"http://127.0.0.1:{port}", None, timeout_s=1)


class _Inner(MetricExporter):
    def __init__(self, result=MetricExportResult.FAILURE, exc: Exception | None = None):
        super().__init__(
            preferred_temporality={int: AggregationTemporality.DELTA},  # type: ignore[dict-item]
        )
        self.result = result
        self.exc = exc
        self.calls = 0

    def export(self, metrics_data, timeout_millis=10_000, **kwargs):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.result

    def force_flush(self, timeout_millis=10_000):
        return True

    def shutdown(self, timeout_millis=30_000, **kwargs):
        return None


# ------------------------------------------------------------------ storing


def test_store_writes_an_expiring_envelope(tmp_path):
    spool = _spool(tmp_path, max_age_s=86_400)
    payload = _payload()

    assert spool.store(payload) is True

    [envelope] = spool.queue.peek(10)
    assert envelope.payload == payload
    assert envelope.content_type == CONTENT_TYPE
    assert (envelope.site_id, envelope.collector_id) == ("site-a", "node-1")
    assert envelope.created_at == T0
    assert envelope.expires_at == T0 + timedelta(hours=24)
    assert spool.counters.get("enqueued") == 1


def test_store_rejects_a_payload_larger_than_the_spool(tmp_path):
    queue = SqliteQueue(str(tmp_path / "s.sqlite3"), max_bytes=512)
    spool = MetricSpool(queue, site_id="site-a", collector_id="node-1", max_age_s=60)

    assert spool.store(b"x" * 4096) is False
    assert queue.count() == 0
    assert spool.counters.get("dropped", "oversize") == 1


def test_store_counts_cap_evictions(tmp_path):
    queue = SqliteQueue(str(tmp_path / "s.sqlite3"), max_records=2)
    spool = MetricSpool(queue, site_id="site-a", collector_id="node-1", max_age_s=60)

    for value in range(3):
        assert spool.store(_payload(value + 1))

    assert queue.count() == 2
    assert spool.counters.get("dropped", "evicted") == 1


def test_store_on_a_broken_queue_reports_failure(tmp_path):
    spool = _spool(tmp_path)
    spool.queue.close()

    assert spool.store(_payload()) is False
    assert spool.counters.get("dropped", "store_error") == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission semantics required")
def test_open_spool_queue_creates_a_private_directory(tmp_path):
    path = tmp_path / "data" / "spool" / "metrics.sqlite3"
    queue = open_spool_queue(str(path), max_bytes=1 << 20, max_records=10)
    try:
        assert path.exists()
        assert (path.parent.stat().st_mode & 0o777) == 0o700
    finally:
        queue.close()


# ------------------------------------------------------------------ exporter


def test_successful_export_is_not_spooled(tmp_path):
    spool = _spool(tmp_path)
    exporter = SpoolingMetricExporter(_Inner(MetricExportResult.SUCCESS), spool)

    assert exporter.export(_metrics_data()) is MetricExportResult.SUCCESS
    assert spool.queue.count() == 0


def test_failed_export_is_spooled_before_success_is_reported(tmp_path):
    spool = _spool(tmp_path)
    data = _metrics_data()
    exporter = SpoolingMetricExporter(_Inner(MetricExportResult.FAILURE), spool)

    assert exporter.export(data) is MetricExportResult.SUCCESS

    [envelope] = spool.queue.peek(10)
    assert envelope.payload == encode_metrics(data).SerializeToString()
    assert spool.counters.get("export_failures", "spooled") == 1


def test_raising_inner_exporter_is_spooled(tmp_path):
    spool = _spool(tmp_path)
    exporter = SpoolingMetricExporter(_Inner(exc=RuntimeError("boom")), spool)

    assert exporter.export(_metrics_data()) is MetricExportResult.SUCCESS
    assert spool.queue.count() == 1


def test_export_that_cannot_be_spooled_reports_failure(tmp_path):
    spool = _spool(tmp_path)
    spool.queue.close()
    exporter = SpoolingMetricExporter(_Inner(MetricExportResult.FAILURE), spool)

    assert exporter.export(_metrics_data()) is MetricExportResult.FAILURE
    assert spool.counters.get("export_failures", "dropped") == 1


def test_exporter_keeps_the_inner_temporality(tmp_path):
    inner = _Inner()
    exporter = SpoolingMetricExporter(inner, _spool(tmp_path))

    # pylint: disable=protected-access
    assert exporter._preferred_temporality == inner._preferred_temporality
    assert exporter._preferred_aggregation == inner._preferred_aggregation


def test_real_otlp_exporter_failure_lands_in_the_spool(tmp_path):
    """The live path end to end: the real OTLP exporter cannot reach the hub,
    and the batch ends up stored rather than dropped."""
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=1))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    server.stop(grace=None).wait()

    spool = _spool(tmp_path)
    inner = OTLPMetricExporter(endpoint=f"127.0.0.1:{port}", insecure=True, timeout=0.5)
    exporter = SpoolingMetricExporter(inner, spool)
    try:
        assert exporter.export(_metrics_data(), timeout_millis=500) is MetricExportResult.SUCCESS
    finally:
        exporter.shutdown(timeout_millis=500)
    assert spool.queue.count() == 1


# ------------------------------------------------------------------ replay


def test_replay_delivers_the_stored_requests_over_grpc(tmp_path, hub):
    servicer, sender, _ = hub
    spool = _spool(tmp_path)
    payloads = [_payload(v) for v in (1, 2, 3)]
    for payload in payloads:
        spool.store(payload)

    assert _replayer(spool, sender).drain_batch() is Outcome.EMPTY

    # The fixed test clock gives every record the same created_at, so the
    # queue's event_id tie-break makes their relative order arbitrary.
    assert sorted(r.SerializeToString() for r in servicer.requests) == sorted(payloads)
    assert spool.queue.count() == 0
    assert spool.counters.get("replayed") == 3


def test_full_batch_asks_for_another_drain(tmp_path, hub):
    _, sender, _ = hub
    spool = _spool(tmp_path)
    for value in range(3):
        spool.store(_payload(value + 1))

    replayer = _replayer(spool, sender, batch_size=2)

    assert replayer.drain_batch() is Outcome.MORE
    assert replayer.drain_batch() is Outcome.EMPTY
    assert spool.queue.count() == 0


def test_spool_survives_a_restart(tmp_path, hub):
    servicer, sender, _ = hub
    spool = _spool(tmp_path)
    spool.store(_payload(7))
    spool.queue.close()

    reopened = _spool(tmp_path)
    _replayer(reopened, sender).drain_batch()

    assert len(servicer.requests) == 1
    assert reopened.queue.count() == 0


def test_unreachable_hub_backs_off_without_counting_attempts(tmp_path):
    spool = _spool(tmp_path)
    spool.store(_payload())
    sender = _closed_port_sender()
    try:
        for _ in range(5):  # more than max_attempts
            assert _replayer(spool, sender).drain_batch() is Outcome.BACKOFF
    finally:
        sender.close()

    [envelope] = spool.queue.peek(10)
    assert envelope.attempt_count == 0
    assert spool.queue.quarantined_count() == 0
    assert spool.counters.get("replay_failures", "unavailable") == 5


@pytest.mark.parametrize(
    "code",
    [
        grpc.StatusCode.UNAVAILABLE,
        grpc.StatusCode.RESOURCE_EXHAUSTED,
        grpc.StatusCode.UNAUTHENTICATED,
    ],
)
def test_hub_side_codes_never_count_against_the_payload(tmp_path, hub, code):
    servicer, sender, _ = hub
    servicer.fail_with = [code] * 5
    spool = _spool(tmp_path)
    spool.store(_payload())

    for _ in range(5):
        assert _replayer(spool, sender).drain_batch() is Outcome.BACKOFF

    assert spool.queue.peek(10)[0].attempt_count == 0
    assert _replayer(spool, sender).drain_batch() is Outcome.EMPTY
    assert len(servicer.requests) == 1


def test_rejected_payload_is_quarantined_and_replay_continues(tmp_path, hub):
    servicer, sender, _ = hub
    servicer.fail_with = [grpc.StatusCode.INVALID_ARGUMENT]
    spool = _spool(tmp_path)
    spool.store(_payload(1))
    spool.store(_payload(2))

    assert _replayer(spool, sender).drain_batch() is Outcome.EMPTY

    assert len(servicer.requests) == 1
    assert spool.queue.count() == 0
    assert spool.queue.quarantined_count() == 1
    assert spool.counters.get("replay_failures", "rejected") == 1
    assert spool.counters.get("dropped", "quarantined") == 1


def test_server_errors_quarantine_after_max_attempts(tmp_path, hub):
    servicer, sender, _ = hub
    servicer.fail_with = [grpc.StatusCode.INTERNAL] * 3
    spool = _spool(tmp_path)
    spool.store(_payload())
    replayer = _replayer(spool, sender, max_attempts=3)

    assert replayer.drain_batch() is Outcome.BACKOFF
    assert replayer.drain_batch() is Outcome.BACKOFF
    assert spool.queue.peek(10)[0].attempt_count == 2
    assert replayer.drain_batch() is Outcome.BACKOFF

    assert spool.queue.count() == 0
    assert spool.queue.quarantined_count() == 1
    assert spool.counters.get("replay_failures", "error") == 3


def test_non_grpc_sender_errors_count_attempts(tmp_path):
    spool = _spool(tmp_path)
    spool.store(_payload())

    def broken(_payload):
        raise ValueError("decode")

    assert _replayer(spool, broken).drain_batch() is Outcome.BACKOFF
    assert spool.queue.peek(10)[0].attempt_count == 1


def test_expired_records_are_dropped_before_sending(tmp_path, hub):
    servicer, sender, _ = hub
    spool = _spool(tmp_path, max_age_s=60)
    spool.store(_payload())
    replayer = Replayer(spool, sender, _policy(), now=lambda: T0 + timedelta(minutes=2))

    assert replayer.drain_batch() is Outcome.EMPTY

    assert servicer.requests == []
    assert spool.counters.get("dropped", "expired") == 1


def test_corrupt_row_cannot_wedge_replay(tmp_path, hub):
    servicer, sender, _ = hub
    spool = _spool(tmp_path)
    spool.store(_payload(1))
    spool.store(_payload(2))
    oldest = spool.queue.peek(1)[0].event_id
    # pylint: disable=protected-access
    spool.queue._conn.execute(
        "UPDATE queue SET envelope_blob = ? WHERE event_id = ?", (b"not-json", oldest)
    )

    assert _replayer(spool, sender).drain_batch() is Outcome.EMPTY

    assert len(servicer.requests) == 1
    assert spool.queue.quarantined_count() == 1
    assert spool.counters.get("dropped", "quarantined") == 1


def test_concurrent_enqueue_and_drain_deliver_each_record_once(tmp_path, hub):
    servicer, sender, _ = hub
    spool = _spool(tmp_path)
    replayer = _replayer(spool, sender, batch_size=5)
    total = 40
    done = threading.Event()

    def produce():
        for value in range(total):
            assert spool.store(_payload(value + 1))
        done.set()

    producer = threading.Thread(target=produce)
    producer.start()
    while not done.is_set() or spool.queue.count():
        replayer.drain_batch()
    producer.join()

    delivered = [r.SerializeToString() for r in servicer.requests]
    assert len(delivered) == total
    assert len(set(delivered)) == total


def test_replayed_partial_success_is_accepted(tmp_path):
    class _Partial(metrics_service_pb2_grpc.MetricsServiceServicer):
        def Export(self, request, context):  # noqa: N802
            response = metrics_service_pb2.ExportMetricsServiceResponse()
            response.partial_success.rejected_data_points = 1
            return response

    server = grpc.server(futures.ThreadPoolExecutor(max_workers=1))
    metrics_service_pb2_grpc.add_MetricsServiceServicer_to_server(_Partial(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    sender = GrpcSender(f"http://127.0.0.1:{port}", None, timeout_s=5)
    try:
        spool = _spool(tmp_path)
        spool.store(_payload())
        assert _replayer(spool, sender).drain_batch() is Outcome.EMPTY
        assert spool.queue.count() == 0
    finally:
        sender.close()
        server.stop(grace=None)


# ------------------------------------------------------------------ the loop


def test_backoff_grows_caps_and_jitters():
    policy = ReplayPolicy(initial_backoff_s=2, max_backoff_s=300)

    assert backoff_delay(1, policy, lambda: 1.0) == 2
    assert backoff_delay(2, policy, lambda: 1.0) == 4
    assert backoff_delay(20, policy, lambda: 1.0) == 300
    assert backoff_delay(1, policy, lambda: 0.0) == 1
    assert backoff_delay(10_000, policy, lambda: 0.5) == pytest.approx(225)


def test_backoff_resets_after_success(tmp_path):
    replayer = _replayer(_spool(tmp_path), lambda p: None)

    first = replayer.next_delay(Outcome.BACKOFF)
    second = replayer.next_delay(Outcome.BACKOFF)
    assert second > first
    assert replayer.next_delay(Outcome.EMPTY) == pytest.approx(0.01)
    assert replayer.next_delay(Outcome.BACKOFF) == first
    assert replayer.next_delay(Outcome.MORE) == 0


async def test_run_recovers_after_an_outage(tmp_path):
    spool = _spool(tmp_path)
    for value in range(3):
        spool.store(_payload(value + 1))
    delivered: list[bytes] = []
    outage = {"remaining": 4}

    class _Unavailable(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.UNAVAILABLE

    def send(payload):
        if outage["remaining"]:
            outage["remaining"] -= 1
            raise _Unavailable()
        delivered.append(payload)

    replayer = _replayer(spool, send)
    stop = asyncio.Event()
    task = asyncio.create_task(replayer.run(stop_event=stop))
    try:
        for _ in range(500):
            if len(delivered) == 3:
                break
            await asyncio.sleep(0.01)
    finally:
        stop.set()
        await task
        replayer.close()

    assert len(delivered) == 3
    assert spool.queue.count() == 0
    assert spool.queue.peek(1) == []


async def test_cancel_waits_for_the_in_flight_batch(tmp_path):
    spool = _spool(tmp_path)
    spool.store(_payload())
    entered = threading.Event()
    release = threading.Event()

    def slow_send(_payload):
        entered.set()
        release.wait(5)

    replayer = _replayer(spool, slow_send)
    task = asyncio.create_task(replayer.run(stop_event=asyncio.Event()))
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    threading.Timer(0.05, release.set).start()

    with pytest.raises(asyncio.CancelledError):
        await task
    replayer.close()

    # The send finished and was acknowledged — not left half-handled.
    assert spool.queue.count() == 0
    assert spool.counters.get("replayed") == 1


async def test_run_survives_a_failing_batch(tmp_path):
    spool = _spool(tmp_path)
    spool.queue.close()  # every batch now raises
    replayer = _replayer(spool, lambda p: None)
    stop = asyncio.Event()
    task = asyncio.create_task(replayer.run(stop_event=stop))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, 2)
    replayer.close()


# ------------------------------------------------------------------ telemetry


def test_spool_metrics_are_observable(tmp_path):
    spool = _spool(tmp_path, clock=lambda: T0 + timedelta(seconds=30))
    spool.store(_payload())
    spool.counters.add("export_failures", "spooled")
    # Rewind the stored record so it has a measurable age.
    spool._clock = lambda: T0 + timedelta(seconds=90)  # pylint: disable=protected-access

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    spool.register_metrics(provider.get_meter("test"))
    data = reader.get_metrics_data()
    provider.shutdown()

    points = {
        metric.name: list(metric.data.data_points)
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
    }
    assert points["sentinel_collector_spool_records"][0].value == 1
    assert points["sentinel_collector_spool_bytes"][0].value > 0
    assert points["sentinel_collector_spool_oldest_age_seconds"][0].value == pytest.approx(60)
    assert points["sentinel_collector_spool_enqueued_total"][0].value == 1
    [failure] = points["sentinel_collector_export_failures_total"]
    assert dict(failure.attributes) == {"reason": "spooled"}


def test_closed_queue_reports_no_gauge_points(tmp_path):
    spool = _spool(tmp_path)
    spool.queue.close()
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    spool.register_metrics(provider.get_meter("test"))
    data = reader.get_metrics_data()  # must not raise
    provider.shutdown()

    names = {
        metric.name
        for rm in (data.resource_metrics if data else [])
        for sm in rm.scope_metrics
        for metric in sm.metrics
    }
    assert "sentinel_collector_spool_records" not in names


def test_logs_never_contain_payload_or_server_text(tmp_path, hub, capsys):
    servicer, sender, _ = hub
    servicer.fail_with = [grpc.StatusCode.INVALID_ARGUMENT, grpc.StatusCode.INTERNAL]
    spool = _spool(tmp_path)
    spool.store(_payload(1))
    spool.store(_payload(2))
    replayer = _replayer(spool, sender)
    replayer.drain_batch()
    replayer.drain_batch()
    SpoolingMetricExporter(_Inner(), spool).export(_metrics_data())

    out = capsys.readouterr()
    assert "spool.rejected" in out.out
    assert SECRET_MARKER not in out.out + out.err


# ------------------------------------------------------------------ targets


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://hub.internal:4317", ("hub.internal:4317", True)),
        ("http://127.0.0.1:4317", ("127.0.0.1:4317", False)),
        ("hub.internal:4317", ("hub.internal:4317", True)),
    ],
)
def test_grpc_target(url, expected):
    assert grpc_target(url) == expected


def test_secure_sender_requires_credentials():
    with pytest.raises(ValueError):
        GrpcSender("https://hub.internal:4317", None, timeout_s=1)
