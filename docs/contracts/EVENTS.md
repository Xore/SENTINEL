# Durable Event Contract

Events include anomalies, RCA results, alerts, audit-derived exports, federation
heartbeats, and model-round messages. Metrics are not wrapped as events.

## Delivery semantics

- Producers create the event ID once and retain it across retries.
- Delivery is at least once.
- Consumers enforce uniqueness by `(tenant_id, site_id, event_id)`.
- A duplicate with the same content hash returns the original acknowledgement.
- A duplicate ID with a different hash is rejected and audited.
- Producers keep an event until a durable acknowledgement is received.

## Envelope rules

The machine-readable schema is `event-envelope.schema.json` (schema_version 1).
It is the single source of truth for the envelope shape. This page states the
rules the schema cannot express, and both implementations enforce them.

- `schema_version` is an integer major version. Version `1` is the only one
  defined. It is written as the bare integer, with no fraction or exponent.
- `event_id` is a lower-case canonical UUID, version 4 or 7 (ADR 0009).
- `event_type` is a stable dotted identifier such as `anomaly.detected`, at most
  128 characters.
- `occurred_at` is producer event time; `observed_at` is first site ingestion
  time. Both are RFC 3339 timestamps in UTC with the `Z` designator (ADR 0009).
  Other offsets are rejected, not converted.
- `site_id`, `collector_id` and `tenant_id` are lower-case DNS labels (ADR 0009).
  `collector_id` is the collector that produced the event. `tenant_id` is derived
  from authenticated enrollment for global data and is never trusted from the body.
- `idempotency_key` must equal `event_id` in schema_version 1. Consumers reject any
  other value.
- `producer` is optional. When present it has exactly `service` and `version`.
- `payload` is a JSON object. Its shape is typed by `(schema_version, event_type)`.
  The maximum payload nesting depth is 64. The payload object counts as depth 1.
  Each nested object or array adds one level, including empty containers.
  Scalar values add no level.
  Per-type payload schemas are not defined yet.
- `content_sha256` is the lowercase hex SHA-256 of the RFC 8785 (JCS) canonical
  form of `payload`. Canonicalization:
  - object members are sorted by UTF-16 code units;
  - strings escape only `"`, `\` and control characters;
  - numbers must be integers within +/-(2^53 - 1);
  - floats, exponents, NaN and Infinity are rejected;
  - duplicate object member names are rejected at parse time;
  - lone surrogate escapes (`\uD800` not part of a valid pair) are rejected.
- Sensitive values are excluded or redacted before envelope creation.

The collector-local cold-queue record (`collector/store/envelope.py`) uses its
own format. New records follow the same lowercase canonical UUIDv4 or UUIDv7
rule for `event_id`.

## Verification

The shared fixtures under `fixtures/event-envelope/` are the compatibility
evidence. `manifest.json` gives the expected error field for each invalid file.

- `valid/`: accepted by the schema and by both implementations. The `py-*` files
  are the exact bytes the Python producer emits.
- `invalid/`: rejected by the schema and by both implementations. Each file breaks
  one schema rule, and the schema and the decoder each name the expected field.
- `invalid-decoder/`: accepted by the schema, rejected by both implementations.
  Each file breaks one rule the schema cannot express, such as the checksum,
  duplicate members, number rules or lone surrogates.

The Python side is `collector/events/envelope.py`, tested in
`collector/tests/events/`. The Go side is `backend/ingest/internal/envelope`,
tested in `compat_test.go`.

Error messages name a field or a document part (`document`, `payload`). They
never repeat a rejected value or a member name, so rejected input cannot leak
into logs.

## Compatibility

### Collector cold-queue upgrades

The collector continues to read queued version 1 records in place. Earlier
versions of the collector always serialized IDs in lowercase canonical form,
including IDs with other UUID versions or variants. The reader accepts those
legacy IDs and preserves them across retries and acknowledgements, so the
stored record still matches its SQLite primary key. The collector can replay
its existing queue after upgrading or rolling back without a data migration.

### Durable event consumers

Consumers:

- accept unknown additive payload fields;
- reject unknown top-level envelope members, because the envelope object is closed;
- reject unsupported major envelope versions;
- quarantine unknown event types instead of discarding them;
- never reinterpret an existing field;
- record validation rejection metrics without putting raw payloads in logs.
