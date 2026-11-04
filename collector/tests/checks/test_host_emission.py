"""Issue #31: host-check metric emission against the Phase 3 contract in
docs/contracts/METRICS.md.

Every family must emit only real measurements: first-sample baselines,
counter resets and degraded reads emit nothing, and labels are limited to the
operator-assigned `target_id` or the bounded `interface`.
"""
from __future__ import annotations

import sys
import types

import pytest
from collector.checks import host_service
from collector.checks.host_cpu import HostCpuCheck
from collector.checks.host_disk import HostDiskCheck
from collector.checks.host_load import HostLoadCheck
from collector.checks.host_memory import HostMemoryCheck
from collector.checks.host_network import HostNetworkCheck
from collector.checks.host_process import HostProcessCheck
from collector.checks.host_service import HostServiceCheck

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="reads Linux /proc semantics")


class _RecordingGauge:
    def __init__(self, unit: str | None):
        self.unit = unit
        self.samples: list[tuple[float, dict[str, str]]] = []

    def set(self, amount, attributes=None):
        self.samples.append((amount, dict(attributes or {})))


class _RecordingMeter:
    def __init__(self):
        self.gauges: dict[str, _RecordingGauge] = {}
        self.create_calls = 0

    def create_gauge(self, name, description=None, unit=None):  # pylint: disable=unused-argument
        self.create_calls += 1
        return self.gauges.setdefault(name, _RecordingGauge(unit))


def _samples(meter: _RecordingMeter, name: str):
    return meter.gauges[name].samples


def _stat(user: int, idle: int) -> str:
    return f"cpu  {user} 0 0 {idle} 0 0 0 0 0 0\n"


@linux_only
class TestCpuEmission:
    async def test_baseline_then_interval(self, settings, tmp_path):
        meter = _RecordingMeter()
        path = tmp_path / "stat"
        path.write_text(_stat(100, 900))
        check = HostCpuCheck(settings, meter, proc_stat_path=str(path))
        name = "sentinel_collector_host_cpu_utilization_ratio"

        await check.run()
        assert not _samples(meter, name), "first-sample baseline must emit nothing"

        path.write_text(_stat(150, 950))  # 50 busy of 100 total jiffies
        await check.run()
        assert _samples(meter, name) == [(pytest.approx(0.5), {})]
        assert meter.gauges[name].unit == "1"

    async def test_counter_reset_emits_nothing(self, settings, tmp_path):
        meter = _RecordingMeter()
        path = tmp_path / "stat"
        path.write_text(_stat(500, 500))
        check = HostCpuCheck(settings, meter, proc_stat_path=str(path))
        await check.run()
        path.write_text(_stat(10, 10))  # counters went backwards
        await check.run()
        assert not _samples(meter, "sentinel_collector_host_cpu_utilization_ratio")

    async def test_instrument_is_reused_across_cycles(self, settings, tmp_path):
        meter = _RecordingMeter()
        path = tmp_path / "stat"
        path.write_text(_stat(1, 1))
        check = HostCpuCheck(settings, meter, proc_stat_path=str(path))
        for _ in range(3):
            await check.run()
        assert meter.create_calls == 1


@linux_only
class TestMemoryEmission:
    async def test_used_ratio(self, settings, tmp_path):
        meter = _RecordingMeter()
        path = tmp_path / "meminfo"
        path.write_text("MemTotal: 1000 kB\nMemAvailable: 250 kB\n")
        check = HostMemoryCheck(settings, meter, meminfo_path=str(path))
        await check.run()
        assert _samples(meter, "sentinel_collector_host_memory_used_ratio") == [
            (pytest.approx(0.75), {})
        ]

    async def test_failed_read_emits_nothing(self, settings, tmp_path):
        meter = _RecordingMeter()
        check = HostMemoryCheck(settings, meter, meminfo_path=str(tmp_path / "missing"))
        result = await check.run()
        assert result.ok is False
        assert not _samples(meter, "sentinel_collector_host_memory_used_ratio")


class TestLoadEmission:
    async def test_three_windows(self, settings, monkeypatch):
        monkeypatch.setattr("os.getloadavg", lambda: (0.5, 1.5, 2.5), raising=False)
        meter = _RecordingMeter()
        await HostLoadCheck(settings, meter).run()
        assert _samples(meter, "sentinel_collector_host_load1") == [(0.5, {})]
        assert _samples(meter, "sentinel_collector_host_load5") == [(1.5, {})]
        assert _samples(meter, "sentinel_collector_host_load15") == [(2.5, {})]

    async def test_implausible_reading_emits_nothing(self, settings, monkeypatch):
        monkeypatch.setattr("os.getloadavg", lambda: (float("nan"), 1.0, 1.0), raising=False)
        meter = _RecordingMeter()
        result = await HostLoadCheck(settings, meter).run()
        assert result.ok is False
        assert all(not gauge.samples for gauge in meter.gauges.values())


class TestDiskEmission:
    async def test_labelled_by_target_id_never_by_path(self, settings, tmp_path):
        meter = _RecordingMeter()
        check = HostDiskCheck(settings, meter, path=str(tmp_path), target_id="scratch")
        result = await check.run()
        assert result.ok is True
        samples = _samples(meter, "sentinel_collector_host_disk_used_ratio")
        assert len(samples) == 1
        value, attributes = samples[0]
        assert 0.0 <= value <= 1.0
        assert attributes == {"target_id": "scratch"}
        assert str(tmp_path) not in repr(result.labels)

    def test_invalid_target_id_rejected(self, settings):
        with pytest.raises(ValueError, match="target_id"):
            HostDiskCheck(settings, meter=None, path="/", target_id="Not_A_Label")

    async def test_failed_read_emits_nothing(self, settings, tmp_path):
        meter = _RecordingMeter()
        check = HostDiskCheck(settings, meter, path=str(tmp_path / "gone"), target_id="gone")
        result = await check.run()
        assert result.ok is False
        assert not _samples(meter, "sentinel_collector_host_disk_used_ratio")


def _net_dev(rx: int, tx: int) -> str:
    return (
        "Inter-|   Receive                            |  Transmit\n"
        " face |bytes    packets errs drop fifo frame compressed multicast|bytes\n"
        f"  eth0: {rx} 0 0 0 0 0 0 0 {tx} 0 0 0 0 0 0 0\n"
    )


def _fake_clock(monkeypatch, ticks: list[float]) -> None:
    """Replace only host_network's clock; asyncio keeps the real one."""
    clock = iter(ticks)
    monkeypatch.setattr(
        "collector.checks.host_network.time", types.SimpleNamespace(monotonic=lambda: next(clock))
    )


@linux_only
class TestNetworkEmission:
    async def test_baseline_then_rate_with_interface_label(self, settings, tmp_path, monkeypatch):
        meter = _RecordingMeter()
        path = tmp_path / "dev"
        path.write_text(_net_dev(1000, 2000))
        _fake_clock(monkeypatch, [100.0, 102.0])
        check = HostNetworkCheck(settings, meter, interface="eth0", net_dev_path=str(path))
        rx = "sentinel_collector_host_network_receive_bytes_per_second"
        tx = "sentinel_collector_host_network_transmit_bytes_per_second"

        await check.run()
        assert not _samples(meter, rx) and not _samples(meter, tx)

        path.write_text(_net_dev(3000, 2400))
        await check.run()
        assert _samples(meter, rx) == [(pytest.approx(1000.0), {"interface": "eth0"})]
        assert _samples(meter, tx) == [(pytest.approx(200.0), {"interface": "eth0"})]
        assert meter.gauges[rx].unit == "By/s"

    async def test_counter_reset_emits_nothing(self, settings, tmp_path, monkeypatch):
        meter = _RecordingMeter()
        path = tmp_path / "dev"
        path.write_text(_net_dev(5000, 5000))
        _fake_clock(monkeypatch, [1.0, 2.0])
        check = HostNetworkCheck(settings, meter, interface="eth0", net_dev_path=str(path))
        await check.run()
        path.write_text(_net_dev(10, 10))
        await check.run()
        assert not _samples(meter, "sentinel_collector_host_network_receive_bytes_per_second")


@linux_only
class TestProcessEmission:
    @staticmethod
    def _proc(tmp_path, comm: str):
        root = tmp_path / "proc"
        (root / "42").mkdir(parents=True)
        (root / "42" / "comm").write_text(comm + "\n")
        return str(root)

    async def test_running_and_absent(self, settings, tmp_path):
        meter = _RecordingMeter()
        name = "sentinel_collector_host_process_running"
        root = self._proc(tmp_path, "sshd")
        await HostProcessCheck(settings, meter, "ssh", "sshd", proc_root=root).run()
        await HostProcessCheck(settings, meter, "web", "nginx", proc_root=root).run()
        assert _samples(meter, name) == [(1.0, {"target_id": "ssh"}), (0.0, {"target_id": "web"})]

    async def test_unproven_absence_emits_nothing(self, settings, tmp_path, monkeypatch):
        meter = _RecordingMeter()
        monkeypatch.setattr(
            "collector.checks.host_process._scan_for_process",
            lambda proc_root, process_name: host_process_scan(found=False, unreadable=3),
        )
        check = HostProcessCheck(settings, meter, "web", "nginx", proc_root=str(tmp_path))
        result = await check.run()
        assert result.ok is False
        assert not _samples(meter, "sentinel_collector_host_process_running")


def host_process_scan(*, found: bool, unreadable: int):
    from collector.checks.host_process import ProcessScan  # pylint: disable=import-outside-toplevel

    return ProcessScan(found=found, unreadable=unreadable)


@linux_only
class TestServiceEmission:
    @pytest.mark.parametrize(("state", "expected"), [("active", 1.0), ("failed", 0.0)])
    async def test_reported_state(self, settings, monkeypatch, state, expected):
        async def fake_query(service_name, *, timeout_s):  # pylint: disable=unused-argument
            return state

        monkeypatch.setattr(host_service, "_query_service_state", fake_query)
        meter = _RecordingMeter()
        await HostServiceCheck(settings, meter, "collector", "sentinel-collector").run()
        assert _samples(meter, "sentinel_collector_host_service_active") == [
            (expected, {"target_id": "collector"})
        ]

    async def test_undetermined_state_emits_nothing(self, settings, monkeypatch):
        async def fake_query(service_name, *, timeout_s):  # pylint: disable=unused-argument
            raise RuntimeError("systemctl not found")

        monkeypatch.setattr(host_service, "_query_service_state", fake_query)
        meter = _RecordingMeter()
        result = await HostServiceCheck(settings, meter, "collector", "sentinel-collector").run()
        assert result.ok is False
        assert not _samples(meter, "sentinel_collector_host_service_active")
