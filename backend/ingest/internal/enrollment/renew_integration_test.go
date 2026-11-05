//go:build integration

package enrollment

import (
	"context"
	"crypto/x509"
	"errors"
	"os"
	"testing"
	"time"

	"github.com/Xore/analyseLaptop/backend/ingest/internal/identity"
	"github.com/jackc/pgx/v5/pgxpool"
)

type renewFixture struct {
	ctx     context.Context
	pool    *pgxpool.Pool
	service *Service
	site    string
	node    string
}

func newRenewFixture(t *testing.T, collectorID string) *renewFixture {
	t.Helper()
	databaseURL := os.Getenv("SENTINEL_TEST_DATABASE_URL")
	if databaseURL == "" {
		t.Skip("SENTINEL_TEST_DATABASE_URL is not set")
	}
	ctx := context.Background()
	pool, err := pgxpool.New(ctx, databaseURL)
	if err != nil {
		t.Fatalf("pgxpool.New() error = %v", err)
	}
	t.Cleanup(pool.Close)
	const siteID = "renew-site"
	if _, err := pool.Exec(ctx, `
INSERT INTO sites (site_id, display_name) VALUES ($1, 'Renewal integration site')
ON CONFLICT (site_id) DO NOTHING`, siteID); err != nil {
		t.Fatalf("seed site: %v", err)
	}
	if _, err := pool.Exec(ctx, `
INSERT INTO collectors (site_id, collector_id) VALUES ($1, $2)
ON CONFLICT (site_id, collector_id) DO UPDATE
SET certificate_serial = NULL, certificate_not_after = NULL,
    previous_certificate_serial = NULL, disabled_at = NULL`,
		siteID, collectorID); err != nil {
		t.Fatalf("seed collector: %v", err)
	}
	now := time.Date(2026, 7, 26, 10, 0, 0, 0, time.UTC)
	return &renewFixture{
		ctx:     ctx,
		pool:    pool,
		service: &Service{pool: pool, authority: newTestAuthority(t), now: func() time.Time { return now }},
		site:    siteID,
		node:    collectorID,
	}
}

// issueRegistered issues a leaf straight from the authority and registers it
// as the collector's current certificate, as a completed enrollment would.
func (f *renewFixture) issueRegistered(t *testing.T) *x509.Certificate {
	t.Helper()
	csrPEM, _ := newTestCSR(t, f.site, f.node)
	csr, err := parseCSR(csrPEM)
	if err != nil {
		t.Fatal(err)
	}
	certPEM, serial, notAfter, err := f.service.authority.issue(
		f.service.now(), identity.Collector{SiteID: f.site, CollectorID: f.node}, csr,
	)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.pool.Exec(f.ctx, `
UPDATE collectors SET certificate_serial = $3, certificate_not_after = $4
WHERE site_id = $1 AND collector_id = $2`, f.site, f.node, serial, notAfter); err != nil {
		t.Fatal(err)
	}
	leaf, err := parseCertificate([]byte(certPEM))
	if err != nil {
		t.Fatal(err)
	}
	return leaf
}

func (f *renewFixture) renew(t *testing.T, peer *x509.Certificate) (*x509.Certificate, error) {
	t.Helper()
	csrPEM, _ := newTestCSR(t, f.site, f.node)
	response, err := f.service.Renew(f.ctx, RenewRequest{
		Peer: peer, SiteID: f.site, CollectorID: f.node, CSRPEM: csrPEM,
	})
	if err != nil {
		return nil, err
	}
	leaf, err := parseCertificate([]byte(response.CertificatePEM))
	if err != nil {
		t.Fatal(err)
	}
	return leaf, nil
}

func (f *renewFixture) serials(t *testing.T) (current, previous *string) {
	t.Helper()
	if err := f.pool.QueryRow(f.ctx, `
SELECT certificate_serial, previous_certificate_serial FROM collectors
WHERE site_id = $1 AND collector_id = $2`, f.site, f.node).Scan(&current, &previous); err != nil {
		t.Fatal(err)
	}
	return current, previous
}

func TestRenewSwapsTheRegisteredSerial(t *testing.T) {
	f := newRenewFixture(t, "renew-swap")
	old := f.issueRegistered(t)

	renewed, err := f.renew(t, old)
	if err != nil {
		t.Fatalf("Renew() error = %v", err)
	}

	if err := renewed.CheckSignatureFrom(f.service.authority.certificate); err != nil {
		t.Fatalf("renewed certificate signature: %v", err)
	}
	id, err := identity.FromCertificate(renewed)
	if err != nil || id.SiteID != f.site || id.CollectorID != f.node {
		t.Fatalf("renewed identity = %#v, %v", id, err)
	}
	current, previous := f.serials(t)
	if *current != renewed.SerialNumber.String() || *previous != old.SerialNumber.String() {
		t.Fatalf("serials current=%v previous=%v", *current, *previous)
	}
}

func TestRenewRetryAfterALostResponse(t *testing.T) {
	f := newRenewFixture(t, "renew-retry")
	old := f.issueRegistered(t)

	lost, err := f.renew(t, old) // the collector never receives this one
	if err != nil {
		t.Fatal(err)
	}
	retried, err := f.renew(t, old)
	if err != nil {
		t.Fatalf("retry with the replaced certificate: %v", err)
	}

	current, previous := f.serials(t)
	if *current != retried.SerialNumber.String() || *previous != old.SerialNumber.String() {
		t.Fatalf("serials current=%v previous=%v", *current, *previous)
	}
	if _, err := f.renew(t, lost); !errors.Is(err, ErrRejected) {
		t.Fatalf("superseded lost certificate: err = %v, want ErrRejected", err)
	}
}

func TestRenewChainsForward(t *testing.T) {
	f := newRenewFixture(t, "renew-chain")
	first := f.issueRegistered(t)
	second, err := f.renew(t, first)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.renew(t, second); err != nil {
		t.Fatalf("renew with the new certificate: %v", err)
	}
	// Two renewals on, the first certificate is neither current nor previous.
	if _, err := f.renew(t, first); !errors.Is(err, ErrRejected) {
		t.Fatalf("stale certificate: err = %v, want ErrRejected", err)
	}
}

func TestRenewRejections(t *testing.T) {
	f := newRenewFixture(t, "renew-reject")
	leaf := f.issueRegistered(t)

	if _, err := f.service.Renew(f.ctx, RenewRequest{
		Peer: leaf, SiteID: f.site, CollectorID: "someone-else", CSRPEM: "x",
	}); !errors.Is(err, ErrRejected) {
		t.Fatalf("body identity mismatch: err = %v", err)
	}

	otherCSR, _ := newTestCSR(t, f.site, "someone-else")
	if _, err := f.service.Renew(f.ctx, RenewRequest{
		Peer: leaf, SiteID: f.site, CollectorID: f.node, CSRPEM: otherCSR,
	}); !errors.Is(err, ErrInvalidRequest) {
		t.Fatalf("CSR identity mismatch: err = %v", err)
	}

	if _, err := f.pool.Exec(f.ctx, `
UPDATE collectors SET disabled_at = now() WHERE site_id = $1 AND collector_id = $2`,
		f.site, f.node); err != nil {
		t.Fatal(err)
	}
	if _, err := f.renew(t, leaf); !errors.Is(err, ErrRejected) {
		t.Fatalf("disabled collector: err = %v", err)
	}
}

func TestRenewRequiresAFreshKey(t *testing.T) {
	f := newRenewFixture(t, "renew-key")
	csrPEM, _ := newTestCSR(t, f.site, f.node)
	csr, err := parseCSR(csrPEM)
	if err != nil {
		t.Fatal(err)
	}
	certPEM, serial, notAfter, err := f.service.authority.issue(
		f.service.now(), identity.Collector{SiteID: f.site, CollectorID: f.node}, csr,
	)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.pool.Exec(f.ctx, `
UPDATE collectors SET certificate_serial = $3, certificate_not_after = $4
WHERE site_id = $1 AND collector_id = $2`, f.site, f.node, serial, notAfter); err != nil {
		t.Fatal(err)
	}
	leaf, _ := parseCertificate([]byte(certPEM))

	if _, err := f.service.Renew(f.ctx, RenewRequest{
		Peer: leaf, SiteID: f.site, CollectorID: f.node, CSRPEM: csrPEM,
	}); !errors.Is(err, ErrInvalidRequest) {
		t.Fatalf("same key: err = %v, want ErrInvalidRequest", err)
	}
}

func TestEnrollmentClearsTheRenewalFallback(t *testing.T) {
	f := newRenewFixture(t, "renew-reenroll")
	old := f.issueRegistered(t)
	if _, err := f.renew(t, old); err != nil {
		t.Fatal(err)
	}
	if _, err := f.pool.Exec(f.ctx, `
UPDATE collectors SET certificate_serial = 'fresh-enrollment', previous_certificate_serial = NULL
WHERE site_id = $1 AND collector_id = $2`, f.site, f.node); err != nil {
		t.Fatal(err)
	}
	if _, err := f.renew(t, old); !errors.Is(err, ErrRejected) {
		t.Fatalf("pre-enrollment certificate: err = %v, want ErrRejected", err)
	}
}
