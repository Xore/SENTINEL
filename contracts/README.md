# SENTINEL Machine-Readable Contracts

Source-of-truth schemas and interface documents that other services and tests
load directly. The human-readable contract notes live in
[`docs/contracts/`](../docs/contracts/README.md).

| Path | Purpose |
|---|---|
| [`api/openapi-v1.json`](api/openapi-v1.json) | OpenAPI 3.1 document for the site API (`/healthz`, `/readyz`, `/api/v1/...`) |
| [`api/asyncapi-v1.json`](api/asyncapi-v1.json) | AsyncAPI 3.0 document for the push-only `/api/v1/ws` live-update channel |
| [`identifiers-v1.schema.json`](identifiers-v1.schema.json) | Source of truth for every identifier format (ADR 0009): site, tenant, collector, target, event, correlation, anomaly, RCA, alert, model, and other durable IDs. Fixtures: [`docs/contracts/fixtures/identifiers/`](../docs/contracts/fixtures/identifiers/) |
| [`collector-update-manifest-v1.schema.json`](collector-update-manifest-v1.schema.json) | JSON Schema for the signed collector update manifest |
| [`metrics/catalog-v1.json`](metrics/catalog-v1.json) | Canonical metric catalog: names, types, units, labels, bounded values and cardinality. Schema: [`metrics/catalog-v1.schema.json`](metrics/catalog-v1.schema.json). Prose: [`docs/contracts/METRICS.md`](../docs/contracts/METRICS.md) |

`api/` is the source of truth for the site API. Its prose companion is
[`docs/contracts/API.md`](../docs/contracts/API.md). Changes to these files
run the backend contract tests in `backend/api/internal/apicontract` and
`backend/api/internal/httpapi`, so update both the documents and the tests
together.
