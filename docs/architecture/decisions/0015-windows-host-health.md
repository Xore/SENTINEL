# ADR 0015 — Windows Host Health via a Windows-only psutil

- **Status:** Accepted
- **Date:** 2026-11-05
- **Issue:** #36

## Context

The seven host checks (#31) read `/proc`, `os.statvfs` and `systemctl`, and
return a failed run on any other platform. Windows is a supported development
and test platform for the collector (`COLLECTOR-UPDATE-MANIFEST-V1`: field
collectors are Linux only). Its CI job runs the full suite, but a collector
started there reported no host health at all.

The metric families must stay identical across platforms; only collection may
differ. `psutil` covers CPU, memory, adapters, processes and services on
Windows. It is a compiled extension, which is why it was deliberately kept
out of `requirements.txt`: the Pi image should not grow for a platform it
never runs on.

## Decision

- Add `psutil==7.2.2; sys_platform == "win32"` to `requirements.txt`. The
  environment marker means Linux installs, images and PyInstaller bundles
  never contain it. `types-psutil` goes into `requirements-dev.txt` so mypy
  checks the Windows code on every OS.
- `collector/checks/host_windows.py` holds the Windows readers. Each returns
  exactly what its Linux counterpart returns, and `psutil` is imported lazily
  inside them. The checks dispatch on `sys.platform` (`linux`, `win32`,
  anything else stays a failed run) and share all validation, delta and
  emission code.

Per family:

| Family | Windows source | Notes |
|---|---|---|
| CPU | `cpu_times()` seconds | same idle/total delta as `/proc/stat` jiffies |
| memory | `virtual_memory()` total/available | same `1 - available/total` ratio |
| load | — | **not emitted.** Windows has no load average; `psutil.getloadavg()` emulates one from a background thread, which is not the Linux quantity. The check stays a failed run rather than emit a look-alike. |
| disk | `shutil.disk_usage` (unchanged) | already portable |
| network | `net_io_counters(pernic=True)` | the configured name must still pass `validate_interface`, so adapter names with spaces cannot be used |
| process | `process_iter(["name"])` | the image name without `.exe`, compared case-insensitively and truncated to 15 characters like Linux `comm`, so one configured name means the same on both. Unreadable names make absence unproven, as on Linux. |
| service | `win_service_get(name).status()` | `running` = 1; the other reported states = 0; an unknown service, denied access or an unexpected token is undetermined (no sample) |

## Consequences

- A Windows development collector emits the same host families as a field
  collector, except the load averages.
- Linux production is unchanged: no new runtime dependency, and no
  behaviour change.
- The Windows CI job exercises the real readers (`tests/checks/test_host_windows.py`).
  The platform-neutral layers run everywhere against a fake `psutil`.
- Bumping `psutil` is an ordinary pinned-dependency change; it must keep an
  abi3 Windows wheel for the CI Python versions.
