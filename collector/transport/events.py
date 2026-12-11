"""Durable collector event delivery over the OTLP Logs service."""

from __future__ import annotations

import asyncio
import contextlib
import random
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime

import structlog
from grpc import aio
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (  # pylint: disable=no-name-in-module
    ExportLogsServiceRequest,
)
from opentelemetry.proto.collector.logs.v1.logs_service_pb2_grpc import LogsServiceStub
from opentelemetry.proto.common.v1.common_pb2 import (  # pylint: disable=no-name-in-module
    AnyValue,
    InstrumentationScope,
)
from opentelemetry.proto.logs.v1.logs_pb2 import (  # pylint: disable=no-name-in-module
    LogRecord,
    ResourceLogs,
    ScopeLogs,
)

from collector.config import CollectorSettings
from collector.events.envelope import EventEnvelope, EventEnvelopeError
from collector.store.envelope import Envelope
from collector.store.sqlite_queue import QueueCapacityError, SqliteQueue
from collector.transport.mtls import load_channel_credentials
from collector.transport.spool import (
    Outcome,
    ReplayPolicy,
    backoff_delay,
    grpc_target,
    open_spool_queue,
)

log = structlog.get_logger()

_CONTENT_TYPE = "application/json; sentinel=event-envelope"
_SCOPE_NAME = "sentinel.events"
_ACK_EVENT_ID = "sentinel-event-id"
_ACK_CONTENT_HASH = "sentinel-content-sha256"
# The v1 cold-queue format requires an expiry timestamp, even for this queue.
_NO_EXPIRY = datetime.max.replace(tzinfo=UTC)


def _open_event_queue(settings: CollectorSettings) -> SqliteQueue:
    return open_spool_queue(
        settings.event_spool_path(),
        max_bytes=settings.spool.max_bytes,
        max_records=settings.spool.max_records,
        preserve_pending=True,
    )


async def _on_disk[**P, R](operation: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    """Finish an in-flight SQLite operation before shutdown can close the queue."""
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class EventExport:
    """Commit each event to its own cold queue before sending it over mTLS."""

    def __init__(
        self,
        settings: CollectorSettings,
        queue: SqliteQueue,
        channel: aio.Channel,
        policy: ReplayPolicy,
    ) -> None:
        self._settings = settings
        self.queue = queue
        self._channel = channel
        self._logs = LogsServiceStub(channel)
        self._policy = policy

    @classmethod
    async def open(cls, settings: CollectorSettings, policy: ReplayPolicy) -> EventExport:
        target, secure = grpc_target(settings.backend.url)
        if not secure:
            raise ValueError("durable event delivery requires an mTLS backend")
        credentials = await asyncio.to_thread(load_channel_credentials, settings.backend.pki_dir)
        channel = aio.secure_channel(target, credentials)
        try:
            queue = await asyncio.to_thread(_open_event_queue, settings)
        except BaseException:
            await channel.close()
            raise
        return cls(settings, queue, channel, policy)

    async def close(self) -> None:
        await self._channel.close()
        await asyncio.to_thread(self.queue.close)

    async def publish_heartbeat(self) -> None:
        """Persist one observed scheduler heartbeat, using the v1 empty payload."""
        now = datetime.now(UTC)
        event = EventEnvelope.create(
            event_type="federation.heartbeat",
            occurred_at=now,
            observed_at=now,
            site_id=self._settings.site_id,
            collector_id=self._settings.collector_id,
            payload={},
        )
        record = Envelope(
            event_id=event.event_id,
            site_id=self._settings.site_id,
            collector_id=self._settings.collector_id,
            observed_at=event.observed_at,
            created_at=now,
            expires_at=_NO_EXPIRY,
            content_type=_CONTENT_TYPE,
            payload=event.to_json_bytes(),
        )
        try:
            await _on_disk(self.queue.enqueue, record)
        except (QueueCapacityError, sqlite3.Error) as exc:
            log.error("event_spool.enqueue_failed", error_type=type(exc).__name__)

    async def _send(self, record: Envelope, event: EventEnvelope) -> bool:
        # A single record lets the receiver acknowledge the exact event in trailers.
        logs = ScopeLogs(
            scope=InstrumentationScope(name=_SCOPE_NAME),
            log_records=[LogRecord(body=AnyValue(string_value=record.payload.decode("utf-8")))],
        )
        request = ExportLogsServiceRequest(resource_logs=[ResourceLogs(scope_logs=[logs])])
        try:
            call = self._logs.Export(request, timeout=self._settings.spool.send_timeout_s)
            response = await call
            metadata = await call.trailing_metadata()
        except aio.AioRpcError as exc:
            log.warning("event_spool.send_failed", event_id=event.event_id, code=exc.code().name)
            return False
        if (
            metadata is None
            or response.HasField("partial_success")
            or metadata.get_all(_ACK_EVENT_ID) != [event.event_id]
            or metadata.get_all(_ACK_CONTENT_HASH) != [event.content_sha256]
        ):
            log.warning("event_spool.unacknowledged", event_id=event.event_id)
            return False
        return True

    async def drain_batch(self, stop_event: asyncio.Event) -> Outcome:
        batch = await _on_disk(self.queue.peek, self._policy.batch_size)
        for record in batch:
            if stop_event.is_set():
                break
            try:
                event = EventEnvelope.from_json_bytes(record.payload)
                if record.content_type != _CONTENT_TYPE or event.event_id != record.event_id:
                    raise EventEnvelopeError("document: inconsistent cold-queue record")
            except EventEnvelopeError:
                await _on_disk(self.queue.quarantine, record.event_id, "invalid_event_envelope")
                log.warning("event_spool.quarantined", event_id=record.event_id)
                continue
            if not await self._send(record, event):
                return Outcome.BACKOFF
            await _on_disk(self.queue.acknowledge, record.event_id)
        return Outcome.MORE if len(batch) == self._policy.batch_size else Outcome.EMPTY

    async def run(self, *, stop_event: asyncio.Event) -> None:
        failures = 0
        while not stop_event.is_set():
            try:
                outcome = await self.drain_batch(stop_event)
            except sqlite3.Error as exc:
                log.error("event_spool.batch_failed", error_type=type(exc).__name__)
                outcome = Outcome.BACKOFF
            if outcome is Outcome.BACKOFF:
                failures += 1
                delay = backoff_delay(failures, self._policy, random.random)
            else:
                failures = 0
                if outcome is Outcome.MORE:
                    continue
                delay = self._policy.poll_interval_s
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
