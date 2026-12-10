# GitHub Actions Pipeline

## Current required validation

| Workflow | Scope | Required behavior |
|---|---|---|
| `collector.yml` | Python collector | Ruff, mypy, pytest |
| `pylint.yml` | Python collector | Pylint |
| `backend.yml` | Go backend and SQL | gofmt, vet, race tests, build, empty-PostgreSQL migration |
| `container-supply-chain.yml` | Go ingest image | PR/main build, fixed high/critical vulnerability gate, SPDX SBOM; signed multi-arch GHCR publish only for `v*` tags |
| `codeql.yml` | Python, Go, Actions | CodeQL when repository security features permit |

All workflows use least-privilege `contents: read` unless a documented write is
required. Pull-request workflows do not execute untrusted repository code with
write-capable tokens or deployment secrets.

## Python dependency updates

Dependabot groups scheduled pip patch and minor updates separately for
`collector/` and `deploy/hub/stub-pki/`. Security updates run outside the weekly
schedule and can propose a major upgrade. Review major upgrades manually for
compatibility before merging.

If Aikido or a Dependabot alert identifies a vulnerability and Dependabot
cannot open a usable PR, update the affected pins in a manual PR and link the
advisory. Run the collector checks for collector changes and the integration
workflow for stub-pki changes.

## Planned gated delivery

Multi-architecture ingest builds, SBOM generation, vulnerability scanning, and
signed provenance are active. Main and pull requests never publish. Creating a
`v*` tag is the explicit release authorization that publishes immutable version
and commit tags to GHCR, signs the digest with GitHub OIDC, and attaches GitHub
provenance and SBOM attestations. `latest` is never emitted.

The following remain intentionally inactive:

1. protected-environment hub deployment;
2. canary/cohort collector rollout;
3. automatic rollback and post-deploy verification.

These activate only after production Dockerfiles/Compose, immutable image
versioning, GitHub environments, secret bootstrap, and rollback procedures exist.
No workflow may deploy to the documented live Wi-Fi-only collector.
