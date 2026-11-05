"""Issue #31: host-check metric emission against the Phase 3 contract in
docs/contracts/METRICS.md.

Every family must export only real, current measurements. First-sample
baselines emit nothing. A counter reset, a degraded read, or a reading older
than two check intervals ends the series instead of repeating the previous
value. Labels are limited to the operator-assigned `target_id` or the bounded
`interface`.

These tests assert on exported points (a real SDK pipeline read by
`InMemoryMetricReader`), because the failure they guard against, a
synchronous gauge re-exporting its last value forever, only shows up there.
"""
from __future__ import annotations

import sys

import pytest
from collector.checks import host_service
from collector.checks.host_cpu import HostCpuCheck
from collector.checks.host_disk import HostDiskCheck
from collector.checks.host_load import HostLoadCheck
from collector.checks.host_memory import HostMemoryCheck
from collector.checks.host_network import HostNetworkCheck
from collector.checks.host_process import HostProcessCheck, ProcessScan
from collector.checks.host_service import HostServiceCheck

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="reads Linux /proc semantics")

CPU = "sentinel_collector_host_cpu_utilization_ratio"
MEMORY = "sentinel_collector_host_memory_used_ratio"
DISK = "sentinel_collector_host_disk_used_ratio"
RX = "sentinel_collector_host_network_receive_bytes_per_second"
TX = "sentinel_collector_host_network_transmit_bytes_per_second"
PROCESS = "sentinel_collector_host_process_running"
SERVICE = "sentinel_collector_host_service_active"
LOADS = tuple(f"sentinel_collector_host_load{window}" for window in (1, 5, 15))


def _stat(user: int, idle: int) -> str:
    return f"cpu  {user} 0 0 {idle} 0 0 0 0 0 0\n"


@linux_only
class TestCpuEmission:
    async def test_baseline_then_interval(self, settings, tmp_path, exported):
        path = tmp_path / "stat"
        path.write_text(_stat(100, 900))
        check = HostCpuCheck(settings, exported.meter, proc_stat_path=str(path))

        await check.run()
        assert not exported.points(CPU), "first-sample baseline must emit nothing"

        path.write_text(_stat(150, 950))  # 50 busy of 100 total jiffies
        await check.run()
        assert exported.points(CPU) == [(pytest.approx(0.5), {})]
        assert exported.units[CPU] == "1"
        # A current reading is reported on every collection, once.
        assert exported.points(CPU) == [(pytest.approx(0.5), {})]

    async def test_counter_reset_ends_the_series(self, settings, tmp_path, exported):
        path = tmp_path / "stat"
        path.write_text(_stat(100, 100))
        check = HostCpuCheck(settings, exported.meter, proc_stat_path=str(path))
        await check.run()
        path.write_text(_stat(500, 500))
        await check.run()
        assert exported.points(CPU)

        path.write_text(_stat(10, 10))  # counters went backwards
        await check.run()
        assert not exported.points(CPU)

    async def test_failed_read_ends_the_series(self, settings, tmp_path, exported):
        path = tmp_path / "stat"
        path.write_text(_stat(100, 900))
        check = HostCpuCheck(settings, exported.meter, proc_stat_path=str(path))
        await check.run()
        path.write_text(_stat(150, 950))
        await check.run()
        assert exported.points(CPU)

        path.unlink()
        result = await check.run()
        assert result.ok is False
        assert not exported.points(CPU)

    async def test_stale_reading_is_not_repeated(self, settings, tmp_path, exported, clock):
        path = tmp_path / "stat"
        path.write_text(_stat(100, 900))
        check = HostCpuCheck(settings, exported.meter, proc_stat_path=str(path), monotonic=clock)
        await check.run()
        path.write_text(_stat(150, 950))
        await check.run()

        clock.now += 2 * check.interval_s  # still within two intervals
        assert exported.points(CPU)
        clock.now += 0.001  # the check has stopped producing readings
        assert not exported.points(CPU)


@linux_only
class TestMemoryEmission:
    async def test_used_ratio(self, settings, tmp_path, exported):
        path = tmp_path / "meminfo"
        path.write_text("MemTotal: 1000 kB\nMemAvailable: 250 kB\n")
        await HostMemoryCheck(settings, exported.meter, meminfo_path=str(path)).run()
        assert exported.points(MEMORY) == [(pytest.approx(0.75), {})]

    async def test_failed_read_emits_nothing(self, settings, tmp_path, exported):
        check = HostMemoryCheck(settings, exported.meter, meminfo_path=str(tmp_path / "missing"))
        result = await check.run()
        assert result.ok is False
        assert not exported.points(MEMORY)

    async def test_failed_read_ends_the_series(self, settings, tmp_path, exported):
        path = tmp_path / "meminfo"
        path.write_text("MemTotal: 1000 kB\nMemAvailable: 250 kB\n")
        check = HostMemoryCheck(settings, exported.meter, meminfo_path=str(path))
        await check.run()
        assert exported.points(MEMORY)

        path.write_text("MemTotal: 1000 kB\nMemAvailable: 2000 kB\n")  # impossible
        result = await check.run()
        assert result.ok is False
        assert not exported.points(MEMORY)

    async def test_stale_reading_is_not_repeated(self, settings, tmp_path, exported, clock):
        path = tmp_path / "meminfo"
        path.write_text("MemTotal: 1000 kB\nMemAvailable: 250 kB\n")
        check = HostMemoryCheck(settings, exported.meter, meminfo_path=str(path), monotonic=clock)
        await check.run()
        clock.now += 2 * check.interval_s + 1
        assert not exported.points(MEMORY)


class TestLoadEmission:
    async def test_three_windows(self, settings, monkeypatch, exported):
        monkeypatch.setattr("os.getloadavg", lambda: (0.5, 1.5, 2.5), raising=False)
        await HostLoadCheck(settings, exported.meter).run()
        points = exported.collect()
        assert [points[name] for name in LOADS] == [[(0.5, {})], [(1.5, {})], [(2.5, {})]]

    async def test_implausible_reading_ends_every_window(self, settings, monkeypatch, exported):
        readings = iter([(0.5, 1.5, 2.5), (float("nan"), 1.0, 1.0)])
        monkeypatch.setattr("os.getloadavg", lambda: next(readings), raising=False)
        check = HostLoadCheck(settings, exported.meter)
        await check.run()
        assert set(LOADS) <= set(exported.collect())

        result = await check.run()
        assert result.ok is False
        assert not set(LOADS) & set(exported.collect())

    async def test_stale_reading_is_not_repeated(self, settings, monkeypatch, exported, clock):
        monkeypatch.setattr("os.getloadavg", lambda: (0.5, 1.5, 2.5), raising=False)
        check = HostLoadCheck(settings, exported.meter, monotonic=clock)
        await check.run()
        clock.now += 2 * check.interval_s + 1
        assert not set(LOADS) & set(exported.collect())


class TestDiskEmission:
    async def test_labelled_by_target_id_never_by_path(self, settings, tmp_path, exported):
        check = HostDiskCheck(settings, exported.meter, path=str(tmp_path), target_id="scratch")
        result = await check.run()
        assert result.ok is True
        points = exported.points(DISK)
        assert len(points) == 1
        value, attributes = points[0]
        assert 0.0 <= value <= 1.0
        assert attributes == {"target_id": "scratch"}
        assert str(tmp_path) not in repr(result.labels)
        assert str(tmp_path) not in repr(points)

    def test_invalid_target_id_rejected(self, settings):
        with pytest.raises(ValueError, match="target_id"):
            HostDiskCheck(settings, meter=None, path="/", target_id="Not_A_Label")

    async def test_failed_read_emits_nothing(self, settings, tmp_path, exported):
        check = HostDiskCheck(
            settings, exported.meter, path=str(tmp_path / "gone"), target_id="gone"
        )
        result = await check.run()
        assert result.ok is False
        assert not exported.points(DISK)

    async def test_failed_read_ends_only_that_series(self, settings, tmp_path, exported):
        kept = tmp_path / "kept"
        lost = tmp_path / "lost"
        kept.mkdir()
        lost.mkdir()
        keep = HostDiskCheck(settings, exported.meter, path=str(kept), target_id="kept")
        lose = HostDiskCheck(settings, exported.meter, path=str(lost), target_id="lost")
        await keep.run()
        await lose.run()
        assert sorted(a["target_id"] for _, a in exported.points(DISK)) == ["kept", "lost"]

        lost.rmdir()
        assert (await lose.run()).ok is False
        assert [a for _, a in exported.points(DISK)] == [{"target_id": "kept"}]

    async def test_stale_reading_is_not_repeated(self, settings, tmp_path, exported, clock):
        check = HostDiskCheck(
            settings, exported.meter, path=str(tmp_path), target_id="scratch", monotonic=clock
        )
        await check.run()
        clock.now += 2 * check.interval_s + 1
        assert not exported.points(DISK)


def _net_dev(rx: int, tx: int, interface: str = "eth0") -> str:
    return (
        "Inter-|   Receive                            |  Transmit\n"
        " face |bytes    packets errs drop fifo frame compressed multicast|bytes\n"
        f"  {interface}: {rx} 0 0 0 0 0 0 0 {tx} 0 0 0 0 0 0 0\n"
    )


@linux_only
class TestNetworkEmission:
    async def test_baseline_then_rate_with_interface_label(
        self, settings, tmp_path, exported, clock
    ):
        path = tmp_path / "dev"
        path.write_text(_net_dev(1000, 2000))
        check = HostNetworkCheck(
            settings, exported.meter, interface="eth0", net_dev_path=str(path), monotonic=clock
        )

        await check.run()
        points = exported.collect()
        assert RX not in points and TX not in points

        path.write_text(_net_dev(3000, 2400))
        clock.now += 2.0
        await check.run()
        points = exported.collect()
        assert points[RX] == [(pytest.approx(1000.0), {"interface": "eth0"})]
        assert points[TX] == [(pytest.approx(200.0), {"interface": "eth0"})]
        assert exported.units[RX] == "By/s"

    async def test_counter_reset_ends_the_series(self, settings, tmp_path, exported, clock):
        path = tmp_path / "dev"
        path.write_text(_net_dev(1000, 1000))
        check = HostNetworkCheck(
            settings, exported.meter, interface="eth0", net_dev_path=str(path), monotonic=clock
        )
        await check.run()
        path.write_text(_net_dev(5000, 5000))
        clock.now += 1.0
        await check.run()
        assert RX in exported.collect()

        path.write_text(_net_dev(10, 10))
        clock.now += 1.0
        await check.run()
        points = exported.collect()
        assert RX not in points and TX not in points

    async def test_failed_read_ends_the_series(self, settings, tmp_path, exported, clock):
        path = tmp_path / "dev"
        path.write_text(_net_dev(1000, 1000))
        check = HostNetworkCheck(
            settings, exported.meter, interface="eth0", net_dev_path=str(path), monotonic=clock
        )
        await check.run()
        path.write_text(_net_dev(5000, 5000))
        clock.now += 1.0
        await check.run()

        path.write_text(_net_dev(9000, 9000, interface="eth1"))  # eth0 disappeared
        clock.now += 1.0
        assert (await check.run()).ok is False
        points = exported.collect()
        assert RX not in points and TX not in points

    async def test_stale_reading_is_not_repeated(self, settings, tmp_path, exported, clock):
        path = tmp_path / "dev"
        path.write_text(_net_dev(1000, 1000))
        check = HostNetworkCheck(
            settings, exported.meter, interface="eth0", net_dev_path=str(path), monotonic=clock
        )
        await check.run()
        path.write_text(_net_dev(5000, 5000))
        clock.now += 1.0
        await check.run()
        clock.now += 2 * check.interval_s + 1
        points = exported.collect()
        assert RX not in points and TX not in points

    async def test_every_interface_is_exported(self, settings, tmp_path, exported, clock):
        path = tmp_path / "dev"
        path.write_text(_net_dev(0, 0) + _net_dev(0, 0, interface="wlan0").split("\n", 2)[2])
        checks = [
            HostNetworkCheck(
                settings, exported.meter, interface=name, net_dev_path=str(path), monotonic=clock
            )
            for name in ("eth0", "wlan0")
        ]
        for check in checks:
            await check.run()
        path.write_text(
            _net_dev(100, 100) + _net_dev(200, 200, interface="wlan0").split("\n", 2)[2]
        )
        clock.now += 1.0
        for check in checks:
            await check.run()
        assert sorted((v, a["interface"]) for v, a in exported.points(RX)) == [
            (100.0, "eth0"),
            (200.0, "wlan0"),
        ]


@linux_only
class TestProcessEmission:
    @staticmethod
    def _proc(tmp_path, comm: str):
        root = tmp_path / "proc"
        (root / "42").mkdir(parents=True)
        (root / "42" / "comm").write_text(comm + "\n")
        return str(root)

    async def test_running_and_absent(self, settings, tmp_path, exported):
        root = self._proc(tmp_path, "sshd")
        ssh = HostProcessCheck(settings, exported.meter, "ssh", "sshd", proc_root=root)
        web = HostProcessCheck(settings, exported.meter, "web", "nginx", proc_root=root)
        await ssh.run()
        await web.run()
        assert sorted(exported.points(PROCESS), key=lambda p: p[1]["target_id"]) == [
            (1.0, {"target_id": "ssh"}),
            (0.0, {"target_id": "web"}),
        ]

    async def test_unproven_absence_emits_nothing(self, settings, tmp_path, monkeypatch, exported):
        monkeypatch.setattr(
            "collector.checks.host_process._scan_for_process",
            lambda proc_root, process_name: ProcessScan(found=False, unreadable=3),
        )
        check = HostProcessCheck(settings, exported.meter, "web", "nginx", proc_root=str(tmp_path))
        result = await check.run()
        assert result.ok is False
        assert not exported.points(PROCESS)

    async def test_unproven_absence_ends_the_series(
        self, settings, tmp_path, monkeypatch, exported
    ):
        scans = iter(
            [ProcessScan(found=True, unreadable=0), ProcessScan(found=False, unreadable=3)]
        )
        monkeypatch.setattr(
            "collector.checks.host_process._scan_for_process",
            lambda proc_root, process_name: next(scans),
        )
        check = HostProcessCheck(settings, exported.meter, "web", "nginx", proc_root=str(tmp_path))
        await check.run()
        assert exported.points(PROCESS) == [(1.0, {"target_id": "web"})]

        assert (await check.run()).ok is False
        assert not exported.points(PROCESS)

    async def test_stale_reading_is_not_repeated(self, settings, tmp_path, exported, clock):
        root = self._proc(tmp_path, "sshd")
        check = HostProcessCheck(
            settings, exported.meter, "ssh", "sshd", proc_root=root, monotonic=clock
        )
        await check.run()
        clock.now += 2 * check.interval_s + 1
        assert not exported.points(PROCESS)


@linux_only
class TestServiceEmission:
    @staticmethod
    def _states(monkeypatch, *outcomes):
        pending = list(outcomes)

        async def fake_query(service_name, *, timeout_s):  # pylint: disable=unused-argument
            outcome = pending.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        monkeypatch.setattr(host_service, "_query_service_state", fake_query)

    @pytest.mark.parametrize(("state", "expected"), [("active", 1.0), ("failed", 0.0)])
    async def test_reported_state(self, settings, monkeypatch, exported, state, expected):
        self._states(monkeypatch, state)
        await HostServiceCheck(settings, exported.meter, "collector", "sentinel-collector").run()
        assert exported.points(SERVICE) == [(expected, {"target_id": "collector"})]

    async def test_undetermined_state_emits_nothing(self, settings, monkeypatch, exported):
        self._states(monkeypatch, RuntimeError("systemctl not found"))
        check = HostServiceCheck(settings, exported.meter, "collector", "sentinel-collector")
        result = await check.run()
        assert result.ok is False
        assert not exported.points(SERVICE)

    async def test_undetermined_state_ends_the_series(self, settings, monkeypatch, exported):
        self._states(monkeypatch, "active", RuntimeError("manager unavailable"))
        check = HostServiceCheck(settings, exported.meter, "collector", "sentinel-collector")
        await check.run()
        assert exported.points(SERVICE) == [(1.0, {"target_id": "collector"})]

        assert (await check.run()).ok is False
        assert not exported.points(SERVICE)

    async def test_stale_reading_is_not_repeated(self, settings, monkeypatch, exported, clock):
        self._states(monkeypatch, "active")
        check = HostServiceCheck(
            settings, exported.meter, "collector", "sentinel-collector", monotonic=clock
        )
        await check.run()
        clock.now += 2 * check.interval_s + 1
        assert not exported.points(SERVICE)
