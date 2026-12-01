"""Durable event envelope (schema_version 1) as described in docs/contracts/EVENTS.md.

This is the cross-service contract unit validated by
`docs/contracts/event-envelope.schema.json`. It is deliberately separate from
`collector.store.envelope`, which is the collector-local cold-queue record.

Producers build envelopes with `EventEnvelope.create`; consumers (and the
compatibility tests) parse bytes with `EventEnvelope.from_json_bytes`. Both paths
apply the same rules, and `content_sha256` is always derived from the payload,
never trusted from input.

Canonicalization follows RFC 8785 (JCS) and is restricted to what the Go consumer
(`backend/ingest/internal/envelope`) also implements: payload numbers must be
integers within +/-(2**53 - 1), and floats, NaN, Infinity and duplicate object
keys are rejected.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

SCHEMA_VERSION = 1
MAX_SAFE_INTEGER = 2**53 - 1

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[47][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_DNS_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_EVENT_TYPE_RE = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
_IDEMPOTENCY_KEY_RE = re.compile(r"[A-Za-z0-9._:-]{16,128}")
_TIMESTAMP_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z"
)
_SHA256_RE = re.compile(r"[a-f0-9]{64}")

_TOP_LEVEL_FIELDS = frozenset(
    {
        "schema_version",
        "event_id",
        "event_type",
        "occurred_at",
        "observed_at",
        "tenant_id",
        "site_id",
        "collector_id",
        "idempotency_key",
        "correlation_id",
        "producer",
        "content_sha256",
        "payload",
    }
)
_REQUIRED_FIELDS = frozenset(
    {
        "schema_version",
        "event_id",
        "event_type",
        "occurred_at",
        "observed_at",
        "site_id",
        "idempotency_key",
        "content_sha256",
        "payload",
    }
)
_PRODUCER_FIELDS = frozenset({"service", "version"})


class EventEnvelopeError(ValueError):
    """An event envelope violates docs/contracts/EVENTS.md or schema_version 1."""


def _check_str(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise EventEnvelopeError(f"{name} must be a string, got {type(value).__name__}")
    return value


def _check_pattern(value: object, name: str, pattern: re.Pattern[str]) -> str:
    text = _check_str(value, name)
    if not pattern.fullmatch(text):
        raise EventEnvelopeError(f"{name} does not match the contract: {text!r}")
    return text


def _check_bounded(value: object, name: str, max_length: int) -> str:
    text = _check_str(value, name)
    if not 1 <= len(text) <= max_length:
        raise EventEnvelopeError(f"{name} must be 1-{max_length} characters: got {len(text)}")
    return text


def _check_utc(value: object, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise EventEnvelopeError(f"{name} must be an aware UTC datetime: got {value!r}")
    if value.utcoffset() != UTC.utcoffset(None):
        raise EventEnvelopeError(f"{name} must be in UTC: got {value!r}")
    if value.year < 1000:
        raise EventEnvelopeError(f"{name} year must be four digits: got {value.year}")
    return value


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_timestamp(value: object, name: str) -> datetime:
    text = _check_pattern(value, name, _TIMESTAMP_RE)
    try:
        return datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError as exc:
        raise EventEnvelopeError(f"{name} is not a valid timestamp: {text!r}") from exc


def _no_float(literal: str) -> object:
    raise EventEnvelopeError(f"numbers must be integers, not {literal!r}")


def _no_constant(name: str) -> object:
    raise EventEnvelopeError(f"non-finite number {name} is not allowed")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise EventEnvelopeError(f"duplicate object key {key!r}")
        result[key] = value
    return result


_STRING_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


def _canonical_string(text: str) -> str:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise EventEnvelopeError("strings must be valid Unicode") from exc
    parts: list[str] = []
    for char in text:
        escaped = _STRING_ESCAPES.get(char)
        if escaped is not None:
            parts.append(escaped)
        elif char < " ":
            parts.append(f"\\u{ord(char):04x}")
        else:
            parts.append(char)
    return '"' + "".join(parts) + '"'


def _utf16_sort_key(key: str) -> bytes:
    """RFC 8785 sorts object members by UTF-16 code units, not by code point."""
    try:
        return key.encode("utf-16-be")
    except UnicodeEncodeError as exc:
        raise EventEnvelopeError("object keys must be valid Unicode") from exc


def canonical_json(value: object) -> str:
    """RFC 8785 (JCS) serialization for the JSON subset the envelope allows."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        if abs(value) > MAX_SAFE_INTEGER:
            raise EventEnvelopeError(f"integer {value} is outside +/-(2**53-1)")
        return str(value)
    if isinstance(value, float):
        raise EventEnvelopeError(f"numbers must be integers, not float {value!r}")
    if isinstance(value, str):
        return _canonical_string(value)
    if isinstance(value, list):
        return "[" + ",".join(canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        members: list[str] = []
        for key in sorted(value, key=_utf16_sort_key_checked):
            members.append(f"{_canonical_string(key)}:{canonical_json(value[key])}")
        return "{" + ",".join(members) + "}"
    raise EventEnvelopeError(f"not a JSON value: {type(value).__name__}")


def _utf16_sort_key_checked(key: object) -> bytes:
    if not isinstance(key, str):
        raise EventEnvelopeError(f"object keys must be strings, got {type(key).__name__}")
    return _utf16_sort_key(key)


@dataclass(frozen=True)
class Producer:
    """Optional identification of the component that created the envelope."""

    service: str
    version: str

    def __post_init__(self) -> None:
        _check_bounded(self.service, "producer.service", 64)
        _check_bounded(self.version, "producer.version", 64)


@dataclass(frozen=True)
class EventEnvelope:  # pylint: disable=too-many-instance-attributes
    """One immutable durable event. Every field is validated on construction,
    and `content_sha256` is computed from the payload here.
    """

    event_id: str
    event_type: str
    occurred_at: datetime
    observed_at: datetime
    site_id: str
    payload: dict[str, Any]
    tenant_id: str | None = None
    collector_id: str | None = None
    correlation_id: str | None = None
    producer: Producer | None = None
    content_sha256: str = field(init=False, default="")

    def __post_init__(self) -> None:
        _check_pattern(self.event_id, "event_id", _UUID_RE)
        _check_pattern(self.event_type, "event_type", _EVENT_TYPE_RE)
        if len(self.event_type) > 128:
            raise EventEnvelopeError("event_type must be at most 128 characters")
        _check_utc(self.occurred_at, "occurred_at")
        _check_utc(self.observed_at, "observed_at")
        _check_pattern(self.site_id, "site_id", _DNS_LABEL_RE)
        if self.tenant_id is not None:
            _check_pattern(self.tenant_id, "tenant_id", _DNS_LABEL_RE)
        if self.collector_id is not None:
            _check_pattern(self.collector_id, "collector_id", _DNS_LABEL_RE)
        if self.correlation_id is not None:
            _check_pattern(self.correlation_id, "correlation_id", _UUID_RE)
        if not isinstance(self.payload, dict):
            raise EventEnvelopeError("payload must be a JSON object")
        if self.producer is not None and not isinstance(self.producer, Producer):
            raise EventEnvelopeError("producer must be a Producer")
        digest = hashlib.sha256(canonical_json(self.payload).encode("utf-8")).hexdigest()
        object.__setattr__(self, "content_sha256", digest)

    @property
    def idempotency_key(self) -> str:
        """Always equal to `event_id`: the producer retries with the same ID."""
        return self.event_id

    @classmethod
    def create(  # pylint: disable=too-many-arguments
        cls,
        *,
        event_type: str,
        site_id: str,
        payload: dict[str, Any],
        occurred_at: datetime,
        collector_id: str | None = None,
        tenant_id: str | None = None,
        correlation_id: str | None = None,
        producer: Producer | None = None,
        event_id: str | None = None,
        observed_at: datetime | None = None,
    ) -> EventEnvelope:
        """Build a new envelope. The event ID is generated once here and must be
        reused for every retry of the same event.
        """
        return cls(
            event_id=event_id if event_id is not None else str(uuid.uuid4()),
            event_type=event_type,
            occurred_at=occurred_at,
            observed_at=observed_at if observed_at is not None else datetime.now(UTC),
            site_id=site_id,
            payload=payload,
            tenant_id=tenant_id,
            collector_id=collector_id,
            correlation_id=correlation_id,
            producer=producer,
        )

    def to_dict(self) -> dict[str, Any]:
        obj: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "occurred_at": _format_timestamp(self.occurred_at),
            "observed_at": _format_timestamp(self.observed_at),
            "site_id": self.site_id,
            "idempotency_key": self.idempotency_key,
            "content_sha256": self.content_sha256,
            "payload": self.payload,
        }
        if self.tenant_id is not None:
            obj["tenant_id"] = self.tenant_id
        if self.collector_id is not None:
            obj["collector_id"] = self.collector_id
        if self.correlation_id is not None:
            obj["correlation_id"] = self.correlation_id
        if self.producer is not None:
            obj["producer"] = {"service": self.producer.service, "version": self.producer.version}
        return obj

    def to_json_bytes(self) -> bytes:
        """Deterministic UTF-8 JSON: RFC 8785 member ordering, no insignificant whitespace."""
        return canonical_json(self.to_dict()).encode("utf-8")

    @classmethod
    def from_json_bytes(cls, data: bytes) -> EventEnvelope:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise EventEnvelopeError("envelope is not valid UTF-8") from exc
        try:
            obj = json.loads(
                text,
                parse_float=_no_float,
                parse_constant=_no_constant,
                object_pairs_hook=_no_duplicate_keys,
            )
        except json.JSONDecodeError as exc:
            raise EventEnvelopeError(f"envelope is not valid JSON: {exc}") from exc
        return cls.from_dict(obj)

    @classmethod
    def from_dict(cls, obj: Mapping[str, Any]) -> EventEnvelope:
        if not isinstance(obj, dict):
            raise EventEnvelopeError("envelope must be a JSON object")
        unknown = sorted(set(obj) - _TOP_LEVEL_FIELDS)
        if unknown:
            raise EventEnvelopeError(f"unknown envelope fields: {unknown}")
        missing = sorted(_REQUIRED_FIELDS - set(obj))
        if missing:
            raise EventEnvelopeError(f"missing required envelope fields: {missing}")
        version = obj["schema_version"]
        if isinstance(version, bool) or not isinstance(version, int) or version != SCHEMA_VERSION:
            raise EventEnvelopeError(f"unsupported schema_version: {version!r}")
        payload = obj["payload"]
        if not isinstance(payload, dict):
            raise EventEnvelopeError("payload must be a JSON object")

        envelope = cls(
            event_id=_check_str(obj["event_id"], "event_id"),
            event_type=_check_str(obj["event_type"], "event_type"),
            occurred_at=_parse_timestamp(obj["occurred_at"], "occurred_at"),
            observed_at=_parse_timestamp(obj["observed_at"], "observed_at"),
            site_id=_check_str(obj["site_id"], "site_id"),
            payload=payload,
            tenant_id=_optional_str(obj, "tenant_id"),
            collector_id=_optional_str(obj, "collector_id"),
            correlation_id=_optional_str(obj, "correlation_id"),
            producer=_parse_producer(obj["producer"]) if "producer" in obj else None,
        )
        _check_pattern(obj["idempotency_key"], "idempotency_key", _IDEMPOTENCY_KEY_RE)
        if obj["idempotency_key"] != envelope.idempotency_key:
            raise EventEnvelopeError("idempotency_key must equal event_id")
        _check_pattern(obj["content_sha256"], "content_sha256", _SHA256_RE)
        if obj["content_sha256"] != envelope.content_sha256:
            raise EventEnvelopeError("content_sha256 does not match the canonical payload")
        return envelope


def _optional_str(obj: Mapping[str, Any], key: str) -> str | None:
    if key not in obj:
        return None
    return _check_str(obj[key], key)


def _parse_producer(value: object) -> Producer:
    if not isinstance(value, dict):
        raise EventEnvelopeError("producer must be a JSON object")
    unknown = sorted(set(value) - _PRODUCER_FIELDS)
    if unknown:
        raise EventEnvelopeError(f"unknown producer fields: {unknown}")
    if set(value) != _PRODUCER_FIELDS:
        raise EventEnvelopeError("producer must have exactly service and version")
    return Producer(
        service=_check_str(value["service"], "producer.service"),
        version=_check_str(value["version"], "producer.version"),
    )
