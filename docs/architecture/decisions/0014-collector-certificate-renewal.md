# ADR 0014 — Collector Certificate Renewal

- **Status:** Accepted
- **Date:** 2026-11-04
- **Issue:** #34

## Context

Collectors authenticate to ingest with an mTLS leaf issued at enrollment
(90 days by default). Enrollment uses a single-use bootstrap token, and
ingest authorizes a collector only while its peer certificate's serial equals
`collectors.certificate_serial`. Nothing renewed the leaf, so every collector
stopped exporting after 90 days until an operator issued a new token.

Three constraints shape renewal:

- the bootstrap token is consumed on first use, so renewal cannot reuse it;
- the serial swap must be atomic, or ingest would accept two certificates;
- a lost renewal response must not lock the collector out. If the hub
  commits a new serial but the collector never receives the certificate, the
  collector still holds only the old one.

## Decision

**Endpoint.** `POST /api/pki/renew` on the existing ingest HTTPS listener
(`:8443`), with the same JSON body and response as `/api/pki/enroll`
(`site_id`, `collector_id`, `csr_pem` → `certificate_pem`,
`ca_certificate_pem`). The listener moves from "never request a client
certificate" to **`VerifyClientCertIfGiven` against the collector CA**:

- enrollment and health checks still need no client certificate;
- renewal requires one that the handshake has verified, and a certificate
  from any other CA, or an expired one, fails the handshake;
- the handler reads identity only from the verified leaf. The body's
  `site_id`/`collector_id` must match it, and no bearer token is accepted.

**Hub rules** (`enrollment.Service.Renew`):

- the CSR subject must match the certificate identity, and the CSR key must
  differ from the current one (renewal rotates the key);
- the peer serial must equal `certificate_serial` or the new
  `previous_certificate_serial` (migration 000006). In one transaction the
  hub issues the new leaf, moves the current serial to `previous` (when the
  peer used the current one), and registers the new serial;
- a renewal authenticated with the previous serial is a retry after a lost
  response. It supersedes the certificate that was never installed and
  leaves `previous` unchanged;
- ingest authorization still accepts only `certificate_serial`. The
  previous serial is honoured for renewal alone, and only until that
  certificate expires, which TLS enforces;
- a fresh enrollment clears `previous_certificate_serial`.

**Collector** (`collector/pki/renew.py`):

- checks at start-up and every `backend.renew_check_interval_s` (6 h);
  renews when fewer than `backend.renew_before_days` (14) remain;
- generates a new key, posts the CSR to `backend.renew_url` (default: the
  enroll URL with `enroll` replaced by `renew`) presenting its current leaf,
  and verifies the returned certificate's key, SPIFFE identity, and that it
  extends validity before writing anything;
- swaps the files crash-safely: all three are written as `*.new` and
  fsynced, then renamed key → cert → CA. Start-up recovery finishes an
  interrupted swap or discards one whose certificate does not match the
  live key;
- network failures and 408/425/429/5xx retry with capped backoff. A refusal
  waits for the next regular check, since the certificate is still valid
  and an operator may re-enroll;
- **restarts to load the new credentials.** gRPC channel credentials are
  fixed when the channel is created, so after a renewal the process exits
  with code 75 and `Restart=on-failure` brings it back. Exports in between
  are kept by the durable spool (#32).

## Consequences

- A collector renews itself roughly every 76 days with no operator action.
- A leaked current certificate can renew itself, just as it can export. The
  response is unchanged: disabling the collector stops both, because
  renewal requires `disabled_at IS NULL`.
- The HTTPS listener now sends a CertificateRequest. Clients without a
  certificate are unaffected.
- Collector deployments must restart the process on a non-zero exit
  (`deploy/systemd/analyselaptop-collector.service` does).
- Certificate state is visible as `sentinel_collector_certificate_expiry_seconds`
  and the `certificate` component of `sentinel_collector_health_score`
  (`docs/contracts/METRICS.md`).
