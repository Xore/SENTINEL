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
integers within +/-(2**53 - 1), and floats, NaN, Infinity, duplicate object
member names and lone surrogate escapes are rejected.

Every error message starts with the field it concerns, `<field>: <reason>`, or
with `document:` or `payload:` for whole-document and payload defects. Messages
never repeat a rejected value or an attacker-chosen member name.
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
MAX_PAYLOAD_DEPTH = 64
MAX_SAFE_INTEGER = 2**53 - 1

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[47][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_DNS_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_EVENT_TYPE_RE = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
_IDEMPOTENCY_KEY_RE = re.compile(r"[A-Za-z0-9._:-]{16,128}")
_TIMESTAMP_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z"
)
_SHA256_RE = re.compile(r"[a-f0-9]{64}")
# Every backslash escape in a JSON text: `\uXXXX`, or a single escaped character.
_ESCAPE_RE = re.compile(r"\\(u[0-9a-fA-F]{4}|.)", re.DOTALL)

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


class _NonIntegerNumber:
    """Placeholder for a float or non-finite literal seen while parsing.

    The parser cannot tell where a literal sits, so it returns this instead of
    raising. Validation then reports the field that holds it (for example
    `payload`), and the literal itself is never echoed.
    """


_NON_INTEGER = _NonIntegerNumber()


def _fail(field_name: str, reason: str) -> EventEnvelopeError:
    return EventEnvelopeError(f"{field_name}: {reason}")


def _check_str(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise _fail(name, "must be a string")
    return value


def _check_pattern(value: object, name: str, pattern: re.Pattern[str]) -> str:
    text = _check_str(value, name)
    if not pattern.fullmatch(text):
        raise _fail(name, "does not match the contract")
    return text


def _check_bounded(value: object, name: str, max_length: int) -> str:
    text = _check_str(value, name)
    if not 1 <= len(text) <= max_length:
        raise _fail(name, f"must be 1-{max_length} characters")
    return text


def _check_utc(value: object, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise _fail(name, "must be an aware UTC datetime")
    if value.utcoffset() != UTC.utcoffset(None):
        raise _fail(name, "must be in UTC")
    if value.year < 1000:
        raise _fail(name, "year must be four digits")
    return value


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_timestamp(value: object, name: str) -> datetime:
    text = _check_pattern(value, name, _TIMESTAMP_RE)
    try:
        return datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError as exc:
        raise _fail(name, "is not a valid timestamp") from exc


def _no_float(_literal: str) -> object:
    return _NON_INTEGER


def _no_constant(_name: str) -> object:
    return _NON_INTEGER


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _fail("document", "duplicate object member name")
        result[key] = value
    return result


def _escaped_code_unit(match: re.Match[str]) -> int | None:
    token = match.group(1)
    if len(token) == 5 and token[0] == "u":
        return int(token[1:], 16)
    return None


def _reject_lone_surrogates(text: str) -> None:
    """Fail on a `\\uD800`-style escape that is not part of a valid surrogate pair.

    `json.loads` would keep such a value, while the Go decoder replaces it with
    U+FFFD. Rejecting it up front keeps the two implementations in step.
    """
    escapes = list(_ESCAPE_RE.finditer(text))
    index = 0
    while index < len(escapes):
        code = _escaped_code_unit(escapes[index])
        if code is None or not 0xD800 <= code <= 0xDFFF:
            index += 1
            continue
        if 0xDC00 <= code:
            raise _fail("document", "lone surrogate escape")
        following = escapes[index + 1] if index + 1 < len(escapes) else None
        low = _escaped_code_unit(following) if following is not None else None
        adjacent = following is not None and following.start() == escapes[index].end()
        if low is None or not adjacent or not 0xDC00 <= low <= 0xDFFF:
            raise _fail("document", "lone surrogate escape")
        index += 2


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


def _utf16_sort_key(key: object) -> bytes:
    """RFC 8785 sorts object members by UTF-16 code units, not by code point."""
    if not isinstance(key, str):
        raise EventEnvelopeError("object member names must be strings")
    try:
        return key.encode("utf-16-be")
    except UnicodeEncodeError as exc:
        raise EventEnvelopeError("object member names must be valid Unicode") from exc


def canonical_json(value: object) -> str:
    """RFC 8785 (JCS) serialization for the JSON subset the envelope allows."""
    return _canonical_json(value, MAX_PAYLOAD_DEPTH)


def _canonical_json(value: object, remaining_depth: int) -> str:
    """Each array or object consumes one level of the container budget."""
    if isinstance(value, (list, dict)) and remaining_depth == 0:
        raise EventEnvelopeError("nesting too deep")
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is _NON_INTEGER or isinstance(value, float):
        raise EventEnvelopeError("numbers must be integers")
    if isinstance(value, int):
        if abs(value) > MAX_SAFE_INTEGER:
            raise EventEnvelopeError("integer is outside the safe range +/-(2**53-1)")
        return str(value)
    if isinstance(value, str):
        return _canonical_string(value)
    if isinstance(value, list):
        return "[" + ",".join(_canonical_json(item, remaining_depth - 1) for item in value) + "]"
    if isinstance(value, dict):
        members: list[str] = []
        for key in sorted(value, key=_utf16_sort_key):
            member = _canonical_json(value[key], remaining_depth - 1)
            members.append(f"{_canonical_string(key)}:{member}")
        return "{" + ",".join(members) + "}"
    raise EventEnvelopeError(f"unsupported JSON value type: {type(value).__name__}")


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
            raise _fail("event_type", "must be at most 128 characters")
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
            raise _fail("payload", "must be a JSON object")
        if self.producer is not None and not isinstance(self.producer, Producer):
            raise _fail("producer", "must be a Producer")
        try:
            canonical = canonical_json(self.payload)
        except EventEnvelopeError as exc:
            raise _fail("payload", str(exc)) from exc
        except RecursionError as exc:
            raise _fail("payload", "nesting too deep") from exc
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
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
        # The envelope object is outside the payload depth budget.
        return _canonical_json(self.to_dict(), MAX_PAYLOAD_DEPTH + 1).encode("utf-8")

    @classmethod
    def from_json_bytes(cls, data: bytes) -> EventEnvelope:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _fail("document", "not valid UTF-8") from exc
        _reject_lone_surrogates(text)
        try:
            obj = json.loads(
                text,
                parse_float=_no_float,
                parse_constant=_no_constant,
                object_pairs_hook=_no_duplicate_keys,
            )
        except EventEnvelopeError:
            raise
        except json.JSONDecodeError as exc:
            raise _fail("document", "not valid JSON") from exc
        except RecursionError as exc:
            raise _fail("document", "nesting too deep") from exc
        except ValueError as exc:
            # The only other ValueError here is the interpreter's cap on integer
            # literal length (sys.get_int_max_str_digits).
            raise _fail("document", "number literal exceeds the decoder limit") from exc
        return cls.from_dict(obj)

    @classmethod
    def from_dict(cls, obj: Mapping[str, Any]) -> EventEnvelope:
        if not isinstance(obj, dict):
            raise _fail("document", "must be a JSON object")
        if set(obj) - _TOP_LEVEL_FIELDS:
            raise _fail("document", "unknown top-level member")
        missing = sorted(_REQUIRED_FIELDS - set(obj))
        if missing:
            raise _fail(missing[0], "missing required field")
        version = obj["schema_version"]
        if isinstance(version, bool) or not isinstance(version, int) or version != SCHEMA_VERSION:
            raise _fail("schema_version", "unsupported version")
        payload = obj["payload"]
        if not isinstance(payload, dict):
            raise _fail("payload", "must be a JSON object")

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
            raise _fail("idempotency_key", "must equal event_id")
        _check_pattern(obj["content_sha256"], "content_sha256", _SHA256_RE)
        if obj["content_sha256"] != envelope.content_sha256:
            raise _fail("content_sha256", "does not match the canonical payload")
        return envelope


def _optional_str(obj: Mapping[str, Any], key: str) -> str | None:
    if key not in obj:
        return None
    return _check_str(obj[key], key)


def _parse_producer(value: object) -> Producer:
    if not isinstance(value, dict):
        raise _fail("producer", "must be a JSON object")
    if set(value) - _PRODUCER_FIELDS:
        raise _fail("producer", "unknown member")
    if set(value) != _PRODUCER_FIELDS:
        raise _fail("producer", "must have exactly service and version")
    return Producer(
        service=_check_str(value["service"], "producer.service"),
        version=_check_str(value["version"], "producer.version"),
    )
