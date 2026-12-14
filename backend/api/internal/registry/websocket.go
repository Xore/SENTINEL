package registry

import (
	"context"
	"crypto/sha256"
	"errors"
	"time"

	"github.com/Xore/analyseLaptop/backend/api/internal/auth"
	"github.com/jackc/pgx/v5"
)

// SaveWebSocketTicket authorizes one site and bounds the credential by both
// the database clock and the parent JWT. A zero expiry means access was denied.
func (s *Store) SaveWebSocketTicket(ctx context.Context, digest [sha256.Size]byte, p auth.Principal, site string) (time.Time, error) {
	ctx, cancel := context.WithTimeout(ctx, s.queryTimeout)
	defer cancel()
	var expires time.Time
	err := s.pool.QueryRow(ctx, `
        WITH expired AS (
            DELETE FROM websocket_tickets WHERE expires_at <= statement_timestamp()
        )
        INSERT INTO websocket_tickets
            (ticket_sha256, user_id, site_id, role, token_issued_at, token_expires_at, expires_at)
        SELECT $1, u.user_id, a.site_id, u.role, $2, $3,
               LEAST(statement_timestamp() + interval '15 seconds', $3::timestamptz)
          FROM users u JOIN user_site_access a USING (user_id)
         WHERE u.user_id = $4 AND u.role = $5 AND u.disabled_at IS NULL
           AND u.token_not_before <= $2 AND $3 > statement_timestamp()
           AND a.site_id = $6 AND a.site_id = ANY($7::text[])
        RETURNING expires_at`, digest[:], p.IssuedAt, p.ExpiresAt, p.UserID, p.Role, site, p.SiteIDs,
	).Scan(&expires)
	if errors.Is(err, pgx.ErrNoRows) {
		return time.Time{}, nil
	}
	if err != nil {
		return time.Time{}, ErrUnavailable
	}
	return expires.UTC(), nil
}

// TakeWebSocketTicket atomically removes a ticket across all API replicas.
// Its original user and single site must still pass AuthorizedSites before use.
func (s *Store) TakeWebSocketTicket(ctx context.Context, digest [sha256.Size]byte) (auth.Principal, error) {
	ctx, cancel := context.WithTimeout(ctx, s.queryTimeout)
	defer cancel()
	var p auth.Principal
	err := s.pool.QueryRow(ctx, `
        WITH taken AS (
            DELETE FROM websocket_tickets WHERE ticket_sha256 = $1 RETURNING *
        )
        SELECT user_id, role, ARRAY[site_id], token_issued_at, token_expires_at
          FROM taken WHERE expires_at > clock_timestamp()`, digest[:],
	).Scan(&p.UserID, &p.Role, &p.SiteIDs, &p.IssuedAt, &p.ExpiresAt)
	if errors.Is(err, pgx.ErrNoRows) {
		return auth.Principal{}, nil
	}
	if err != nil {
		return auth.Principal{}, ErrUnavailable
	}
	return p, nil
}

// AuthorizedSites intersects the JWT or ticket scope with live grants in one
// query, including users who can access a site with no registered collectors.
func (s *Store) AuthorizedSites(ctx context.Context, p auth.Principal) ([]string, error) {
	ctx, cancel := context.WithTimeout(ctx, s.queryTimeout)
	defer cancel()
	var sites []string
	err := s.pool.QueryRow(ctx, `
        SELECT ARRAY(
            SELECT a.site_id FROM users u JOIN user_site_access a USING (user_id)
             WHERE u.user_id = $1 AND u.role = $2 AND u.disabled_at IS NULL
               AND u.token_not_before <= $3 AND a.site_id = ANY($4::text[])
             ORDER BY a.site_id
        )`, p.UserID, p.Role, p.IssuedAt, p.SiteIDs,
	).Scan(&sites)
	if err != nil {
		return nil, ErrUnavailable
	}
	return sites, nil
}
