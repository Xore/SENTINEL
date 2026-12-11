-- Existing site-local enrollments share the foundation schema's local tenant.
ALTER TABLE sites
    ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'local'
        CHECK (tenant_id ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$');
