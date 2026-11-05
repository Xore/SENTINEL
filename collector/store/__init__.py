"""Crash-safe local storage for telemetry pending delivery.

`envelope.Envelope` is the immutable, versioned unit stored; `sqlite_queue.SqliteQueue`
is the durable disk-backed cold queue that holds them;
`collector.transport.spool` is the transport integration that fills and
drains it.
"""
from __future__ import annotations

from collector.store.envelope import ENVELOPE_VERSION, Envelope, EnvelopeError
from collector.store.sqlite_queue import QueueCapacityError, SqliteQueue

__all__ = [
    "ENVELOPE_VERSION",
    "Envelope",
    "EnvelopeError",
    "QueueCapacityError",
    "SqliteQueue",
]
