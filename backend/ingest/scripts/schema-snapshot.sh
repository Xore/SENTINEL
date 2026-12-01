#!/usr/bin/env bash
# Schema drift guard for the ingest database (ADR 0010).
#
# Migrates an empty PostgreSQL 16 database to head with the real runner,
# dumps the schema deterministically, and compares it with the committed
# snapshot at backend/ingest/schema/schema.sql.
#
#   check   fails when the snapshot does not equal head. This catches a
#           migration that changed the schema without a snapshot update, and
#           a snapshot edit that has no migration behind it.
#   update  rewrites the snapshot. Run after adding or changing a migration.
#
# Usage (from anywhere):
#   SENTINEL_SCHEMA_DATABASE_URL=postgres://user:pass@host:5432/db?sslmode=disable \
#       backend/ingest/scripts/schema-snapshot.sh check
#
# The database must be empty (no CREATE statements in its schema dump); the
# script refuses to run otherwise, so it never touches data. Both the pg_dump
# client and the server must be PostgreSQL 16, matching the stack pin in
# deploy/hub/docker-compose.dev.yml and .github/workflows/backend.yml.
# Set PG_DUMP to choose the client binary (default: pg_dump on PATH).

set -euo pipefail

mode="${1:-}"
case "$mode" in
  check|update) ;;
  *)
    echo "usage: $0 check|update" >&2
    exit 2
    ;;
esac

url="${SENTINEL_SCHEMA_DATABASE_URL:?set SENTINEL_SCHEMA_DATABASE_URL to an empty PostgreSQL 16 database}"
pg_dump_bin="${PG_DUMP:-pg_dump}"

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ingest_dir="$(cd "$script_dir/.." && pwd)"
snapshot="$ingest_dir/schema/schema.sql"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

dump() {
  # --schema-only with no owner or privilege clauses keeps the output free of
  # role names, which differ between environments. The sed filter removes the
  # two header lines that carry the server build version and the random
  # tokens that newer pg_dump releases print around \restrict.
  "$pg_dump_bin" --schema-only --no-owner --no-privileges "$url" \
    | sed -E '/^-- Dumped (from|by) /d; /^\\(un)?restrict /d'
}

client_version="$("$pg_dump_bin" --version)"
if [[ ! "$client_version" =~ PostgreSQL\)\ 16\. ]]; then
  echo "pg_dump must be PostgreSQL 16, got: $client_version" >&2
  exit 2
fi

# Pre-migration dump: proves the database is empty and that the server is 16.
"$pg_dump_bin" --schema-only --no-owner --no-privileges "$url" > "$work/before.sql"
if ! grep -q '^-- Dumped from database version 16\.' "$work/before.sql"; then
  echo "target server must be PostgreSQL 16:" >&2
  grep '^-- Dumped from database version' "$work/before.sql" >&2 || true
  exit 2
fi
if grep -q '^CREATE ' "$work/before.sql"; then
  echo "target database is not empty; refusing to migrate it" >&2
  exit 2
fi

(
  cd "$ingest_dir"
  SENTINEL_DATABASE_URL="$url" go run ./cmd/migrate
)

dump > "$work/head.sql"
if [[ ! -s "$work/head.sql" ]]; then
  echo "schema dump of migrated database is empty" >&2
  exit 1
fi

if [[ "$mode" == "update" ]]; then
  mkdir -p "$(dirname "$snapshot")"
  cp "$work/head.sql" "$snapshot"
  echo "wrote $snapshot"
  exit 0
fi

if [[ ! -f "$snapshot" ]]; then
  echo "missing snapshot $snapshot; run: $0 update" >&2
  exit 1
fi
if ! diff -u --label "committed schema.sql" --label "migrated head" "$snapshot" "$work/head.sql"; then
  cat >&2 <<'EOF'

schema drift: the migrated head schema differs from backend/ingest/schema/schema.sql.
If a migration changed the schema, regenerate the snapshot in the same change:
  SENTINEL_SCHEMA_DATABASE_URL=<empty PostgreSQL 16 database> \
      backend/ingest/scripts/schema-snapshot.sh update
Do not edit schema.sql by hand.
EOF
  exit 1
fi
echo "schema snapshot matches migrated head"
