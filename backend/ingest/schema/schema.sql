--
-- PostgreSQL database dump
--



SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: reject_notification_attempt_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_notification_attempt_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'notification attempt records are append-only';
END;
$$;


--
-- Name: reject_operational_audit_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_operational_audit_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'operational audit records are append-only';
END;
$$;


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: alert_instances; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.alert_instances (
    alert_id uuid NOT NULL,
    site_id text NOT NULL,
    dedup_key text NOT NULL,
    severity text NOT NULL,
    summary text NOT NULL,
    source text NOT NULL,
    fired_at timestamp with time zone NOT NULL,
    version bigint DEFAULT 1 NOT NULL,
    created_by text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    acknowledged_at timestamp with time zone,
    acknowledged_by text,
    silenced_until timestamp with time zone,
    silenced_by text,
    silence_reason text,
    CONSTRAINT alert_instances_check CHECK ((((acknowledged_at IS NULL) AND (acknowledged_by IS NULL)) OR ((acknowledged_at IS NOT NULL) AND (acknowledged_by IS NOT NULL)))),
    CONSTRAINT alert_instances_check1 CHECK ((((silenced_until IS NULL) AND (silenced_by IS NULL)) OR ((silenced_until IS NOT NULL) AND (silenced_by IS NOT NULL)))),
    CONSTRAINT alert_instances_dedup_key_check CHECK ((((char_length(dedup_key) >= 1) AND (char_length(dedup_key) <= 200)) AND (dedup_key = btrim(dedup_key)))),
    CONSTRAINT alert_instances_severity_check CHECK ((severity = ANY (ARRAY['info'::text, 'warning'::text, 'critical'::text]))),
    CONSTRAINT alert_instances_silence_reason_check CHECK (((silence_reason IS NULL) OR (((char_length(silence_reason) >= 1) AND (char_length(silence_reason) <= 500)) AND (silence_reason = btrim(silence_reason))))),
    CONSTRAINT alert_instances_source_check CHECK ((((char_length(source) >= 1) AND (char_length(source) <= 100)) AND (source = btrim(source)))),
    CONSTRAINT alert_instances_summary_check CHECK ((((char_length(summary) >= 1) AND (char_length(summary) <= 500)) AND (summary = btrim(summary)))),
    CONSTRAINT alert_instances_version_check CHECK ((version > 0))
);


--
-- Name: collectors; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.collectors (
    site_id text NOT NULL,
    collector_id text NOT NULL,
    certificate_serial text,
    certificate_not_after timestamp with time zone,
    enrolled_at timestamp with time zone DEFAULT now() NOT NULL,
    disabled_at timestamp with time zone,
    last_seen timestamp with time zone,
    previous_certificate_serial text,
    CONSTRAINT collectors_collector_id_check CHECK ((collector_id ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'::text))
);


--
-- Name: durable_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.durable_events (
    tenant_id text DEFAULT 'local'::text NOT NULL,
    site_id text NOT NULL,
    event_id uuid NOT NULL,
    collector_id text,
    schema_version integer NOT NULL,
    event_type text NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    idempotency_key text NOT NULL,
    content_sha256 bytea NOT NULL,
    payload json NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    quarantined boolean DEFAULT false NOT NULL,
    correlation_id uuid,
    producer json,
    CONSTRAINT durable_events_content_sha256_check CHECK ((octet_length(content_sha256) = 32)),
    CONSTRAINT durable_events_schema_version_check CHECK ((schema_version > 0))
);


--
-- Name: enrollment_tokens; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.enrollment_tokens (
    token_sha256 bytea NOT NULL,
    site_id text NOT NULL,
    collector_id text NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    consumed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT enrollment_tokens_token_sha256_check CHECK ((octet_length(token_sha256) = 32))
);


--
-- Name: event_hash_conflicts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.event_hash_conflicts (
    tenant_id text NOT NULL,
    site_id text NOT NULL,
    event_id uuid NOT NULL,
    collector_id text NOT NULL,
    attempted_sha256 bytea NOT NULL,
    rejected_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT event_hash_conflicts_attempted_sha256_check CHECK ((octet_length(attempted_sha256) = 32))
);


--
-- Name: federation_outbox; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.federation_outbox (
    tenant_id text DEFAULT 'local'::text NOT NULL,
    site_id text NOT NULL,
    event_id uuid NOT NULL,
    attempt_count integer DEFAULT 0 NOT NULL,
    next_attempt_at timestamp with time zone DEFAULT now() NOT NULL,
    acknowledged_at timestamp with time zone,
    last_error_code text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT federation_outbox_attempt_count_check CHECK ((attempt_count >= 0))
);


--
-- Name: maintenance_windows; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.maintenance_windows (
    window_id uuid NOT NULL,
    site_id text NOT NULL,
    starts_at timestamp with time zone NOT NULL,
    ends_at timestamp with time zone NOT NULL,
    reason text NOT NULL,
    version bigint DEFAULT 1 NOT NULL,
    created_by text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    ended_at timestamp with time zone,
    ended_by text,
    CONSTRAINT maintenance_windows_check CHECK ((ends_at > starts_at)),
    CONSTRAINT maintenance_windows_check1 CHECK ((ends_at <= (starts_at + '31 days'::interval))),
    CONSTRAINT maintenance_windows_check2 CHECK ((((ended_at IS NULL) AND (ended_by IS NULL)) OR ((ended_at IS NOT NULL) AND (ended_by IS NOT NULL)))),
    CONSTRAINT maintenance_windows_reason_check CHECK ((((char_length(reason) >= 1) AND (char_length(reason) <= 500)) AND (reason = btrim(reason)))),
    CONSTRAINT maintenance_windows_version_check CHECK ((version > 0))
);


--
-- Name: notification_attempts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.notification_attempts (
    attempt_id uuid NOT NULL,
    notification_id uuid NOT NULL,
    attempt_no integer NOT NULL,
    outcome text NOT NULL,
    detail text DEFAULT ''::text NOT NULL,
    attempted_by text NOT NULL,
    attempted_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT notification_attempts_attempt_no_check CHECK ((attempt_no > 0)),
    CONSTRAINT notification_attempts_attempted_by_check CHECK ((((char_length(attempted_by) >= 1) AND (char_length(attempted_by) <= 100)) AND (attempted_by = btrim(attempted_by)))),
    CONSTRAINT notification_attempts_detail_check CHECK ((octet_length(detail) <= 500)),
    CONSTRAINT notification_attempts_outcome_check CHECK ((outcome = ANY (ARRAY['success'::text, 'retryable_failure'::text, 'permanent_failure'::text])))
);


--
-- Name: notification_outbox; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.notification_outbox (
    notification_id uuid NOT NULL,
    site_id text NOT NULL,
    channel text NOT NULL,
    dedup_key text NOT NULL,
    payload jsonb NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    max_attempts integer DEFAULT 8 NOT NULL,
    next_attempt_at timestamp with time zone DEFAULT now() NOT NULL,
    leased_by text,
    lease_expires_at timestamp with time zone,
    last_error text,
    version bigint DEFAULT 1 NOT NULL,
    created_by text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    delivered_at timestamp with time zone,
    CONSTRAINT notification_outbox_attempts_check CHECK ((attempts >= 0)),
    CONSTRAINT notification_outbox_channel_check CHECK ((channel = ANY (ARRAY['webhook'::text, 'smtp'::text]))),
    CONSTRAINT notification_outbox_check CHECK (((leased_by IS NULL) = (lease_expires_at IS NULL))),
    CONSTRAINT notification_outbox_check1 CHECK (((status = 'delivered'::text) = (delivered_at IS NOT NULL))),
    CONSTRAINT notification_outbox_check2 CHECK (((status = ANY (ARRAY['pending'::text, 'leased'::text])) OR (leased_by IS NULL))),
    CONSTRAINT notification_outbox_dedup_key_check CHECK ((((char_length(dedup_key) >= 1) AND (char_length(dedup_key) <= 200)) AND (dedup_key = btrim(dedup_key)))),
    CONSTRAINT notification_outbox_last_error_check CHECK (((last_error IS NULL) OR (((char_length(last_error) >= 1) AND (char_length(last_error) <= 500)) AND (last_error = btrim(last_error))))),
    CONSTRAINT notification_outbox_leased_by_check CHECK (((leased_by IS NULL) OR (((char_length(leased_by) >= 1) AND (char_length(leased_by) <= 100)) AND (leased_by = btrim(leased_by))))),
    CONSTRAINT notification_outbox_max_attempts_check CHECK (((max_attempts >= 1) AND (max_attempts <= 32))),
    CONSTRAINT notification_outbox_payload_check CHECK (((jsonb_typeof(payload) = 'object'::text) AND (octet_length((payload)::text) <= 8192))),
    CONSTRAINT notification_outbox_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'leased'::text, 'delivered'::text, 'dead'::text]))),
    CONSTRAINT notification_outbox_version_check CHECK ((version > 0))
);


--
-- Name: operational_audit_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.operational_audit_log (
    audit_id uuid NOT NULL,
    site_id text NOT NULL,
    actor_user_id text NOT NULL,
    action text NOT NULL,
    resource_type text NOT NULL,
    resource_id uuid NOT NULL,
    resource_version bigint NOT NULL,
    details jsonb DEFAULT '{}'::jsonb NOT NULL,
    occurred_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT operational_audit_log_action_check CHECK ((action = ANY (ARRAY['maintenance.created'::text, 'maintenance.ended'::text, 'alert.raised'::text, 'alert.acknowledged'::text, 'alert.silenced'::text]))),
    CONSTRAINT operational_audit_log_details_check CHECK ((jsonb_typeof(details) = 'object'::text)),
    CONSTRAINT operational_audit_log_resource_type_check CHECK ((resource_type = ANY (ARRAY['maintenance_window'::text, 'alert_instance'::text]))),
    CONSTRAINT operational_audit_log_resource_version_check CHECK ((resource_version > 0))
);


--
-- Name: sentinel_schema_migrations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sentinel_schema_migrations (
    version bigint NOT NULL,
    filename text NOT NULL,
    sha256 bytea NOT NULL,
    applied_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT sentinel_schema_migrations_sha256_check CHECK ((octet_length(sha256) = 32)),
    CONSTRAINT sentinel_schema_migrations_version_check CHECK ((version > 0))
);


--
-- Name: sites; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sites (
    site_id text NOT NULL,
    display_name text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    tenant_id text DEFAULT 'local'::text NOT NULL,
    CONSTRAINT sites_site_id_check CHECK ((site_id ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'::text)),
    CONSTRAINT sites_tenant_id_check CHECK ((tenant_id ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'::text))
);


--
-- Name: user_site_access; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.user_site_access (
    user_id text NOT NULL,
    site_id text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: users; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.users (
    user_id text NOT NULL,
    role text NOT NULL,
    token_not_before timestamp with time zone DEFAULT '-infinity'::timestamp with time zone NOT NULL,
    disabled_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT users_role_check CHECK ((role = ANY (ARRAY['viewer'::text, 'operator'::text, 'analyst'::text, 'admin'::text, 'ot-operator'::text]))),
    CONSTRAINT users_user_id_check CHECK ((user_id ~ '^[A-Za-z0-9][A-Za-z0-9._@-]{0,127}$'::text))
);


--
-- Name: websocket_tickets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.websocket_tickets (
    ticket_sha256 bytea NOT NULL,
    user_id text NOT NULL,
    site_id text NOT NULL,
    role text NOT NULL,
    token_issued_at timestamp with time zone NOT NULL,
    token_expires_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    CONSTRAINT websocket_tickets_check CHECK ((expires_at <= token_expires_at)),
    CONSTRAINT websocket_tickets_ticket_sha256_check CHECK ((octet_length(ticket_sha256) = 32))
);


--
-- Name: alert_instances alert_instances_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.alert_instances
    ADD CONSTRAINT alert_instances_pkey PRIMARY KEY (alert_id);


--
-- Name: alert_instances alert_instances_site_id_dedup_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.alert_instances
    ADD CONSTRAINT alert_instances_site_id_dedup_key_key UNIQUE (site_id, dedup_key);


--
-- Name: collectors collectors_certificate_serial_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collectors
    ADD CONSTRAINT collectors_certificate_serial_key UNIQUE (certificate_serial);


--
-- Name: collectors collectors_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collectors
    ADD CONSTRAINT collectors_pkey PRIMARY KEY (site_id, collector_id);


--
-- Name: collectors collectors_previous_certificate_serial_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collectors
    ADD CONSTRAINT collectors_previous_certificate_serial_key UNIQUE (previous_certificate_serial);


--
-- Name: durable_events durable_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.durable_events
    ADD CONSTRAINT durable_events_pkey PRIMARY KEY (tenant_id, site_id, event_id);


--
-- Name: durable_events durable_events_tenant_id_site_id_idempotency_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.durable_events
    ADD CONSTRAINT durable_events_tenant_id_site_id_idempotency_key_key UNIQUE (tenant_id, site_id, idempotency_key);


--
-- Name: enrollment_tokens enrollment_tokens_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.enrollment_tokens
    ADD CONSTRAINT enrollment_tokens_pkey PRIMARY KEY (token_sha256);


--
-- Name: federation_outbox federation_outbox_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.federation_outbox
    ADD CONSTRAINT federation_outbox_pkey PRIMARY KEY (tenant_id, site_id, event_id);


--
-- Name: maintenance_windows maintenance_windows_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_windows
    ADD CONSTRAINT maintenance_windows_pkey PRIMARY KEY (window_id);


--
-- Name: notification_attempts notification_attempts_notification_id_attempt_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_attempts
    ADD CONSTRAINT notification_attempts_notification_id_attempt_no_key UNIQUE (notification_id, attempt_no);


--
-- Name: notification_attempts notification_attempts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_attempts
    ADD CONSTRAINT notification_attempts_pkey PRIMARY KEY (attempt_id);


--
-- Name: notification_outbox notification_outbox_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_outbox
    ADD CONSTRAINT notification_outbox_pkey PRIMARY KEY (notification_id);


--
-- Name: notification_outbox notification_outbox_site_id_channel_dedup_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_outbox
    ADD CONSTRAINT notification_outbox_site_id_channel_dedup_key_key UNIQUE (site_id, channel, dedup_key);


--
-- Name: operational_audit_log operational_audit_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_audit_log
    ADD CONSTRAINT operational_audit_log_pkey PRIMARY KEY (audit_id);


--
-- Name: sentinel_schema_migrations sentinel_schema_migrations_filename_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sentinel_schema_migrations
    ADD CONSTRAINT sentinel_schema_migrations_filename_key UNIQUE (filename);


--
-- Name: sentinel_schema_migrations sentinel_schema_migrations_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sentinel_schema_migrations
    ADD CONSTRAINT sentinel_schema_migrations_pkey PRIMARY KEY (version);


--
-- Name: sites sites_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sites
    ADD CONSTRAINT sites_pkey PRIMARY KEY (site_id);


--
-- Name: user_site_access user_site_access_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_site_access
    ADD CONSTRAINT user_site_access_pkey PRIMARY KEY (user_id, site_id);


--
-- Name: users users_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (user_id);


--
-- Name: websocket_tickets websocket_tickets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.websocket_tickets
    ADD CONSTRAINT websocket_tickets_pkey PRIMARY KEY (ticket_sha256);


--
-- Name: alert_instances_open_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX alert_instances_open_idx ON public.alert_instances USING btree (site_id, silenced_until) WHERE (acknowledged_at IS NULL);


--
-- Name: alert_instances_site_fired_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX alert_instances_site_fired_idx ON public.alert_instances USING btree (site_id, fired_at DESC, alert_id DESC);


--
-- Name: durable_events_site_time_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX durable_events_site_time_idx ON public.durable_events USING btree (site_id, occurred_at DESC);


--
-- Name: durable_events_type_time_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX durable_events_type_time_idx ON public.durable_events USING btree (event_type, occurred_at DESC);


--
-- Name: federation_outbox_pending_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX federation_outbox_pending_idx ON public.federation_outbox USING btree (next_attempt_at) WHERE (acknowledged_at IS NULL);


--
-- Name: maintenance_windows_open_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX maintenance_windows_open_idx ON public.maintenance_windows USING btree (site_id, ends_at) WHERE (ended_at IS NULL);


--
-- Name: maintenance_windows_site_time_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX maintenance_windows_site_time_idx ON public.maintenance_windows USING btree (site_id, starts_at DESC, window_id DESC);


--
-- Name: notification_outbox_pending_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX notification_outbox_pending_idx ON public.notification_outbox USING btree (next_attempt_at, notification_id) WHERE (status = ANY (ARRAY['pending'::text, 'leased'::text]));


--
-- Name: notification_outbox_site_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX notification_outbox_site_idx ON public.notification_outbox USING btree (site_id, created_at DESC, notification_id DESC);


--
-- Name: operational_audit_resource_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX operational_audit_resource_idx ON public.operational_audit_log USING btree (resource_type, resource_id, resource_version);


--
-- Name: operational_audit_site_time_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX operational_audit_site_time_idx ON public.operational_audit_log USING btree (site_id, occurred_at DESC, audit_id DESC);


--
-- Name: user_site_access_site_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX user_site_access_site_idx ON public.user_site_access USING btree (site_id, user_id);


--
-- Name: websocket_tickets_expiry_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX websocket_tickets_expiry_idx ON public.websocket_tickets USING btree (expires_at);


--
-- Name: notification_attempts notification_attempts_no_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER notification_attempts_no_update BEFORE DELETE OR UPDATE ON public.notification_attempts FOR EACH ROW EXECUTE FUNCTION public.reject_notification_attempt_mutation();


--
-- Name: operational_audit_log operational_audit_no_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER operational_audit_no_update BEFORE DELETE OR UPDATE ON public.operational_audit_log FOR EACH ROW EXECUTE FUNCTION public.reject_operational_audit_mutation();


--
-- Name: alert_instances alert_instances_acknowledged_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.alert_instances
    ADD CONSTRAINT alert_instances_acknowledged_by_fkey FOREIGN KEY (acknowledged_by) REFERENCES public.users(user_id);


--
-- Name: alert_instances alert_instances_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.alert_instances
    ADD CONSTRAINT alert_instances_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(user_id);


--
-- Name: alert_instances alert_instances_silenced_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.alert_instances
    ADD CONSTRAINT alert_instances_silenced_by_fkey FOREIGN KEY (silenced_by) REFERENCES public.users(user_id);


--
-- Name: alert_instances alert_instances_site_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.alert_instances
    ADD CONSTRAINT alert_instances_site_id_fkey FOREIGN KEY (site_id) REFERENCES public.sites(site_id);


--
-- Name: collectors collectors_site_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collectors
    ADD CONSTRAINT collectors_site_id_fkey FOREIGN KEY (site_id) REFERENCES public.sites(site_id);


--
-- Name: durable_events durable_events_site_id_collector_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.durable_events
    ADD CONSTRAINT durable_events_site_id_collector_id_fkey FOREIGN KEY (site_id, collector_id) REFERENCES public.collectors(site_id, collector_id);


--
-- Name: durable_events durable_events_site_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.durable_events
    ADD CONSTRAINT durable_events_site_id_fkey FOREIGN KEY (site_id) REFERENCES public.sites(site_id);


--
-- Name: enrollment_tokens enrollment_tokens_site_id_collector_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.enrollment_tokens
    ADD CONSTRAINT enrollment_tokens_site_id_collector_id_fkey FOREIGN KEY (site_id, collector_id) REFERENCES public.collectors(site_id, collector_id);


--
-- Name: enrollment_tokens enrollment_tokens_site_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.enrollment_tokens
    ADD CONSTRAINT enrollment_tokens_site_id_fkey FOREIGN KEY (site_id) REFERENCES public.sites(site_id);


--
-- Name: event_hash_conflicts event_hash_conflicts_tenant_id_site_id_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.event_hash_conflicts
    ADD CONSTRAINT event_hash_conflicts_tenant_id_site_id_event_id_fkey FOREIGN KEY (tenant_id, site_id, event_id) REFERENCES public.durable_events(tenant_id, site_id, event_id);


--
-- Name: federation_outbox federation_outbox_tenant_id_site_id_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.federation_outbox
    ADD CONSTRAINT federation_outbox_tenant_id_site_id_event_id_fkey FOREIGN KEY (tenant_id, site_id, event_id) REFERENCES public.durable_events(tenant_id, site_id, event_id) ON DELETE CASCADE;


--
-- Name: maintenance_windows maintenance_windows_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_windows
    ADD CONSTRAINT maintenance_windows_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(user_id);


--
-- Name: maintenance_windows maintenance_windows_ended_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_windows
    ADD CONSTRAINT maintenance_windows_ended_by_fkey FOREIGN KEY (ended_by) REFERENCES public.users(user_id);


--
-- Name: maintenance_windows maintenance_windows_site_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_windows
    ADD CONSTRAINT maintenance_windows_site_id_fkey FOREIGN KEY (site_id) REFERENCES public.sites(site_id);


--
-- Name: notification_attempts notification_attempts_notification_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_attempts
    ADD CONSTRAINT notification_attempts_notification_id_fkey FOREIGN KEY (notification_id) REFERENCES public.notification_outbox(notification_id) ON DELETE CASCADE;


--
-- Name: notification_outbox notification_outbox_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_outbox
    ADD CONSTRAINT notification_outbox_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(user_id);


--
-- Name: notification_outbox notification_outbox_site_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_outbox
    ADD CONSTRAINT notification_outbox_site_id_fkey FOREIGN KEY (site_id) REFERENCES public.sites(site_id);


--
-- Name: operational_audit_log operational_audit_log_actor_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_audit_log
    ADD CONSTRAINT operational_audit_log_actor_user_id_fkey FOREIGN KEY (actor_user_id) REFERENCES public.users(user_id);


--
-- Name: operational_audit_log operational_audit_log_site_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_audit_log
    ADD CONSTRAINT operational_audit_log_site_id_fkey FOREIGN KEY (site_id) REFERENCES public.sites(site_id);


--
-- Name: user_site_access user_site_access_site_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_site_access
    ADD CONSTRAINT user_site_access_site_id_fkey FOREIGN KEY (site_id) REFERENCES public.sites(site_id) ON DELETE CASCADE;


--
-- Name: user_site_access user_site_access_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_site_access
    ADD CONSTRAINT user_site_access_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;


--
-- Name: websocket_tickets websocket_tickets_user_id_site_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.websocket_tickets
    ADD CONSTRAINT websocket_tickets_user_id_site_id_fkey FOREIGN KEY (user_id, site_id) REFERENCES public.user_site_access(user_id, site_id) ON DELETE CASCADE;


--
-- PostgreSQL database dump complete
--


