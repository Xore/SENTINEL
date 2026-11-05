"""Tests for the Wi-Fi link health check (#37)."""
from __future__ import annotations

import sys

import pytest
from collector.checks import net_wifi
from collector.checks.net_wifi import WifiCheck
from collector.checks.net_wifi_linux import WifiLink, parse_iw_link
from collector.checks.net_wifi_windows import parse_netsh_interfaces
from collector.config import ConfigError, load_settings
from collector.utils.command import CommandNotFound, CommandResult, run_command
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

IW_CONNECTED = """Connected to AA:BB:CC:00:11:22 (on wlan0)
\tSSID: customer-network
\tfreq: 5180
\tRX: 1532 bytes (12 packets)
\tTX: 860 bytes (8 packets)
\tsignal: -52 dBm
\trx bitrate: 433.3 MBit/s VHT-MCS 9 80MHz short GI VHT-NSS 1
\ttx bitrate: 390.0 MBit/s VHT-MCS 8 80MHz short GI VHT-NSS 1
\tbss flags:\tshort-slot-time
\tdtim period:\t1
"""

NETSH = """
There are 2 interfaces on the system:

    Name                   : Wi-Fi
    Description            : Intel(R) Wi-Fi 6 AX201 160MHz
    GUID                   : 0f2a0000-0000-0000-0000-000000000000
    Physical address       : 11:22:33:44:55:66
    State                  : connected
    SSID                   : customer-network
    BSSID                  : aa:bb:cc:00:11:22
    Network type           : Infrastructure
    Radio type             : 802.11ax
    Authentication         : WPA2-Personal
    Channel                : 36
    Receive rate (Mbps)    : 866.7
    Transmit rate (Mbps)   : 720
    Signal                 : 84%
    Rssi                   : -48
    Profile                : customer-network

    Name                   : Wi-Fi 2
    State                  : disconnected
"""


# ------------------------------------------------------------------ parsers


def test_iw_connected():
    link = parse_iw_link(IW_CONNECTED)
    assert link == WifiLink(
        connected=True,
        bssid="aa:bb:cc:00:11:22",
        signal_dbm=-52.0,
        rx_bytes_per_second=pytest.approx(433.3e6 / 8),
        tx_bytes_per_second=pytest.approx(390.0e6 / 8),
    )


def test_iw_not_connected():
    assert parse_iw_link("Not connected.\n") == WifiLink(connected=False)


@pytest.mark.parametrize("text", ["", "command failed: No such device (-19)\n", "garbage"])
def test_iw_unrecognized_output_is_an_error_not_a_disconnect(text):
    with pytest.raises(ValueError):
        parse_iw_link(text)


def test_iw_link_without_signal_lines():
    link = parse_iw_link("Connected to aa:bb:cc:00:11:22 (on wlan0)\n\tSSID: x\n")
    assert link.connected and link.signal_dbm is None and link.rx_bytes_per_second is None


def test_netsh_connected_adapter():
    link = parse_netsh_interfaces(NETSH, "Wi-Fi")
    assert link.connected
    assert link.bssid == "aa:bb:cc:00:11:22"
    assert link.signal_dbm == -48.0
    assert link.signal_quality_ratio == pytest.approx(0.84)
    assert link.rx_bytes_per_second == pytest.approx(866.7e6 / 8)
    assert link.tx_bytes_per_second == pytest.approx(720e6 / 8)


def test_netsh_without_rssi_never_derives_dbm():
    text = NETSH.replace("    Rssi                   : -48\n", "")
    link = parse_netsh_interfaces(text, "Wi-Fi")
    assert link.signal_dbm is None and link.signal_quality_ratio == pytest.approx(0.84)


def test_netsh_disconnected_adapter():
    assert parse_netsh_interfaces(NETSH, "Wi-Fi 2") == WifiLink(connected=False)


@pytest.mark.parametrize(
    "text",
    [
        NETSH.replace("Name                   : Wi-Fi\n", "Name : Ethernet\n"),
        "The Wireless AutoConfig Service (wlansvc) is not running.",
        NETSH.replace("State                  : connected", "Status : verbunden"),
    ],
)
def test_netsh_unusable_output(text):
    with pytest.raises(ValueError):
        parse_netsh_interfaces(text, "Wi-Fi")


# ------------------------------------------------------------------ the check


class _Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def _settings(**wifi):
    values = {"enabled": True, "interface": "wlan0"}
    values.update(wifi)
    return load_settings(collector_id="node-1", wifi=values)


@pytest.fixture(name="linux")
def _linux(monkeypatch):
    monkeypatch.setattr(net_wifi.sys, "platform", "linux")
    outputs: list[object] = []
    calls: list[list[str]] = []

    async def fake_run(argv, *, timeout_s):  # pylint: disable=unused-argument
        calls.append(argv)
        item = outputs.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(net_wifi, "run_command", fake_run)
    return outputs, calls


def _ok(text: str) -> CommandResult:
    return CommandResult(returncode=0, stdout=text, stderr="")


def _points(reader):
    data = reader.get_metrics_data()
    if data is None:
        return {}
    out: dict[str, list] = {}
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                out[metric.name] = [(p.value, dict(p.attributes)) for p in metric.data.data_points]
    return out


def _meter():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    return provider, reader, provider.get_meter("test")


async def test_connected_link_is_exported_with_interface_label_only(linux):
    outputs, calls = linux
    provider, reader, meter = _meter()
    outputs.append(_ok(IW_CONNECTED))
    check = WifiCheck(_settings(), meter)

    result = await check.run()

    assert result.ok and result.labels == {"interface": "wlan0"}
    assert calls == [["iw", "dev", "wlan0", "link"]]
    points = _points(reader)
    provider.shutdown()
    assert points["sentinel_collector_wifi_connected"] == [(1.0, {"interface": "wlan0"})]
    assert points["sentinel_collector_wifi_signal_dbm"] == [(-52.0, {"interface": "wlan0"})]
    assert points["sentinel_collector_wifi_receive_bitrate_bytes_per_second"][0][0] == (
        pytest.approx(433.3e6 / 8)
    )
    assert "sentinel_collector_wifi_signal_quality_ratio" not in points
    rendered = repr(points)
    assert "customer-network" not in rendered and "aa:bb:cc" not in rendered


async def test_disconnect_stops_signal_series_but_reports_connected_zero(linux):
    outputs, _ = linux
    provider, reader, meter = _meter()
    check = WifiCheck(_settings(), meter)
    outputs.extend([_ok(IW_CONNECTED), _ok("Not connected.\n")])
    await check.run()
    _points(reader)

    result = await check.run()

    points = _points(reader)
    provider.shutdown()
    assert not result.ok and result.metrics == {"wifi_connected": 0.0}
    assert points["sentinel_collector_wifi_connected"] == [(0.0, {"interface": "wlan0"})]
    assert "sentinel_collector_wifi_signal_dbm" not in points


async def test_failed_read_reports_nothing(linux):
    outputs, _ = linux
    provider, reader, meter = _meter()
    check = WifiCheck(_settings(), meter)
    outputs.extend([_ok(IW_CONNECTED), CommandNotFound("iw not found")])
    await check.run()
    _points(reader)

    result = await check.run()

    points = _points(reader)
    provider.shutdown()
    assert not result.ok and result.error == "wlan0: CommandNotFound"
    assert "sentinel_collector_wifi_connected" not in points


async def test_stale_reading_is_not_repeated(linux):
    outputs, _ = linux
    clock = _Clock()
    provider, reader, meter = _meter()
    check = WifiCheck(_settings(scan_interval_s=60), meter, monotonic=clock)
    outputs.append(_ok(IW_CONNECTED))
    await check.run()
    clock.now += 121  # more than two intervals without a reading

    points = _points(reader)
    provider.shutdown()
    assert "sentinel_collector_wifi_signal_dbm" not in points
    assert "sentinel_collector_wifi_connected" not in points


async def test_ap_change_is_counted_and_logged_without_the_bssid(linux, capsys):
    outputs, _ = linux
    provider, reader, meter = _meter()
    check = WifiCheck(_settings(), meter)
    other_ap = IW_CONNECTED.replace("AA:BB:CC:00:11:22", "AA:BB:CC:00:11:99")
    outputs.extend([
        _ok(IW_CONNECTED),
        _ok(IW_CONNECTED),  # same AP: no change
        _ok("Not connected.\n"),
        _ok(other_ap),  # reconnected elsewhere: one change
    ])
    results = [await check.run() for _ in range(4)]

    points = _points(reader)
    provider.shutdown()
    assert [r.metrics.get("wifi_ap_changed") for r in results] == [None, None, None, 1.0]
    assert points["sentinel_collector_wifi_ap_changes_total"] == [(1, {"interface": "wlan0"})]
    out = capsys.readouterr().out
    assert "wifi.ap_changed" in out
    assert "aa:bb:cc" not in out.lower() and "customer-network" not in out


async def test_ap_change_alert_off_logs_at_info(linux, capsys):
    outputs, _ = linux
    check = WifiCheck(_settings(ap_change_alert=False), None)
    outputs.extend(
        [_ok(IW_CONNECTED), _ok(IW_CONNECTED.replace("AA:BB:CC:00:11:22", "AA:BB:CC:00:11:99"))]
    )
    await check.run()
    await check.run()
    out = capsys.readouterr().out
    line = next(entry for entry in out.splitlines() if "wifi.ap_changed" in entry)
    assert "info" in line and "warning" not in line


async def test_nonzero_exit_is_degraded(linux):
    outputs, _ = linux
    outputs.append(CommandResult(returncode=237, stdout="", stderr="No such device"))
    result = await WifiCheck(_settings(), None).run()
    assert not result.ok and result.error == "wlan0: RuntimeError"


async def test_windows_reads_netsh_for_the_named_adapter(monkeypatch):
    monkeypatch.setattr(net_wifi.sys, "platform", "win32")
    calls = []

    async def fake_run(argv, *, timeout_s):  # pylint: disable=unused-argument
        calls.append(argv)
        return _ok(NETSH)

    monkeypatch.setattr(net_wifi, "run_command", fake_run)
    result = await WifiCheck(_settings(interface="Wi-Fi"), None).run()
    assert calls == [["netsh", "wlan", "show", "interfaces"]]
    assert result.ok and result.metrics["wifi_signal_quality_ratio"] == pytest.approx(0.84)


async def test_unsupported_platform(monkeypatch):
    monkeypatch.setattr(net_wifi.sys, "platform", "darwin")
    result = await WifiCheck(_settings(), None).run()
    assert not result.ok


def test_disabled_by_default_and_interface_validated():
    assert load_settings(collector_id="node-1").wifi.enabled is False
    with pytest.raises(ConfigError):
        load_settings(collector_id="node-1", wifi={"interface": "wlan0; rm -rf /"})
    with pytest.raises(ConfigError):
        load_settings(collector_id="node-1", wifi={"interface": "Local Area Connection"})


async def test_real_host_without_wifi_degrades_cleanly():
    """On CI there is no wireless adapter (or no iw/netsh WLAN service)."""
    settings = _settings(interface="wlan0" if sys.platform != "win32" else "Wi-Fi")
    result = await WifiCheck(settings, None).run()
    if result.ok:
        pytest.skip("this host really has an associated wireless link")
    assert result.error is not None and "wifi_signal_dbm" not in result.metrics


# ------------------------------------------------------------------ run_command


async def test_run_command_captures_output():
    result = await run_command([sys.executable, "-c", "print('hi')"], timeout_s=30)
    assert result.returncode == 0 and result.stdout.strip() == "hi"


async def test_run_command_timeout_kills_the_child():
    with pytest.raises(TimeoutError):
        await run_command([sys.executable, "-c", "import time; time.sleep(30)"], timeout_s=0.5)


async def test_run_command_missing_binary():
    with pytest.raises(CommandNotFound):
        await run_command(["sentinel-no-such-binary"], timeout_s=5)


async def test_run_command_output_cap():
    with pytest.raises(ValueError):
        await run_command(
            [sys.executable, "-c", "print('x' * 5000)"], timeout_s=30, max_output_bytes=100
        )
