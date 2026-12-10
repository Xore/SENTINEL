# Metrics Contract

The machine-readable catalog [`contracts/metrics/catalog-v1.json`](../../contracts/metrics/catalog-v1.json)
(schema: `catalog-v1.schema.json` beside it) is the **source of truth** for
every canonical name, type, unit, label, bounded value set and cardinality
below. This document explains the rules. The two must agree; the collector
tests in `collector/tests/contracts/` fail when they do not, and the
collector's registered instruments are checked against the catalog on every
CI run.

## Naming

- New project metrics start with `sentinel_`.
- Use base SI units in names where Prometheus conventions require them:
  `_seconds`, `_bytes`, `_total`, `_ratio`.
- Counters end in `_total`; state and current values are gauges.
- Do not encode units in labels.
- Units in the tables are UCUM codes: `s` (seconds), `1` (dimensionless),
  `By` (bytes), `By/s` (bytes per second). `dBm` is the one non-UCUM unit,
  kept for Wi-Fi signal strength, which the catalog allows by name.

`collector_heartbeat_total` is a temporary Phase 1 compatibility name. Emit
`sentinel_collector_heartbeat_total` as canonical and retain the old name only
until consumers migrate.

## Required resource attributes

Every collector metric includes:

These are OTLP resource attributes. Prometheus-side label names come from
resource promotion, so the table gives both the OTLP key and the metric label.

| OTLP resource attribute | Metric label | Rule | Ingest enforces it |
|---|---|---|---|
| `site_id` | `site_id` | ADR 0009 identifier, certificate-bound | yes |
| `collector_id` | `collector_id` | ADR 0009 identifier, certificate-bound | yes |
| `service.name` | `service_name` | `sentinel-collector` (ingest also accepts the legacy `analyselaptop-collector`) | yes |
| `service.version` | `service_version` | released collector semantic version | yes |

Ingest requires `site_id` and `collector_id` to match the client certificate.
It requires `service.name` to be `sentinel-collector` or the legacy
`analyselaptop-collector`. Both service names follow the same validation rules. The catalog
requires a semantic version in `service.version`, including for prereleases.

## Label policy

Allowed point labels are enumerated values or controlled identifiers:
`target_id`, `interface`, `check`, `outcome`, `state`, `record_type`,
`reason`, `component` and the bounded MTR `hop` index. Each family lists its
own labels in the tables below, and the catalog gives each label's value set or
bound. `site_id` and `collector_id` are resource attributes, not point labels
(see above). `record_type` is restricted to the configured DNS allow-list; it
is never arbitrary response data.

Forbidden labels include:

- arbitrary exception/error text;
- raw URL/path/query values;
- packet payload or OT register content;
- unhashed user identifiers;
- dynamically generated request/event IDs;
- raw SSID when it can contain customer/user data;
- unbounded IP/MAC/flow tuples outside explicitly capped flow metrics.

Cardinality budgets must be stated beside each metric family. The per-family
figures in the tables are the enforced bounds. A default collector budget of
2,000 active series is the intended ceiling, but the dropped-series metric
that was meant to report going over it is not implemented yet (follow-up), so
it is not a current guarantee.

## Phase 1 canonical families

| Metric | Type | Unit | Extra labels | Cardinality |
|---|---|---|---|---:|
| `sentinel_collector_heartbeat_total` | counter | `1` | none | 1/collector |
| `sentinel_collector_check_runs_total` | counter | `1` | `check`, `outcome` | <= 64/collector |
| `sentinel_collector_check_duration_seconds` | histogram | `s` | `check` | <= 32/collector |
| `sentinel_collector_export_failures_total` | counter | `1` | `reason` enum | <= 8/collector |
| `sentinel_collector_cycle_duration_seconds` | histogram | `s` | none | 1/collector |
| `sentinel_collector_event_loop_lag_seconds` (planned) | gauge | `s` | none | 1/collector |

Label values:

- `check` is the scheduler's check name: `heartbeat`, `host_cpu`, `host_disk`,
  `host_load`, `host_memory`, `host_network`, `host_process`, `host_service`,
  `net_dns`, `net_http`, `net_icmp`, `net_latency`, `net_mtr`, `net_tcp`,
  `net_wifi`. The catalog holds this fixed set.
- `outcome` is `ok`, `failed`, `timeout` or `exception`.
- `sentinel_collector_event_loop_lag_seconds` is **planned**: the loop
  watchdog currently only logs `event_loop.blocked`, so the gauge is not
  emitted yet. The catalog marks it `planned`, and a test fails if the
  collector starts emitting it without the status changing.

## Phase 2 core network families

All target-bearing families use the operator-assigned `target_id`; raw hosts,
IP addresses, ports, URLs, paths, queries, and credentials are forbidden as
metric attributes. Cardinality below is expressed as logical instrument series
before any backend histogram projection.

| Metric | Type | Unit | Extra labels | Cardinality |
|---|---|---|---|---:|
| `sentinel_collector_icmp_rtt_seconds` | histogram | `s` | `target_id` | <= 32/collector |
| `sentinel_collector_icmp_loss_ratio` | gauge | `1` | `target_id` | <= 32/collector |
| `sentinel_collector_tcp_connect_seconds` | histogram | `s` | `target_id` | <= 32/collector |
| `sentinel_collector_http_response_seconds` | histogram | `s` | `target_id`, `state` (`ok`/`error`) | <= 64/collector |
| `sentinel_collector_dns_resolve_seconds` | histogram | `s` | `target_id`, `record_type` | <= 256/collector |
| `sentinel_collector_latency_rtt_seconds` | gauge | `s` | `target_id` | <= 32/collector |
| `sentinel_collector_latency_jitter_seconds` | gauge | `s` | `target_id` | <= 32/collector |
| `sentinel_collector_latency_loss_ratio` | gauge | `1` | `target_id` | <= 32/collector |

The target configuration contract is:

- at most 32 targets per check family and unique `target_id` values within that
  family;
- `target_id` is an explicit DNS-label-style identifier and is never derived
  from target content;
- ICMP, TCP, HTTP, DNS, and latency use structured targets containing
  `target_id` plus the operational host/port/URL fields;
- DNS `record_type` is one of `A`, `AAAA`, `CNAME`, `MX`, `NS`, `PTR`, `SRV`,
  or `TXT`;
- HTTP `state` is exactly `ok` or `error`; status codes remain in structured
  logs/results, not metric labels;
- millisecond and percentage probe results are converted to seconds and ratios
  before recording.

Latency probing has a separate configuration section, is disabled by default,
and runs in addition to the lightweight ICMP check only when explicitly
enabled with its own targets. This avoids multiplying packet volume silently.
Each per-type `enabled` flag gates construction in the collector entry point;
scan level remains the independent scheduler eligibility gate.

## Phase 3 host families

Host vitals for the three-layer fleet view (#31). All are observable gauges
that report the latest completed measurement only while it is current. A
check that has no real sample (first cycle of a delta-based family, a counter
reset, an unreadable `/proc` entry, an unproven process absence, an
undetermined service state) exports no point rather than a fabricated zero.

Freshness rule: each series reports its latest real reading only while that
reading is at most two check intervals old (`interval_s`: 30 s for CPU,
memory, load and network, 60 s for disk, process and service). A failed or
degraded run clears that series' reading at once. A reading that ages past
the limit also stops reporting, so a check that stops running cannot leave its
last value on the hub as if it were live. The series resumes with the next
real measurement. Like the Wi-Fi gauges, these are observable rather than
synchronous: a synchronous OpenTelemetry gauge re-exports its last `set()`
value on every collection. Every instance of a family (one per disk,
interface, process or service) reports through one instrument per metric name.

| Metric | Type | Unit | Extra labels | Cardinality |
|---|---|---|---|---:|
| `sentinel_collector_host_cpu_utilization_ratio` | gauge | `1` | none | 1/collector |
| `sentinel_collector_host_memory_used_ratio` | gauge | `1` | none | 1/collector |
| `sentinel_collector_host_load1` | gauge | `1` | none | 1/collector |
| `sentinel_collector_host_load5` | gauge | `1` | none | 1/collector |
| `sentinel_collector_host_load15` | gauge | `1` | none | 1/collector |
| `sentinel_collector_host_disk_used_ratio` | gauge | `1` | `target_id` | <= 16/collector |
| `sentinel_collector_host_network_receive_bytes_per_second` | gauge | `By/s` | `interface` | <= 8/collector |
| `sentinel_collector_host_network_transmit_bytes_per_second` | gauge | `By/s` | `interface` | <= 8/collector |
| `sentinel_collector_host_process_running` | gauge | `1` | `target_id` | <= 32/collector |
| `sentinel_collector_host_service_active` | gauge | `1` | `target_id` | <= 32/collector |

The host configuration contract (`host:` section, `HOST__*` env vars) is:

- `enabled` switches the whole family; `cpu`, `memory` and `load` switch
  their checks. A disabled or empty sub-family constructs no check and
  creates no instrument.
- `disks` is a list of `{target_id, path}`, at most 16, unique `target_id`.
  The default is one entry, `{target_id: root, path: /}`. The label is the
  operator-assigned `target_id`; the mount path never becomes a label (#50).
- `interfaces` is a list of at most 8 unique interface names, each at most
  15 characters (`IFNAMSIZ - 1`) from `[A-Za-z0-9._:-]`. The name is the
  `interface` label.
- `processes` (`{target_id, process_name}`) and `services`
  (`{target_id, service_name}`) are each at most 32 entries with unique
  `target_id`. Process and unit names are lookup values only and stay in
  structured logs.
- `process_running` is `0` only when every PID was inspectable;
  `service_active` is `0` only for a state `systemctl` actually reported.
- Linux reads `/proc` and systemd; Windows (a development platform) reads the
  same quantities through a Windows-only `psutil` and emits identical
  families, except the load averages, which Windows does not have
  (ADR 0015). Any other platform degrades these checks to a failed run; disk
  usage works everywhere.

Identifier rules (`target_id`, interface, process, unit and path bounds) live
in one module, `collector/validation.py`, used by both configuration loading
and check construction (#49).

## Phase C4 Wi-Fi families

Link health for one configured wireless interface (#37, `wifi:` section,
`WIFI__*`; **off by default**). Linux reads `iw dev <interface> link`;
Windows reads `netsh wlan show interfaces` (English output only). Neither
scans: a scan needs CAP_NET_ADMIN and takes the radio off-channel.

| Metric | Type | Unit | Extra labels | Cardinality |
|---|---|---|---|---:|
| `sentinel_collector_wifi_connected` | gauge | `1` | `interface` | 1/collector |
| `sentinel_collector_wifi_signal_dbm` | gauge | `dBm` | `interface` | 1/collector |
| `sentinel_collector_wifi_signal_quality_ratio` | gauge | `1` | `interface` | 1/collector |
| `sentinel_collector_wifi_receive_bitrate_bytes_per_second` | gauge | `By/s` | `interface` | 1/collector |
| `sentinel_collector_wifi_transmit_bitrate_bytes_per_second` | gauge | `By/s` | `interface` | 1/collector |
| `sentinel_collector_wifi_ap_changes_total` | counter | `1` | `interface` | 1/collector |

Label and unit decisions:

- `interface` is the only label. The SSID can carry customer data and the
  BSSID is a MAC address, so **neither is ever a label**. The `wifi.ap_changed`
  log line carries 12-character salted SHA-256 fingerprints of the two
  BSSIDs instead, which is enough to tell roaming from flapping.
- Signal strength stays in **dBm**: it is a logarithmic power reading with no
  meaningful base-unit conversion. It is emitted only when measured: `iw`
  always provides it, and on Windows only when `netsh` prints `Rssi`.
  Windows' 0-100 % quality is exported separately as a `_ratio` and is
  never converted into dBm.
- Link (PHY) rates are converted from Mbit/s to the contract's base unit,
  bytes per second, like the host network family.
- The gauges are observable and report only a current reading (associated,
  and at most two check intervals old). A disconnected link reports
  `connected` 0 and stops the other series rather than repeating stale values.
- An AP change is a different BSSID on the next association, including
  after a disconnect. Re-associating with the same AP is not a change.
  `ap_change_alert` chooses whether the change logs at warning or info; it
  is counted either way.

## Phase C6 MTR families

Native raw-ICMP hop tracing to each `mtr:` target (#38; Linux,
`CAP_NET_RAW`; scan level 2). No external `mtr`/`traceroute` binary.

| Metric | Type | Unit | Extra labels | Cardinality |
|---|---|---|---|---:|
| `sentinel_collector_mtr_hop_rtt_seconds` | gauge | `s` | `target_id`, `hop` | <= 8 x 32/collector |
| `sentinel_collector_mtr_hop_loss_ratio` | gauge | `1` | `target_id`, `hop` | <= 8 x 32/collector |
| `sentinel_collector_mtr_destination_reached` | gauge | `1` | `target_id` | <= 8/collector |
| `sentinel_collector_mtr_hop_count` | gauge | `1` | `target_id` | <= 8/collector |
| `sentinel_collector_mtr_path_changes_total` | counter | `1` | `target_id` | <= 8/collector |

**Label decision.** The per-hop label is `hop`, the TTL index as a decimal
string (`"1"` … `"32"`). It is bounded because `mtr.max_hops` is capped at
32 and `mtr.targets` at 8, so each per-hop family has at most 256 series.
A hop **address** is unbounded (any router, any reroute) and is **never a
label**:

- route changes are `path_changes_total`;
- the hop list appears only in the `mtr.path_changed` log line;
- MTR targets use the ICMP target shape, so the operator's `target_id`
  (never the host) is the target label.

Semantics:

- `hop_rtt_seconds` is the mean RTT of the answered probes at that TTL. It
  is absent for a hop that answered none. `hop_loss_ratio` is the share of
  that TTL's `probes_per_hop` probes left unanswered.
- Intermediate routers often rate-limit ICMP Time Exceeded, so loss at a
  middle hop with none at the destination is **not** forward-path loss.
- A trace ends at the first TTL the destination answers, or at a
  Destination Unreachable. `hop_count` is reported only when the
  destination was reached.
- A path change is a different hop count, or a hop answering from a
  different address than the last one known there. A silent hop is unknown,
  not a change, so rate limiting does not raise false changes. Unreached
  traces never count.
- All gauges are observable and report only the latest trace while it is at
  most two `mtr.interval_s` old. A failed trace clears them.

## Phase 4 spool families

The durable export spool (#32) keeps OTLP exports the hub did not accept and
replays them. A failed live export is committed to a local SQLite WAL queue
under `<data_dir>/spool/` before the exporter reports success to the SDK;
one replay task per collector drains it oldest-first. Delivery is
at-least-once (#51): a crash between a successful send and its
acknowledgement replays that request once, and the receiver treats the
repeated identical points as duplicates.

| Metric | Type | Unit | Extra labels | Cardinality |
|---|---|---|---|---:|
| `sentinel_collector_spool_records` | gauge | `1` | none | 1/collector |
| `sentinel_collector_spool_bytes` | gauge | `By` | none | 1/collector |
| `sentinel_collector_spool_oldest_age_seconds` | gauge | `s` | none | 1/collector |
| `sentinel_collector_spool_quarantined_records` | gauge | `1` | none | 1/collector |
| `sentinel_collector_spool_enqueued_total` | counter | `1` | none | 1/collector |
| `sentinel_collector_spool_replayed_total` | counter | `1` | none | 1/collector |
| `sentinel_collector_spool_replay_failures_total` | counter | `1` | `reason` enum | <= 3/collector |
| `sentinel_collector_spool_dropped_total` | counter | `1` | `reason` enum | <= 5/collector |

`reason` values are fixed enums, never error text:

- `export_failures_total`: `spooled` (the batch is safe on disk), `dropped`
  (it could not be stored and is lost).
- `spool_replay_failures_total`: `unavailable` (the hub or the path to it
  refused: unavailable, timeout, throttling, auth, endpoint), `rejected`
  (the hub rejected the payload as invalid), `error` (any other failure).
- `spool_dropped_total`: `expired` (older than `max_age_s`), `evicted`
  (pushed out by the size caps, oldest first), `quarantined` (rejected,
  corrupt, or out of attempts), `oversize` (larger than the whole spool),
  `store_error` (the disk write failed).

Bounds and policy (`spool:` section, `SPOOL__*` env vars):

- `max_age_s` (default and ceiling 24 h) and `max_bytes` (default and
  ceiling 200 MB) bound the backlog; `max_records` defaults to 100,000.
- Only `unavailable` failures leave a record untouched, so an outage of any
  length up to `max_age_s` loses nothing. `error` failures count an attempt
  and quarantine the record after `max_attempts` (default 10); `rejected`
  quarantines it at once. Quarantine never blocks the records behind it.
- Retry backoff starts at `backend.retry_backoff_s`, doubles to
  `max_backoff_s` (default 300 s), and is jittered to 50-100 % so a fleet
  does not reconnect in lockstep. It resets after a successful send.
- If the spool cannot be opened, the collector logs `spool.unavailable` and
  exports live only; `enabled: false` does the same deliberately.
- Logs name event IDs, counts and gRPC status-code names only, never payload
  bytes or server error text.

## Phase 4 hot buffer families

The recent-sample hot buffer (#35): an LMDB ring at `<data_dir>/hot.lmdb`
holding every exported data point from the last `hot.window_s` (default
30 minutes, at most 1 hour). It is recall only (`python -m
collector.store.hot` shows it on site) and never part of delivery; a buffer
that fails to open is rebuilt, and a failed write never fails an export.

| Metric | Type | Unit | Extra labels | Cardinality |
|---|---|---|---|---:|
| `sentinel_collector_hot_buffer_records` | gauge | `1` | none | 1/collector |
| `sentinel_collector_hot_buffer_bytes` | gauge | `By` | none | 1/collector |

Bounds: records older than the window are pruned on every write, at most
`hot.max_records` (default 200,000) are kept, and the LMDB map is fixed at
`hot.map_size_bytes` (default 64 MB, at most 256 MB). When it fills, the
oldest half is dropped until the write fits. Records carry only each
point's own attributes, which this contract already bounds.

## Phase 5 health and certificate families

The collector's self-assessed health (#34). All three are observable gauges
computed on the SDK's collection thread, so a wedged event loop still
reports a falling score instead of going silent.

| Metric | Type | Unit | Extra labels | Cardinality |
|---|---|---|---|---:|
| `sentinel_collector_health_score` | gauge | `1` | none | 1/collector |
| `sentinel_collector_health_component_score` | gauge | `1` | `component` enum | <= 4/collector |
| `sentinel_collector_certificate_expiry_seconds` | gauge | `s` | none | 1/collector |

`component` is a fixed enum. Each component maps one signal onto 0-1
(1 = healthy):

- `heartbeat`: time since the scheduler last ran the heartbeat check.
  1 up to 2 heartbeat intervals, falling linearly to 0 at 10 intervals.
- `cycle`: 1 minus the share of the last 20 scheduler cycles that overran
  the cycle period.
- `export`: age of the oldest spooled export. 1 below 5 minutes, falling
  linearly to 0 at `spool.max_age_s`. Absent when the spool is disabled or
  unreadable.
- `certificate`: time left on the mTLS leaf, as a fraction of the renewal
  window (`backend.renew_before_days`). 1 outside the window, 0 at expiry
  or when no certificate is readable.

`health_score` is the minimum of the components present, so one failing
signal makes the collector unhealthy and the component gauge says which.
eBPF capture is not part of the collector yet; it will join as a further
`component` value when it is.

`certificate_expiry_seconds` is negative once the certificate has expired
and is not reported when no certificate can be read. Renewal (ADR 0014)
starts when it falls below `renew_before_days` (default 14 days); a
renewed collector restarts itself to load the new credentials.

## Site API query catalogue

The bounded range-query API accepts the exact canonical names above, including
the planned event-loop family, so the API catalogue matches the metric catalogue.
For every histogram family it additionally accepts the Prometheus projections
ending in `_bucket`, `_count`, and `_sum`. Arbitrary MetricsQL expressions,
compatibility aliases (including `collector_heartbeat_total`), and metrics
outside this catalogue are not accepted. `backend/api/internal/metricquery`
is tested against the catalog.

## Contract enforcement

- Collector tests (`collector/tests/contracts/`) validate the catalog against
  its schema and naming rules, register the collector's real instruments and
  check their names, types and units against it, check the labels, bounded
  values and per-family limits of the points it records, and check this
  document's tables row by row against it.
- Ingest rejects the entire export with gRPC `InvalidArgument` before updating
  last-seen or forwarding to storage when a resource attribute or point label
  violates the catalog. Only the four resource keys above are accepted.
  Deploy collectors that emit this exact resource before upgrading ingest,
  and drain older spooled exports first. SDK-added and environment-derived
  resource attributes in older payloads will cause the export to be rejected.
- Ingest checks every point against its metric family, including required
  labels, enumerations, identifier patterns and distinct-value/series limits
  across one export from a collector. Counts reset for each export.
  Instrumentation scope attributes, metric metadata attributes and exemplar
  filtered attributes have no catalog entries and are rejected.
- Ingest embeds a copy of the catalog for standalone builds. After editing
  the canonical JSON, run `go generate ./internal/ingest` in `backend/ingest`.
  The Go contract tests compare the two files byte for byte.
- A compatibility test queries VictoriaMetrics after an OTLP fixture export.
