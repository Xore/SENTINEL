"""Wi-Fi link health (#37): signal, link rate, association and AP changes
for one configured wireless interface.

Readers: `iw dev <if> link` on Linux (`net_wifi_linux`), `netsh wlan show
interfaces` on Windows (`net_wifi_windows`). Both are run through the
bounded, shell-free `run_command`.

Label policy (`docs/contracts/METRICS.md`): the only label is the validated
`interface`. The SSID can carry customer data and the BSSID is a MAC
address, so neither is ever a label. AP changes are a counter; the log line
for a change carries short salted fingerprints of the two BSSIDs, enough to
tell roaming apart from flapping without publishing the MAC addresses.

The signal and rate gauges are *observable*: they report the latest reading
only while it is current (connected, and no older than two check
intervals). A disconnected or unreadable link stops those series instead of
repeating the last value.
"""
from __future__ import annotations

import asyncio
import hashlib
import sys
import time
from collections.abc import Callable, Iterable

import structlog
from opentelemetry.metrics import CallbackOptions, Meter, Observation

from collector.checks import BaseCheck, CheckResult
from collector.checks.net_wifi_linux import WifiLink, iw_argv, parse_iw_link
from collector.checks.net_wifi_windows import NETSH_ARGV, parse_netsh_interfaces
from collector.config import CollectorSettings
from collector.utils.command import CommandNotFound, run_command
from collector.validation import validate_interface

log = structlog.get_logger()

DEFAULT_TIMEOUT_S = 5.0


def _fingerprint(salt: str, bssid: str) -> str:
    return hashlib.sha256(f"{salt}:{bssid}".encode()).hexdigest()[:12]


class WifiCheck(BaseCheck):  # pylint: disable=too-many-instance-attributes
    """One wireless interface's link health."""

    name = "net_wifi"
    scan_level = 1  # reads local driver state; sends nothing on the air

    def __init__(
        self,
        config: CollectorSettings,
        meter: Meter | None,
        *,
        interface: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        monotonic: Callable[[], float] = time.monotonic,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        super().__init__(config, meter, semaphore=semaphore)
        self.interface = validate_interface(interface or config.wifi.interface)
        self.interval_s = float(config.wifi.scan_interval_s)
        self._timeout_s = timeout_s
        self._monotonic = monotonic
        self._link: WifiLink | None = None
        self._read_at: float | None = None
        self._last_bssid: str | None = None
        self._attributes = {"interface": self.interface}
        self._ap_changes = (
            meter.create_counter(
                "sentinel_collector_wifi_ap_changes_total",
                description="Times the interface associated with a different access point",
                unit="1",
            )
            if meter is not None
            else None
        )
        if meter is not None:
            self._register(meter)

    def is_enabled(self) -> bool:
        return super().is_enabled() and self.config.wifi.enabled

    # -------------------------------------------------------------- gauges

    def _current(self) -> WifiLink | None:
        if self._link is None or self._read_at is None:
            return None
        if self._monotonic() - self._read_at > 2 * self.interval_s:
            return None  # stale: the check has stopped producing readings
        return self._link

    def _observe(
        self, pick: Callable[[WifiLink], float | None], *, connected_only: bool = True
    ) -> Callable[[CallbackOptions], Iterable[Observation]]:
        def callback(_options: CallbackOptions) -> Iterable[Observation]:
            link = self._current()
            if link is None or (connected_only and not link.connected):
                return []
            value = pick(link)
            return [] if value is None else [Observation(value, self._attributes)]

        return callback

    def _register(self, meter: Meter) -> None:
        meter.create_observable_gauge(
            "sentinel_collector_wifi_connected",
            callbacks=[
                self._observe(lambda link: 1.0 if link.connected else 0.0, connected_only=False)
            ],
            description="1 while the interface is associated with an access point",
            unit="1",
        )
        meter.create_observable_gauge(
            "sentinel_collector_wifi_signal_dbm",
            callbacks=[self._observe(lambda link: link.signal_dbm)],
            description="Received signal strength of the current association",
            unit="dBm",
        )
        meter.create_observable_gauge(
            "sentinel_collector_wifi_signal_quality_ratio",
            callbacks=[self._observe(lambda link: link.signal_quality_ratio)],
            description="Driver-reported signal quality, 0-1 (Windows)",
            unit="1",
        )
        meter.create_observable_gauge(
            "sentinel_collector_wifi_receive_bitrate_bytes_per_second",
            callbacks=[self._observe(lambda link: link.rx_bytes_per_second)],
            description="Current receive link (PHY) rate",
            unit="By/s",
        )
        meter.create_observable_gauge(
            "sentinel_collector_wifi_transmit_bitrate_bytes_per_second",
            callbacks=[self._observe(lambda link: link.tx_bytes_per_second)],
            description="Current transmit link (PHY) rate",
            unit="By/s",
        )

    # -------------------------------------------------------------- run

    async def _read(self) -> WifiLink:
        if sys.platform == "linux":
            result = await run_command(iw_argv(self.interface), timeout_s=self._timeout_s)
            if result.returncode != 0:
                raise RuntimeError(f"iw exited {result.returncode}")
            return parse_iw_link(result.stdout)
        if sys.platform == "win32":
            result = await run_command(NETSH_ARGV, timeout_s=self._timeout_s)
            if result.returncode != 0:
                raise RuntimeError(f"netsh exited {result.returncode}")
            return parse_netsh_interfaces(result.stdout, self.interface)
        raise RuntimeError(f"unsupported platform: {sys.platform}")

    def _track_ap(self, link: WifiLink) -> bool:
        if not link.connected or link.bssid is None:
            return False
        changed = self._last_bssid is not None and link.bssid != self._last_bssid
        if changed:
            salt = self.config.collector_id
            event = log.warning if self.config.wifi.ap_change_alert else log.info
            event(
                "wifi.ap_changed",
                interface=self.interface,
                previous_ap=_fingerprint(salt, self._last_bssid or ""),
                current_ap=_fingerprint(salt, link.bssid),
            )
            if self._ap_changes is not None:
                self._ap_changes.add(1, attributes=self._attributes)
        self._last_bssid = link.bssid
        return changed

    async def run(self) -> CheckResult:
        try:
            link = await self._read()
        except (CommandNotFound, TimeoutError, RuntimeError, ValueError) as exc:
            self._link = None
            log.warning(
                "check.degraded", check=self.name, interface=self.interface,
                error_type=type(exc).__name__,
            )
            return CheckResult(ok=False, error=f"{self.interface}: {type(exc).__name__}")

        self._link, self._read_at = link, self._monotonic()
        changed = self._track_ap(link)
        metrics: dict[str, float] = {"wifi_connected": 1.0 if link.connected else 0.0}
        for key, value in (
            ("wifi_signal_dbm", link.signal_dbm),
            ("wifi_signal_quality_ratio", link.signal_quality_ratio),
            ("wifi_rx_bytes_per_second", link.rx_bytes_per_second),
            ("wifi_tx_bytes_per_second", link.tx_bytes_per_second),
        ):
            if link.connected and value is not None:
                metrics[key] = value
        if changed:
            metrics["wifi_ap_changed"] = 1.0
        if not link.connected:
            return CheckResult(
                ok=False, metrics=metrics, labels=self._attributes,
                error=f"{self.interface}: not associated",
            )
        return CheckResult(ok=True, metrics=metrics, labels=self._attributes)
