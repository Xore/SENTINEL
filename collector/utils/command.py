"""Bounded, shell-free subprocess execution for checks.

`run_command` runs a fixed argv with a timeout and a byte cap on output. On
every path except a clean exit — timeout, read error, cancellation of the
calling task — the child is killed and reaped before control returns, so a
check can never leave a process or a zombie behind (the guarantee
`host_service` established for `systemctl`).
"""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass

MAX_OUTPUT_BYTES = 64 * 1024


class CommandNotFound(RuntimeError):
    """The executable is not installed on this host."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


async def _reap(proc: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(Exception):
        await proc.wait()


async def kill_and_reap(proc: asyncio.subprocess.Process) -> None:
    """Kill and collect the child, safely from a cancellation path: the reap
    runs as a shielded task, so a cancelled caller still leaves no zombie."""
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
    reap = asyncio.ensure_future(_reap(proc))
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.shield(reap)


async def run_command(
    argv: list[str], *, timeout_s: float, max_output_bytes: int = MAX_OUTPUT_BYTES
) -> CommandResult:
    """Run `argv` (no shell). Raises `CommandNotFound`, `TimeoutError`, or
    `ValueError` when the output exceeds `max_output_bytes`."""
    if not argv:
        raise ValueError("argv must not be empty")
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise CommandNotFound(f"{argv[0]} not found") from exc
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except BaseException:
        await kill_and_reap(proc)
        raise
    if len(stdout) > max_output_bytes:
        raise ValueError(f"{argv[0]} produced more than {max_output_bytes} bytes")
    return CommandResult(
        returncode=proc.returncode if proc.returncode is not None else -1,
        stdout=stdout.decode("utf-8", errors="replace"),
        stderr=stderr[:2048].decode("utf-8", errors="replace"),
    )
