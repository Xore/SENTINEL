# ADR 0009 — Identity, Tenancy, and Time Invariants

- **Status:** Accepted
- **Date:** 2026-07-26

## Decision

- `site_id` and `collector_id` are lower-case DNS-label-compatible identifiers,
  1–63 characters each.
- Collector identity is the tuple `(site_id, collector_id)` and must be unique.
- A certificate binds both values; payload attributes cannot override them.
- Global data additionally carries `tenant_id`; it is derived from authenticated
  server-side enrollment, never accepted from an untrusted query/body as scope.
- Durable IDs use UUIDv7 where the runtime has a vetted implementation;
  otherwise UUIDv4 plus a separate UTC timestamp.
- Records use UTC RFC 3339 timestamps. Durations and scheduler decisions use
  monotonic clocks.
- Services expose clock-offset health. Correlation uses event time plus recorded
  clock uncertainty and ingestion time.

## Consequences

Every database key, API authorization query, metric validation path, and
federation envelope applies the same identity rules.

The identifier formats are defined once, in
`contracts/identifiers-v1.schema.json`. That file is the source of truth for
every identifier this ADR names (site, tenant, collector, target, event,
correlation, anomaly, RCA, alert, model, maintenance window, and the other
durable IDs). Its valid and invalid cases are in
`docs/contracts/fixtures/identifiers/`. The envelope schema, the OpenAPI
document and the metric catalog repeat the same patterns because their
validators load them in isolation. `collector/tests/contracts/test_identifiers.py`
fails if any copy drifts, and the Go tests in `backend/api` and `backend/ingest`
check the same fixtures against the real minting and decoding code.
