# SENTINEL Cross-Service Contracts

These contracts are the stable boundary between collector, ingest, analysis,
API, federation, global services, and frontends.

| Contract | Purpose |
|---|---|
| [`METRICS.md`](METRICS.md) | Metric naming, labels, units, and cardinality |
| [`EVENTS.md`](EVENTS.md) | Durable event envelope and idempotency |
| [`event-envelope.schema.json`](event-envelope.schema.json) | Machine-readable event schema |
| [V1 event payload schemas](EVENTS.md#v1-payload-registry) | Payload shape for each registered durable event type |
| [`../../contracts/identifiers-v1.schema.json`](../../contracts/identifiers-v1.schema.json) | Source of truth for every identifier format (ADR 0009); fixtures in [`fixtures/identifiers/`](fixtures/identifiers/) |
| [`ENROLLMENT.md`](ENROLLMENT.md) | One-time-token CSR enrollment and certificate identity |
| [`SERVICE-BOUNDARIES.md`](SERVICE-BOUNDARIES.md) | Component ownership and data flow |
| [`EVIDENCE.md`](EVIDENCE.md) | Deterministic, bounded evidence bundle format and verification |

Contract changes require:

1. a schema/version compatibility statement;
2. producer and consumer tests;
3. an upgrade and rollback path;
4. a coordination-ledger handoff before implementation.
