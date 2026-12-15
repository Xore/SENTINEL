//go:build integration

package registry

import (
	"context"
	"errors"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/Xore/analyseLaptop/backend/ingest/internal/envelope"
	"github.com/Xore/analyseLaptop/backend/ingest/internal/identity"
	"github.com/Xore/analyseLaptop/backend/ingest/internal/ingest"
	"github.com/jackc/pgx/v5"
)

func TestPostgresAuthorizeAndMarkSeen(t *testing.T) {
	databaseURL := os.Getenv("SENTINEL_TEST_DATABASE_URL")
	if databaseURL == "" {
		t.Fatal("SENTINEL_TEST_DATABASE_URL is required for integration tests")
	}
	ctx := context.Background()
	registry, err := Open(ctx, databaseURL)
	if err != nil {
		t.Fatal(err)
	}
	defer registry.Close()

	_, err = registry.pool.Exec(ctx, `
		INSERT INTO sites (site_id, display_name, tenant_id)
		VALUES ('integration-site', 'Integration Site', 'tenant-integrated')
		ON CONFLICT (site_id) DO UPDATE SET tenant_id = EXCLUDED.tenant_id;

		INSERT INTO collectors (
			site_id, collector_id, certificate_serial
		) VALUES (
			'integration-site', 'probe-01', '42'
		)
		ON CONFLICT (site_id, collector_id)
		DO UPDATE SET certificate_serial = EXCLUDED.certificate_serial,
		              disabled_at = NULL,
		              last_seen = NULL;
	`)
	if err != nil {
		t.Fatal(err)
	}

	observedAt := time.Now().UTC().Truncate(time.Microsecond)
	id := identity.Collector{
		SiteID:            "integration-site",
		CollectorID:       "probe-01",
		CertificateSerial: "42",
	}
	tenantID, err := registry.AuthorizeAndMarkSeen(ctx, id, observedAt)
	if err != nil {
		t.Fatalf("AuthorizeAndMarkSeen() error = %v", err)
	}

	if tenantID != "tenant-integrated" {
		t.Fatalf("tenant = %q", tenantID)
	}

	var lastSeen time.Time
	err = registry.pool.QueryRow(ctx, `
		SELECT last_seen
		  FROM collectors
		 WHERE site_id = $1 AND collector_id = $2
	`, id.SiteID, id.CollectorID).Scan(&lastSeen)
	if err != nil {
		t.Fatal(err)
	}
	if !lastSeen.Equal(observedAt) {
		t.Fatalf("last_seen = %s, want %s", lastSeen, observedAt)
	}
}

func TestPostgresRejectsMismatchedAndDisabledCollectors(t *testing.T) {
	databaseURL := os.Getenv("SENTINEL_TEST_DATABASE_URL")
	if databaseURL == "" {
		t.Fatal("SENTINEL_TEST_DATABASE_URL is required for integration tests")
	}
	ctx := context.Background()
	registry, err := Open(ctx, databaseURL)
	if err != nil {
		t.Fatal(err)
	}
	defer registry.Close()

	_, err = registry.pool.Exec(ctx, `
		INSERT INTO sites (site_id, display_name)
		VALUES ('disabled-site', 'Disabled Site')
		ON CONFLICT (site_id) DO NOTHING;

		INSERT INTO collectors (
			site_id, collector_id, certificate_serial, disabled_at
		) VALUES (
			'disabled-site', 'probe-01', '43', now()
		)
		ON CONFLICT (site_id, collector_id)
		DO UPDATE SET certificate_serial = EXCLUDED.certificate_serial,
		              disabled_at = now(),
		              last_seen = NULL;
	`)
	if err != nil {
		t.Fatal(err)
	}

	cases := []identity.Collector{
		{SiteID: "disabled-site", CollectorID: "probe-01", CertificateSerial: "43"},
		{SiteID: "disabled-site", CollectorID: "probe-01", CertificateSerial: "wrong"},
		{SiteID: "disabled-site", CollectorID: "unknown", CertificateSerial: "42"},
	}
	for _, id := range cases {
		_, err := registry.AuthorizeAndMarkSeen(ctx, id, time.Now().UTC())
		if !errors.Is(err, ingest.ErrCollectorUnauthorized) {
			t.Fatalf("AuthorizeAndMarkSeen(%#v) error = %v", id, err)
		}
	}

	var lastSeen *time.Time
	err = registry.pool.QueryRow(ctx, `
		SELECT last_seen
		  FROM collectors
		 WHERE site_id = 'disabled-site' AND collector_id = 'probe-01'
	`).Scan(&lastSeen)
	if err != nil && !errors.Is(err, pgx.ErrNoRows) {
		t.Fatal(err)
	}
	if lastSeen != nil {
		t.Fatalf("unauthorized request updated last_seen: %s", lastSeen)
	}
}

func TestConcurrentEventStorage(t *testing.T) {
	ctx := context.Background()
	r, err := Open(ctx, os.Getenv("SENTINEL_TEST_DATABASE_URL"))
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	_, err = r.pool.Exec(ctx, `
		INSERT INTO sites (site_id, display_name) VALUES
			('event-site', 'test'), ('other-site', 'test') ON CONFLICT DO NOTHING;
		INSERT INTO collectors (site_id, collector_id) VALUES
			('event-site', 'event-probe'), ('other-site', 'event-probe') ON CONFLICT DO NOTHING`)
	if err != nil {
		t.Fatal(err)
	}
	var id string
	if err := r.pool.QueryRow(ctx, "SELECT gen_random_uuid()::text").Scan(&id); err != nil {
		t.Fatal(err)
	}
	e := &envelope.Envelope{
		TenantID: "local", SiteID: "event-site", CollectorID: "event-probe",
		EventID: id, IdempotencyKey: id, SchemaVersion: 1, EventType: "custom.event",
		OccurredAt: time.Now(), ObservedAt: time.Now(), Payload: []byte(`{"opaque":"\u0000"}`),
		ContentSHA256: strings.Repeat("a", 64),
	}
	start := make(chan struct{})
	results := make(chan error, 8)
	for i := 0; i < cap(results); i++ {
		go func() {
			<-start
			results <- r.StoreEvent(ctx, e, true)
		}()
	}
	close(start)
	for i := 0; i < cap(results); i++ {
		if err := <-results; err != nil {
			t.Fatal(err)
		}
	}
	// Reusing the key with a different event ID is a conflict even when the
	// content matches. The audit entry must point to the existing event.
	reused := *e
	if err := r.pool.QueryRow(ctx, "SELECT gen_random_uuid()::text").Scan(&reused.EventID); err != nil {
		t.Fatal(err)
	}
	if err := r.StoreEvent(ctx, &reused, false); !errors.Is(err, ingest.ErrEventConflict) {
		t.Fatalf("reused idempotency key: %v", err)
	}
	e.ContentSHA256 = strings.Repeat("b", 64)
	if err := r.StoreEvent(ctx, e, false); !errors.Is(err, ingest.ErrEventConflict) {
		t.Fatalf("conflicting retry: %v", err)
	}
	// The conflicting hash is a new event in each independent scope.
	for _, scope := range []struct{ tenant, site string }{
		{"local", "other-site"}, {"another-tenant", "event-site"},
	} {
		other := *e
		other.TenantID, other.SiteID = scope.tenant, scope.site
		other.Producer = &envelope.Producer{Service: "probe", Version: "v1"}
		other.CorrelationID = id
		if err := r.StoreEvent(ctx, &other, false); err != nil {
			t.Fatalf("independent scope %v: %v", scope, err)
		}
	}
	var stored, accepted, hashAudits, keyAudits, reusedStored int
	err = r.pool.QueryRow(ctx, `
		SELECT
			(SELECT count(*) FROM durable_events
			 WHERE event_id=$1 AND quarantined AND encode(content_sha256,'hex')=$2),
			(SELECT count(*) FROM durable_events
			 WHERE event_id=$1 AND NOT quarantined AND encode(content_sha256,'hex')=$3
			   AND correlation_id=$1 AND producer->>'service'='probe'),
			(SELECT count(*) FROM event_hash_conflicts
			 WHERE event_id=$1 AND encode(attempted_sha256,'hex')=$3),
			(SELECT count(*) FROM event_hash_conflicts
			 WHERE event_id=$1 AND encode(attempted_sha256,'hex')=$2),
			(SELECT count(*) FROM durable_events WHERE event_id=$4)`,
		id, reused.ContentSHA256, e.ContentSHA256, reused.EventID).
		Scan(&stored, &accepted, &hashAudits, &keyAudits, &reusedStored)
	if err != nil {
		t.Fatal(err)
	}
	if stored != 1 || accepted != 2 || hashAudits != 1 || keyAudits != 1 || reusedStored != 0 {
		t.Fatalf("quarantined %d, accepted %d, hash conflicts %d, key conflicts %d, rejected event rows %d",
			stored, accepted, hashAudits, keyAudits, reusedStored)
	}
}
