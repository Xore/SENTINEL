"""Windows readers for the host-health checks (#36, ADR 0015).

Each function returns exactly the shape its Linux counterpart returns, so a
host check runs the same validation, delta and emission logic on both
platforms and the metric families stay identical — only collection differs.

`psutil` is a Windows-only dependency (`sys_platform == "win32"` marker in
`requirements.txt`); it is imported lazily here so Linux never loads it.

Platform notes, recorded in ADR 0015:

* **CPU** — `psutil.cpu_times()` seconds instead of `/proc/stat` jiffies; the
  check diffs idle/total exactly as on Linux.
* **memory** — `virtual_memory().total/.available`, the same
  `1 - available/total` ratio as `MemAvailable`.
* **load** — Windows has no load average. `psutil.getloadavg()` would
  *emulate* one from a background thread, which is not the Linux quantity,
  so the load check stays a failed run on Windows rather than emitting a
  look-alike.
* **network** — `net_io_counters(pernic=True)[interface]`; the configured
  name must still pass `validate_interface` (so adapter names with spaces
  cannot be used as labels).
* **process** — Linux matches `/proc/<pid>/comm`, which the kernel truncates
  to 15 characters. Windows compares the image name without `.exe`,
  case-insensitively, truncated the same way, so one configured name means
  the same thing on both.
* **service** — the Windows service status. `running` is active; the other
  states Windows reports are inactive; a missing service or an unreadable
  status is *undetermined*, never a silent 0.
"""
from __future__ import annotations

from typing import Any

from collector.validation import MAX_COMM_LEN

RUNNING_STATE = "running"
KNOWN_INACTIVE_STATES = frozenset(
    {"stopped", "start_pending", "stop_pending", "continue_pending", "pause_pending", "paused"}
)


def _psutil() -> Any:
    import psutil  # pylint: disable=import-outside-toplevel,import-error

    return psutil


def read_cpu_times() -> tuple[float, float]:
    """`(idle, total)` CPU seconds since boot, all CPUs."""
    times = _psutil().cpu_times()
    total = float(sum(times))
    return float(times.idle), total


def read_memory() -> tuple[int, int]:
    """`(total, available)` bytes of physical memory."""
    memory = _psutil().virtual_memory()
    return int(memory.total), int(memory.available)


def read_interface_counters(interface: str) -> tuple[int, int]:
    """`(rx_bytes, tx_bytes)` for one adapter. Raises `KeyError` when the
    adapter does not exist, mirroring the Linux reader's `ValueError`."""
    counters = _psutil().net_io_counters(pernic=True)
    if interface not in counters:
        raise KeyError(f"interface {interface!r} not found")
    stats = counters[interface]
    return int(stats.bytes_recv), int(stats.bytes_sent)


def image_matches(image_name: str, process_name: str) -> bool:
    """Whether a Windows image name is the configured process (see module
    docstring for why this mirrors Linux `comm` truncation)."""
    stem = image_name[:-4] if image_name.lower().endswith(".exe") else image_name
    return stem[:MAX_COMM_LEN].casefold() == process_name.casefold()


def scan_for_process(process_name: str) -> tuple[bool, int]:
    """`(found, unreadable)`. A process whose name cannot be read is counted
    in `unreadable` — it could be the one being looked for."""
    psutil = _psutil()
    unreadable = 0
    for proc in psutil.process_iter(["name"]):
        name = proc.info.get("name")
        if name is None:
            unreadable += 1
            continue
        if image_matches(name, process_name):
            return True, unreadable
    return False, unreadable


def query_service_state(service_name: str) -> str:
    """The service's status token. Raises `RuntimeError` when no state can
    be determined (unknown service, access denied, unexpected token)."""
    psutil = _psutil()
    try:
        state = str(psutil.win_service_get(service_name).status())
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError) as exc:
        raise RuntimeError(f"service state undetermined: {type(exc).__name__}") from exc
    if state != RUNNING_STATE and state not in KNOWN_INACTIVE_STATES:
        raise RuntimeError(f"service reported no usable state ({state[:32]!r})")
    return state
