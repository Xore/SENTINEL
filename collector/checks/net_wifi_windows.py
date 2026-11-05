"""Windows Wi-Fi link reader: `netsh wlan show interfaces` (#37).

Windows is a development platform (ADR 0015). `netsh` prints localized field
names, so this parser understands the English output only; on any other
locale, or a host without the WLAN service, the check degrades to a failed
run rather than guessing.

Windows reports signal *quality* (0-100 %), exported as its own ratio
family. A dBm value is emitted only when `netsh` prints an `Rssi` line
(recent Windows 11 builds); it is never derived from the percentage.
"""
from __future__ import annotations

import re

from collector.checks.net_wifi_linux import WifiLink

_FIELD_RE = re.compile(r"^\s*([^:]+?)\s*:\s*(.*?)\s*$")
_MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}$")
_BITS_PER_MBIT = 1_000_000


def _blocks(text: str) -> list[dict[str, str]]:
    blocks: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in text.splitlines():
        match = _FIELD_RE.match(line)
        if match is None:
            continue
        key, value = match.group(1).lower(), match.group(2)
        if key == "name":
            if current:
                blocks.append(current)
            current = {}
        current[key] = value
    if current:
        blocks.append(current)
    return blocks


def _number(value: str | None, suffix: str = "") -> float | None:
    if value is None:
        return None
    try:
        return float(value.removesuffix(suffix).strip())
    except ValueError:
        return None


def parse_netsh_interfaces(text: str, interface: str) -> WifiLink:
    """The link for the adapter named `interface`. Raises `ValueError` when
    the adapter is absent or the output is not understood."""
    for block in _blocks(text):
        if block.get("name") != interface:
            continue
        state = block.get("state", "").lower()
        if state == "disconnected":
            return WifiLink(connected=False)
        if state != "connected":
            raise ValueError("unrecognized netsh state")
        bssid = block.get("bssid", "")
        if not _MAC_RE.match(bssid):
            raise ValueError("connected adapter without a BSSID")
        quality = _number(block.get("signal"), "%")
        rx = _number(block.get("receive rate (mbps)"))
        tx = _number(block.get("transmit rate (mbps)"))
        return WifiLink(
            connected=True,
            bssid=bssid.lower(),
            signal_dbm=_number(block.get("rssi")),
            signal_quality_ratio=None if quality is None else min(1.0, max(0.0, quality / 100)),
            rx_bytes_per_second=None if rx is None else rx * _BITS_PER_MBIT / 8,
            tx_bytes_per_second=None if tx is None else tx * _BITS_PER_MBIT / 8,
        )
    raise ValueError("wireless interface not found in netsh output")


NETSH_ARGV = ["netsh", "wlan", "show", "interfaces"]
