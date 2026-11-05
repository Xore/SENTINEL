"""Windows host-health backends (#36, ADR 0015).

Three layers:

* the readers in `collector.checks.host_windows`, against a fake `psutil`
  (runs everywhere);
* each host check with `sys.platform` forced to `win32`, proving it emits the
  same metric families and labels as on Linux;
* real `psutil` on a real Windows host (runs on the Windows CI job).
"""
from __future__ import annotations

import os
import sys
import types
from collections import namedtuple

import pytest
from collector.checks import host_windows
from collector.checks.host_cpu import HostCpuCheck
from collector.checks.host_load import HostLoadCheck
from collector.checks.host_memory import HostMemoryCheck
from collector.checks.host_network import HostNetworkCheck
from collector.checks.host_process import HostProcessCheck
from collector.checks.host_service import HostServiceCheck
from collector.validation import validate_interface

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="needs a real Windows host")

_CpuTimes = namedtuple("_CpuTimes", "user system idle interrupt dpc")
_Memory = namedtuple("_Memory", "total available percent used free")
_NetIO = namedtuple("_NetIO", "bytes_sent bytes_recv packets_sent packets_recv")


class _NoSuchProcess(Exception):
    pass


class _AccessDenied(Exception):
    pass


class _Proc:
    def __init__(self, name):
        self.info = {"name": name}


class _Service:
    def __init__(self, state):
        self._state = state

    def status(self):
        return self._state


def _fake_psutil(
    *,
    cpu=(10.0, 5.0, 85.0, 0.0, 0.0),
    memory=(8_000, 2_000),
    nics=None,
    procs=("System", "svchost.exe"),
    services=None,
):
    module = types.SimpleNamespace(
        NoSuchProcess=_NoSuchProcess,
        AccessDenied=_AccessDenied,
        cpu_times=lambda: _CpuTimes(*cpu),
        virtual_memory=lambda: _Memory(memory[0], memory[1], 0.0, 0, 0),
        net_io_counters=lambda pernic: {
            name: _NetIO(tx, rx, 0, 0) for name, (rx, tx) in (nics or {}).items()
        },
        process_iter=lambda attrs: [_Proc(n) for n in procs],
    )

    def win_service_get(name):
        state = (services or {}).get(name)
        if state is None:
            raise _NoSuchProcess(name)
        if isinstance(state, BaseException):
            raise state
        return _Service(state)

    module.win_service_get = win_service_get
    return module


@pytest.fixture(name="psutil")
def _psutil(monkeypatch):
    holder = {}

    def install(**kwargs):
        holder["module"] = _fake_psutil(**kwargs)
        monkeypatch.setattr(host_windows, "_psutil", lambda: holder["module"])
        return holder["module"]

    return install


# ------------------------------------------------------------------ readers


def test_cpu_times_are_idle_and_total(psutil):
    psutil(cpu=(10.0, 5.0, 85.0, 0.5, 0.5))
    assert host_windows.read_cpu_times() == (85.0, 101.0)


def test_memory_is_total_and_available(psutil):
    psutil(memory=(8_000, 2_000))
    assert host_windows.read_memory() == (8_000, 2_000)


def test_interface_counters_and_missing_interface(psutil):
    psutil(nics={"Ethernet": (1_000, 2_000)})
    assert host_windows.read_interface_counters("Ethernet") == (1_000, 2_000)
    with pytest.raises(KeyError):
        host_windows.read_interface_counters("Wi-Fi")


@pytest.mark.parametrize(
    ("image", "configured", "expected"),
    [
        ("sentinel.exe", "sentinel", True),
        ("SENTINEL.EXE", "sentinel", True),
        ("sentinel", "sentinel", True),
        ("sentinel-helper.exe", "sentinel", False),
        # The 15-character truncation Linux applies to /proc/<pid>/comm.
        ("analyselaptop-collector.exe", "analyselaptop-c", True),
        ("analyselaptop-collector.exe", "analyselaptop-collector", False),
        ("python.exe.exe", "python.exe", True),
    ],
)
def test_image_matching_mirrors_comm_truncation(image, configured, expected):
    assert host_windows.image_matches(image, configured) is expected


def test_process_scan_counts_unreadable_names(psutil):
    psutil(procs=(None, "svchost.exe", None))
    assert host_windows.scan_for_process("sentinel") == (False, 2)
    psutil(procs=(None, "sentinel.exe"))
    assert host_windows.scan_for_process("sentinel") == (True, 1)


@pytest.mark.parametrize(
    ("state", "result"),
    [("running", "running"), ("stopped", "stopped"), ("paused", "paused"),
     ("start_pending", "start_pending")],
)
def test_known_service_states(psutil, state, result):
    psutil(services={"Spooler": state})
    assert host_windows.query_service_state("Spooler") == result


@pytest.mark.parametrize(
    "services",
    [{}, {"Spooler": "exploded"}, {"Spooler": _AccessDenied("no")}],
)
def test_undeterminable_service_state_raises(psutil, services):
    psutil(services=services)
    with pytest.raises(RuntimeError):
        host_windows.query_service_state("Spooler")


# ------------------------------------------------------------------ the checks on win32


class _Gauge:
    def __init__(self):
        self.samples = []

    def set(self, amount, attributes=None):
        self.samples.append((amount, dict(attributes or {})))


class _Meter:
    def __init__(self):
        self.gauges = {}

    def create_gauge(self, name, description=None, unit=None):  # pylint: disable=unused-argument
        return self.gauges.setdefault(name, _Gauge())


@pytest.fixture(name="on_windows")
def _on_windows(monkeypatch):
    for module in ("host_cpu", "host_memory", "host_network", "host_process", "host_service"):
        monkeypatch.setattr(f"collector.checks.{module}.sys.platform", "win32")


async def test_cpu_check_on_windows(settings, psutil, on_windows):  # pylint: disable=unused-argument
    meter = _Meter()
    check = HostCpuCheck(settings, meter)
    psutil(cpu=(10.0, 0.0, 90.0, 0.0, 0.0))
    assert (await check.run()).ok
    psutil(cpu=(40.0, 0.0, 160.0, 0.0, 0.0))
    result = await check.run()

    assert result.ok
    assert result.metrics["cpu_utilization_ratio"] == pytest.approx(0.3)
    assert meter.gauges["sentinel_collector_host_cpu_utilization_ratio"].samples == [
        (pytest.approx(0.3), {})
    ]


async def test_memory_check_on_windows(settings, psutil, on_windows):  # pylint: disable=unused-argument
    meter = _Meter()
    psutil(memory=(8_000, 2_000))
    result = await HostMemoryCheck(settings, meter).run()
    assert result.metrics["memory_used_ratio"] == pytest.approx(0.75)
    assert meter.gauges["sentinel_collector_host_memory_used_ratio"].samples == [(0.75, {})]


async def test_memory_check_rejects_impossible_reading(settings, psutil, on_windows):  # pylint: disable=unused-argument
    psutil(memory=(1_000, 2_000))
    result = await HostMemoryCheck(settings, _Meter()).run()
    assert not result.ok


async def test_network_check_on_windows(settings, psutil, on_windows, monkeypatch):  # pylint: disable=unused-argument
    meter = _Meter()
    clock = iter([100.0, 102.0])
    monkeypatch.setattr(
        "collector.checks.host_network.time", types.SimpleNamespace(monotonic=lambda: next(clock))
    )
    check = HostNetworkCheck(settings, meter, interface="Ethernet")
    psutil(nics={"Ethernet": (1_000, 4_000)})
    await check.run()
    psutil(nics={"Ethernet": (3_000, 10_000)})
    result = await check.run()

    assert result.labels == {"interface": "Ethernet"}
    assert meter.gauges["sentinel_collector_host_network_receive_bytes_per_second"].samples == [
        (1_000.0, {"interface": "Ethernet"})
    ]
    assert meter.gauges["sentinel_collector_host_network_transmit_bytes_per_second"].samples == [
        (3_000.0, {"interface": "Ethernet"})
    ]


async def test_missing_adapter_is_a_failed_run(settings, psutil, on_windows):  # pylint: disable=unused-argument
    psutil(nics={})
    result = await HostNetworkCheck(settings, _Meter(), interface="Ethernet").run()
    assert not result.ok and result.error == "Ethernet: KeyError"


@pytest.mark.parametrize(
    ("procs", "value", "ok"),
    [(("sentinel.exe",), 1.0, True), (("svchost.exe",), 0.0, False)],
)
async def test_process_check_on_windows(settings, psutil, on_windows, procs, value, ok):  # pylint: disable=unused-argument
    meter = _Meter()
    psutil(procs=procs)
    result = await HostProcessCheck(
        settings, meter, target_id="agent", process_name="sentinel"
    ).run()
    assert result.ok is ok
    assert meter.gauges["sentinel_collector_host_process_running"].samples == [
        (value, {"target_id": "agent"})
    ]


async def test_unproven_absence_emits_nothing(settings, psutil, on_windows):  # pylint: disable=unused-argument
    meter = _Meter()
    psutil(procs=(None, "svchost.exe"))
    result = await HostProcessCheck(
        settings, meter, target_id="agent", process_name="sentinel"
    ).run()
    assert not result.ok
    assert meter.gauges["sentinel_collector_host_process_running"].samples == []


@pytest.mark.parametrize(
    ("state", "value", "ok"),
    [("running", 1.0, True), ("stopped", 0.0, False), ("paused", 0.0, False)],
)
async def test_service_check_on_windows(settings, psutil, on_windows, state, value, ok):  # pylint: disable=unused-argument
    meter = _Meter()
    psutil(services={"Spooler": state})
    result = await HostServiceCheck(
        settings, meter, target_id="spooler", service_name="Spooler"
    ).run()
    assert result.ok is ok
    assert meter.gauges["sentinel_collector_host_service_active"].samples == [
        (value, {"target_id": "spooler"})
    ]


async def test_missing_service_emits_nothing(settings, psutil, on_windows):  # pylint: disable=unused-argument
    meter = _Meter()
    psutil(services={})
    result = await HostServiceCheck(
        settings, meter, target_id="spooler", service_name="Spooler"
    ).run()
    assert not result.ok
    assert meter.gauges["sentinel_collector_host_service_active"].samples == []


async def test_load_stays_a_failed_run_without_getloadavg(settings, monkeypatch):
    """No emulated load average on Windows (ADR 0015)."""
    monkeypatch.delattr("collector.checks.host_load.os.getloadavg", raising=False)
    meter = _Meter()
    result = await HostLoadCheck(settings, meter).run()
    assert not result.ok
    assert all(not g.samples for g in meter.gauges.values())


# ------------------------------------------------------------------ real Windows


@windows_only
async def test_real_cpu_and_memory(settings):
    cpu = HostCpuCheck(settings, None)
    await cpu.run()
    result = await cpu.run()
    assert result.ok
    if result.metrics:
        assert 0.0 <= result.metrics["cpu_utilization_ratio"] <= 1.0
    memory = await HostMemoryCheck(settings, None).run()
    assert memory.ok and 0.0 < memory.metrics["memory_used_ratio"] < 1.0


@windows_only
async def test_real_network_adapter(settings):
    import psutil  # pylint: disable=import-outside-toplevel,import-error

    names = []
    for name in psutil.net_io_counters(pernic=True):
        try:
            names.append(validate_interface(name))
        except ValueError:
            continue
    if not names:
        pytest.skip("no adapter name on this host is a valid interface label")
    check = HostNetworkCheck(settings, None, interface=names[0])
    assert (await check.run()).ok
    assert (await check.run()).ok


@windows_only
async def test_real_process_is_found(settings):
    image = os.path.basename(sys.executable)
    stem = image[:-4] if image.lower().endswith(".exe") else image
    result = await HostProcessCheck(
        settings, None, target_id="self", process_name=stem[:15]
    ).run()
    assert result.ok and result.metrics["process_running"] == 1.0


@windows_only
async def test_real_service_states(settings):
    running = await HostServiceCheck(
        settings, None, target_id="eventlog", service_name="EventLog"
    ).run()
    assert running.ok and running.metrics["service_active"] == 1.0
    missing = await HostServiceCheck(
        settings, None, target_id="nope", service_name="SentinelNoSuchService"
    ).run()
    assert not missing.ok and "service_active" not in missing.metrics
