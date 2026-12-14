-- Keep one deduplication key across accepted and quarantined envelopes.
ALTER TABLE durable_events
    ADD COLUMN quarantined BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN correlation_id UUID,
    ADD COLUMN producer JSON,
    ALTER COLUMN payload TYPE JSON USING payload::json;

-- JSON preserves valid escaped U+0000 in opaque payloads and producer strings.

CREATE TABLE event_hash_conflicts (
    tenant_id TEXT NOT NULL,
    site_id TEXT NOT NULL,
    event_id UUID NOT NULL,
    collector_id TEXT NOT NULL,
    attempted_sha256 BYTEA NOT NULL CHECK (octet_length(attempted_sha256) = 32),
    rejected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, site_id, event_id)
        REFERENCES durable_events (tenant_id, site_id, event_id)
);
