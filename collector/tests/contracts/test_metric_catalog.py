"""CON-01: the machine-readable metric catalog is the source of truth.

`contracts/metrics/catalog-v1.json` lists every canonical metric family with
its type, unit, labels, bounded label values and cardinality. These tests
hold the collector to it:

* the catalog validates against its own schema and follows the naming rules;
* every family the collector registers is catalogued with the same type and
  unit, and every catalogued family marked `emitted` is registered (a
  `planned` family must not be registered yet);
* every emitted family records a point through the real check, spool, health
  and scheduler code, and the SDK in-memory reader verifies that the observed
  labels, values and bounds agree with the catalog;
* docs/contracts/METRICS.md agrees with the catalog, row by row.

Registration uses the real `collector.__main__._build_checks` with every
family enabled, plus the real spool, hot-buffer and health registrations, so a
new instrument anywhere on those paths fails here until it is catalogued.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import jsonschema
import pytest
import structlog
from opentelemetry.metrics import Meter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.resources import Resource

from collector.__main__ import _build_checks
from collector.checks import (
    BaseCheck,
    host_cpu,
    host_memory,
    host_network,
    host_process,
    host_service,
    net_dns,
    net_icmp,
    net_latency,
    net_mtr,
)
from collector.checks.host_disk import HostDiskCheck
from collector.checks.net_http import HttpCheck
from collector.checks.net_tcp import TcpCheck
from collector.checks.net_wifi import WifiCheck
from collector.checks.net_wifi_linux import WifiLink
from collector.config import CollectorSettings, load_settings
from collector.health.score import HealthMonitor
from collector.scheduler import _SchedulerMetrics
from collector.store.hot import HotBuffer
from collector.store.hot import register_metrics as register_hot_metrics
from collector.transport.spool import MetricSpool, open_spool_queue

REPO_ROOT = Path(__file__).resolve().parents[3]
CATALOG_PATH = REPO_ROOT / "contracts" / "metrics" / "catalog-v1.json"
SCHEMA_PATH = REPO_ROOT / "contracts" / "metrics" / "catalog-v1.schema.json"
METRICS_DOC = REPO_ROOT / "docs" / "contracts" / "METRICS.md"

NAME_RE = re.compile(r"^sentinel_collector_[a-z0-9]+(_[a-z0-9]+)*$")
KIND_BY_TYPE = {"counter": "counter", "histogram": "histogram", "gauge": "gauge"}
DNS_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


# --------------------------------------------------------------- catalog access


def load_catalog() -> dict[str, Any]:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def catalog_metrics() -> dict[str, dict[str, Any]]:
    return {metric["name"]: metric for metric in load_catalog()["metrics"]}


def emitted_names(catalog: dict[str, Any]) -> set[str]:
    return {m["name"] for m in catalog["metrics"] if m["status"] == "emitted"}


def label_names(metric: dict[str, Any]) -> set[str]:
    return set(metric["required_labels"]) | set(metric["optional_labels"])


# -------------------------------------------------------- recording meter


class RecordingMeter:
    """A duck-typed `Meter` that records every instrument the code registers and
    delegates to a real SDK meter, so emitted points still reach the reader.
    """

    def __init__(self, delegate: Meter) -> None:
        self._delegate = delegate
        self.registrations: list[tuple[str, str, str | None]] = []

    def _record(self, kind: str, name: str, kwargs: dict[str, Any]) -> None:
        self.registrations.append((name, kind, kwargs.get("unit")))

    def create_counter(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self._record("counter", name, kwargs)
        return self._delegate.create_counter(name, *args, **kwargs)

    def create_histogram(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self._record("histogram", name, kwargs)
        return self._delegate.create_histogram(name, *args, **kwargs)

    def create_gauge(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self._record("gauge", name, kwargs)
        return self._delegate.create_gauge(name, *args, **kwargs)

    def create_observable_gauge(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self._record("gauge", name, kwargs)
        return self._delegate.create_observable_gauge(name, *args, **kwargs)

    def create_observable_counter(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self._record("counter", name, kwargs)
        return self._delegate.create_observable_counter(name, *args, **kwargs)


class Harness:  # pylint: disable=too-many-instance-attributes
    """The collector's real registrations on one SDK provider with a reader."""

    def __init__(self, tmp_path: Path) -> None:
        self.reader = InMemoryMetricReader()
        provider = MeterProvider(
            metric_readers=[self.reader],
            resource=Resource.create(
                {
                    "service.name": "sentinel-collector",
                    "service.version": "0.0.0-test",
                    "site_id": "site-a",
                    "collector_id": "node-1",
                }
            ),
        )
        self.provider = provider
        self.meter = RecordingMeter(provider.get_meter("sentinel-collector-test"))
        self.settings = _all_families_settings(tmp_path)
        self.checks: list[BaseCheck] = _build_checks(
            self.settings,
            cast(Meter, self.meter),
            structlog.get_logger(),
            semaphore=None,
        )
        self.spool = MetricSpool(
            open_spool_queue(
                str(tmp_path / "spool.sqlite"), max_bytes=10_000_000, max_records=1000
            ),
            site_id="site-a",
            collector_id="node-1",
            max_age_s=3600,
        )
        self.hot = HotBuffer(str(tmp_path / "hot.lmdb"))
        self.health = HealthMonitor(
            heartbeat_interval_s=30.0,
            cycle_s=30.0,
            renew_before_s=14 * 24 * 3600,
            certificate_remaining_s=lambda: 30 * 24 * 3600.0,
        )
        self.scheduler = _SchedulerMetrics(cast(Meter, self.meter))
        self.spool.register_metrics(cast(Meter, self.meter))
        register_hot_metrics(cast(Meter, self.meter), self.hot)
        self.health.register_metrics(cast(Meter, self.meter))

    def points(self) -> dict[str, list[dict[str, Any]]]:
        """Every recorded point, grouped by metric name, after one collection."""
        out: dict[str, list[dict[str, Any]]] = {}
        data = self.reader.get_metrics_data()
        if data is None:
            return out
        for resource_metrics in data.resource_metrics:
            for scope in resource_metrics.scope_metrics:
                for metric in scope.metrics:
                    rows = out.setdefault(metric.name, [])
                    for point in metric.data.data_points:
                        rows.append(
                            {
                                "attributes": dict(point.attributes or {}),
                                "data_type": type(metric.data).__name__,
                                "monotonic": getattr(metric.data, "is_monotonic", None),
                                "unit": metric.unit,
                            }
                        )
        return out

    def close(self) -> None:
        self.hot.close()
        self.spool.queue.close()


def _all_families_settings(tmp_path: Path) -> CollectorSettings:
    """Every probe family and host sub-family enabled, one target each."""
    return load_settings(
        collector_id="node-1",
        site_id="site-a",
        scan_level_max=3,
        icmp={"enabled": True, "targets": [{"target_id": "gw", "host": "192.0.2.1"}]},
        tcp={"enabled": True, "targets": [{"target_id": "web", "host": "192.0.2.1", "port": 443}]},
        http={"enabled": True, "targets": [{"target_id": "health", "url": "http://192.0.2.1/"}]},
        dns={
            "enabled": True,
            "targets": [{"target_id": "app-dns", "hostname": "example.com"}],
            "record_types": ["A", "AAAA"],
        },
        latency={"enabled": True, "targets": [{"target_id": "core", "host": "192.0.2.1"}]},
        mtr={"enabled": True, "targets": [{"target_id": "isp", "host": "192.0.2.1"}]},
        wifi={"enabled": True, "interface": "wlan0"},
        host={
            "enabled": True,
            "disks": [{"target_id": "scratch", "path": str(tmp_path)}],
            "interfaces": ["eth0"],
            "processes": [{"target_id": "sshd", "process_name": "sshd"}],
            "services": [{"target_id": "collector", "service_name": "sentinel-collector"}],
        },
    )


@pytest.fixture(name="harness")
def _harness_fixture(tmp_path: Path) -> Iterator[Harness]:
    built = Harness(tmp_path)
    yield built
    built.close()


# ------------------------------------------------------------- schema & naming


def test_catalog_validates_against_its_schema() -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    errors = sorted(validator.iter_errors(load_catalog()), key=lambda e: list(e.path))
    assert not errors, [f"{list(e.path)}: {e.message}" for e in errors[:5]]


UNIT_SUFFIXES = {"s": "_seconds", "By": "_bytes", "By/s": "_bytes_per_second", "dBm": "_dbm"}


def _naming_problems(metric: dict[str, Any], forbidden: list[str]) -> list[str]:
    name, kind, unit = metric["name"], metric["type"], metric["unit"]
    problems: list[str] = []
    if not NAME_RE.match(name):
        problems.append(f"{name}: needs snake_case and the sentinel_collector_ prefix")
    if (kind == "counter") != name.endswith("_total"):
        problems.append(f"{name}: counters, and only counters, end in _total")
    suffix = UNIT_SUFFIXES.get(unit)
    if suffix is not None and not name.endswith(suffix):
        problems.append(f"{name}: unit {unit} needs a {suffix} suffix")
    if "_ratio" in name and unit != "1":
        problems.append(f"{name}: a _ratio metric is dimensionless (unit 1)")
    if set(label_names(metric)) & set(forbidden):
        problems.append(f"{name}: uses a forbidden label")
    return problems


def test_catalog_names_are_unique_and_follow_naming_rules() -> None:
    catalog = load_catalog()
    names = [m["name"] for m in catalog["metrics"]]
    assert len(names) == len(set(names)), "duplicate metric name"
    problems = [
        problem
        for metric in catalog["metrics"]
        for problem in _naming_problems(metric, catalog["forbidden_labels"])
    ]
    assert not problems, "\n".join(problems)


def test_catalog_references_are_consistent() -> None:
    catalog = load_catalog()
    definitions = catalog["label_definitions"]
    metrics = {m["name"]: m for m in catalog["metrics"]}
    for metric in catalog["metrics"]:
        allowed = label_names(metric)
        assert set(metric["label_constraints"]) <= allowed, (
            f"{metric['name']}: label_constraints names a label the family does not declare"
        )
        for label in allowed:
            assert label in definitions, f"{metric['name']}: label {label!r} is not defined"
        for label, constraint in metric["label_constraints"].items():
            definition = definitions[label]
            if "values" in constraint and "values" in definition:
                assert set(constraint["values"]) <= set(definition["values"]), label
            if "max_values" in constraint and "max_values" in definition:
                assert constraint["max_values"] <= definition["max_values"], label
        assert not set(metric["required_labels"]) & set(metric["optional_labels"]), metric["name"]
    for alias in catalog["legacy_aliases"]:
        assert alias["canonical"] in metrics, f"{alias['name']} points at an unknown family"
        assert metrics[alias["canonical"]]["status"] == "emitted"
        assert alias["name"] not in metrics


# ------------------------------------------------- registration against code


def test_registered_families_match_the_catalog(harness: Harness) -> None:
    catalog = load_catalog()
    by_name = catalog_metrics()
    legacy = {alias["name"]: alias for alias in catalog["legacy_aliases"]}

    registered = harness.meter.registrations
    registered_names = [name for name, _, _ in registered]
    # One family can be registered by several check instances (one DNS check per
    # record type); every registration of it must agree on kind and unit.
    for name in set(registered_names):
        shapes = {(kind, unit) for n, kind, unit in registered if n == name}
        assert len(shapes) == 1, f"{name} is registered with conflicting shapes {shapes}"

    uncatalogued = set(registered_names) - set(by_name) - set(legacy)
    assert not uncatalogued, f"collector registers uncatalogued metrics: {sorted(uncatalogued)}"

    for name, kind, unit in registered:
        if name in legacy:
            assert kind == legacy[name]["type"], name
            assert unit == legacy[name]["unit"], name
            continue
        metric = by_name[name]
        assert metric["status"] == "emitted", f"{name} is planned but the collector registers it"
        assert kind == KIND_BY_TYPE[metric["type"]], f"{name}: registered as {kind}"
        assert unit == metric["unit"], f"{name}: registered with unit {unit!r}"

    missing = emitted_names(catalog) - set(registered_names)
    assert not missing, f"catalogued as emitted but never registered: {sorted(missing)}"


def test_check_names_match_the_catalog_check_enum(harness: Harness) -> None:
    catalog = load_catalog()
    enum = set(catalog["label_definitions"]["check"]["values"])
    built = {check.name for check in harness.checks}
    assert built == enum, (
        f"check names drifted: only in code {built - enum}, only in catalog {enum - built}"
    )


# ------------------------------------------------------- emitted points


async def _answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Minimal HTTP/1.1 responder: `/bad*` answers 500, anything else 200."""
    try:
        request_line = await reader.readline()
        while await reader.readline() not in (b"\r\n", b""):
            pass
        status = b"500 Internal Server Error" if b"/bad" in request_line else b"200 OK"
        writer.write(
            b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )
        await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


def _local_checks(harness: Harness, port: int, tmp_path: Path) -> list[BaseCheck]:
    """The real HTTP, TCP and disk checks, pointed at the local responder."""
    meter = cast(Meter, harness.meter)
    http_target = harness.settings.http.targets[0]
    tcp_target = harness.settings.tcp.targets[0].model_copy(
        update={"host": "127.0.0.1", "port": port}
    )
    settings = harness.settings.model_copy(
        update={
            "tcp": harness.settings.tcp.model_copy(update={"targets": [tcp_target]}),
        }
    )
    return [
        HttpCheck(
            settings,
            meter,
            http_target.model_copy(update={"url": f"http://127.0.0.1:{port}/ok"}),
        ),
        HttpCheck(
            settings,
            meter,
            http_target.model_copy(
                update={"target_id": "bad", "url": f"http://127.0.0.1:{port}/bad"}
            ),
        ),
        TcpCheck(settings, meter, tcp_target),
        HostDiskCheck(settings, meter, path=str(tmp_path), target_id="scratch"),
    ]


def _feed_counters(harness: Harness) -> None:
    """Scheduler outcomes and spool counters, through the real recording calls."""
    for check in harness.checks:
        harness.scheduler.record_check(check.name, "ok", 0.01)
    harness.scheduler.record_check("net_tcp", "timeout", 0.5)
    harness.scheduler.record_check("net_tcp", "exception", 0.5)
    harness.scheduler.record_check("net_tcp", "failed", 0.5)
    harness.scheduler.record_cycle(0.5)
    for name, reasons in (
        ("export_failures", ("spooled", "dropped")),
        ("replay_failures", ("unavailable", "rejected", "error")),
        ("dropped", ("expired", "evicted", "quarantined", "oversize", "store_error")),
    ):
        for reason in reasons:
            harness.spool.counters.add(name, reason)
    harness.spool.counters.add("enqueued")
    harness.spool.counters.add("replayed")


def _fake_network_sampling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide two successful traces and Wi-Fi readings with a change between them."""
    for module in (net_icmp, net_latency):
        monkeypatch.setattr(module, "ping", AsyncMock(return_value=10.0))
    monkeypatch.setattr(net_dns, "dns_resolve", AsyncMock(return_value=10.0))
    monkeypatch.setattr(net_mtr, "sys", SimpleNamespace(platform="linux"))

    traces = [
        net_mtr.Trace(
            [net_mtr.Hop(1, sent=1, rtts_s=[0.01], addresses={address: 1})], reached=True
        )
        for address in ("192.0.2.1", "192.0.2.2")
    ]
    monkeypatch.setattr(net_mtr, "run_in_thread", AsyncMock(side_effect=traces))

    links = [
        WifiLink(
            connected=True,
            bssid=bssid,
            signal_dbm=-55.0,
            signal_quality_ratio=0.75,
            rx_bytes_per_second=10_000,
            tx_bytes_per_second=20_000,
        )
        for bssid in ("02:00:00:00:00:01", "02:00:00:00:00:02")
    ]
    monkeypatch.setattr(WifiCheck, "_read", AsyncMock(side_effect=links))


def _fake_host_sampling(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    """Provide deterministic host readings, including two samples for rate calculations."""
    for module in (host_cpu, host_memory, host_network, host_process, host_service):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="linux"))

    monkeypatch.setattr(host_cpu, "_read_cpu_jiffies", Mock(side_effect=[(20, 100), (30, 120)]))
    memory = {"MemTotal": 1024, "MemAvailable": 768}
    monkeypatch.setattr(host_memory, "_read_meminfo", Mock(return_value=memory))
    monkeypatch.setattr(os, "getloadavg", lambda: (0.25, 0.5, 0.75), raising=False)
    monkeypatch.setattr(
        host_network, "_read_interface_counters", Mock(side_effect=[(10, 20), (30, 50)])
    )
    for check in harness.checks:
        if isinstance(check, host_network.HostNetworkCheck):
            monkeypatch.setattr(check, "_monotonic", Mock(side_effect=[1.0, 2.0]))
    monkeypatch.setattr(
        host_process, "_scan_for_process", Mock(return_value=host_process.ProcessScan(True, 0))
    )
    monkeypatch.setattr(host_service, "_query_service_state", AsyncMock(return_value="active"))


async def _drive_emission(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drive the collector's normal recording paths with local or synthetic inputs."""
    server = await asyncio.start_server(_answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        for check in _local_checks(harness, port, tmp_path):
            await check.run()
            await check.aclose()
    finally:
        server.close()
        await server.wait_closed()
    _fake_network_sampling(monkeypatch)
    _fake_host_sampling(monkeypatch, harness)
    for check in harness.checks:
        if check.name in {"net_http", "net_tcp", "host_disk"}:
            continue  # These checks already ran with local inputs.
        for _ in range(2):
            result = await check.run()
            assert result.ok, f"{check.name}: {result.error}"
    _feed_counters(harness)


def _constraint_problems(
    metric: dict[str, Any], catalog: dict[str, Any], label: str, value: str
) -> list[str]:
    definition = catalog["label_definitions"][label]
    problems: list[str] = []
    if "pattern" in definition and not re.match(definition["pattern"], value):
        problems.append(f"{label}={value!r} does not match {definition['pattern']}")
    if "values" in definition and value not in definition["values"]:
        problems.append(f"{label}={value!r} is outside the bounded set")
    constraint = metric["label_constraints"].get(label, {})
    if "values" in constraint and value not in constraint["values"]:
        problems.append(f"{label}={value!r} is outside the family's value set")
    return problems


def _sdk_type(data_type: str, monotonic: bool | None) -> str:
    if data_type == "Sum":
        return "counter" if monotonic else "updowncounter"
    return {"Gauge": "gauge", "Histogram": "histogram"}[data_type]


def _expectation(
    name: str, by_name: dict[str, dict[str, Any]], legacy: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    if name in legacy:
        alias = legacy[name]
        return {
            "type": alias["type"],
            "unit": alias["unit"],
            "required_labels": [],
            "optional_labels": [],
            "label_constraints": {},
        }
    return by_name.get(name)


def _family_problems(
    name: str, rows: list[dict[str, Any]], metric: dict[str, Any], catalog: dict[str, Any]
) -> list[str]:
    problems: list[str] = []
    allowed = label_names(metric)
    for row in rows:
        actual_type = _sdk_type(row["data_type"], row["monotonic"])
        if actual_type != metric["type"]:
            problems.append(f"{name}: recorded as {actual_type}, catalog says {metric['type']}")
        if row["unit"] != metric["unit"]:
            problems.append(f"{name}: unit {row['unit']!r}, catalog says {metric['unit']!r}")
        for key, value in row["attributes"].items():
            if key not in allowed:
                problems.append(f"{name}: label {key!r} is not allowed")
                continue
            problems.extend(
                f"{name}: {issue}"
                for issue in _constraint_problems(metric, catalog, key, str(value))
            )
        problems.extend(
            f"{name}: required label {key!r} missing on a point"
            for key in metric["required_labels"]
            if key not in row["attributes"]
        )
    return problems


def _assert_bounded(
    name: str, rows: list[dict[str, Any]], metric: dict[str, Any], catalog: dict[str, Any]
) -> None:
    """Bounded labels stay within their per-family distinct-value limits."""
    for label in label_names(metric):
        constraint: dict[str, Any] = metric["label_constraints"].get(label, {})
        bound = constraint.get("max_values", catalog["label_definitions"][label].get("max_values"))
        if bound is None:
            continue
        distinct = {str(row["attributes"][label]) for row in rows if label in row["attributes"]}
        assert len(distinct) <= bound, f"{name}: {len(distinct)} values of {label}, limit {bound}"


async def test_recorded_points_match_the_catalog(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = load_catalog()
    by_name = catalog_metrics()
    legacy = {alias["name"]: alias for alias in catalog["legacy_aliases"]}
    await _drive_emission(harness, tmp_path, monkeypatch)
    points = harness.points()

    observed_families = {name for name, rows in points.items() if rows}
    missing = (emitted_names(catalog) | set(legacy)) - observed_families
    assert not missing, f"catalogued families emitted nothing: {sorted(missing)}"

    problems: list[str] = []
    for name, rows in points.items():
        expected = _expectation(name, by_name, legacy)
        if expected is None:
            problems.append(f"{name}: recorded but not catalogued")
            continue
        problems.extend(_family_problems(name, rows, expected, catalog))
    assert not problems, "\n".join(problems)

    for name, rows in points.items():
        if name in by_name:
            _assert_bounded(name, rows, by_name[name], catalog)


# -------------------------------------------------------- METRICS.md agreement

ROW_RE = re.compile(r"^\|\s*`(sentinel_[a-z0-9_]+)`(?P<planned> \(planned\))?\s*(?=\||$)")


def metrics_doc_rows(path: Path) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        match = ROW_RE.match(line)
        if not match:
            continue
        name = match.group(1)
        cells = [cell.strip() for cell in line[1:].removesuffix("|").split("|")]
        location = f"{path.name}:{line_number}: {name}"
        assert len(cells) == 5, f"{location}: expected 5 columns, got {len(cells)}"
        assert name not in rows, f"{location}: duplicate metric row"
        _, metric_type, unit, extra_labels, cardinality = cells
        rows[name] = {
            "planned": match.group("planned") is not None,
            "type": metric_type,
            "unit": unit.strip("`"),
            # Drop enum notes such as "(`ok`/`error`)" so only label keys remain.
            "labels": set(re.findall(r"`([a-z_]+)`", re.sub(r"\([^)]*\)", "", extra_labels))),
            "cardinality": cardinality,
        }
    return rows


@pytest.mark.parametrize(
    ("cardinality_columns", "repetitions", "message"),
    [
        (" | 1/collector", 2, "duplicate metric row"),
        (" | 1/collector | unexpected", 1, "expected 5 columns"),
        ("", 1, "expected 5 columns"),
    ],
    ids=["duplicate", "extra-column", "missing-column"],
)
def test_metrics_doc_rejects_bad_rows(
    tmp_path: Path,
    cardinality_columns: str,
    repetitions: int,
    message: str,
) -> None:
    doc = tmp_path / "METRICS.md"
    row = "| `sentinel_collector_heartbeat_total` | counter | `1` | none"
    doc.write_text(f"{row}{cardinality_columns} |\n" * repetitions, encoding="utf-8")
    with pytest.raises(AssertionError, match=message):
        metrics_doc_rows(doc)


def _doc_cardinality(text: str) -> int:
    """`1/collector` -> 1, `<= 32/collector` -> 32, `<= 8 x 32/collector` -> 256."""
    factors = [int(n) for n in re.findall(r"\d+", text)]
    product = 1
    for factor in factors if " x " in text else factors[:1]:
        product *= factor
    return product


def test_metrics_doc_agrees_with_catalog() -> None:
    catalog = load_catalog()
    by_name = catalog_metrics()
    rows = metrics_doc_rows(METRICS_DOC)
    assert set(rows) == set(by_name), (
        f"doc-only: {sorted(set(rows) - set(by_name))}; "
        f"catalog-only: {sorted(set(by_name) - set(rows))}"
    )
    for name, row in rows.items():
        metric = by_name[name]
        assert row["planned"] == (metric["status"] == "planned"), f"{name}: planned marker"
        assert row["type"] == metric["type"], f"{name}: type"
        assert row["unit"] == metric["unit"], f"{name}: unit {row['unit']!r}"
        assert row["labels"] == label_names(metric), f"{name}: labels {row['labels']}"
        expected_cardinality = metric["cardinality"]["max_series_per_collector"]
        assert _doc_cardinality(row["cardinality"]) == expected_cardinality, (
            f"{name}: cardinality {row['cardinality']!r}"
        )
    doc_text = METRICS_DOC.read_text(encoding="utf-8")
    for attribute in catalog["resource_attributes"]:
        key, label = attribute["otlp_key"], attribute["metric_label"]
        assert key in doc_text, f"doc omits resource attribute {key}"
        assert label in doc_text, f"doc omits label {label}"
    for alias in catalog["legacy_aliases"]:
        assert alias["name"] in doc_text and alias["canonical"] in doc_text
