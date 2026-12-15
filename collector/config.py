"""Collector configuration — pydantic models + layered loader + SIGHUP reload.

Precedence (highest wins): explicit init kwargs > process env / ``.env`` >
optional YAML config file > model defaults. Env vars use the ``__`` nested
delimiter, so ``WIFI__ENABLED=true`` maps to ``settings.wifi.enabled`` and
``BACKEND__URL=...`` maps to ``settings.backend.url``.

Never read ``os.environ`` directly elsewhere in the collector — always resolve
configuration through :func:`load_settings` so validation, defaults, and test
overrides all flow through one place. Schema mirrors
``docs/collector/COLLECTOR-V2-REFACTOR.md`` §9.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import os
import re
import signal
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    SettingsError,
)

from collector.utils.thread_pool import default_worker_count
from collector.validation import (
    validate_dns_label,
    validate_interface,
    validate_mount_path,
    validate_process_name,
    validate_service_name,
)

# Env var naming the YAML config file, if the caller doesn't pass one explicitly.
CONFIG_ENV_VAR = "COLLECTOR_CONFIG"

# ADR 0009 identity rule, shared with the check modules (collector.validation,
# issue #49). Rejected rather than silently coerced (e.g. lower-cased) — a
# silent transform would let an operator believe they configured "Site-A" when
# the system actually identifies the node as "site-a".
_validate_dns_label = validate_dns_label


class ConfigError(Exception):
    """Raised when configuration cannot be loaded or fails validation."""


# docs/contracts/METRICS.md: at most 32 targets per probe family, so the
# operator-assigned target_id label stays within its stated cardinality budget.
_MAX_TARGETS_PER_FAMILY = 32

# A deliberately lenient hostname check (not full RFC 1123): rejects empty,
# whitespace-padded, control-character, or absurdly long values without
# implementing a complete DNS-name grammar.
_HOSTNAME_RE = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)(\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*$")

# docs/contracts/METRICS.md's DNS record_type allow-list — restricted to this
# set so record_type can safely be a metric label (never arbitrary response
# data).
_ALLOWED_DNS_RECORD_TYPES = frozenset({"A", "AAAA", "CNAME", "MX", "NS", "PTR", "SRV", "TXT"})


def _validate_host(value: str) -> str:
    """A probe target host must be a syntactically valid IPv4/IPv6 address or
    hostname — not empty, not whitespace-padded, no control characters."""
    if not value or value != value.strip():
        raise ValueError(f"host must be a non-empty, non-whitespace-padded value: got {value!r}")
    try:
        ipaddress.ip_address(value)
    except ValueError:
        if len(value) > 253 or not _HOSTNAME_RE.match(value):
            raise ValueError(
                f"host must be a valid IP address or hostname: got {value!r}"
            ) from None
    return value


def _validate_icmp_host(value: str) -> str:
    value = _validate_host(value)
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return value
    if address.version != 4:
        raise PydanticCustomError(
            "ipv4_only", "ICMP and latency probes currently support IPv4 only"
        )
    return value


def _validate_finite_timeout(value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout_s must be a positive finite number")
    return value


def _validate_target_url(value: str) -> str:
    """An HTTP probe target must be an absolute http(s) URL."""
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"url must be an absolute http:// or https:// URL: got {value!r}")
    return value


def _validate_target_list(targets: list[Any], family: str) -> list[Any]:
    """Shared cap/uniqueness check for every probe family's target list —
    at most `_MAX_TARGETS_PER_FAMILY` entries, unique `target_id` values."""
    if len(targets) > _MAX_TARGETS_PER_FAMILY:
        raise PydanticCustomError(
            "target_limit", "{family} targets: at most {cap} allowed",
            {"family": family, "cap": _MAX_TARGETS_PER_FAMILY},
        )
    seen: set[str] = set()
    for target in targets:
        if target.target_id in seen:
            raise PydanticCustomError(
                "duplicate_target_id", "{family} targets: duplicate target_id", {"family": family}
            )
        seen.add(target.target_id)
    return targets


# --------------------------------------------------------------------------- #
# Sub-configuration models (COLLECTOR-V2-REFACTOR.md §9)
# --------------------------------------------------------------------------- #
class _ConfigSection(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class BackendConfig(_ConfigSection):
    url: str = "https://hub.internal:4317"
    pki_dir: str = "/var/lib/analyselaptop/pki"
    retry_max: int = Field(default=10, ge=0)
    retry_backoff_s: float = Field(default=2.0, gt=0)
    enroll_url: str = "https://hub.internal:8443/api/pki/enroll"
    bootstrap_token: str | None = None
    # Certificate renewal (#34, ADR 0014). `renew_url` defaults to the
    # enroll URL with its last path segment replaced by `renew`.
    renew_url: str | None = None
    renew_before_days: float = Field(default=14.0, gt=0, le=60)
    renew_check_interval_s: float = Field(default=6 * 60 * 60, gt=0)

    def effective_renew_url(self) -> str:
        if self.renew_url:
            return self.renew_url
        base, _, _last = self.enroll_url.rstrip("/").rpartition("/")
        return f"{base}/renew"


class WifiConfig(_ConfigSection):
    """Wi-Fi link health for one interface (#37). Opt-in: most collectors
    are wired, and a check against a missing `wlan0` would only fail."""

    enabled: bool = False
    interface: str = "wlan0"
    scan_interval_s: int = Field(default=60, gt=0, le=3600)
    # Log an AP change at warning (True) or info (False); always counted.
    ap_change_alert: bool = True

    @field_validator("interface")
    @classmethod
    def _interface_is_a_bounded_label(cls, value: str) -> str:
        return validate_interface(value)


class BcastMcastConfig(_ConfigSection):
    enabled: bool = True
    interface: str = "eth0"
    window_s: int = Field(default=30, gt=0)
    top_n: int = Field(default=10, ge=1)
    interval_s: int = Field(default=300, gt=0)

    @field_validator("interface")
    @classmethod
    def _validate_interface(cls, value: str) -> str:
        return validate_interface(value)


class EbpfConfig(_ConfigSection):
    enabled: bool = True  # auto-disabled at runtime if the bcc import fails
    flow_track: bool = True


class IcmpTarget(_ConfigSection):
    """A single ICMP probe target. `target_id` (not `host`) is the only
    identifier that may ever reach a metric label — see METRICS.md."""

    target_id: str
    host: str

    @field_validator("target_id")
    @classmethod
    def _validate_target_id(cls, value: str) -> str:
        return _validate_dns_label(value, "target_id")

    @field_validator("host")
    @classmethod
    def _validate_host_field(cls, value: str) -> str:
        return _validate_icmp_host(value)


MTR_MAX_TARGETS = 8
MTR_MAX_HOPS = 32


class MtrConfig(_ConfigSection):
    """Hop tracing (#38). Targets use the ICMP target shape, so only the
    operator's `target_id` (never the host) can become a label; the hop
    *index* is the per-hop label, bounded by `max_hops`. Together the caps
    bound each per-hop family at MTR_MAX_TARGETS x MTR_MAX_HOPS series."""

    enabled: bool = True
    targets: list[IcmpTarget] = Field(default_factory=list)
    max_hops: int = Field(default=30, ge=1, le=MTR_MAX_HOPS)
    probes_per_hop: int = Field(default=3, ge=1, le=10)
    interval_s: int = Field(default=300, ge=60)
    # How long one probe round waits for its replies.
    timeout_s: float = Field(default=1.0, gt=0, le=5)

    @field_validator("targets")
    @classmethod
    def _validate_targets_field(cls, value: list[IcmpTarget]) -> list[IcmpTarget]:
        if len(value) > MTR_MAX_TARGETS:
            raise ValueError(f"mtr targets: at most {MTR_MAX_TARGETS} allowed, got {len(value)}")
        return _validate_target_list(value, "mtr")


class IcmpConfig(_ConfigSection):
    enabled: bool = True
    targets: list[IcmpTarget] = Field(default_factory=list)
    interval_s: int = Field(default=10, gt=0)
    timeout_s: float = Field(default=2.0, gt=0)

    @field_validator("targets")
    @classmethod
    def _validate_targets_field(cls, value: list[IcmpTarget]) -> list[IcmpTarget]:
        return _validate_target_list(value, "icmp")

    @field_validator("timeout_s")
    @classmethod
    def _validate_timeout(cls, value: float) -> float:
        return _validate_finite_timeout(value)


class TcpTarget(_ConfigSection):
    target_id: str
    host: str
    port: int = Field(ge=1, le=65535)

    @field_validator("target_id")
    @classmethod
    def _validate_target_id(cls, value: str) -> str:
        return _validate_dns_label(value, "target_id")

    @field_validator("host")
    @classmethod
    def _validate_host_field(cls, value: str) -> str:
        return _validate_host(value)


class TcpConfig(_ConfigSection):
    enabled: bool = True
    targets: list[TcpTarget] = Field(default_factory=list)
    interval_s: int = Field(default=30, gt=0)
    timeout_s: float = Field(default=5.0, gt=0)

    @field_validator("targets")
    @classmethod
    def _validate_targets_field(cls, value: list[TcpTarget]) -> list[TcpTarget]:
        return _validate_target_list(value, "tcp")

    @field_validator("timeout_s")
    @classmethod
    def _validate_timeout(cls, value: float) -> float:
        return _validate_finite_timeout(value)


class HttpTarget(_ConfigSection):
    target_id: str
    url: str

    @field_validator("target_id")
    @classmethod
    def _validate_target_id(cls, value: str) -> str:
        return _validate_dns_label(value, "target_id")

    @field_validator("url")
    @classmethod
    def _validate_url_field(cls, value: str) -> str:
        return _validate_target_url(value)


class HttpConfig(_ConfigSection):
    enabled: bool = True
    targets: list[HttpTarget] = Field(default_factory=list)
    interval_s: int = Field(default=30, gt=0)
    timeout_s: float = Field(default=10.0, gt=0)
    verify_tls: bool = True

    @field_validator("targets")
    @classmethod
    def _validate_targets_field(cls, value: list[HttpTarget]) -> list[HttpTarget]:
        return _validate_target_list(value, "http")

    @field_validator("timeout_s")
    @classmethod
    def _validate_timeout(cls, value: float) -> float:
        return _validate_finite_timeout(value)


class DnsTarget(_ConfigSection):
    target_id: str
    hostname: str

    @field_validator("target_id")
    @classmethod
    def _validate_target_id(cls, value: str) -> str:
        return _validate_dns_label(value, "target_id")

    @field_validator("hostname")
    @classmethod
    def _validate_hostname_field(cls, value: str) -> str:
        return _validate_host(value)


class DnsConfig(_ConfigSection):
    enabled: bool = True
    targets: list[DnsTarget] = Field(default_factory=list)
    record_types: list[str] = Field(default_factory=lambda: ["A"])
    resolvers: list[str] = Field(default_factory=list)  # empty = system default
    interval_s: int = Field(default=30, gt=0)
    timeout_s: float = Field(default=5.0, gt=0)

    @field_validator("targets")
    @classmethod
    def _validate_targets_field(cls, value: list[DnsTarget]) -> list[DnsTarget]:
        return _validate_target_list(value, "dns")

    @field_validator("record_types")
    @classmethod
    def _validate_record_types(cls, value: list[str]) -> list[str]:
        for record_type in value:
            if record_type not in _ALLOWED_DNS_RECORD_TYPES:
                raise ValueError(
                    f"dns record_types: {record_type!r} not in allowed set "
                    f"{sorted(_ALLOWED_DNS_RECORD_TYPES)}"
                )
        return value

    @field_validator("timeout_s")
    @classmethod
    def _validate_timeout(cls, value: float) -> float:
        return _validate_finite_timeout(value)


class LatencyTarget(_ConfigSection):
    target_id: str
    host: str

    @field_validator("target_id")
    @classmethod
    def _validate_target_id(cls, value: str) -> str:
        return _validate_dns_label(value, "target_id")

    @field_validator("host")
    @classmethod
    def _validate_host_field(cls, value: str) -> str:
        return _validate_icmp_host(value)


class LatencyConfig(_ConfigSection):
    """RTT/jitter burst probing. Separate from `IcmpConfig` and disabled by
    default (Q-4's resolution, the former coordination ledger (git history)) — sharing
    ICMP's target list would silently multiply packet volume on every
    enabled ICMP target."""

    enabled: bool = False
    targets: list[LatencyTarget] = Field(default_factory=list)
    sample_count: int = Field(default=5, ge=1)
    interval_s: int = Field(default=10, gt=0)
    timeout_s: float = Field(default=2.0, gt=0)

    @field_validator("targets")
    @classmethod
    def _validate_targets_field(cls, value: list[LatencyTarget]) -> list[LatencyTarget]:
        return _validate_target_list(value, "latency")

    @field_validator("timeout_s")
    @classmethod
    def _validate_timeout(cls, value: float) -> float:
        return _validate_finite_timeout(value)


# --------------------------------------------------------------------------- #
# Host health (Phase 3, issue #31) — docs/contracts/METRICS.md "Phase 3 host
# families". Each list is capped so its label stays within the family's
# stated cardinality budget, and every label-bearing entry carries an
# operator-assigned `target_id`; paths, process names and unit names are
# operational lookup values that never become labels.
# --------------------------------------------------------------------------- #
_MAX_HOST_DISKS = 16
_MAX_HOST_INTERFACES = 8


def _validate_unique_ids(targets: list[Any], family: str, cap: int) -> list[Any]:
    if len(targets) > cap:
        raise PydanticCustomError(
            "target_limit", "host {family}: at most {cap} allowed", {"family": family, "cap": cap}
        )
    seen: set[str] = set()
    for target in targets:
        if target.target_id in seen:
            raise PydanticCustomError(
                "duplicate_target_id", "host {family}: duplicate target_id", {"family": family}
            )
        seen.add(target.target_id)
    return targets


class HostDiskTarget(_ConfigSection):
    """One mount whose used ratio is reported under `target_id` (issue #50)."""

    target_id: str
    path: str

    @field_validator("target_id")
    @classmethod
    def _validate_target_id(cls, value: str) -> str:
        return validate_dns_label(value, "target_id")

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        return validate_mount_path(value)


class HostProcessTarget(_ConfigSection):
    target_id: str
    process_name: str

    @field_validator("target_id")
    @classmethod
    def _validate_target_id(cls, value: str) -> str:
        return validate_dns_label(value, "target_id")

    @field_validator("process_name")
    @classmethod
    def _validate_process_name(cls, value: str) -> str:
        return validate_process_name(value)


class HostServiceTarget(_ConfigSection):
    target_id: str
    service_name: str

    @field_validator("target_id")
    @classmethod
    def _validate_target_id(cls, value: str) -> str:
        return validate_dns_label(value, "target_id")

    @field_validator("service_name")
    @classmethod
    def _validate_service_name(cls, value: str) -> str:
        return validate_service_name(value)


def _default_disks() -> list[HostDiskTarget]:
    return [HostDiskTarget(target_id="root", path="/")]


class HostConfig(_ConfigSection):
    """Host vitals. `enabled` is the family switch; each sub-family has its
    own flag or list, and a disabled or empty sub-family constructs no check.

    CPU, memory, load and the root disk are on by default because the fleet
    view cannot tell host stress from collector failure without them.
    Interfaces, processes and services are site-specific and start empty.
    """

    enabled: bool = True
    cpu: bool = True
    memory: bool = True
    load: bool = True
    disks: list[HostDiskTarget] = Field(default_factory=_default_disks)
    interfaces: list[str] = Field(default_factory=list)
    processes: list[HostProcessTarget] = Field(default_factory=list)
    services: list[HostServiceTarget] = Field(default_factory=list)
    service_timeout_s: float = Field(default=5.0, gt=0)

    @field_validator("disks")
    @classmethod
    def _validate_disks(cls, value: list[HostDiskTarget]) -> list[HostDiskTarget]:
        return _validate_unique_ids(value, "disks", _MAX_HOST_DISKS)

    @field_validator("interfaces")
    @classmethod
    def _validate_interfaces(cls, value: list[str]) -> list[str]:
        if len(value) > _MAX_HOST_INTERFACES:
            raise PydanticCustomError(
                "target_limit", "host interfaces: at most {cap} allowed",
                {"cap": _MAX_HOST_INTERFACES},
            )
        if len(set(value)) != len(value):
            raise PydanticCustomError("duplicate_interface", "duplicate interface name")
        return [validate_interface(interface) for interface in value]

    @field_validator("processes")
    @classmethod
    def _validate_processes(cls, value: list[HostProcessTarget]) -> list[HostProcessTarget]:
        return _validate_unique_ids(value, "processes", _MAX_TARGETS_PER_FAMILY)

    @field_validator("services")
    @classmethod
    def _validate_services(cls, value: list[HostServiceTarget]) -> list[HostServiceTarget]:
        return _validate_unique_ids(value, "services", _MAX_TARGETS_PER_FAMILY)

    @field_validator("service_timeout_s")
    @classmethod
    def _validate_timeout(cls, value: float) -> float:
        return _validate_finite_timeout(value)


# --------------------------------------------------------------------------- #
# Durable export spool (Phase 4, issue #32) — docs/contracts/METRICS.md
# "Phase 4 spool families". The two upper bounds are the architecture's
# retention envelope: at most 24 hours of buffered telemetry and at most
# 200 MB on disk. Operators may configure less, never more.
# --------------------------------------------------------------------------- #
SPOOL_MAX_AGE_S = 24 * 60 * 60
SPOOL_MAX_BYTES = 200 * 1024 * 1024


HOT_MAX_WINDOW_S = 60 * 60
HOT_MAX_MAP_BYTES = 256 * 1024 * 1024


class HotBufferConfig(_ConfigSection):
    """The local recent-sample window (#35): the last `window_s` of exported
    data points, for on-site recall without the hub. Not a delivery path —
    outage durability is the spool's job."""

    enabled: bool = True
    path: str | None = None
    window_s: int = Field(default=30 * 60, gt=0, le=HOT_MAX_WINDOW_S)
    map_size_bytes: int = Field(default=64 * 1024 * 1024, ge=1024 * 1024, le=HOT_MAX_MAP_BYTES)
    max_records: int = Field(default=200_000, gt=0)


class SpoolConfig(_ConfigSection):
    """Failed OTLP exports are written here and replayed oldest-first.

    `path` defaults to `<data_dir>/spool/metrics.sqlite3`. Retry pacing reuses
    `backend.retry_backoff_s` as the initial delay.
    """

    enabled: bool = True
    path: str | None = None
    max_bytes: int = Field(default=SPOOL_MAX_BYTES, gt=0, le=SPOOL_MAX_BYTES)
    max_records: int = Field(default=100_000, gt=0)
    max_age_s: int = Field(default=SPOOL_MAX_AGE_S, gt=0, le=SPOOL_MAX_AGE_S)
    batch_size: int = Field(default=50, gt=0, le=1000)
    poll_interval_s: float = Field(default=5.0, gt=0)
    max_backoff_s: float = Field(default=300.0, gt=0)
    max_attempts: int = Field(default=10, gt=0)
    send_timeout_s: float = Field(default=10.0, gt=0)

    @field_validator("poll_interval_s", "max_backoff_s", "send_timeout_s")
    @classmethod
    def _validate_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("must be a finite number")
        return value


# --------------------------------------------------------------------------- #
# YAML settings source
# --------------------------------------------------------------------------- #
class _YamlSettingsSource(PydanticBaseSettingsSource):
    """A pydantic-settings source that reads a flat/nested mapping from a YAML
    file. Missing file → empty mapping (the file is optional)."""

    def __init__(self, settings_cls: type[BaseSettings], path: Path | None) -> None:
        super().__init__(settings_cls)
        self._data: dict[str, Any] = {}
        if path is not None:
            self._data = _read_yaml(path, settings_cls)

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return self._data.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return self._data


# The settings source hook is a classmethod. Scope the input to each load so
# overlapping loads (such as a reload running off the event loop) stay isolated.
_yaml_input: ContextVar[tuple[Path | None, bool]] = ContextVar("yaml_input", default=(None, False))


class _SettingsLoader(yaml.SafeLoader):  # pylint: disable=too-many-ancestors
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys: set[str] = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ConfigError("YAML configuration keys must be strings")
            if key in keys:
                raise ConfigError("YAML configuration contains a duplicate key")
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


def _read_yaml(path: Path, settings_cls: type[BaseSettings]) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if _yaml_input.get()[1]:
            raise ConfigError("configured YAML file disappeared") from None
        return {}
    except (OSError, UnicodeError):
        raise ConfigError("cannot read configured YAML file") from None
    try:
        loader = _SettingsLoader(text)
        try:
            loaded = loader.get_single_data()
        finally:
            loader.dispose()
    except (yaml.YAMLError, RecursionError, ValueError):
        raise ConfigError("invalid YAML configuration") from None
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ConfigError("top-level YAML must be a mapping")
    if loaded.keys() - settings_cls.model_fields.keys():
        raise ConfigError("YAML configuration contains unknown top-level fields")
    return loaded


class CollectorSettings(BaseSettings):
    """Top-level collector configuration."""

    collector_id: str
    site_id: str = "default"
    scan_level_max: Literal[1, 2, 3] = 2
    backend: BackendConfig = BackendConfig()
    wifi: WifiConfig = WifiConfig()
    mtr: MtrConfig = MtrConfig()
    bcast_mcast: BcastMcastConfig = BcastMcastConfig()
    ebpf: EbpfConfig = EbpfConfig()
    icmp: IcmpConfig = IcmpConfig()
    tcp: TcpConfig = TcpConfig()
    http: HttpConfig = HttpConfig()
    dns: DnsConfig = DnsConfig()
    latency: LatencyConfig = LatencyConfig()
    host: HostConfig = HostConfig()
    spool: SpoolConfig = SpoolConfig()
    events_enabled: bool = False
    hot: HotBufferConfig = HotBufferConfig()
    log_level: str = "INFO"
    data_dir: str = "/var/lib/analyselaptop/data"
    # Shared semaphore size capping total concurrent check network operations
    # (see docs/guides/ASYNCIO-OPTIMIZATION.md §4). The default of 20 was
    # derived from the retired Raspberry Pi 3B baseline and is due to be
    # re-derived for the reference Pi 5 (ADR 0012) — that needs measurement,
    # not a guess, so the value is unchanged here. Raise it per node rather
    # than hardcoding a new one.
    max_concurrent_probes: int = Field(default=20, ge=1)
    # Workers in the shared CPU-bound thread pool (see
    # docs/guides/ASYNCIO-OPTIMIZATION.md §3). Defaults to a count derived
    # from the host's cores rather than a literal — ADR 0012 retired the
    # Raspberry Pi 3B baseline that produced the old hard-coded 2, and the
    # reference Pi 5 is the floor. Set explicitly to override.
    cpu_pool_workers: int = Field(default_factory=default_worker_count, ge=1)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_nested_delimiter="__",
        extra="ignore",
        allow_inf_nan=False,
    )

    def hot_path(self) -> str:
        """Where the recent-sample LMDB environment lives on disk."""
        return self.hot.path or os.path.join(self.data_dir, "hot.lmdb")

    def spool_path(self) -> str:
        """Where the durable export spool lives on disk."""
        return self.spool.path or os.path.join(self.data_dir, "spool", "metrics.sqlite3")

    def event_spool_path(self) -> str:
        return os.path.join(self.data_dir, "spool", "events.sqlite3")

    @model_validator(mode="after")
    def _validate_spool_paths(self) -> CollectorSettings:
        if self.events_enabled:
            try:
                event_path = Path(self.event_spool_path()).resolve()
                metric_path = Path(self.spool_path()).resolve()
            except (OSError, RuntimeError, ValueError):
                raise ConfigError("cannot resolve event and metric spool paths") from None
            if event_path == metric_path:
                raise ConfigError("event and metric spool paths must differ")
        return self

    @field_validator("collector_id", "site_id")
    @classmethod
    def _validate_identity_fields(cls, value: str, info: ValidationInfo) -> str:
        return _validate_dns_label(value, info.field_name or "identity")

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        value = value.upper()
        if value not in logging.getLevelNamesMapping():
            raise ValueError("unknown log level")
        return value

    @field_validator("scan_level_max", mode="before")
    @classmethod
    def _coerce_scan_level_max(cls, value: Any) -> Any:
        # Env vars are always strings, and pydantic-settings' env source
        # doesn't coerce them for Literal[int, ...] fields the way it does
        # for plain int fields — Literal validation is an exact-match check,
        # not a coercive type, so e.g. SCAN_LEVEL_MAX=1 arrives as the
        # string "1" and fails Literal[1, 2, 3] outright. Found live on lab
        # host .33 (see the former coordination ledger (git history), S1-02 Codex
        # review 1). Only numeric strings are converted; anything else
        # passes through so the Literal check still rejects it with a
        # clear error.
        if isinstance(value, str):
            try:
                return int(value)
            except ValueError:
                return value
        return value

    # Signature is fixed by pydantic-settings' BaseSettings override contract;
    # it cannot be reduced without breaking the hook.
    @classmethod
    # pylint: disable-next=too-many-positional-arguments
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Highest priority first: init kwargs > env > .env > YAML > secrets.
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            _YamlSettingsSource(settings_cls, _yaml_input.get()[0]),
            file_secret_settings,
        )


def load_settings(
    config_file: str | os.PathLike[str] | None = None,
    *,
    require_config_file: bool = False,
    **overrides: Any,
) -> CollectorSettings:
    """Validate settings from explicit overrides, env, .env, YAML and defaults.

    A selected YAML path may be absent at startup. A live reload requests
    ``require_config_file`` so a disappeared file cannot reset live settings.
    ConfigError messages omit config values, which may contain secrets.
    """
    path = config_file or os.environ.get(CONFIG_ENV_VAR)
    token = _yaml_input.set((Path(path) if path else None, require_config_file))
    try:
        return CollectorSettings(**overrides)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        reasons = []
        for error in errors:
            kind = error["type"]
            # Extra field names and generic custom validator messages can
            # contain arbitrary input. Known custom messages contain only bounds.
            location = error["loc"][:-1] if kind == "extra_forbidden" else error["loc"]
            field = ".".join(map(str, location)) or "settings"
            safe_message = kind in {
                "ipv4_only", "target_limit", "duplicate_target_id", "duplicate_interface",
            }
            detail = error["msg"] if safe_message else kind
            reasons.append(f"{field}: {detail}")
        raise ConfigError("invalid collector settings (" + "; ".join(reasons) + ")") from None
    except (SettingsError, RecursionError):
        raise ConfigError("cannot parse collector settings") from None
    finally:
        _yaml_input.reset(token)


def install_sighup_reload(request_reload: Callable[[], None]) -> Callable[[], None] | None:
    """Schedule a reload on the event loop and return a handler cleanup."""
    if not hasattr(signal, "SIGHUP"):
        return None
    loop = asyncio.get_running_loop()
    # Windows pylint/typeshed omit SIGHUP even after the platform guard.
    sighup = signal.SIGHUP  # type: ignore[attr-defined]  # pylint: disable=no-member
    try:
        loop.add_signal_handler(sighup, request_reload)
    except NotImplementedError:
        return None

    def remove_handler() -> None:
        loop.remove_signal_handler(sighup)

    return remove_handler
