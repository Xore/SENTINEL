"""Tests for collector.__main__ — config -> PKI check -> OTLP -> scheduler wiring."""

from __future__ import annotations

import asyncio
import os
import signal
from pathlib import Path

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

import collector.__main__ as main_module
from collector.__main__ import main
from collector.checks import BaseCheck, CheckResult
from collector.checks.host_cpu import HostCpuCheck
from collector.checks.host_disk import HostDiskCheck
from collector.checks.host_load import HostLoadCheck
from collector.checks.host_memory import HostMemoryCheck
from collector.checks.host_network import HostNetworkCheck
from collector.checks.host_process import HostProcessCheck
from collector.checks.host_service import HostServiceCheck
from collector.checks.metrics import CheckMetrics
from collector.checks.net_dns import DnsCheck
from collector.checks.net_http import HttpCheck
from collector.checks.net_icmp import IcmpCheck
from collector.checks.net_latency import LatencyCheck
from collector.checks.net_mtr import MtrCheck
from collector.checks.net_tcp import TcpCheck
from collector.checks.net_wifi import WifiCheck
from collector.config import load_settings
from collector.events.envelope import EventEnvelope
from collector.pki.enroll import CERT_FILENAME
from collector.store.sqlite_queue import SqliteQueue
from collector.transport.events import EventExport


@pytest.fixture(autouse=True)
def _spool_in_tmp(monkeypatch, tmp_path):
    """main() opens the durable spool under DATA_DIR; keep it in tmp_path."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))


async def test_missing_collector_id_exits_with_code_1():
    with pytest.raises(SystemExit) as exc_info:
        await main()
    assert exc_info.value.code == 1


class _FakeCounter:
    def __init__(self):
        self.value = 0

    # attributes is unused, but must stay in the signature to duck-type the
    # real opentelemetry Counter.add(amount, attributes=...) call in __main__.py.
    def add(self, amount, attributes=None):  # pylint: disable=unused-argument
        self.value += amount


class _FakeHistogram:
    def __init__(self):
        self.values: list[float] = []

    def record(self, amount, attributes=None):  # pylint: disable=unused-argument
        self.values.append(amount)


class _FakeGauge:
    def __init__(self):
        self.values: list[float] = []

    def set(self, amount, attributes=None):  # pylint: disable=unused-argument
        self.values.append(amount)


class _FakeMeter:
    def __init__(self):
        self.counters: dict[str, _FakeCounter] = {}
        self.histograms: dict[str, _FakeHistogram] = {}
        self.gauges: dict[str, _FakeGauge] = {}
        self.observables: dict[str, list] = {}

    # The spool (issue #32) and the host checks (issue #31) register observable
    # instruments.
    # pylint: disable-next=unused-argument
    def create_observable_gauge(self, name, callbacks=None, description=None, unit=None):
        self.observables[name] = list(callbacks or [])

    # pylint: disable-next=unused-argument
    def create_observable_counter(self, name, callbacks=None, description=None, unit=None):
        self.observables[name] = list(callbacks or [])

    # Network checks (ICMP, latency) create synchronous gauges at construction.
    def create_gauge(self, name, description=None, unit=None):  # pylint: disable=unused-argument
        return self.gauges.setdefault(name, _FakeGauge())

    # description/unit are unused for the same duck-typing reason as above.
    def create_counter(self, name, description=None, unit=None):  # pylint: disable=unused-argument
        counter = _FakeCounter()
        self.counters[name] = counter
        return counter

    # collector.scheduler creates histograms for canonical run/duration
    # telemetry (docs/contracts/METRICS.md); this fake must duck-type that
    # too now that run_scheduler() is called with a real meter in main().
    def create_histogram(self, name, description=None, unit=None):  # pylint: disable=unused-argument
        histogram = _FakeHistogram()
        self.histograms[name] = histogram
        return histogram


class _FakeMeterProvider:
    def __init__(self):
        self.meter = _FakeMeter()


@pytest.mark.parametrize("events_enabled", [False, True])
async def test_wires_up_and_emits_heartbeat(monkeypatch, enrolled_pki_dir, capsys, events_enabled):
    monkeypatch.setenv("COLLECTOR_ID", "node-1")
    monkeypatch.setenv("SITE_ID", "site-a")
    monkeypatch.setenv("BACKEND__PKI_DIR", str(enrolled_pki_dir))
    monkeypatch.setenv("BACKEND__URL", "https://localhost:4317")
    monkeypatch.setenv("EVENTS_ENABLED", str(events_enabled))
    monkeypatch.setattr(main_module, "HEARTBEAT_INTERVAL_S", 0.01)

    # build_meter_provider/shutdown_meter_provider belong to transport/otlp.py,
    # which already has its own tests exercising the real OTLP SDK objects
    # (construction, resource attributes, meter creation). Here they'd try a
    # real gRPC export against a backend.url that isn't a real server, which
    # is slow (retry/backoff) and leaves a background thread running past the
    # test if not shut down correctly. This test's job is __main__'s
    # orchestration — that it enrolls, builds a provider, creates a counter,
    # runs the scheduler, and shuts down — not OTLP wire behaviour.
    fake_provider = _FakeMeterProvider()
    shutdown_calls = []
    monkeypatch.setattr(
        main_module, "build_meter_provider", lambda settings, **kwargs: fake_provider
    )
    monkeypatch.setattr(main_module, "get_meter", lambda provider: provider.meter)
    monkeypatch.setattr(main_module, "shutdown_meter_provider", shutdown_calls.append)

    event_replayers = []

    async def wait_for_shutdown(self, *, stop_event):
        event_replayers.append(self)
        await stop_event.wait()

    monkeypatch.setattr(EventExport, "run", wait_for_shutdown)

    stop_event = asyncio.Event()

    async def stop_after_first_heartbeat() -> None:
        # Stop on the event under test, not a fixed timer: start-up (spool,
        # LMDB hot buffer) is far slower on a Windows runner than on Linux.
        for _ in range(1000):
            counter = fake_provider.meter.counters.get("sentinel_collector_heartbeat_total")
            if counter is not None and counter.value >= 1:
                break
            await asyncio.sleep(0.01)
        stop_event.set()

    stopper = asyncio.create_task(stop_after_first_heartbeat())
    await asyncio.wait_for(main(stop_event=stop_event), 30)
    await stopper
    await asyncio.sleep(0.01)  # let the last fire-and-forget heartbeat land

    out = capsys.readouterr().out
    assert "collector.started" in out
    assert "collector.heartbeat" in out
    assert "collector.shutdown" in out
    assert shutdown_calls == [fake_provider]
    assert "spool.opened" in out
    assert "sentinel_collector_spool_records" in fake_provider.meter.observables
    event_path = load_settings().event_spool_path()
    assert await asyncio.to_thread(Path(event_path).is_file) is events_enabled
    assert len(event_replayers) == int(events_enabled)
    if events_enabled:
        with SqliteQueue(event_path, preserve_pending=True) as queue:
            record = queue.peek(1)[0]
        assert EventEnvelope.from_json_bytes(record.payload).event_type == "federation.heartbeat"
    # Canonical name (docs/contracts/METRICS.md) and the temporary Phase 1
    # compatibility alias must both increment on every heartbeat cycle.
    assert fake_provider.meter.counters["sentinel_collector_heartbeat_total"].value >= 1
    assert fake_provider.meter.counters["collector_heartbeat_total"].value >= 1
    assert (
        fake_provider.meter.counters["sentinel_collector_heartbeat_total"].value
        == fake_provider.meter.counters["collector_heartbeat_total"].value
    )


async def test_broken_check_is_contained_and_shutdown_still_runs(
    monkeypatch, enrolled_pki_dir, capsys
):
    """S2-01: a check that bypasses BaseCheck's never-raise contract must be
    contained as a failed run by the scheduler, not crash it — main() keeps
    running (and later shuts down cleanly on stop_event) instead of
    propagating an ExceptionGroup.
    """
    monkeypatch.setenv("COLLECTOR_ID", "node-1")
    monkeypatch.setenv("BACKEND__PKI_DIR", str(enrolled_pki_dir))
    monkeypatch.setenv("BACKEND__URL", "https://localhost:4317")
    monkeypatch.setattr(main_module, "HEARTBEAT_INTERVAL_S", 0.01)

    fake_provider = _FakeMeterProvider()
    shutdown_calls = []
    monkeypatch.setattr(
        main_module, "build_meter_provider", lambda settings, **kwargs: fake_provider
    )
    monkeypatch.setattr(main_module, "get_meter", lambda provider: provider.meter)
    monkeypatch.setattr(main_module, "shutdown_meter_provider", shutdown_calls.append)

    ran = asyncio.Event()

    class _BrokenHeartbeat(main_module._HeartbeatCheck):  # pylint: disable=protected-access
        async def run(self):
            ran.set()
            raise RuntimeError("boom")

    monkeypatch.setattr(main_module, "_HeartbeatCheck", _BrokenHeartbeat)

    stop_event = asyncio.Event()

    async def stop_after_the_broken_run() -> None:
        # Stop on the event under test, not a fixed timer (slow Windows
        # start-up; see test_wires_up_and_emits_heartbeat).
        await asyncio.wait_for(ran.wait(), 30)
        await asyncio.sleep(0.05)  # let the scheduler log the contained failure
        stop_event.set()

    stopper = asyncio.create_task(stop_after_the_broken_run())
    await asyncio.wait_for(main(stop_event=stop_event), 40)  # must not raise
    await stopper

    assert shutdown_calls == [fake_provider]
    out = capsys.readouterr().out
    assert "scheduler.check_exception" in out
    assert "collector.shutdown" in out


class _TrackingCheck(BaseCheck):
    name = "tracking"
    scan_level = 1

    def __init__(self, config, meter, *, raise_on_close=False):
        super().__init__(config, meter)
        self.closed = False
        self._raise_on_close = raise_on_close

    async def run(self) -> CheckResult:
        return CheckResult(ok=True)

    async def aclose(self) -> None:
        if self._raise_on_close:
            raise RuntimeError("close failed")
        self.closed = True


async def test_close_checks_closes_every_check(settings):
    checks = [_TrackingCheck(settings, meter=None), _TrackingCheck(settings, meter=None)]
    log = main_module.structlog.get_logger()

    await main_module._close_checks(checks, log)  # pylint: disable=protected-access

    assert all(c.closed for c in checks)


async def test_close_checks_survives_one_check_raising(settings):
    broken = _TrackingCheck(settings, meter=None, raise_on_close=True)
    healthy = _TrackingCheck(settings, meter=None)
    log = main_module.structlog.get_logger()

    await main_module._close_checks([broken, healthy], log)  # pylint: disable=protected-access

    assert healthy.closed is True


async def test_main_closes_heartbeat_check_on_shutdown(monkeypatch, enrolled_pki_dir):
    monkeypatch.setenv("COLLECTOR_ID", "node-1")
    monkeypatch.setenv("BACKEND__PKI_DIR", str(enrolled_pki_dir))
    monkeypatch.setenv("BACKEND__URL", "https://localhost:4317")
    monkeypatch.setattr(main_module, "HEARTBEAT_INTERVAL_S", 0.01)

    fake_provider = _FakeMeterProvider()
    monkeypatch.setattr(
        main_module, "build_meter_provider", lambda settings, **kwargs: fake_provider
    )
    monkeypatch.setattr(main_module, "get_meter", lambda provider: provider.meter)
    monkeypatch.setattr(main_module, "shutdown_meter_provider", lambda provider: None)

    close_calls = []
    heartbeat_check_cls = main_module._HeartbeatCheck  # pylint: disable=protected-access
    original_aclose = heartbeat_check_cls.aclose

    async def tracking_aclose(self):
        close_calls.append(self)
        await original_aclose(self)

    monkeypatch.setattr(heartbeat_check_cls, "aclose", tracking_aclose)

    stop_event = asyncio.Event()
    asyncio.get_running_loop().call_later(0.03, stop_event.set)
    await main(stop_event=stop_event)

    assert len(close_calls) == 1
    assert isinstance(close_calls[0], heartbeat_check_cls)


async def test_live_reload_updates_checks_and_retains_last_valid_config(
    monkeypatch, enrolled_pki_dir, tmp_path, capsys
):
    monkeypatch.setenv("COLLECTOR_CONFIG", str(tmp_path / "collector.yaml"))
    monkeypatch.setenv("BACKEND__PKI_DIR", str(enrolled_pki_dir))
    monkeypatch.setattr(main_module, "SCHEDULER_CYCLE_S", 0.02)
    monkeypatch.setattr(main_module, "build_meter_provider", lambda *_a, **_kw: MeterProvider())
    observed: asyncio.Queue[tuple[str, float, str]] = asyncio.Queue()
    shutdown = asyncio.Event()
    windows_reload = None
    reload_finished = asyncio.Event()
    original_reload = main_module._RunningChecks.reload  # pylint: disable=protected-access

    def replace_config(target, timeout, site="site-a"):
        update = tmp_path / "collector.tmp"
        update.write_text(
            f"collector_id: node-1\nsite_id: {site}\n"
            f"host: {{enabled: false}}\nspool: {{enabled: false}}\nhot: {{enabled: false}}\n"
            f"http:\n  interval_s: 1\n  timeout_s: {timeout}\n  targets:\n"
            f"    - {{target_id: {target}, url: 'https://local.test/health'}}\n",
            encoding="utf-8",
        )
        update.replace(tmp_path / "collector.yaml")

    async def run(check):
        observed.put_nowait(
            (check.target.target_id, check.config.http.timeout_s, check.config.site_id)
        )
        return CheckResult(ok=True)

    def install_for_windows(callback):
        nonlocal windows_reload
        windows_reload = callback

    async def reload_with_notification(checks):
        result = await original_reload(checks)
        reload_finished.set()
        return result

    async def request_reload(event):
        reload_finished.clear()
        if sighup := getattr(signal, "SIGHUP", None):
            os.kill(os.getpid(), sighup)
        else:
            assert windows_reload is not None
            windows_reload()
        await asyncio.wait_for(reload_finished.wait(), 5)
        assert event in capsys.readouterr().out

    if not hasattr(signal, "SIGHUP"):
        monkeypatch.setattr(main_module, "install_sighup_reload", install_for_windows)
    monkeypatch.setattr(HttpCheck, "run", run)
    # pylint: disable-next=protected-access
    monkeypatch.setattr(main_module._RunningChecks, "reload", reload_with_notification)
    replace_config("old-target", 2)
    running = asyncio.create_task(main(stop_event=shutdown))
    try:
        assert await asyncio.wait_for(observed.get(), 5) == ("old-target", 2, "site-a")
        replace_config("new-target", 4)
        await request_reload('"config.reloaded"')
        assert await asyncio.wait_for(observed.get(), 5) == ("new-target", 4, "site-a")

        replace_config("invalid-target", 0)
        await request_reload('"config.reload_rejected"')
        assert await asyncio.wait_for(observed.get(), 5) == ("new-target", 4, "site-a")

        replace_config("restart-target", 3, site="different-site")
        await request_reload('"config.reload_requires_restart"')
        assert await asyncio.wait_for(observed.get(), 5) == ("new-target", 4, "site-a")
    finally:
        shutdown.set()
        await asyncio.wait_for(running, 5)


def test_reloadable_check_gauges_only_observe_current_checks():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    metrics = CheckMetrics(provider.get_meter("test-collector"))

    def collect():
        data = reader.get_metrics_data()
        if data is None:
            return {}
        return {
            point.attributes["target_id"]: point.value
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            for point in metric.data.data_points
        }

    try:
        initial = metrics.stage()
        initial.create_gauge("reading").set(1, {"target_id": "old"})
        metrics.activate(initial)
        assert collect() == {"old": 1}

        replacement = metrics.stage()
        new_gauge = replacement.create_gauge("reading")
        new_gauge.set(2, {"target_id": "new-a"})
        new_gauge.set(3, {"target_id": "new-b"})
        assert collect() == {"old": 1}
        metrics.activate(replacement)
        assert collect() == {"new-a": 2, "new-b": 3}
        metrics.activate(metrics.stage())
        assert not collect()
    finally:
        provider.shutdown()


class TestBuildChecks:
    """S2-02: registration wiring — one check instance per configured target
    per probe family, plus the heartbeat. Each check's own `is_enabled()`
    gates whether it actually runs; construction itself is unconditional.
    """

    def test_no_targets_configured_returns_heartbeat_and_default_host_checks(self, settings):
        checks = main_module._build_checks(  # pylint: disable=protected-access
            settings, meter=None, log=main_module.structlog.get_logger(), semaphore=None
        )
        assert [type(c) for c in checks] == [
            main_module._HeartbeatCheck,  # pylint: disable=protected-access
            HostCpuCheck,
            HostMemoryCheck,
            HostLoadCheck,
            HostDiskCheck,
        ]

    def test_host_disabled_returns_only_heartbeat(self):
        settings = load_settings(collector_id="c", host={"enabled": False})
        checks = main_module._build_checks(  # pylint: disable=protected-access
            settings, meter=None, log=main_module.structlog.get_logger(), semaphore=None
        )
        assert len(checks) == 1
        assert isinstance(checks[0], main_module._HeartbeatCheck)  # pylint: disable=protected-access

    def test_one_instance_per_target_per_family(self):
        settings = load_settings(
            collector_id="c",
            icmp={"targets": [{"target_id": "icmp-1", "host": "10.0.0.1"}]},
            tcp={"targets": [{"target_id": "tcp-1", "host": "10.0.0.1", "port": 443}]},
            http={"targets": [{"target_id": "http-1", "url": "https://10.0.0.1/"}]},
            dns={"targets": [{"target_id": "dns-1", "hostname": "example.com"}]},
            latency={
                "enabled": True,
                "targets": [{"target_id": "lat-1", "host": "10.0.0.1"}],
            },
            host={"enabled": False},
        )
        checks = main_module._build_checks(  # pylint: disable=protected-access
            settings, meter=None, log=main_module.structlog.get_logger(), semaphore=None
        )

        by_type = {type(c) for c in checks}
        assert by_type == {
            main_module._HeartbeatCheck,  # pylint: disable=protected-access
            IcmpCheck,
            TcpCheck,
            HttpCheck,
            DnsCheck,
            LatencyCheck,
        }
        assert len(checks) == 6

    def test_dns_constructs_one_check_per_configured_record_type(self):
        settings = load_settings(
            collector_id="c",
            dns={
                "targets": [{"target_id": "dns-1", "hostname": "example.com"}],
                "record_types": ["A", "AAAA"],
            },
        )
        checks = main_module._build_checks(  # pylint: disable=protected-access
            settings, meter=None, log=main_module.structlog.get_logger(), semaphore=None
        )

        dns_checks = [c for c in checks if isinstance(c, DnsCheck)]
        assert len(dns_checks) == 2
        assert {c.record_type for c in dns_checks} == {"A", "AAAA"}

    def test_multiple_targets_in_one_family_each_get_an_instance(self):
        settings = load_settings(
            collector_id="c",
            icmp={
                "targets": [
                    {"target_id": "icmp-1", "host": "10.0.0.1"},
                    {"target_id": "icmp-2", "host": "10.0.0.2"},
                ]
            },
        )
        checks = main_module._build_checks(  # pylint: disable=protected-access
            settings, meter=None, log=main_module.structlog.get_logger(), semaphore=None
        )

        icmp_checks = [c for c in checks if isinstance(c, IcmpCheck)]
        assert len(icmp_checks) == 2
        assert {c.target.target_id for c in icmp_checks} == {"icmp-1", "icmp-2"}

    @pytest.mark.parametrize(
        ("family", "target"),
        [
            ("icmp", {"target_id": "icmp-1", "host": "10.0.0.1"}),
            ("tcp", {"target_id": "tcp-1", "host": "10.0.0.1", "port": 443}),
            ("http", {"target_id": "http-1", "url": "https://10.0.0.1/"}),
            ("dns", {"target_id": "dns-1", "hostname": "example.com"}),
            ("latency", {"target_id": "lat-1", "host": "10.0.0.1"}),
        ],
    )
    def test_disabled_family_does_not_construct_checks(self, family, target):
        settings = load_settings(
            collector_id="c",
            host={"enabled": False},
            **{family: {"enabled": False, "targets": [target]}},
        )
        checks = main_module._build_checks(  # pylint: disable=protected-access
            settings, meter=None, log=main_module.structlog.get_logger(), semaphore=None
        )

        assert len(checks) == 1
        assert isinstance(checks[0], main_module._HeartbeatCheck)  # pylint: disable=protected-access

    def test_latency_disabled_by_default_does_not_construct_checks(self):
        settings = load_settings(
            collector_id="c",
            latency={"targets": [{"target_id": "lat-1", "host": "10.0.0.1"}]},
        )
        checks = main_module._build_checks(  # pylint: disable=protected-access
            settings, meter=None, log=main_module.structlog.get_logger(), semaphore=None
        )

        assert not any(isinstance(check, LatencyCheck) for check in checks)


class TestBuildHostChecks:
    """Issue #31: host-check registration. A disabled sub-family or an empty
    list constructs nothing; every configured entry gets exactly one check."""

    @staticmethod
    def _build(**host):
        settings = load_settings(collector_id="c", host=host)
        return main_module._build_host_checks(  # pylint: disable=protected-access
            settings, meter=None, semaphore=None
        )

    def test_every_sub_family_constructs_one_check_per_entry(self):
        checks = self._build(
            disks=[{"target_id": "root", "path": "/"}, {"target_id": "data", "path": "/srv"}],
            interfaces=["eth0", "wlan0"],
            processes=[{"target_id": "sshd", "process_name": "sshd"}],
            services=[{"target_id": "collector", "service_name": "sentinel-collector"}],
        )
        counts: dict[type, int] = {}
        for check in checks:
            counts[type(check)] = counts.get(type(check), 0) + 1
        assert counts == {
            HostCpuCheck: 1,
            HostMemoryCheck: 1,
            HostLoadCheck: 1,
            HostDiskCheck: 2,
            HostNetworkCheck: 2,
            HostProcessCheck: 1,
            HostServiceCheck: 1,
        }
        disks = [c for c in checks if isinstance(c, HostDiskCheck)]
        assert {(c.target_id, c.path) for c in disks} == {("root", "/"), ("data", "/srv")}

    def test_disabled_scalar_families_are_not_constructed(self):
        checks = self._build(cpu=False, memory=False, load=False, disks=[])
        assert not checks

    def test_family_switch_off_constructs_nothing(self):
        checks = self._build(
            enabled=False,
            interfaces=["eth0"],
            processes=[{"target_id": "sshd", "process_name": "sshd"}],
        )
        assert not checks

    def test_service_timeout_is_passed_through(self):
        checks = self._build(
            services=[{"target_id": "collector", "service_name": "sentinel-collector"}],
            service_timeout_s=2.5,
        )
        service = next(c for c in checks if isinstance(c, HostServiceCheck))
        assert service._timeout_s == 2.5  # pylint: disable=protected-access

    def test_instruments_are_created_once_at_construction(self):
        meter = _FakeMeter()
        settings = load_settings(collector_id="c", host={"interfaces": ["eth0"]})
        main_module._build_host_checks(  # pylint: disable=protected-access
            settings, meter=meter, semaphore=None
        )
        assert set(meter.observables) == {
            "sentinel_collector_host_cpu_utilization_ratio",
            "sentinel_collector_host_memory_used_ratio",
            "sentinel_collector_host_load1",
            "sentinel_collector_host_load5",
            "sentinel_collector_host_load15",
            "sentinel_collector_host_disk_used_ratio",
            "sentinel_collector_host_network_receive_bytes_per_second",
            "sentinel_collector_host_network_transmit_bytes_per_second",
        }

    def test_disabled_family_creates_no_instruments(self):
        meter = _FakeMeter()
        settings = load_settings(collector_id="c", host={"enabled": False})
        main_module._build_host_checks(  # pylint: disable=protected-access
            settings, meter=meter, semaphore=None
        )
        assert not meter.observables
        assert not meter.gauges


async def test_main_spools_under_data_dir_and_degrades_when_unavailable(
    monkeypatch, enrolled_pki_dir, tmp_path, capsys
):
    """#32: the spool lives under DATA_DIR; when it cannot be opened the
    collector logs it and runs live-only instead of failing."""
    monkeypatch.setenv("COLLECTOR_ID", "node-1")
    monkeypatch.setenv("BACKEND__PKI_DIR", str(enrolled_pki_dir))
    monkeypatch.setenv("BACKEND__URL", "https://localhost:4317")
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setenv("SPOOL__PATH", str(blocker / "spool.sqlite3"))
    monkeypatch.setattr(main_module, "HEARTBEAT_INTERVAL_S", 0.01)

    seen_spool = []
    fake_provider = _FakeMeterProvider()

    def _build(settings, *, spool=None, hot=None):  # pylint: disable=unused-argument
        seen_spool.append(spool)
        return fake_provider

    monkeypatch.setattr(main_module, "build_meter_provider", _build)
    monkeypatch.setattr(main_module, "get_meter", lambda provider: provider.meter)
    monkeypatch.setattr(main_module, "shutdown_meter_provider", lambda provider: None)

    stop_event = asyncio.Event()
    asyncio.get_running_loop().call_later(0.03, stop_event.set)
    await main(stop_event=stop_event)

    out = capsys.readouterr().out
    assert seen_spool == [None]
    assert "spool.unavailable" in out
    assert "collector.shutdown" in out
    assert not [name for name in fake_provider.meter.observables if "_spool_" in name]
    assert "sentinel_collector_health_score" in fake_provider.meter.observables


async def test_main_with_spool_disabled_builds_no_spool(monkeypatch, enrolled_pki_dir, capsys):
    monkeypatch.setenv("COLLECTOR_ID", "node-1")
    monkeypatch.setenv("BACKEND__PKI_DIR", str(enrolled_pki_dir))
    monkeypatch.setenv("BACKEND__URL", "https://localhost:4317")
    monkeypatch.setenv("SPOOL__ENABLED", "false")
    monkeypatch.setattr(main_module, "HEARTBEAT_INTERVAL_S", 0.01)

    seen_spool = []
    fake_provider = _FakeMeterProvider()

    def _build(settings, *, spool=None, hot=None):  # pylint: disable=unused-argument
        seen_spool.append(spool)
        return fake_provider

    monkeypatch.setattr(main_module, "build_meter_provider", _build)
    monkeypatch.setattr(main_module, "get_meter", lambda provider: provider.meter)
    monkeypatch.setattr(main_module, "shutdown_meter_provider", lambda provider: None)

    stop_event = asyncio.Event()
    asyncio.get_running_loop().call_later(0.03, stop_event.set)
    await main(stop_event=stop_event)

    assert seen_spool == [None]
    assert "spool.disabled" in capsys.readouterr().out


async def test_heartbeat_reports_to_the_health_monitor(settings):
    beats: list[bool] = []
    check = main_module._HeartbeatCheck(  # pylint: disable=protected-access
        settings, None, main_module.structlog.get_logger(), on_beat=lambda: beats.append(True)
    )
    await check.run()
    assert beats == [True]


async def test_renewed_certificate_requests_a_restart(monkeypatch, enrolled_pki_dir, capsys):
    """#34: new credentials need a fresh process, so main() returns the
    restart exit code once renewal succeeds."""
    monkeypatch.setenv("COLLECTOR_ID", "node-1")
    monkeypatch.setenv("BACKEND__PKI_DIR", str(enrolled_pki_dir))
    monkeypatch.setenv("BACKEND__URL", "https://localhost:4317")
    monkeypatch.setattr(main_module, "HEARTBEAT_INTERVAL_S", 0.01)
    fake_provider = _FakeMeterProvider()
    monkeypatch.setattr(
        main_module, "build_meter_provider", lambda settings, **kwargs: fake_provider
    )
    monkeypatch.setattr(main_module, "get_meter", lambda provider: provider.meter)
    monkeypatch.setattr(main_module, "shutdown_meter_provider", lambda provider: None)

    async def renews_at_once(settings, *, stop_event, on_renewed):  # pylint: disable=unused-argument
        await asyncio.sleep(0.02)
        on_renewed()

    monkeypatch.setattr(main_module, "renewal_loop", renews_at_once)

    code = await asyncio.wait_for(main(), 5)

    assert code == main_module.RESTART_EXIT_CODE == 75
    out = capsys.readouterr().out
    assert "collector.restart_for_renewed_certificate" in out
    assert "collector.shutdown" in out


async def test_main_finishes_an_interrupted_certificate_swap(monkeypatch, enrolled_pki_dir):
    (enrolled_pki_dir / (CERT_FILENAME + ".new")).write_text("not a certificate")
    monkeypatch.setenv("COLLECTOR_ID", "node-1")
    monkeypatch.setenv("BACKEND__PKI_DIR", str(enrolled_pki_dir))
    fake_provider = _FakeMeterProvider()
    monkeypatch.setattr(
        main_module, "build_meter_provider", lambda settings, **kwargs: fake_provider
    )
    monkeypatch.setattr(main_module, "get_meter", lambda provider: provider.meter)
    monkeypatch.setattr(main_module, "shutdown_meter_provider", lambda provider: None)
    stop_event = asyncio.Event()
    asyncio.get_running_loop().call_later(0.03, stop_event.set)

    assert await main(stop_event=stop_event) is None
    assert not list(enrolled_pki_dir.glob("*.new"))


async def test_main_opens_the_hot_buffer_under_data_dir(monkeypatch, enrolled_pki_dir, tmp_path):
    """#35: the recent-sample buffer lives at <data_dir>/hot.lmdb."""
    monkeypatch.setenv("COLLECTOR_ID", "node-1")
    monkeypatch.setenv("BACKEND__PKI_DIR", str(enrolled_pki_dir))
    seen = []
    fake_provider = _FakeMeterProvider()

    def _build(settings, *, spool=None, hot=None):  # pylint: disable=unused-argument
        seen.append(hot)
        return fake_provider

    monkeypatch.setattr(main_module, "build_meter_provider", _build)
    monkeypatch.setattr(main_module, "get_meter", lambda provider: provider.meter)
    monkeypatch.setattr(main_module, "shutdown_meter_provider", lambda provider: None)
    stop_event = asyncio.Event()
    asyncio.get_running_loop().call_later(0.03, stop_event.set)
    await main(stop_event=stop_event)

    assert len(seen) == 1
    hot = seen[0]
    assert hot is not None and hot.path == str(tmp_path / "data" / "hot.lmdb")
    assert "sentinel_collector_hot_buffer_records" in fake_provider.meter.observables


async def test_main_without_the_hot_buffer(monkeypatch, enrolled_pki_dir):
    monkeypatch.setenv("COLLECTOR_ID", "node-1")
    monkeypatch.setenv("BACKEND__PKI_DIR", str(enrolled_pki_dir))
    monkeypatch.setenv("HOT__ENABLED", "false")
    seen = []
    fake_provider = _FakeMeterProvider()

    def _build(settings, *, spool=None, hot=None):  # pylint: disable=unused-argument
        seen.append(hot)
        return fake_provider

    monkeypatch.setattr(main_module, "build_meter_provider", _build)
    monkeypatch.setattr(main_module, "get_meter", lambda provider: provider.meter)
    monkeypatch.setattr(main_module, "shutdown_meter_provider", lambda provider: None)
    stop_event = asyncio.Event()
    asyncio.get_running_loop().call_later(0.03, stop_event.set)
    await main(stop_event=stop_event)
    assert seen == [None]


def test_wifi_check_is_built_only_when_enabled():
    """#37: Wi-Fi is opt-in."""
    log = main_module.structlog.get_logger()
    off = load_settings(collector_id="node-1")
    on = load_settings(collector_id="node-1", wifi={"enabled": True, "interface": "wlan1"})
    assert not [c for c in main_module._build_checks(off, None, log, semaphore=None)  # pylint: disable=protected-access
                if isinstance(c, WifiCheck)]
    [wifi] = [c for c in main_module._build_checks(on, None, log, semaphore=None)  # pylint: disable=protected-access
              if isinstance(c, WifiCheck)]
    assert wifi.interface == "wlan1"


def test_mtr_checks_are_built_per_target():
    """#38: one MtrCheck per configured target."""
    settings = load_settings(
        collector_id="node-1",
        mtr={"targets": [{"target_id": "isp", "host": "192.0.2.1"},
                         {"target_id": "dns", "host": "192.0.2.53"}]},
    )
    log = main_module.structlog.get_logger()
    built = [c for c in main_module._build_checks(settings, None, log, semaphore=None)  # pylint: disable=protected-access
             if isinstance(c, MtrCheck)]
    assert [c.target.target_id for c in built] == ["isp", "dns"]
