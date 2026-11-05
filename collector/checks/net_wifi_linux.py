"""Linux Wi-Fi link reader: `iw dev <interface> link` (#37).

Only the link view is read. `iw ... scan` is deliberately not used: it needs
CAP_NET_ADMIN and takes the radio off-channel for each scan, which a
once-a-minute health check must not do to the link it is measuring.

`iw` output when associated:

    Connected to aa:bb:cc:dd:ee:ff (on wlan0)
            SSID: example
            freq: 5180
            signal: -52 dBm
            rx bitrate: 433.3 MBit/s VHT-MCS 9 80MHz short GI VHT-NSS 1
            tx bitrate: 390.0 MBit/s VHT-MCS 8 80MHz short GI VHT-NSS 1

and `Not connected.` otherwise. Anything else is treated as unreadable,
never as "disconnected".
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_CONNECTED_RE = re.compile(r"^Connected to ([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})\b")
_SIGNAL_RE = re.compile(r"^\s*signal:\s*(-?\d+(?:\.\d+)?)\s*dBm\b")
_BITRATE_RE = re.compile(r"^\s*(rx|tx) bitrate:\s*(\d+(?:\.\d+)?)\s*MBit/s\b")
_BITS_PER_MBIT = 1_000_000


@dataclass(frozen=True)
class WifiLink:
    """One reading of the link. `bssid` stays in memory (AP-change
    detection) and is never a metric label or a raw log field."""

    connected: bool
    bssid: str | None = None
    signal_dbm: float | None = None
    signal_quality_ratio: float | None = None
    rx_bytes_per_second: float | None = None
    tx_bytes_per_second: float | None = None


def parse_iw_link(text: str) -> WifiLink:
    """Parse `iw dev <if> link`. Raises `ValueError` for unrecognized output."""
    lines = text.strip().splitlines()
    if not lines:
        raise ValueError("empty iw output")
    if lines[0].strip() == "Not connected.":
        return WifiLink(connected=False)
    match = _CONNECTED_RE.match(lines[0].strip())
    if match is None:
        raise ValueError("unrecognized iw link output")
    signal: float | None = None
    rates: dict[str, float] = {}
    for line in lines[1:]:
        if (m := _SIGNAL_RE.match(line)) is not None:
            signal = float(m.group(1))
        elif (m := _BITRATE_RE.match(line)) is not None:
            rates[m.group(1)] = float(m.group(2)) * _BITS_PER_MBIT / 8
    return WifiLink(
        connected=True,
        bssid=match.group(1).lower(),
        signal_dbm=signal,
        rx_bytes_per_second=rates.get("rx"),
        tx_bytes_per_second=rates.get("tx"),
    )


def iw_argv(interface: str) -> list[str]:
    return ["iw", "dev", interface, "link"]
