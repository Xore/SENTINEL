//go:build integration

package registry

import (
	"context"
	"crypto/sha256"
	"os"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Xore/analyseLaptop/backend/api/internal/auth"
	"github.com/jackc/pgx/v5/pgxpool"
)

func TestWebSocketTicketLifecycle(t *testing.T) {
	dsn := os.Getenv("SENTINEL_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("SENTINEL_TEST_DATABASE_URL is not set")
	}
	ctx := context.Background()
	pool, err := pgxpool.New(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	exec := func(query string) {
		t.Helper()
		if _, err := pool.Exec(ctx, query); err != nil {
			t.Fatal(err)
		}
	}
	const cleanup = "DELETE FROM users WHERE user_id = 'ws-viewer'; DELETE FROM sites WHERE site_id IN ('ws-a','ws-b')"
	exec(cleanup)
	defer exec(cleanup)
	exec(`INSERT INTO sites (site_id, display_name) VALUES ('ws-a','A'),('ws-b','B');
          INSERT INTO users (user_id, role) VALUES ('ws-viewer','viewer');
          INSERT INTO user_site_access (user_id, site_id) VALUES ('ws-viewer','ws-a'),('ws-viewer','ws-b')`)

	store := NewStore(pool, 5*time.Second)
	p := auth.Principal{UserID: "ws-viewer", Role: "viewer", SiteIDs: []string{"ws-a", "ws-b", "ws-c"},
		IssuedAt: time.Now().UTC().Truncate(time.Second), ExpiresAt: time.Now().Add(time.Hour).UTC().Truncate(time.Second)}
	digest := sha256.Sum256([]byte("test ticket"))
	issue := func(p auth.Principal, site string, allowed bool) time.Time {
		t.Helper()
		expiry, err := store.SaveWebSocketTicket(ctx, digest, p, site)
		if err != nil || expiry.IsZero() == allowed {
			t.Fatalf("save for %s: expiry=%v err=%v, allowed=%v", site, expiry, err, allowed)
		}
		return expiry
	}
	denied := func() {
		t.Helper()
		if got, err := store.TakeWebSocketTicket(ctx, digest); err != nil || got.UserID != "" {
			t.Fatalf("expected rejection, got %+v err=%v", got, err)
		}
	}
	checkSites := func(p auth.Principal, want ...string) {
		t.Helper()
		if got, err := store.AuthorizedSites(ctx, p); err != nil || !slices.Equal(got, want) {
			t.Fatalf("sites=%v err=%v want=%v", got, err, want)
		}
	}
	checkSites(p, "ws-a", "ws-b")
	scoped := p
	scoped.SiteIDs = []string{"ws-b"}
	issue(scoped, "ws-a", false)
	issue(p, "ws-c", false)
	expired := p
	expired.ExpiresAt = time.Now().Add(-time.Second)
	issue(expired, "ws-a", false)

	short := p
	short.ExpiresAt = time.Now().Add(10 * time.Second).Truncate(time.Second)
	if !issue(short, "ws-a", true).Equal(short.ExpiresAt) {
		t.Fatal("ticket outlived its parent JWT")
	}
	exec("UPDATE websocket_tickets SET expires_at = now() WHERE user_id = 'ws-viewer'")
	denied()

	if ttl := time.Until(issue(p, "ws-a", true)); ttl <= 0 || ttl > 16*time.Second {
		t.Fatalf("unexpected lifetime %v", ttl)
	}
	var winners atomic.Int32
	var wg sync.WaitGroup
	start := make(chan struct{})
	for range 12 {
		wg.Go(func() {
			<-start
			got, err := store.TakeWebSocketTicket(ctx, digest)
			if err != nil {
				t.Error(err)
			} else if got.UserID != "" {
				winners.Add(1)
				if got.UserID != p.UserID || got.Role != p.Role || !slices.Equal(got.SiteIDs, []string{"ws-a"}) ||
					!got.IssuedAt.Equal(p.IssuedAt) || !got.ExpiresAt.Equal(p.ExpiresAt) {
					t.Errorf("wrong scope: %+v", got)
				}
			}
		})
	}
	close(start)
	wg.Wait()
	if winners.Load() != 1 {
		t.Fatalf("redemptions=%d, want 1", winners.Load())
	}
	denied()

	issue(p, "ws-a", true)
	exec("DELETE FROM user_site_access WHERE user_id='ws-viewer' AND site_id='ws-a'")
	denied()
	checkSites(p, "ws-b")
	exec("UPDATE users SET disabled_at=now() WHERE user_id='ws-viewer'")
	checkSites(p)
	issue(p, "ws-b", false)
	exec("UPDATE users SET disabled_at=NULL, role='admin' WHERE user_id='ws-viewer'")
	checkSites(p)
	issue(p, "ws-b", false)
	exec("UPDATE users SET role='viewer', token_not_before=now()+interval '1 minute' WHERE user_id='ws-viewer'")
	checkSites(p)
	issue(p, "ws-b", false)
}
