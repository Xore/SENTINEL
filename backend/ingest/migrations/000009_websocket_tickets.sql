-- Only the digest crosses the database boundary. Removing a site grant
-- invalidates its outstanding tickets even if the grant is later restored.
CREATE TABLE websocket_tickets (
    ticket_sha256 BYTEA PRIMARY KEY CHECK (octet_length(ticket_sha256) = 32),
    user_id TEXT NOT NULL,
    site_id TEXT NOT NULL,
    role TEXT NOT NULL,
    token_issued_at TIMESTAMPTZ NOT NULL,
    token_expires_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL CHECK (expires_at <= token_expires_at),
    FOREIGN KEY (user_id, site_id) REFERENCES user_site_access (user_id, site_id) ON DELETE CASCADE
);

CREATE INDEX websocket_tickets_expiry_idx ON websocket_tickets (expires_at);
