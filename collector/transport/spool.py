"""Durable export spool — keeps OTLP metric exports that the hub could not
accept, and replays them when it is reachable again (Phase 4, issue #32).

Three pieces, all around the reviewed `collector.store.SqliteQueue`:

* `MetricSpool` stores one failed export as an `Envelope` holding the
  serialized OTLP `ExportMetricsServiceRequest`, and owns the spool counters.
* `SpoolingMetricExporter` wraps the real OTLP exporter. A failed export is
  committed to the spool **before** the exporter reports success to the SDK,
  so the SDK never discards a batch that is not durably stored. It runs on
  the SDK's reader thread, never on the event loop.
* `Replayer` is the single drainer (the delivery-lease decision in #51): an
  async task that hands each batch to one dedicated worker thread, so SQLite
  and gRPC never block the event loop and no two senders can transmit the
  same envelope.

Delivery is at-least-once. A crash between a successful send and the
acknowledgement replays that request once more; the receiver deduplicates
(identical OTLP points carry identical timestamps).

Failure policy, by gRPC status of a replayed request:

* hub unavailable or throttling (`UNAVAILABLE`, `DEADLINE_EXCEEDED`,
  `RESOURCE_EXHAUSTED`, `CANCELLED`, auth/endpoint errors): stop the batch
  and back off. These say nothing about the payload, so they never count
  against an envelope — a 24-hour outage must not quarantine the backlog.
* payload rejected (`INVALID_ARGUMENT`, `OUT_OF_RANGE`): quarantine at once
  and continue with the next envelope; retrying cannot succeed.
* anything else (`INTERNAL`, `UNKNOWN`, ...): count an attempt against the
  envelope, quarantine it after `max_attempts`, and back off.

Corrupt rows are quarantined by the queue itself; expired rows are removed
before every batch. Neither can wedge replay.

Logs carry event IDs, counts and status-code names only — never payload
bytes, server error text, or credentials.
"""
from __future__ import annotations

import asyncio
import contextlib
import enum
import os
import random
import threading
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures.thread import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import grpc
import structlog
from opentelemetry.exporter.otlp.proto.common.metrics_encoder import encode_metrics
from opentelemetry.metrics import CallbackOptions, Meter, Observation
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (  # pylint: disable=no-name-in-module
    ExportMetricsServiceRequest,
)
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2_grpc import (
    MetricsServiceStub,
)
from opentelemetry.sdk.metrics.export import (
    MetricExporter,
    MetricExportResult,
    MetricsData,
)

from collector.store.envelope import Envelope
from collector.store.sqlite_queue import QueueCapacityError, SqliteQueue

log = structlog.get_logger()

CONTENT_TYPE = "application/x-protobuf; otlp=metrics"

# Payload-rejection codes: retrying the same bytes cannot succeed.
_REJECTED_CODES = frozenset({grpc.StatusCode.INVALID_ARGUMENT, grpc.StatusCode.OUT_OF_RANGE})

# Codes that describe the hub or the path to it, not the payload.
_UNAVAILABLE_CODES = frozenset(
    {
        grpc.StatusCode.UNAVAILABLE,
        grpc.StatusCode.DEADLINE_EXCEEDED,
        grpc.StatusCode.RESOURCE_EXHAUSTED,
        grpc.StatusCode.CANCELLED,
        grpc.StatusCode.UNAUTHENTICATED,
        grpc.StatusCode.PERMISSION_DENIED,
        grpc.StatusCode.NOT_FOUND,
        grpc.StatusCode.UNIMPLEMENTED,
    }
)

Sender = Callable[[bytes], None]


class _Counters:
    """Thread-safe process-lifetime counters behind the observable
    instruments. The exporter thread, the replay worker and the SDK's
    collection callback all touch them."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[tuple[str, str], int] = {}

    def add(self, name: str, reason: str = "", amount: int = 1) -> None:
        if amount <= 0:
            return
        with self._lock:
            key = (name, reason)
            self._values[key] = self._values.get(key, 0) + amount

    def get(self, name: str, reason: str = "") -> int:
        with self._lock:
            return self._values.get((name, reason), 0)

    def items(self, name: str) -> list[tuple[str, int]]:
        with self._lock:
            return [(reason, v) for (n, reason), v in self._values.items() if n == name]


class MetricSpool:
    """The durable store for failed exports, plus its telemetry."""

    def __init__(
        self,
        queue: SqliteQueue,
        *,
        site_id: str,
        collector_id: str,
        max_age_s: float,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.queue = queue
        self._site_id = site_id
        self._collector_id = collector_id
        self._max_age = timedelta(seconds=max_age_s)
        self._clock = clock
        self.counters = _Counters()

    def store(self, payload: bytes) -> bool:
        """Durably enqueue one serialized export. Returns whether it is now
        safely on disk. Blocking — call from a worker thread, never the loop."""
        now = self._clock()
        envelope = Envelope(
            event_id=str(uuid.uuid4()),
            site_id=self._site_id,
            collector_id=self._collector_id,
            observed_at=now,
            created_at=now,
            expires_at=now + self._max_age,
            content_type=CONTENT_TYPE,
            payload=payload,
        )
        evicted_before = self.queue.evicted_total()
        try:
            self.queue.enqueue(envelope)
        except QueueCapacityError:
            self.counters.add("dropped", "oversize")
            log.error("spool.store_failed", reason="oversize", payload_bytes=len(payload))
            return False
        except Exception as exc:  # disk full, I/O error, closed queue
            self.counters.add("dropped", "store_error")
            log.error("spool.store_failed", reason="store_error", error_type=type(exc).__name__)
            return False
        self.counters.add("dropped", "evicted", self.queue.evicted_total() - evicted_before)
        self.counters.add("enqueued")
        return True

    def oldest_age_s(self) -> float:
        """Age of the oldest spooled export in seconds; 0 when empty."""
        oldest = self.queue.oldest_created_at()
        if oldest is None:
            return 0.0
        return max(0.0, (self._clock() - oldest).total_seconds())

    def register_metrics(self, meter: Meter) -> None:
        """Expose the Phase 4 spool families as observable instruments. Their
        callbacks run on the SDK's collection thread, not the event loop."""

        def _gauge(fn: Callable[[], float]) -> Callable[[CallbackOptions], Iterable[Observation]]:
            def callback(_options: CallbackOptions) -> Iterable[Observation]:
                try:
                    return [Observation(fn())]
                except Exception:  # a closed or broken queue reports nothing
                    return []

            return callback

        def _counter(name: str) -> Callable[[CallbackOptions], Iterable[Observation]]:
            def callback(_options: CallbackOptions) -> Iterable[Observation]:
                return [
                    Observation(value, {"reason": reason} if reason else {})
                    for reason, value in self.counters.items(name)
                ]

            return callback

        meter.create_observable_gauge(
            "sentinel_collector_spool_records",
            callbacks=[_gauge(lambda: float(self.queue.count()))],
            description="Exports waiting in the durable spool",
            unit="1",
        )
        meter.create_observable_gauge(
            "sentinel_collector_spool_bytes",
            callbacks=[_gauge(lambda: float(self.queue.total_bytes()))],
            description="Bytes held by the durable spool",
            unit="By",
        )
        meter.create_observable_gauge(
            "sentinel_collector_spool_oldest_age_seconds",
            callbacks=[_gauge(self.oldest_age_s)],
            description="Age of the oldest spooled export (0 when empty)",
            unit="s",
        )
        meter.create_observable_gauge(
            "sentinel_collector_spool_quarantined_records",
            callbacks=[_gauge(lambda: float(self.queue.quarantined_count()))],
            description="Spooled exports held in quarantine",
            unit="1",
        )
        for name, metric, description in (
            ("enqueued", "sentinel_collector_spool_enqueued_total", "Exports written to the spool"),
            ("replayed", "sentinel_collector_spool_replayed_total", "Spooled exports delivered"),
            (
                "replay_failures",
                "sentinel_collector_spool_replay_failures_total",
                "Failed replay attempts by reason",
            ),
            ("dropped", "sentinel_collector_spool_dropped_total", "Exports lost, by reason"),
            (
                "export_failures",
                "sentinel_collector_export_failures_total",
                "Live OTLP export failures by outcome",
            ),
        ):
            meter.create_observable_counter(
                metric, callbacks=[_counter(name)], description=description, unit="1"
            )


class SpoolingMetricExporter(MetricExporter):
    """Delegates to the real exporter; on failure, spools the batch.

    Returns `SUCCESS` for a failed export only once the batch is committed to
    the spool — that is the acknowledgement the SDK acts on.
    """

    def __init__(self, inner: MetricExporter, spool: MetricSpool) -> None:
        super().__init__(
            preferred_temporality=inner._preferred_temporality,  # pylint: disable=protected-access
            preferred_aggregation=inner._preferred_aggregation,  # pylint: disable=protected-access
        )
        self._inner = inner
        self._spool = spool

    def export(
        self, metrics_data: MetricsData, timeout_millis: float = 10_000, **kwargs: Any
    ) -> MetricExportResult:
        try:
            result = self._inner.export(metrics_data, timeout_millis=timeout_millis, **kwargs)
        except Exception as exc:  # an exporter bug must not lose the batch
            log.warning("export.raised", error_type=type(exc).__name__)
            result = MetricExportResult.FAILURE
        if result is MetricExportResult.SUCCESS:
            return result

        try:
            payload = encode_metrics(metrics_data).SerializeToString()
        except Exception as exc:
            self._spool.counters.add("export_failures", "dropped")
            log.error("export.encode_failed", error_type=type(exc).__name__)
            return MetricExportResult.FAILURE
        if self._spool.store(payload):
            self._spool.counters.add("export_failures", "spooled")
            log.info("export.spooled", payload_bytes=len(payload))
            return MetricExportResult.SUCCESS
        self._spool.counters.add("export_failures", "dropped")
        return MetricExportResult.FAILURE

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        return self._inner.force_flush(timeout_millis=timeout_millis)

    def shutdown(self, timeout_millis: float = 30_000, **kwargs: Any) -> None:
        self._inner.shutdown(timeout_millis=timeout_millis, **kwargs)


class Outcome(enum.Enum):
    """What one replay batch concluded."""

    EMPTY = "empty"  # nothing (left) to send
    MORE = "more"  # a full batch went out; drain again immediately
    BACKOFF = "backoff"  # the hub is not accepting; wait before retrying


@dataclass(frozen=True)
class ReplayPolicy:
    batch_size: int = 50
    poll_interval_s: float = 5.0
    initial_backoff_s: float = 2.0
    max_backoff_s: float = 300.0
    max_attempts: int = 10


def backoff_delay(failures: int, policy: ReplayPolicy, rng: Callable[[], float]) -> float:
    """Exponential backoff capped at `max_backoff_s`, with jitter in [50%, 100%]
    so a fleet that lost the hub together does not reconnect in lockstep."""
    exponent = min(max(failures - 1, 0), 32)
    base = min(policy.max_backoff_s, policy.initial_backoff_s * (2**exponent))
    return base * (0.5 + 0.5 * rng())


class Replayer:
    """The single drainer of the spool."""

    def __init__(
        self,
        spool: MetricSpool,
        send: Sender,
        policy: ReplayPolicy,
        *,
        rng: Callable[[], float] = random.random,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._spool = spool
        self._send = send
        self._policy = policy
        self._rng = rng
        self._now = now
        # One worker: the in-process half of the single-flight guarantee.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="spool-replay")
        self._failures = 0

    def drain_batch(self) -> Outcome:
        """One oldest-first batch. Blocking — runs on the replay worker."""
        queue = self._spool.queue
        counters = self._spool.counters
        counters.add("dropped", "expired", queue.remove_expired(self._now()))
        quarantined_before = queue.quarantined_total()
        try:
            batch = queue.peek(self._policy.batch_size)
            for envelope in batch:
                if not self._deliver(envelope):
                    return Outcome.BACKOFF
        finally:
            counters.add("dropped", "quarantined", queue.quarantined_total() - quarantined_before)
        return Outcome.MORE if len(batch) == self._policy.batch_size else Outcome.EMPTY

    def _deliver(self, envelope: Envelope) -> bool:
        """Send one envelope. Returns False when the batch should stop."""
        queue = self._spool.queue
        counters = self._spool.counters
        try:
            self._send(envelope.payload)
        except grpc.RpcError as exc:
            code = exc.code() if callable(getattr(exc, "code", None)) else None
            code_name = code.name if isinstance(code, grpc.StatusCode) else "UNKNOWN"
            if code in _REJECTED_CODES:
                counters.add("replay_failures", "rejected")
                queue.quarantine(envelope.event_id, f"rejected:{code_name}")
                log.warning("spool.rejected", event_id=envelope.event_id, code=code_name)
                return True
            if code in _UNAVAILABLE_CODES:
                counters.add("replay_failures", "unavailable")
                log.info("spool.hub_unavailable", event_id=envelope.event_id, code=code_name)
                return False
            self._count_attempt(envelope, code_name)
            return False
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self._count_attempt(envelope, type(exc).__name__)
            return False
        queue.acknowledge(envelope.event_id)
        counters.add("replayed")
        return True

    def _count_attempt(self, envelope: Envelope, reason: str) -> None:
        queue = self._spool.queue
        self._spool.counters.add("replay_failures", "error")
        try:
            updated = queue.mark_attempt(envelope.event_id)
        except QueueCapacityError:
            # The bumped record no longer fits at all; it can never be stored
            # again, so it cannot be retried either.
            queue.quarantine(envelope.event_id, f"oversize:{reason}"[:64])
            return
        attempts = updated.attempt_count if updated is not None else 0
        log.warning("spool.replay_error", event_id=envelope.event_id, reason=reason,
                    attempts=attempts)
        if updated is not None and attempts >= self._policy.max_attempts:
            queue.quarantine(envelope.event_id, f"max_attempts:{reason}"[:64])

    async def _run_batch(self) -> Outcome:
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(self._executor, self.drain_batch)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # Let the in-flight batch finish, so every envelope ends either
            # acknowledged or still queued — never half-handled.
            with contextlib.suppress(Exception):
                await asyncio.wait({future})
            raise

    def next_delay(self, outcome: Outcome) -> float:
        if outcome is Outcome.BACKOFF:
            self._failures += 1
            return backoff_delay(self._failures, self._policy, self._rng)
        self._failures = 0
        return 0.0 if outcome is Outcome.MORE else self._policy.poll_interval_s

    async def run(self, *, stop_event: asyncio.Event) -> None:
        """Drain until `stop_event` is set. Never raises for a replay
        failure; a broken batch backs off like an unreachable hub."""
        while not stop_event.is_set():
            try:
                outcome = await self._run_batch()
            except Exception as exc:  # pylint: disable=broad-exception-caught
                log.error("spool.batch_failed", error_type=type(exc).__name__)
                outcome = Outcome.BACKOFF
            delay = self.next_delay(outcome)
            if delay <= 0:
                await asyncio.sleep(0)
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=delay)

    def close(self) -> None:
        """Wait for the worker to finish and release it."""
        self._executor.shutdown(wait=True)


def grpc_target(url: str) -> tuple[str, bool]:
    """`(host:port, secure)` for a backend URL, matching how the OTLP gRPC
    exporter interprets the same setting."""
    parsed = urlparse(url)
    target = parsed.netloc or url
    return target, parsed.scheme != "http"


class GrpcSender:
    """Sends a stored OTLP request over its own channel to the hub."""

    def __init__(
        self,
        url: str,
        credentials: grpc.ChannelCredentials | None,
        *,
        timeout_s: float,
    ) -> None:
        target, secure = grpc_target(url)
        if secure:
            if credentials is None:
                raise ValueError("a secure backend URL needs channel credentials")
            self._channel = grpc.secure_channel(target, credentials)
        else:
            self._channel = grpc.insecure_channel(target)
        self._stub = MetricsServiceStub(self._channel)
        self._timeout_s = timeout_s

    def __call__(self, payload: bytes) -> None:
        request = ExportMetricsServiceRequest.FromString(payload)
        response = self._stub.Export(request, timeout=self._timeout_s)
        rejected = response.partial_success.rejected_data_points
        if rejected:
            # Retrying the same points cannot change the verdict; accept and record.
            log.warning("spool.partial_success", rejected_data_points=rejected)

    def close(self) -> None:
        self._channel.close()


def open_spool_queue(
    path: str, *, max_bytes: int, max_records: int, preserve_pending: bool = False
) -> SqliteQueue:
    """Open (creating if needed) the on-disk spool. Blocking."""
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, mode=0o700, exist_ok=True)
    return SqliteQueue(
        path, max_bytes=max_bytes, max_records=max_records, preserve_pending=preserve_pending
    )


__all__ = [
    "CONTENT_TYPE",
    "GrpcSender",
    "MetricSpool",
    "Outcome",
    "ReplayPolicy",
    "Replayer",
    "SpoolingMetricExporter",
    "backoff_delay",
    "grpc_target",
    "open_spool_queue",
]
