# Ingest Database Migrations

Migrations follow ADR 0010.

- Files are named `<six-digit-version>_<description>.sql`.
- Applied files are immutable.
- The production runner holds a PostgreSQL advisory lock and records the file
  SHA-256 before committing the version.
- Run it with `go run ./cmd/migrate` and `SENTINEL_DATABASE_URL` set. The
  command is idempotent and refuses unknown, reordered, renamed, or modified
  applied migrations.
- `deploy/hub/postgres/init.sql` only creates/bootstrap roles and invokes the
  migration process; it is not the evolving schema authority.

The first migration establishes certificate-bound `(site_id, collector_id)`
identity, consumed enrollment tokens, idempotent durable events, and the
federation outbox.

## Schema snapshot and drift check

`backend/ingest/schema/schema.sql` is the normalized `pg_dump --schema-only`
of a database migrated to head. CI job `schema-drift` regenerates it on an
empty PostgreSQL 16 database and fails on any difference.

Regenerate after adding or changing a migration:

```sh
SENTINEL_SCHEMA_DATABASE_URL='postgres://USER:PASS@HOST:5432/EMPTY_DB?sslmode=disable' \
  backend/ingest/scripts/schema-snapshot.sh update
```

Use a disposable, empty PostgreSQL 16 database. The script refuses a database
that already contains tables, and it needs `pg_dump` 16 (set `PG_DUMP` to point
at it). Check locally with `... schema-snapshot.sh check`.

Do not hand-edit `schema.sql`. The snapshot lives outside `migrations/`
because the runner embeds every `*.sql` file in that directory.
