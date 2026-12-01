# Architecture Decision Records

ADRs are immutable after acceptance. Supersede a decision with a new ADR rather
than rewriting its outcome. Implementation must follow accepted ADRs unless an open
`design-question` issue records a blocking conflict.

| ADR | Decision | Status |
|---|---|---|
| [0001](0001-canonical-service-layout.md) | Canonical service and source layout | Accepted (frontend framework superseded by 0013) |
| [0002](0002-telemetry-ingest-and-naming.md) | Telemetry path and metric naming | Accepted |
| [0003](0003-federation-event-replication.md) | Federation transport and event replication | Accepted |
| [0004](0004-federated-learning-privacy.md) | Federated-learning privacy boundary | Accepted |
| [0005](0005-passive-modbus-detection.md) | Passive Modbus write detection contract | Accepted |
| [0006](0006-signed-collector-updates.md) | Signed collector update authority | Accepted |
| [0007](0007-production-ha-and-versioning.md) | HA configuration and version pinning | Accepted |
| [0008](0008-measured-capacity-envelopes.md) | Scale claims require measured envelopes | Accepted |
| [0009](0009-identity-tenancy-and-time.md) | Identity, tenancy, and time invariants | Accepted |
| [0010](0010-database-migrations.md) | Database migration policy | Accepted |
| [0011](0011-direct-probe-backend-routing.md) | Direct probe-to-backend routing | Accepted |
| [0012](0012-collector-reference-hardware.md) | Collector reference hardware baseline (Pi 5 minimum) | Accepted |
| [0013](0013-tanstack-dashboard.md) | TanStack (Router, Query, Table) static SPA for the dashboards | Accepted (amended by 0016) |
| [0014](0014-collector-certificate-renewal.md) | Collector certificate renewal over mTLS with a previous-serial retry fallback | Accepted |
| [0015](0015-windows-host-health.md) | Windows host health through a Windows-only psutil dependency | Accepted |
| [0016](0016-astryx-design-system.md) | Astryx component and theme layer for all SENTINEL dashboards | Accepted |
