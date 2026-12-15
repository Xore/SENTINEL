package registry

import (
	"context"
	"encoding/json"

	"github.com/Xore/analyseLaptop/backend/ingest/internal/envelope"
	"github.com/Xore/analyseLaptop/backend/ingest/internal/ingest"
)

func (r *Postgres) StoreEvent(ctx context.Context, e *envelope.Envelope, quarantined bool) error {
	tx, err := r.pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer tx.Rollback(ctx)
	var producer []byte
	if e.Producer != nil {
		producer, err = json.Marshal(map[string]string{"service": e.Producer.Service, "version": e.Producer.Version})
		if err != nil {
			return err
		}
	}
	tag, err := tx.Exec(ctx, `
		INSERT INTO durable_events (
			tenant_id, site_id, event_id, collector_id, schema_version, event_type,
			occurred_at, observed_at, idempotency_key, content_sha256, payload,
			quarantined, correlation_id, producer
		) VALUES (
			$1, $2, $3, $4, $5, $6, $7, $8, $9, decode($10, 'hex'), $11,
			$12, NULLIF($13, '')::uuid, $14
		)
		ON CONFLICT DO NOTHING`,
		e.TenantID, e.SiteID, e.EventID, e.CollectorID, e.SchemaVersion, e.EventType,
		e.OccurredAt, e.ObservedAt, e.IdempotencyKey, e.ContentSHA256, e.Payload,
		quarantined, e.CorrelationID, producer)
	if err != nil {
		return err
	}
	conflict := false
	if tag.RowsAffected() == 0 {
		// A separate READ COMMITTED statement sees the winner of a concurrent insert.
		// Prefer the existing event ID for auditing if the two keys match different rows.
		var storedEventID string
		err = tx.QueryRow(ctx, `
			SELECT event_id::text,
			       event_id <> $3 OR idempotency_key <> $4 OR content_sha256 <> decode($5, 'hex')
			FROM durable_events
			WHERE tenant_id = $1 AND site_id = $2
			  AND (event_id = $3 OR idempotency_key = $4)
			ORDER BY (event_id = $3) DESC
			LIMIT 1
			FOR SHARE`, e.TenantID, e.SiteID, e.EventID, e.IdempotencyKey, e.ContentSHA256).
			Scan(&storedEventID, &conflict)
		if err != nil {
			return err
		}
		if conflict {
			_, err = tx.Exec(ctx, `
				INSERT INTO event_hash_conflicts
					(tenant_id, site_id, event_id, collector_id, attempted_sha256)
				VALUES ($1, $2, $3, $4, decode($5, 'hex'))`,
				e.TenantID, e.SiteID, storedEventID, e.CollectorID, e.ContentSHA256)
			if err != nil {
				return err
			}
		}
	}
	if err := tx.Commit(ctx); err != nil {
		return err
	}
	if conflict {
		return ingest.ErrEventConflict
	}
	return nil
}
