//go:build integration

package migrations

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"sync"
	"testing"
	"testing/fstest"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

// Every test below runs in its own schema selected through search_path, so
// the migrations (which use unqualified names) never touch the public schema
// that the CI steps after this package depend on.

func integrationURL(t *testing.T) string {
	t.Helper()
	databaseURL := os.Getenv("SENTINEL_TEST_DATABASE_URL")
	if databaseURL == "" {
		t.Skip("SENTINEL_TEST_DATABASE_URL is not set")
	}
	return databaseURL
}

func dropSchema(t *testing.T, databaseURL, schema string) {
	t.Helper()
	ctx := context.Background()
	pool, err := pgxpool.New(ctx, databaseURL)
	if err != nil {
		t.Fatalf("pgxpool.New() error = %v", err)
	}
	defer pool.Close()
	if _, err := pool.Exec(ctx, "DROP SCHEMA IF EXISTS "+schema+" CASCADE"); err != nil {
		t.Fatalf("drop schema %s: %v", schema, err)
	}
}

// schemaPool returns a pool whose connections all resolve unqualified names in
// a freshly created, empty schema.
func schemaPool(t *testing.T, schema string) *pgxpool.Pool {
	t.Helper()
	ctx := context.Background()
	databaseURL := integrationURL(t)
	dropSchema(t, databaseURL, schema)

	admin, err := pgxpool.New(ctx, databaseURL)
	if err != nil {
		t.Fatalf("pgxpool.New() error = %v", err)
	}
	if _, err := admin.Exec(ctx, "CREATE SCHEMA "+schema); err != nil {
		admin.Close()
		t.Fatalf("create schema %s: %v", schema, err)
	}
	admin.Close()
	t.Cleanup(func() { dropSchema(t, databaseURL, schema) })

	cfg, err := pgxpool.ParseConfig(databaseURL)
	if err != nil {
		t.Fatalf("parse database URL: %v", err)
	}
	if cfg.ConnConfig.RuntimeParams == nil {
		cfg.ConnConfig.RuntimeParams = map[string]string{}
	}
	cfg.ConnConfig.RuntimeParams["search_path"] = schema
	cfg.MaxConns = 12
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		t.Fatalf("pgxpool.NewWithConfig() error = %v", err)
	}
	t.Cleanup(pool.Close)
	return pool
}

// migratedPool returns a schema migrated to head by the real runner.
func migratedPool(t *testing.T, schema string) *pgxpool.Pool {
	t.Helper()
	pool := schemaPool(t, schema)
	if err := NewRunner(pool).Run(context.Background()); err != nil {
		t.Fatalf("Run() on %s error = %v", schema, err)
	}
	return pool
}

func embeddedMigrations(t *testing.T) []migration {
	t.Helper()
	items, err := loadMigrations(embeddedFiles)
	if err != nil {
		t.Fatalf("load embedded migrations: %v", err)
	}
	return items
}

// sourceFromEmbedded builds a migration source holding the embedded files up
// to and including maxVersion, which is how an older release looked.
func sourceFromEmbedded(t *testing.T, maxVersion int64) fstest.MapFS {
	t.Helper()
	source := fstest.MapFS{}
	for _, item := range embeddedMigrations(t) {
		if item.version > maxVersion {
			continue
		}
		source[item.filename] = &fstest.MapFile{Data: []byte(item.sql)}
	}
	return source
}

// assertLedgerMatches checks that the ledger holds exactly the expected
// migrations, in order, with the expected filenames and SHA-256 digests.
func assertLedgerMatches(t *testing.T, pool *pgxpool.Pool, want []migration) {
	t.Helper()
	rows, err := pool.Query(context.Background(), `
SELECT version, filename, sha256
FROM sentinel_schema_migrations
ORDER BY version`)
	if err != nil {
		t.Fatalf("read ledger: %v", err)
	}
	defer rows.Close()

	var got []migration
	for rows.Next() {
		var item migration
		var digest []byte
		if err := rows.Scan(&item.version, &item.filename, &digest); err != nil {
			t.Fatalf("scan ledger: %v", err)
		}
		copy(item.checksum[:], digest)
		got = append(got, item)
	}
	if err := rows.Err(); err != nil {
		t.Fatalf("iterate ledger: %v", err)
	}
	if len(got) != len(want) {
		t.Fatalf("ledger has %d rows, want %d", len(got), len(want))
	}
	for i := range want {
		if got[i].version != want[i].version ||
			got[i].filename != want[i].filename ||
			got[i].checksum != want[i].checksum {
			t.Fatalf("ledger row %d = {%d %s %x}, want {%d %s %x}",
				i, got[i].version, got[i].filename, got[i].checksum,
				want[i].version, want[i].filename, want[i].checksum)
		}
	}
}

// schemaFingerprint summarises tables, columns and indexes of schema. Names
// are qualified with the schema in some catalogs, so the schema prefix is
// stripped before comparison.
func schemaFingerprint(t *testing.T, pool *pgxpool.Pool, schema string) string {
	t.Helper()
	ctx := context.Background()
	var out bytes.Buffer

	rows, err := pool.Query(ctx, `
SELECT table_name, column_name, data_type, is_nullable,
       replace(coalesce(column_default, ''), $1 || '.', '')
FROM information_schema.columns
WHERE table_schema = $1
ORDER BY table_name, column_name`, schema)
	if err != nil {
		t.Fatalf("columns of %s: %v", schema, err)
	}
	for rows.Next() {
		var table, column, dataType, nullable, def string
		if err := rows.Scan(&table, &column, &dataType, &nullable, &def); err != nil {
			rows.Close()
			t.Fatalf("scan columns: %v", err)
		}
		fmt.Fprintf(&out, "column %s.%s %s null=%s default=%s\n", table, column, dataType, nullable, def)
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		t.Fatalf("iterate columns: %v", err)
	}

	rows, err = pool.Query(ctx, `
SELECT indexname, replace(indexdef, $1 || '.', '')
FROM pg_indexes
WHERE schemaname = $1
ORDER BY indexname`, schema)
	if err != nil {
		t.Fatalf("indexes of %s: %v", schema, err)
	}
	for rows.Next() {
		var name, def string
		if err := rows.Scan(&name, &def); err != nil {
			rows.Close()
			t.Fatalf("scan indexes: %v", err)
		}
		fmt.Fprintf(&out, "index %s %s\n", name, def)
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		t.Fatalf("iterate indexes: %v", err)
	}
	return out.String()
}

func TestEmptyDatabaseMigratesToHead(t *testing.T) {
	ctx := context.Background()
	pool := schemaPool(t, "migtest_empty")
	runner := NewRunner(pool)

	if err := runner.Run(ctx); err != nil {
		t.Fatalf("first Run() error = %v", err)
	}
	want := embeddedMigrations(t)
	assertLedgerMatches(t, pool, want)

	var appliedBefore string
	if err := pool.QueryRow(ctx,
		"SELECT string_agg(applied_at::text, ',' ORDER BY version) FROM sentinel_schema_migrations",
	).Scan(&appliedBefore); err != nil {
		t.Fatalf("read applied_at: %v", err)
	}
	if err := runner.Run(ctx); err != nil {
		t.Fatalf("idempotent Run() error = %v", err)
	}
	var appliedAfter string
	if err := pool.QueryRow(ctx,
		"SELECT string_agg(applied_at::text, ',' ORDER BY version) FROM sentinel_schema_migrations",
	).Scan(&appliedAfter); err != nil {
		t.Fatalf("read applied_at: %v", err)
	}
	if appliedBefore != appliedAfter {
		t.Fatal("re-running on a head database re-applied migrations")
	}

	for _, table := range []string{"maintenance_windows", "operational_audit_log"} {
		var exists bool
		if err := pool.QueryRow(ctx,
			"SELECT to_regclass($1) IS NOT NULL", table,
		).Scan(&exists); err != nil {
			t.Fatalf("check table %s: %v", table, err)
		}
		if !exists {
			t.Fatalf("table %s was not created", table)
		}
	}
}

func TestUpgradeFromPreviousHeadMatchesFreshInstall(t *testing.T) {
	ctx := context.Background()
	all := embeddedMigrations(t)
	if len(all) < 2 {
		t.Fatal("upgrade test needs at least two migrations")
	}
	head := all[len(all)-1].version
	previous := head - 1

	upgraded := schemaPool(t, "migtest_upgrade")
	if err := NewRunner(upgraded).runFrom(ctx, sourceFromEmbedded(t, previous)); err != nil {
		t.Fatalf("migrate to version %06d: %v", previous, err)
	}
	assertLedgerMatches(t, upgraded, all[:len(all)-1])

	if err := NewRunner(upgraded).Run(ctx); err != nil {
		t.Fatalf("upgrade to head error = %v", err)
	}
	assertLedgerMatches(t, upgraded, all)

	fresh := migratedPool(t, "migtest_fresh")
	gotUpgrade := schemaFingerprint(t, upgraded, "migtest_upgrade")
	wantFresh := schemaFingerprint(t, fresh, "migtest_fresh")
	if gotUpgrade != wantFresh {
		t.Fatalf("upgraded schema differs from fresh install\n--- upgraded\n%s\n--- fresh\n%s",
			gotUpgrade, wantFresh)
	}
}

func TestTamperedAppliedMigrationIsRejected(t *testing.T) {
	ctx := context.Background()
	all := embeddedMigrations(t)
	second := all[1]

	t.Run("source contents edited", func(t *testing.T) {
		pool := migratedPool(t, "migtest_tamper_contents")
		source := sourceFromEmbedded(t, all[len(all)-1].version)
		source[second.filename] = &fstest.MapFile{Data: []byte(second.sql + "\n-- edited after apply\n")}

		err := NewRunner(pool).runFrom(ctx, source)
		if !errors.Is(err, ErrMigrationChanged) {
			t.Fatalf("Run() error = %v, want ErrMigrationChanged", err)
		}
		assertLedgerMatches(t, pool, all)
	})

	t.Run("source file renamed", func(t *testing.T) {
		pool := migratedPool(t, "migtest_tamper_rename")
		source := sourceFromEmbedded(t, all[len(all)-1].version)
		delete(source, second.filename)
		source["000002_renamed_after_apply.sql"] = &fstest.MapFile{Data: []byte(second.sql)}

		err := NewRunner(pool).runFrom(ctx, source)
		if !errors.Is(err, ErrMigrationChanged) {
			t.Fatalf("Run() error = %v, want ErrMigrationChanged", err)
		}
		assertLedgerMatches(t, pool, all)
	})

	t.Run("ledger checksum altered", func(t *testing.T) {
		pool := migratedPool(t, "migtest_tamper_ledger")
		if _, err := pool.Exec(ctx, `
UPDATE sentinel_schema_migrations
SET sha256 = decode(repeat('00', 32), 'hex')
WHERE version = 1`); err != nil {
			t.Fatalf("corrupt migration checksum: %v", err)
		}
		if err := NewRunner(pool).Run(ctx); !errors.Is(err, ErrMigrationChanged) {
			t.Fatalf("Run() error = %v, want ErrMigrationChanged", err)
		}
	})
}

func TestLedgerHistoryGapAndAheadAreRejected(t *testing.T) {
	ctx := context.Background()

	t.Run("gap in applied history", func(t *testing.T) {
		pool := migratedPool(t, "migtest_gap")
		if _, err := pool.Exec(ctx,
			"DELETE FROM sentinel_schema_migrations WHERE version = 2"); err != nil {
			t.Fatalf("delete ledger row: %v", err)
		}
		if err := NewRunner(pool).Run(ctx); !errors.Is(err, ErrMigrationGap) {
			t.Fatalf("Run() error = %v, want ErrMigrationGap", err)
		}
	})

	t.Run("applied version unknown to binary", func(t *testing.T) {
		pool := migratedPool(t, "migtest_ahead")
		if _, err := pool.Exec(ctx, `
INSERT INTO sentinel_schema_migrations (version, filename, sha256)
VALUES (999999, '999999_future.sql', decode(repeat('00', 32), 'hex'))`); err != nil {
			t.Fatalf("insert future ledger row: %v", err)
		}
		if err := NewRunner(pool).Run(ctx); !errors.Is(err, ErrDatabaseAhead) {
			t.Fatalf("Run() error = %v, want ErrDatabaseAhead", err)
		}
	})
}

func TestAdvisoryLockSerializesRunners(t *testing.T) {
	ctx := context.Background()
	pool := schemaPool(t, "migtest_lock")

	holder, err := pool.Acquire(ctx)
	if err != nil {
		t.Fatalf("acquire holder connection: %v", err)
	}
	defer holder.Release()
	if _, err := holder.Exec(ctx, "SELECT pg_advisory_lock($1)", advisoryLockID); err != nil {
		t.Fatalf("take advisory lock: %v", err)
	}

	done := make(chan error, 1)
	go func() { done <- NewRunner(pool).Run(ctx) }()

	select {
	case err := <-done:
		t.Fatalf("Run() returned while another session held the migration lock: %v", err)
	case <-time.After(750 * time.Millisecond):
	}

	var ledgerExists bool
	if err := pool.QueryRow(ctx,
		"SELECT to_regclass('sentinel_schema_migrations') IS NOT NULL").Scan(&ledgerExists); err != nil {
		t.Fatalf("check ledger: %v", err)
	}
	if ledgerExists {
		t.Fatal("runner touched the schema before acquiring the migration lock")
	}

	if _, err := holder.Exec(ctx, "SELECT pg_advisory_unlock($1)", advisoryLockID); err != nil {
		t.Fatalf("release advisory lock: %v", err)
	}
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("Run() after lock release error = %v", err)
		}
	case <-time.After(30 * time.Second):
		t.Fatal("Run() did not proceed after the migration lock was released")
	}
	assertLedgerMatches(t, pool, embeddedMigrations(t))
}

func TestConcurrentRunnersConverge(t *testing.T) {
	ctx := context.Background()
	pool := schemaPool(t, "migtest_concurrent")
	want := embeddedMigrations(t)

	const runners = 8
	var (
		wg    sync.WaitGroup
		start = make(chan struct{})
		errs  = make([]error, runners)
	)
	for i := 0; i < runners; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			<-start
			errs[i] = NewRunner(pool).Run(ctx)
		}(i)
	}
	close(start)
	wg.Wait()

	for i, err := range errs {
		if err != nil {
			t.Errorf("runner %d error = %v", i, err)
		}
	}
	assertLedgerMatches(t, pool, want)
}
