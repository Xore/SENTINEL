"""Exercise the durable event wire contract with a real OTLP Logs RPC."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import grpc
import pytest
from collector.config import load_settings
from collector.events.envelope import EventEnvelope
from collector.transport import events
from collector.transport.events import EventExport
from collector.transport.spool import Outcome, ReplayPolicy
from grpc import aio
from jsonschema import Draft202012Validator
from opentelemetry.proto.collector.logs.v1 import logs_service_pb2, logs_service_pb2_grpc

_HEARTBEAT_SCHEMA = (
    Path(__file__).resolve().parents[3]
    / "docs/contracts/event-payloads/v1/federation.heartbeat.schema.json"
)


class _Hub(logs_service_pb2_grpc.LogsServiceServicer):
    def __init__(self) -> None:
        self.payloads: list[bytes] = []
        self.reply = "lost_ack"

    async def Export(self, request, context):  # noqa: N802 — gRPC method name
        [resource] = request.resource_logs
        [scope_logs] = resource.scope_logs
        [record] = scope_logs.log_records
        assert scope_logs.scope.name == "sentinel.events"
        payload = record.body.string_value.encode("utf-8")
        self.payloads.append(payload)
        event = EventEnvelope.from_json_bytes(payload)
        if self.reply == "lost_ack":
            await context.abort(grpc.StatusCode.UNAVAILABLE, "connection lost")
        response = logs_service_pb2.ExportLogsServiceResponse()  # pylint: disable=no-member
        if self.reply == "no_trailers":
            return response
        event_id = "wrong-id" if self.reply == "wrong_id" else event.event_id
        content_hash = "wrong-hash" if self.reply == "wrong_hash" else event.content_sha256
        context.set_trailing_metadata(
            (("sentinel-event-id", event_id), ("sentinel-content-sha256", content_hash))
        )
        if self.reply == "partial_success":
            response.partial_success.rejected_log_records = 1
        return response


@pytest.fixture
async def hub(monkeypatch, tmp_path):
    receiver = _Hub()
    server = aio.server()
    logs_service_pb2_grpc.add_LogsServiceServicer_to_server(receiver, server)
    port = server.add_secure_port("127.0.0.1:0", grpc.local_server_credentials())
    monkeypatch.setattr(
        events, "load_channel_credentials", lambda _dir: grpc.local_channel_credentials()
    )
    settings = load_settings(
        collector_id="node-1",
        site_id="site-a",
        data_dir=str(tmp_path),
        events_enabled=True,
        backend={"url": f"https://127.0.0.1:{port}"},
        spool={"max_records": 1, "max_age_s": 1, "max_attempts": 1},
    )
    await server.start()
    try:
        yield receiver, settings
    finally:
        await server.stop(0)


async def test_replays_same_envelope_after_restart_and_waits_for_durable_ack(hub):
    receiver, settings = hub
    stop_event = asyncio.Event()
    policy = ReplayPolicy(max_attempts=1)
    export = await EventExport.open(settings, policy)
    try:
        await export.publish_heartbeat()
        [record] = await asyncio.to_thread(export.queue.peek, 10)
        event = EventEnvelope.from_json_bytes(record.payload)
        assert event.event_type == "federation.heartbeat"
        assert event.event_id == event.idempotency_key == record.event_id
        assert event.collector_id == "node-1"
        assert event.site_id == "site-a"
        assert event.tenant_id is None
        assert event.payload == {}
        schema = json.loads(await asyncio.to_thread(_HEARTBEAT_SCHEMA.read_text, encoding="utf-8"))
        Draft202012Validator(schema).validate(event.payload)

        # A full event spool rejects a second publication and retains the first.
        await export.publish_heartbeat()
        assert await asyncio.to_thread(export.queue.peek, 10) == [record]
        assert await export.drain_batch(stop_event) is Outcome.BACKOFF
    finally:
        await export.close()

    export = await EventExport.open(settings, policy)
    try:
        for reply in ("no_trailers", "wrong_id", "wrong_hash", "partial_success"):
            receiver.reply = reply
            assert await export.drain_batch(stop_event) is Outcome.BACKOFF
            assert await asyncio.to_thread(export.queue.peek, 10) == [record]
        receiver.reply = "durable_ack"
        assert await export.drain_batch(stop_event) is Outcome.EMPTY
        assert await asyncio.to_thread(export.queue.count) == 0
        assert receiver.payloads == [record.payload] * 6
        await export.publish_heartbeat()
        [new_record] = await asyncio.to_thread(export.queue.peek, 10)
        assert new_record.event_id != record.event_id
    finally:
        await export.close()
