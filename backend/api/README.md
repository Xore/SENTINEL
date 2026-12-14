# SENTINEL site API

The site API is a stateless Go/Gin service. Its first vertical slice exposes
unauthenticated liveness/readiness and an authenticated, site-scoped collector
fleet view backed by PostgreSQL.

Required environment variables:

- `SENTINEL_DATABASE_URL`
- `SENTINEL_API_JWT_SECRET` (at least 32 bytes)

Optional settings:

- `SENTINEL_API_ADDRESS` (default `:8080`)
- `SENTINEL_API_JWT_ISSUER` (default `sentinel-site`)
- `SENTINEL_API_JWT_AUDIENCE` (default `sentinel-site-api`)
- `SENTINEL_API_VM_QUERY_URL` (default `http://victoriametrics:8428`)

The API never issues JWTs. An identity provider or the deployment's
authentication boundary issues short-lived tokens according to
`docs/contracts/API.md`.

Browser clients exchange a JWT for a single-use ticket at
`POST /api/v1/ws/ticket` before upgrading `/api/v1/ws`. Apply migration 000009
before deploying the API. The handshake supports bearer clients directly.
The server handles WebSocket control frames. Live change publication remains
part of API-01.

## Contracts

The REST and WebSocket contracts are `contracts/api/openapi-v1.json` (OpenAPI
3.1) and `contracts/api/asyncapi-v1.json` (AsyncAPI 3.0). `docs/contracts/API.md`
describes their behaviour. `go test ./...` validates both documents against their
meta-schemas, checks that every operation declares its required responses, and
checks that the router's responses conform to the OpenAPI document.
