# ADR 0010 — Database Migration Policy

- **Status:** Accepted
- **Date:** 2026-07-26

## Decision

Use versioned SQL migrations owned by `backend/`. `init.sql` may bootstrap the
migration role/database but may not define evolving application schema.

Migrations are:

- immutable after merge;
- forward-only in production;
- transactional where PostgreSQL permits;
- protected by a global advisory migration lock;
- compatible with the previously deployed application during rolling upgrades;
- tested from empty database and from the latest released schema.

Rollback is application rollback plus a restore/forward-fix procedure, not
destructive down migrations. Destructive column/table removal requires a
multi-release expand/migrate/contract sequence.

## Consequences

- Tests in `backend/ingest/migrations` run on PostgreSQL 16 in CI and cover an
  empty database, an upgrade from the previous head, tampered or renamed
  applied migrations, ledger gaps, unknown future versions, advisory-lock
  serialization of concurrent runners, and the absence of down migrations.
- The committed schema snapshot `backend/ingest/schema/schema.sql` is the
  reviewable record of head. The CI job `schema-drift` fails when a migration
  changes the schema without the snapshot being regenerated, and when the
  snapshot is edited without a migration. Regenerate it with
  `backend/ingest/scripts/schema-snapshot.sh update`, pointed at an empty
  PostgreSQL 16 database (see `backend/ingest/migrations/README.md`).
