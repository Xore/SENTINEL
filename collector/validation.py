"""Shared bounded-identifier validators (issue #49).

One home for every rule that decides whether a configured value may become a
metric label or be passed to the OS. `collector.config` uses these to reject
bad configuration at load time; check modules use the same functions as
construction-time assertions, so a check built directly (as tests do) gets the
same guarantee as one built from validated settings.

Every validator returns the value unchanged on success and raises `ValueError`
otherwise. None of them coerces (e.g. lower-cases) — a silent transform would
let an operator believe they configured one value while the collector uses
another.
"""
from __future__ import annotations

import re

# ADR 0009 — site_id/collector_id/target_id are lower-case RFC 1123 DNS labels
# (1-63 chars). Every database key, API authorization query, metric validation
# path, and federation envelope relies on this same identity rule.
DNS_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

# Linux caps an interface name at `IFNAMSIZ - 1` and forbids whitespace and
# '/'. `interface` is an allowed `METRICS.md` label, so it must be bounded.
MAX_IFNAME_LEN = 15
_INTERFACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")

# The kernel truncates `/proc/<pid>/comm` to `TASK_COMM_LEN - 1` characters, so
# a longer configured name can never match any process.
MAX_COMM_LEN = 15

# systemd's documented unit-name length limit.
MAX_UNIT_NAME_LEN = 255

# systemd unit names use alphanumerics plus ":-_.\" and "@" for templates. The
# leading character must be alphanumeric so a configured name can never be
# parsed by `systemctl` as an option.
_SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_.@\\-]*$")


def validate_dns_label(value: str, field_name: str = "target_id") -> str:
    """ADR 0009 identifier: the only kind of value allowed as an identity or
    `target_id` metric label."""
    if not isinstance(value, str) or not DNS_LABEL_RE.fullmatch(value):
        raise ValueError(
            f"{field_name} must be a lowercase RFC 1123 DNS label 1-63 characters "
            f"long, matching [a-z0-9]([a-z0-9-]*[a-z0-9])? (ADR 0009): got {value!r}"
        )
    return value


def validate_target_id(value: str) -> str:
    """The operator-assigned identifier that may become a `target_id` label."""
    return validate_dns_label(value, "target_id")


def _require_plain_string(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(
            f"{field_name} must be a non-empty, non-whitespace-padded value: got {value!r}"
        )
    return value


def validate_interface(value: str) -> str:
    """Bound a network interface name so it is safe as an `interface` label."""
    _require_plain_string(value, "interface")
    if len(value) > MAX_IFNAME_LEN:
        raise ValueError(
            f"interface must be at most {MAX_IFNAME_LEN} characters (IFNAMSIZ-1): got {value!r}"
        )
    if not _INTERFACE_RE.match(value):
        raise ValueError(
            "interface must start with an alphanumeric character and contain only "
            f"alphanumerics, '.', '_', ':' or '-': got {value!r}"
        )
    return value


def validate_mount_path(value: str) -> str:
    """Bound a disk mount path — non-empty, single-line, printable.

    The path is an operational value only: `METRICS.md` forbids raw paths as
    metric labels, so it is reported through structured logs, never labels.
    """
    _require_plain_string(value, "path")
    if not value.isprintable():
        raise ValueError("path must not contain control characters")
    return value


def validate_process_name(value: str) -> str:
    """Bound a process lookup value: printable and short enough that the
    kernel's `comm` truncation cannot make it unmatchable."""
    _require_plain_string(value, "process_name")
    if not value.isprintable():
        raise ValueError("process_name must not contain control characters")
    if len(value) > MAX_COMM_LEN:
        raise ValueError(
            f"process_name must be at most {MAX_COMM_LEN} characters — the kernel truncates "
            f"/proc/<pid>/comm to TASK_COMM_LEN-1, so a longer name never matches: got {value!r}"
        )
    return value


def validate_service_name(value: str) -> str:
    """Bound a systemd unit name: printable, option-safe, length-capped."""
    _require_plain_string(value, "service_name")
    if len(value) > MAX_UNIT_NAME_LEN:
        raise ValueError(
            f"service_name must be at most {MAX_UNIT_NAME_LEN} characters: got {len(value)}"
        )
    if not _SERVICE_NAME_RE.match(value):
        raise ValueError(
            "service_name must start with an alphanumeric character and contain only "
            rf"alphanumerics, ':', '_', '.', '@', '\' or '-': got {value!r}"
        )
    return value
