# ADR 0013 — TanStack for the Site and Global Dashboards

- **Status:** Accepted
- **Date:** 2026-11-04
- **Supersedes:** the "SvelteKit" framework annotation on `frontend/` and
  `frontend-global/` in [ADR 0001](0001-canonical-service-layout.md). The
  source roots themselves are unchanged.

## Context

ADR 0001 named SvelteKit for both UIs. No frontend source exists yet (UI-01,
#98), so the choice can change without migration cost. The project owner has
directed a move to the TanStack ecosystem.

The dashboards are data-dense operator views: fleet tables with sorting and
filtering, time-range queries against the site API, live updates over
WebSocket, and a topology map. Their hard constraints come from the rest of
the architecture, not from the framework:

- the site must run fully air-gapped (AIR-01), so the UI ships as files with
  no runtime package fetch and no CDN;
- the hub runs least-privilege containers behind Nginx (DEP-01), so a UI
  that needs no server process of its own is one fewer service to harden;
- all data comes from the Go site API (`backend/api/`) and, later, the global
  API; there is no server-side rendering requirement.

## Decision

Both UIs are **static single-page applications** built with:

| Concern | Choice |
|---|---|
| Language / view layer | TypeScript, React |
| Build | Vite, emitting static assets only |
| Routing | **TanStack Router** — file-based, type-safe route params and search params (time range, filters live in the URL) |
| Server state | **TanStack Query** — every API call, polling, cache invalidation from WebSocket events |
| Tables | **TanStack Table** — fleet, alerts, maintenance, audit and evidence lists |
| Long lists | **TanStack Virtual** where a table or timeline can exceed a few hundred rows |
| Forms | **TanStack Form** for maintenance windows, silences and settings |

**TanStack Start is not used.** It adds a Node server runtime for SSR and
server functions that this architecture does not need. Nginx serves the built
assets and proxies `/api/` to the Go API, exactly as the SvelteKit static SPA
was planned to be served. Revisit only with a measured need for SSR.

Rules that follow from the constraints above:

- API types are generated from the versioned REST contract (CON-03, #68), not
  hand-written; Query keys include `site_id` so cached data cannot cross a
  tenant boundary.
- Every query has explicit loading, empty and error states and honours the
  API's error envelope.
- WebSocket messages invalidate or patch Query caches; they never become a
  second source of truth.
- No runtime dependency is loaded from the network; the production bundle is
  self-contained and its dependencies are pinned in a lockfile.

Charting and the topology-map renderer are not TanStack libraries. They are
decided in [ADR 0016](0016-astryx-design-system.md): ECharts for charts and
cytoscape for the topology map.

## Consequences

- `frontend/` and `frontend-global/` keep the roots ADR 0001 assigned; only the
  framework annotation changes. Read ADR 0001's layout together with this ADR.
- Specs and issues that said "SvelteKit" now mean the stack above.
- CI gains a Node toolchain for build, type-check, lint and unit tests; the
  runtime image remains Nginx plus static files.
- Browser E2E tests (Phase 12 exit gate) run against the built bundle, not a
  dev server.
- The component and theme layer is Astryx, which amends this ADR without
  superseding it. See [ADR 0016](0016-astryx-design-system.md).
