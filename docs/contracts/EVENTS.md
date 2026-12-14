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
  See the v1 payload registry below.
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

## Collector delivery over OTLP Logs

The collector initially produces `federation.heartbeat` with an empty v1
payload when its scheduler heartbeat runs. The local queue is the first site
ingestion point, so `observed_at` records the collector's initial observation.
`collector_id` identifies the heartbeat source and `site_id` identifies its
site. Ingest derives tenant identity from enrollment. The site analysis service
owns anomaly decisions and produces `anomaly.detected` once detectors are
available. [Service boundaries](SERVICE-BOUNDARIES.md)

The collector sends one envelope per `LogsService.Export` request on the
same mTLS gRPC endpoint that receives metrics. The request has one resource,
one `ScopeLogs` with scope name `sentinel.events`, and one `LogRecord` with the
envelope's UTF-8 JSON in `body.string_value`. The envelope carries the identity
and timestamps. Other OTLP record fields are optional and have no bearing on
the event's identity.

The collector endpoint requires both `site_id` and `collector_id` to match
the collector certificate, including on federation heartbeats. Its registry
checks the certificate serial and enabled enrollment, then sets the event's
`tenant_id` from the enrolled site's `sites.tenant_id`. Existing site-local
installations use `local` by default. A tenant supplied in the body is
replaced before the event is used for storage or authorization.

A site-origin envelope may omit `collector_id` on the separate global
federation HTTPS endpoint defined by ADR 0003. That endpoint must authenticate
the federation site's credential, match its enrolled site to `site_id`, and
derive tenant scope from that enrollment. A collector credential cannot submit
a site-origin event by omitting its collector ID.

After durably storing the event, or finding an identical committed event,
ingest returns gRPC `OK` without `partial_success` and supplies exactly one
`sentinel-event-id` and one `sentinel-content-sha256` in the trailing metadata.
The values must match the request's `event_id` and `content_sha256`. A transport
error, missing or different acknowledgement, or partial success leaves the
event pending. [Ingest implementation tracking](https://github.com/Xore/SENTINEL/issues/221)

Before sending, the collector saves the serialized envelope in a separate
SQLite cold queue at `<data_dir>/spool/events.sqlite3`. Retries, including
after a collector restart, send the same bytes. This queue retains pending
events without expiry or eviction. It uses `spool.max_bytes` and
`spool.max_records` as independent capacity limits. A full event queue rejects
a new event and logs the enqueue failure. Enable delivery with
`EVENTS_ENABLED=true` or `events_enabled: true` once the target ingest serves
this contract.

## V1 payload registry

After validating the envelope, select the schema by its exact registered
`(schema_version, event_type)` pair and validate the **payload object**.
Each entry below is for version 1. Unknown types go to quarantine. Resolve
the identifier schema URI locally from `contracts/identifiers-v1.schema.json`.
The registry defines the payloads for producer and ingest integration in
issues #220 and #221. The existing envelope codecs continue to validate the
envelope and its canonical payload hash independently.

| Event type and payload schema | Meaning and fields |
|---|---|
| [`anomaly.detected`](event-payloads/v1/anomaly.detected.schema.json) | Detection. The optional anomaly record ID is distinct from the envelope event ID. The optional metric name, signed integer delta and integer score match the original producer fixture. |
| [`rca.result`](event-payloads/v1/rca.result.schema.json) | RCA result. When supplied, `rca_id` identifies the result and `anomaly_id` identifies a related anomaly. The original fixture predates both fields. |
| [`alert.changed`](event-payloads/v1/alert.changed.schema.json) | Alert lifecycle change. Carry the alert instance ID and resulting state. Severity, when present, uses the alert operations vocabulary. |
| [`federation.heartbeat`](event-payloads/v1/federation.heartbeat.schema.json) | Site liveness (ADR 0003). Site identity and timestamps are in the envelope, so an empty payload is valid. |
| [`model.round.started`](event-payloads/v1/model.round.started.schema.json) | The aggregator announces a round. |
| [`model.round.update`](event-payloads/v1/model.round.update.schema.json) | A site reports an update for a round. |
| [`model.round.completed`](event-payloads/v1/model.round.completed.schema.json) | The aggregator reports a completed round. |
| [`audit.exported`](event-payloads/v1/audit.exported.schema.json) | One exported audit record, identified by its operational audit row ID. |

The three model-round messages share an opaque, nonempty string `round_id`
and optional model artifact ID and version. These schemas describe event
metadata. The federated-learning protocol still needs to specify signed round
metadata, replay checks and the tensor encoding (ADR 0004 and issue #106).
Schema acceptance alone supplies no authentication or authorization to train
or promote a model. The projection of audit details beyond the record ID
and encoding of fractional RCA scores in integer-only payloads remain open.

All payload objects permit additive members. New v1 fields must be optional
and preserve previously valid payloads. Existing fields keep their meaning,
units, type and requiredness. A breaking change requires a new registered
event type or major schema version. The original valid v1 fixtures are
compatible with the registry. Adding these schema files requires no queue
migration and changes no serialized envelope bytes.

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

Both languages also run the valid and invalid payload cases in
`fixtures/event-payloads-v1.json` against every registered payload schema,
and validate the payloads in the existing valid envelope fixtures.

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

Site ingest exposes the Prometheus counter
`sentinel_event_validation_rejections_total` at `GET /metrics`. Each rejected
OTLP request shape, malformed envelope, invalid registered payload, or event
ID with conflicting content increments the counter once. Unknown event types
are durably retained in `durable_events` with `quarantined = true`. Consumers
processing known events must select `WHERE NOT quarantined`. A conflicting
retry records the submitting collector and attempted hash in
`event_hash_conflicts`; the original event remains authoritative.
