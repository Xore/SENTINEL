# Collector v2 — Design

> **Language:** Python 3.12  
> **Packaging:** PyInstaller single-file executable (Linux amd64 + arm64, Windows amd64)  
> **Date:** 2026-07-25  
> **Status:** Design / Approved  

---

## 1. Why Python for the v2 Collector?

The v2 collector is a **probe agent** running on Raspberry Pi nodes, OT edge devices, and laptops. The backend services (`ingest`, `analyse`, `api`, federation agent) already use Python for ML/analysis work. Unifying the entire stack on Python eliminates the Go toolchain from the project entirely:

| Criterion | Python (v2) |
|---|---|
| Language consistency | Single language across all components |
| eBPF integration | `bcc` Python bindings — well-documented, widely used |
| Packet capture | `scapy.AsyncSniffer` — pure Python, AF_PACKET |
| SNMP | `pysnmp` / `easysnmp` |
| Modbus | `pymodbus` — mature, OT-standard |
| OTLP export | `opentelemetry-sdk` + `opentelemetry-exporter-otlp-proto-grpc` |
| mTLS | `grpc.ssl_channel_credentials()` + `ssl` stdlib |
| Packaging | PyInstaller `--onefile` (~18–22 MB) |
| ARM cross-compile | `pyinstaller --target-arch arm64` via Docker buildx |
| CI build time | ~90 s (PyInstaller; acceptable) |
| Async concurrency | `asyncio` task loop |
| Hot/cold store | `lmdb` (fast) or `sqlite3` (stdlib fallback) |
| PKI / cert handling | `cryptography` library |
| Config validation | `pydantic` v2 |

**Decision:** Python 3.12 throughout. The federation agent (site server) is also Python, completing the single-language stack.

---

## 2. Requirements

### 2.1 Functional Requirements

| ID | Requirement |
|---|---|
| FR-01 | Probe all check types: ICMP ping, TCP connect, HTTP/HTTPS, DNS, SNMP |
| FR-02 | Additional check types: MTR hop-tracing, Wi-Fi health, broadcast/multicast top-talker |
| FR-03 | Bundle host metrics: CPU, memory, disk, network interfaces, systemd unit state |
| FR-04 | Export all metrics via OTLP/gRPC with mTLS to the ingest service |
| FR-05 | Self-manage PKI leaf cert: auto-enroll, auto-renew when <14 days remaining |
| FR-06 | Offline resilience: buffer up to 24 h of metrics locally when backend unreachable |
| FR-07 | Graceful degradation: if eBPF unavailable (no CAP_BPF), skip eBPF checks and log warning |
| FR-08 | Multi-platform: Linux amd64, Linux arm64 (Raspberry Pi), Windows amd64 |
| FR-09 | Configurable via YAML with `pydantic` validation; hot-reload on SIGHUP |
| FR-10 | Structured logging (JSON) to stdout; log level configurable |

### 2.2 Non-Functional Requirements

| ID | Requirement |
|---|---|
| NFR-01 | Memory footprint ≤ 150 MB RSS on the reference Raspberry Pi 5 (4 GB RAM) — under 4% of node memory. Was ≤ 80 MB on a Pi 3B; see [ADR 0012](../architecture/decisions/0012-collector-reference-hardware.md). Proposal pending measurement per ADR 0008. |
| NFR-02 | CPU usage ≤ 5% average on the reference Raspberry Pi 5 (4-core ARM Cortex-A76 @ 2.4 GHz). The share is unchanged from the Pi 3B figure; the absolute work it buys is roughly 3–4× greater. |
| NFR-03 | PyInstaller binary size ≤ 25 MB |
| NFR-04 | Check cycle ≤ 30 s wall-clock for full scan level 2 workload |
| NFR-05 | Local buffer (lmdb) ≤ 200 MB on disk |
| NFR-06 | Zero external runtime dependencies beyond the PyInstaller bundle |
| NFR-07 | CAP_NET_RAW sufficient for ICMP, AF_PACKET; CAP_BPF + CAP_PERFMON for eBPF checks |

---

## 3. Python Package Structure

```
collector/
├── __main__.py                  # Entry point: asyncio.run(main())
├── config.py                    # pydantic Settings model; YAML loader; SIGHUP hot-reload
├── scheduler.py                 # asyncio task loop: MDP-style priority queue of check coroutines
├── transport/
│   ├── __init__.py
│   ├── otlp.py                  # OTLP/gRPC exporter (opentelemetry-exporter-otlp-proto-grpc)
│   ├── mtls.py                  # grpc.ssl_channel_credentials() + cert/key loading
│   └── retry.py                 # Exponential backoff retry queue; local lmdb buffer on failure
├── pki/
│   ├── __init__.py
│   ├── enroll.py                # POST /pki/enroll → write collector.key + collector.crt
│   └── renew.py                 # Check expiry; auto-renew when days_remaining < 14
├── checks/
│   ├── __init__.py
│   ├── net_icmp.py              # Raw ICMP echo (socket.SOCK_RAW); requires CAP_NET_RAW
│   ├── net_tcp.py               # TCP connect probe (asyncio.open_connection)
│   ├── net_http.py              # HTTP/HTTPS probe (aiohttp)
│   ├── net_dns.py               # DNS resolution probe (dnspython asyncio)
│   ├── net_snmp.py              # SNMP GET/WALK (pysnmp asyncio)
│   ├── net_modbus.py            # Modbus TCP passive check (pymodbus) — Linux only
│   ├── net_latency.py           # RTT histogram + jitter (wraps net_icmp)
│   ├── net_arp_watch.py         # ARP cache change detection (/proc/net/arp)
│   ├── net_mtr.py               # MTR-style hop tracing: raw ICMP TTL-exceeded; CAP_NET_RAW
│   ├── net_wifi_linux.py        # iw link + iw scan; AP change detection — Linux only
│   ├── net_wifi_windows.py      # netsh wlan show interfaces — Windows only
│   ├── net_bcast.py             # Broadcast/multicast top-talker: scapy.AsyncSniffer; CAP_NET_RAW
│   └── ebpf/
│       ├── __init__.py
│       ├── flow_tracker.py      # eBPF flow tracking via bcc Python bindings — Linux only
│       └── programs/
│           └── flow_track.c     # BPF C program loaded by bcc
├── os_health/
│   ├── __init__.py
│   ├── linux.py                 # /proc/stat, /proc/meminfo, /proc/net/dev, /proc/uptime, syscall statvfs
│   ├── windows.py               # psutil / WMI (Windows)
│   └── processes.py             # systemctl show (Linux) / win32service (Windows)
├── store/
│   ├── __init__.py
│   ├── hot.py                   # lmdb ring buffer: last 30 min of metric samples
│   └── cold.py                  # sqlite3: historical samples for local trend; WAL mode
└── health/
    ├── __init__.py
    └── score.py                 # Collector health score (0–1): heartbeat gap, cycle overrun, cert expiry, eBPF state
```

---

## 4. Dependencies (`requirements.txt`)

```
# OTLP export
opentelemetry-sdk==1.44.0
opentelemetry-exporter-otlp-proto-grpc==1.44.0
grpcio==1.83.0
grpcio-status==1.83.0

# Config validation
pydantic==2.7.4
pydantic-settings==2.3.4

# HTTP probing
aiohttp==3.9.5

# DNS probing
dnspython==2.6.1

# SNMP
pysnmp==6.2.5

# Modbus (OT)
pymodbus==3.6.9

# Packet capture (broadcast/multicast top-talker)
scapy==2.5.0

# eBPF (Linux only — installed conditionally in CI and on-node)
# bcc is NOT pip-installable; installed via OS package manager:
#   apt install python3-bpfcc  OR  pip install bcc (kernel-version-matched)
# Import guard in flow_tracker.py: try: from bcc import BPF except ImportError: BPF = None

# PKI / TLS
cryptography==42.0.8

# Local store
lmdb==1.4.7

# Logging
structlog==24.2.0

# Build (dev/CI only — not bundled)
pyinstaller==6.8.0
```

---

## 5. Async Task Loop (`scheduler.py`)

Replaces the Go goroutine pool and MDP-style priority scheduler:

```python
# collector/scheduler.py
import asyncio
import time
from dataclasses import dataclass, field
from typing import Callable, Coroutine

@dataclass(order=True)
class CheckTask:
    next_run: float
    interval_s: float = field(compare=False)
    coro_fn: Callable[[], Coroutine] = field(compare=False)
    name: str = field(compare=False)

async def run_scheduler(tasks: list[CheckTask]) -> None:
    import heapq
    heap = list(tasks)
    heapq.heapify(heap)
    while True:
        now = time.monotonic()
        task = heap[0]
        if task.next_run > now:
            await asyncio.sleep(task.next_run - now)
            continue
        heapq.heappop(heap)
        asyncio.create_task(task.coro_fn(), name=task.name)
        task.next_run = now + task.interval_s
        heapq.heappush(heap, task)
```

---

## 6. Check Inventory

### 6.1 Check Table

| Phase | Module | Capability required | Linux | Windows | Scan level |
|---|---|---|---|---|---|
| C1 | `net_icmp.py` | CAP_NET_RAW | ✅ | ✅ | 1 |
| C2 | `net_tcp.py` | none | ✅ | ✅ | 1 |
| C3 | `net_http.py` | none | ✅ | ✅ | 1 |
| C4 | `net_wifi_linux.py` | none (iw) | ✅ | — | 2 |
| C4w | `net_wifi_windows.py` | none (netsh) | — | ✅ | 2 |
| C5 | `net_dns.py` | none | ✅ | ✅ | 1 |
| C6 | `net_mtr.py` | CAP_NET_RAW | ✅ | — | 2 |
| C7 | `net_latency.py` | CAP_NET_RAW | ✅ | ✅ | 1 |
| C8 | `net_snmp.py` | none | ✅ | ✅ | 2 |
| C9 | `net_arp_watch.py` | none | ✅ | — | 1 |
| C10 | `net_modbus.py` | none | ✅ | — | 2 |
| C11 | `net_bcast.py` | CAP_NET_RAW | ✅ | — | 2 |
| C13 | `ebpf/flow_tracker.py` | CAP_BPF + CAP_PERFMON | ✅ | — | 3 |
| C14 | `os_health/linux.py` | none | ✅ | — | 1 |
| C14w | `os_health/windows.py` | none | — | ✅ | 1 |
| C15 | `os_health/processes.py` | none | ✅ | ✅ | 1 |

### 6.2 Key Implementation Notes

**net_icmp.py** — raw `socket.SOCK_RAW, socket.IPPROTO_ICMP`; asyncio-compatible via `loop.sock_recv`.

**net_mtr.py** — TTL-exceeded tracing: send ICMP Echo with TTL=1..N, collect ICMP Time Exceeded replies. Same approach as the Linux `mtr` tool. No external binary needed.

**net_bcast.py** — `scapy.AsyncSniffer` with BPF filter `ether broadcast or ether multicast`; 30 s window; top-10 by byte count. Requires `CAP_NET_RAW`. Graceful skip if scapy import fails.

**net_wifi_linux.py** — `subprocess(['iw', 'dev', iface, 'link'])` + `subprocess(['iw', 'dev', iface, 'scan'])`. No kernel privilege needed beyond normal user on most distros (iw scan may need `CAP_NET_ADMIN` or be run as root).

**ebpf/flow_tracker.py** — `bcc` is installed via OS package manager, not pip. Import guard:
```python
try:
    from bcc import BPF
    BPF_AVAILABLE = True
except ImportError:
    BPF_AVAILABLE = False  # graceful degradation: log warning, skip eBPF checks
```

**os_health/linux.py** — pure `/proc/` reads; zero external dependencies beyond Python stdlib.

---

## 7. File Tree (source layout)

```
collector/
├── __main__.py
├── config.py
├── scheduler.py
├── requirements.txt             ← dependency manifest
├── requirements-dev.txt         ← pyinstaller, pytest, mypy, ruff
├── pyproject.toml               ← project metadata, ruff/mypy config
├── transport/
│   ├── otlp.py
│   ├── mtls.py
│   └── retry.py
├── pki/
│   ├── enroll.py
│   └── renew.py
├── checks/
│   ├── net_icmp.py
│   ├── net_tcp.py
│   ├── net_http.py
│   ├── net_dns.py
│   ├── net_snmp.py
│   ├── net_modbus.py
│   ├── net_latency.py
│   ├── net_arp_watch.py
│   ├── net_mtr.py
│   ├── net_wifi_linux.py
│   ├── net_wifi_windows.py
│   ├── net_bcast.py
│   └── ebpf/
│       ├── flow_tracker.py
│       └── programs/
│           └── flow_track.c
├── os_health/
│   ├── linux.py
│   ├── windows.py
│   └── processes.py
├── store/
│   ├── hot.py
│   └── cold.py
└── health/
    └── score.py
```

---

## 8. `requirements.txt` (canonical)

See Section 4. The `bcc` package is NOT in `requirements.txt` — it is installed via the OS package manager on nodes that need eBPF:

```bash
# On Debian/Ubuntu/Raspberry Pi OS:
sudo apt install -y python3-bpfcc
# On RHEL/Rocky:
sudo dnf install -y python3-bcc
```

All other dependencies are bundled by PyInstaller into the single-file executable.

---

## 9. Collector configuration (COL-01)

[`CollectorSettings`](../../collector/config.py) and its nested models are
the schema for the collector. Resolve settings in this order, highest first:
explicit overrides, process environment, `.env`, the YAML file selected by
`COLLECTOR_CONFIG`, then defaults. A nested environment name such as
`HTTP__TIMEOUT_S` overrides the corresponding YAML field. YAML keys must
be strings. Duplicate keys, unknown settings in YAML and invalid values
are rejected. To inspect the fields, types and bounds from a checkout with
the collector dependencies installed, run from the repository root:

```bash
python -c 'import json; from collector.config import CollectorSettings; print(json.dumps(CollectorSettings.model_json_schema(), indent=2))'
```

| Setting group | How changes take effect |
| --- | --- |
| `scan_level_max`, `max_concurrent_probes`, `cpu_pool_workers` | Live reload |
| `wifi`, `icmp`, `mtr`, `tcp`, `http`, `dns`, `latency`, `host` | Live reload |
| `collector_id`, `site_id`, `backend`, `data_dir`, `events_enabled`, `spool`, `hot`, `log_level` | Process restart |
| `bcast_mcast`, `ebpf` | Reserved in the schema for future runtime wiring |

On POSIX, replace the YAML file atomically and send `SIGHUP` to the collector
process. The running scheduler finishes its current check batch, validates
and prepares the new check set, then swaps it in together with its gauges.
New probe targets and settings take effect on the next batch. The collector
keeps the previous configuration if the file disappears or fails parsing or
validation, a replacement check cannot be prepared, or the effective edit
also changes a setting that requires a restart. Reloads report the names of
changed fields or a sanitized error in the collector log. On Windows, restart
the process to apply changes.

The collector CI suite exercises layer precedence in
[`test_config.py`](../../collector/tests/test_config.py) and the running
scheduler's valid and rejected reloads in
[`test_main.py`](../../collector/tests/test_main.py). The requirement and
review record are tracked in [#70](https://github.com/Xore/SENTINEL/issues/70).

---

## 10. Metrics Emitted

### Network probes

```
icmp_rtt_ms{collector_id, site_id, target}                     gauge
icmp_loss_pct{collector_id, site_id, target}                   gauge
tcp_connect_ms{collector_id, site_id, target, port}            gauge
http_response_ms{collector_id, site_id, target, status_code}   gauge
dns_resolve_ms{collector_id, site_id, target, record_type}     gauge
snmp_poll_ms{collector_id, site_id, target, oid}               gauge
arp_table_size{collector_id, site_id}                          gauge
arp_new_entry_total{collector_id, site_id}                     counter
mtr_hop_rtt_ms{collector_id, site_id, target, hop, hop_ip}     gauge
mtr_hop_loss_pct{collector_id, site_id, target, hop, hop_ip}   gauge
wifi_rssi_dbm{collector_id, site_id, interface, bssid}         gauge
wifi_link_speed_mbps{collector_id, site_id, interface}         gauge
wifi_ap_changes_total{collector_id, site_id, interface}        counter
bcast_top_talker_bytes_total{collector_id, site_id, iface, src_mac, src_ip, proto}  counter
bcast_top_talker_pkts_total{collector_id, site_id, iface, src_mac, src_ip, proto}   counter
bcast_segment_rate_pps{collector_id, site_id, iface}           gauge
ebpf_flow_bytes_total{collector_id, site_id, src_ip, dst_ip, proto, port}  counter
```

### Host metrics

```
host_cpu_usage_pct{collector_id, site_id}                      gauge
host_load1{collector_id, site_id}                              gauge
host_mem_available_bytes{collector_id, site_id}                gauge
host_mem_total_bytes{collector_id, site_id}                    gauge
host_disk_free_bytes{collector_id, site_id, mountpoint}        gauge
host_uptime_s{collector_id, site_id}                           gauge
host_net_rx_bytes_total{collector_id, site_id, interface}      counter
host_net_tx_bytes_total{collector_id, site_id, interface}      counter
host_systemd_unit_active{collector_id, site_id, unit}          gauge
host_systemd_restart_count_30m{collector_id, site_id, unit}    gauge
collector_heartbeat_total{collector_id, site_id}               counter
collector_cycle_duration_ms{collector_id, site_id}             gauge
collector_cert_days_left{collector_id, site_id}                gauge
collector_health_score{collector_id, site_id}                  gauge
```

---

## 11. PyInstaller Build

### Single-file executable

```bash
# Linux amd64 (native)
pyinstaller \
  --onefile \
  --name analyselaptop-collector \
  --add-data "checks/ebpf/programs:checks/ebpf/programs" \
  collector/__main__.py

# Output: dist/analyselaptop-collector  (~18-22 MB)
```

### Cross-compile for ARM64 (Raspberry Pi)

PyInstaller does not support true cross-compilation. Use Docker buildx with a native ARM64 emulation layer:

```dockerfile
# Dockerfile.collector-arm64
FROM python:3.12-slim AS builder
RUN apt-get update && apt-get install -y binutils
COPY collector/ /src/collector/
WORKDIR /src/collector
RUN pip install -r requirements.txt -r requirements-dev.txt
RUN pyinstaller --onefile --name analyselaptop-collector collector/__main__.py

FROM scratch
COPY --from=builder /src/collector/dist/analyselaptop-collector /analyselaptop-collector
```

```bash
# Build for arm64 on amd64 host via QEMU
docker buildx build \
  --platform linux/arm64 \
  -f Dockerfile.collector-arm64 \
  --output type=local,dest=collector/dist/arm64 \
  .
```

### bcc exclusion from bundle

`bcc` is NOT bundled by PyInstaller — it is a kernel-version-matched package that must be installed on the target node. The import guard in `flow_tracker.py` handles absence gracefully.

---

## 12. CI Pipeline (GitHub Actions)

```yaml
# .github/workflows/ci.yml — collector job
test-collector:
  runs-on: ubuntu-latest
  steps:
    - uses: actions/checkout@v4
    - uses: actions/setup-python@v5
      with: { python-version: '3.12' }
    - run: pip install -r collector/requirements.txt -r collector/requirements-dev.txt
    - run: pytest collector/tests/ -v --tb=short
    - run: mypy collector/ --ignore-missing-imports
    - run: ruff check collector/

build-collector:
  runs-on: ubuntu-latest
  steps:
    - uses: actions/checkout@v4
    - uses: actions/setup-python@v5
      with: { python-version: '3.12' }
    - run: pip install -r collector/requirements.txt pyinstaller
    - name: Build Linux amd64 binary
      run: |
        cd collector
        pyinstaller --onefile --name analyselaptop-collector-linux-amd64 __main__.py
    - name: Build Linux arm64 binary (via Docker buildx)
      uses: docker/setup-buildx-action@v3
    - run: |
        docker buildx build \
          --platform linux/arm64 \
          -f Dockerfile.collector-arm64 \
          --output type=local,dest=collector/dist/arm64 .
    - uses: actions/upload-artifact@v4
      with:
        name: collector-binaries
        path: collector/dist/
        retention-days: 30
```

---

## 13. Phased Implementation Plan

| Phase | Deliverable | Weeks | Notes |
|---|---|---|---|
| P1 | Project scaffold: `pyproject.toml`, `config.py`, `scheduler.py`, `transport/otlp.py`, `transport/mtls.py`, `pki/enroll.py` | 1–2 | |
| P2 | Core probes: `net_icmp.py`, `net_tcp.py`, `net_http.py`, `net_dns.py`, `net_latency.py` | 3–4 | |
| P3 | OS health: `os_health/linux.py`, `os_health/windows.py`, `os_health/processes.py` | 5 | No deps beyond stdlib |
| P4 | Store + retry: `store/hot.py` (lmdb), `store/cold.py` (sqlite3), `transport/retry.py` | 6 | |
| P5 | PKI auto-renew: `pki/renew.py`; health score: `health/score.py` | 7 | |
| C4 | Wi-Fi health: `net_wifi_linux.py`, `net_wifi_windows.py` | 8 | |
| C6 | MTR hop-tracing: `net_mtr.py` | 9 | |
| C8 | SNMP: `net_snmp.py` (pysnmp) | 10 | |
| C9 | ARP watch: `net_arp_watch.py` | 10 | |
| C10 | Modbus passive: `net_modbus.py` (pymodbus) | 11 | |
| C11 | Broadcast/multicast top-talker: `net_bcast.py` (scapy) | 12 | Research: issue #43 |
| C13 | eBPF flow tracking: `ebpf/flow_tracker.py` (bcc) | 13–14 | Linux only; bcc via apt |
| B1 | PyInstaller build pipeline + Dockerfile.collector-arm64 | 14 | |
| B2 | CI: pytest + mypy + ruff + pyinstaller artifact upload | 14 | |

**Total: ~14 weeks.**

---

## 14. Academic & Technical References

| Reference | What it grounds |
|---|---|
| OpenTelemetry Python SDK (opentelemetry.io) | OTLP/gRPC export; `opentelemetry-exporter-otlp-proto-grpc` |
| scapy documentation (scapy.net) | `AsyncSniffer` for broadcast/multicast capture (C11) |
| bcc Python reference (github.com/iovisor/bcc) | Python eBPF bindings for flow tracking (C13) |
| pymodbus documentation (pymodbus.readthedocs.io) | Modbus TCP passive monitoring (C10) |
| pysnmp documentation (pysnmp.com) | SNMP v2c/v3 GET/WALK (C8) |
| cryptography library (cryptography.io) | X.509 PKI cert handling; mTLS credential loading |
| pydantic v2 (docs.pydantic.dev) | Config validation; zero-cost model serialisation |
| PyInstaller manual (pyinstaller.org) | Single-file bundle; `--onefile`; exclusion of OS-matched packages |
| TU Munich (Brügge & Simon, NET-2024-04-1) | Broadcast storm as wireless OT congestion cause (C11) |
| RITICS/NCSC ICS-COI 2024, Appendix A | Broadcast storm as OT IoC (C11) |
| 802.11k/v (IEEE 2008) | Roaming event detection via Wi-Fi health (C4) |
