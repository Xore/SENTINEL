"""Collector entry point — wires config, PKI enrollment, OTLP/gRPC transport,
and the scheduler together; emits `collector_heartbeat_total` on each cycle.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import structlog
from opentelemetry.metrics import Meter

from collector.checks import BaseCheck, CheckResult
from collector.checks.host_cpu import HostCpuCheck
from collector.checks.host_disk import HostDiskCheck
from collector.checks.host_load import HostLoadCheck
from collector.checks.host_memory import HostMemoryCheck
from collector.checks.host_network import HostNetworkCheck
from collector.checks.host_process import HostProcessCheck
from collector.checks.host_service import HostServiceCheck
from collector.checks.metrics import CheckMetrics
from collector.checks.net_dns import DnsCheck
from collector.checks.net_http import HttpCheck
from collector.checks.net_icmp import IcmpCheck
from collector.checks.net_latency import LatencyCheck
from collector.checks.net_mtr import MtrCheck
from collector.checks.net_tcp import TcpCheck
from collector.checks.net_wifi import WifiCheck
from collector.config import CollectorSettings, ConfigError, install_sighup_reload, load_settings
from collector.health.loop_watchdog import loop_latency_watchdog
from collector.health.score import HealthMonitor
from collector.pki.enroll import ensure_enrolled
from collector.pki.renew import (
    RESTART_EXIT_CODE,
    recover_pending,
    renewal_loop,
    seconds_remaining,
)
from collector.scheduler import CheckReload, run_scheduler
from collector.store.hot import HotBuffer
from collector.store.hot import register_metrics as register_hot_metrics
from collector.transport.events import EventExport
from collector.transport.otlp import (
    build_meter_provider,
    build_replay_sender,
    get_meter,
    shutdown_meter_provider,
)
from collector.transport.spool import (
    GrpcSender,
    MetricSpool,
    Replayer,
    ReplayPolicy,
    open_spool_queue,
)
from collector.utils import thread_pool

HEARTBEAT_INTERVAL_S = 30.0
# run_scheduler's default cycle; the health score measures overruns against it.
SCHEDULER_CYCLE_S = 30.0


class _HeartbeatCheck(BaseCheck):
    """Internal check emitting the collector heartbeat on its own cycle.

    Emits both `sentinel_collector_heartbeat_total` (canonical, per
    `docs/contracts/METRICS.md`) and `collector_heartbeat_total` (temporary
    Phase 1 compatibility alias, retained until consumers migrate).
    """

    name = "heartbeat"
    scan_level = 1

    def __init__(
        self,
        config: CollectorSettings,
        meter: Meter | None,
        log: structlog.BoundLogger,
        *,
        semaphore: asyncio.Semaphore | None = None,
        on_beat: Callable[[], None] | None = None,
        publish_heartbeat: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(config, meter, semaphore=semaphore)
        self._on_beat = on_beat
        self._publish_heartbeat = publish_heartbeat
        # Read at construction time (not a class-body assignment) so tests
        # can monkeypatch the module-level HEARTBEAT_INTERVAL_S before main()
        # builds this check.
        self.interval_s = HEARTBEAT_INTERVAL_S
        self._log = log
        self._counter = (
            meter.create_counter(
                "sentinel_collector_heartbeat_total",
                description="Collector scheduler heartbeat",
                unit="1",
            )
            if meter is not None
            else None
        )
        self._legacy_counter = (
            meter.create_counter(
                "collector_heartbeat_total",
                description="Collector scheduler heartbeat (temporary compatibility alias)",
                unit="1",
            )
            if meter is not None
            else None
        )

    async def run(self) -> CheckResult:
        if self._counter is not None:
            self._counter.add(1)
        if self._legacy_counter is not None:
            self._legacy_counter.add(1)
        if self._on_beat is not None:
            self._on_beat()
        self._log.info("collector.heartbeat")
        if self._publish_heartbeat is not None:
            await self._publish_heartbeat()
        return CheckResult(ok=True)


def _log_level(name: str) -> int:
    return getattr(logging, name.upper(), logging.INFO)


def _configure_logging(log_level: str) -> None:
    level = _log_level(log_level)
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level, force=True)
    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


def _install_shutdown_signals(stop_event: asyncio.Event) -> None:
    """Set stop_event on SIGTERM/SIGINT for a graceful shutdown.

    No-op on platforms without `add_signal_handler` (e.g. Windows) — Ctrl+C
    there still raises KeyboardInterrupt, handled at the top level.
    """
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            return


async def _close_checks(checks: list[BaseCheck], log: structlog.BoundLogger) -> None:
    """Call `aclose()` on every check during shutdown.

    `aclose()` itself must never raise (same contract as `run()`), but this
    defends anyway: one check's broken close must not stop the others from
    closing or block the rest of shutdown.
    """
    for check in checks:
        try:
            await check.aclose()
        except Exception as exc:  # checks must never raise; defend anyway
            log.warning("check.close_failed", check=check.name, error=str(exc))


def _build_host_checks(
    settings: CollectorSettings,
    meter: Meter | None,
    *,
    semaphore: asyncio.Semaphore | None,
) -> list[BaseCheck]:
    """Host-health checks (issue #31). A disabled family, or an empty list,
    constructs nothing — disabled families never create instruments."""
    host = settings.host
    if not host.enabled:
        return []
    checks: list[BaseCheck] = []
    if host.cpu:
        checks.append(HostCpuCheck(settings, meter, semaphore=semaphore))
    if host.memory:
        checks.append(HostMemoryCheck(settings, meter, semaphore=semaphore))
    if host.load:
        checks.append(HostLoadCheck(settings, meter, semaphore=semaphore))
    for disk in host.disks:
        checks.append(
            HostDiskCheck(
                settings, meter, path=disk.path, target_id=disk.target_id, semaphore=semaphore
            )
        )
    for interface in host.interfaces:
        checks.append(HostNetworkCheck(settings, meter, interface=interface, semaphore=semaphore))
    for process in host.processes:
        checks.append(
            HostProcessCheck(
                settings, meter, process.target_id, process.process_name, semaphore=semaphore
            )
        )
    for service in host.services:
        checks.append(
            HostServiceCheck(
                settings,
                meter,
                service.target_id,
                service.service_name,
                timeout_s=host.service_timeout_s,
                semaphore=semaphore,
            )
        )
    return checks


def _build_network_checks(
    settings: CollectorSettings,
    meter: Meter | None,
    *,
    semaphore: asyncio.Semaphore | None,
) -> list[BaseCheck]:
    """One check per target in each enabled network probe family."""
    checks: list[BaseCheck] = []
    if settings.wifi.enabled:
        checks.append(WifiCheck(settings, meter, semaphore=semaphore))
    if settings.icmp.enabled:
        checks += [
            IcmpCheck(settings, meter, t, semaphore=semaphore) for t in settings.icmp.targets
        ]
    if settings.mtr.enabled:
        checks += [MtrCheck(settings, meter, t, semaphore=semaphore) for t in settings.mtr.targets]
    if settings.tcp.enabled:
        checks += [TcpCheck(settings, meter, t, semaphore=semaphore) for t in settings.tcp.targets]
    if settings.http.enabled:
        checks += [
            HttpCheck(settings, meter, t, semaphore=semaphore) for t in settings.http.targets
        ]
    if settings.dns.enabled:
        checks += [
            DnsCheck(settings, meter, target, record_type, semaphore=semaphore)
            for target in settings.dns.targets
            for record_type in settings.dns.record_types
        ]
    if settings.latency.enabled:
        checks += [
            LatencyCheck(settings, meter, t, semaphore=semaphore) for t in settings.latency.targets
        ]
    return checks


def _build_checks(
    settings: CollectorSettings,
    meter: Meter | None,
    log: structlog.BoundLogger,
    *,
    semaphore: asyncio.Semaphore | None,
    on_heartbeat: Callable[[], None] | None = None,
    publish_heartbeat: Callable[[], Awaitable[None]] | None = None,
) -> list[BaseCheck]:
    """One check per target in each enabled probe family, the enabled host
    checks, plus heartbeat."""
    checks: list[BaseCheck] = [
        _HeartbeatCheck(
            settings,
            meter,
            log,
            semaphore=semaphore,
            on_beat=on_heartbeat,
            publish_heartbeat=publish_heartbeat,
        )
    ]

    checks.extend(_build_network_checks(settings, meter, semaphore=semaphore))
    checks.extend(_build_host_checks(settings, meter, semaphore=semaphore))
    return checks


def _install_uvloop() -> None:
    """Install uvloop as the default event loop policy on Linux, if
    available. A soft dependency: the collector must run correctly without
    it (Windows dev machines, environments where it isn't installed) — see
    `docs/guides/ASYNCIO-OPTIMIZATION.md` §7.
    """
    if sys.platform != "linux":
        return
    try:
        # Imported here, not at module scope, so the collector still starts
        # on platforms/environments without uvloop installed.
        import uvloop  # pylint: disable=import-outside-toplevel

        uvloop.install()
    except ImportError:
        pass


async def _open_spool(
    settings: CollectorSettings, log: structlog.BoundLogger
) -> MetricSpool | None:
    """Open the durable export spool, or `None` if it is disabled or cannot be
    opened. A broken spool degrades to live-only export; it never stops the
    collector, since that would lose live data too."""
    if not settings.spool.enabled:
        log.warning("spool.disabled")
        return None
    path = settings.spool_path()
    try:
        queue = await asyncio.to_thread(
            open_spool_queue,
            path,
            max_bytes=settings.spool.max_bytes,
            max_records=settings.spool.max_records,
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        log.error("spool.unavailable", path=path, error_type=type(exc).__name__)
        return None
    log.info("spool.opened", path=path, records=queue.count())
    return MetricSpool(
        queue,
        site_id=settings.site_id,
        collector_id=settings.collector_id,
        max_age_s=settings.spool.max_age_s,
    )


async def _open_hot_buffer(
    settings: CollectorSettings, log: structlog.BoundLogger
) -> HotBuffer | None:
    """Open the recent-sample buffer, or `None`. It is recall only, so any
    failure costs local history, never delivery."""
    if not settings.hot.enabled:
        return None
    path = settings.hot_path()
    try:
        return await asyncio.to_thread(
            HotBuffer.open_or_rebuild,
            path,
            window_s=settings.hot.window_s,
            map_size_bytes=settings.hot.map_size_bytes,
            max_records=settings.hot.max_records,
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        log.error("hot_buffer.unavailable", path=path, error_type=type(exc).__name__)
        return None


def _replay_policy(settings: CollectorSettings) -> ReplayPolicy:
    return ReplayPolicy(
        batch_size=settings.spool.batch_size,
        poll_interval_s=settings.spool.poll_interval_s,
        initial_backoff_s=settings.backend.retry_backoff_s,
        max_backoff_s=settings.spool.max_backoff_s,
        max_attempts=settings.spool.max_attempts,
    )


@dataclass
class _Export:
    """Metric export, optional metric replay, and durable event delivery."""

    provider: Any
    meter: Meter
    spool: MetricSpool | None = None
    hot: HotBuffer | None = None
    sender: GrpcSender | None = None
    replayer: Replayer | None = None
    events: EventExport | None = None

    @classmethod
    async def open(cls, settings: CollectorSettings, log: structlog.BoundLogger) -> _Export:
        spool = await _open_spool(settings, log)
        hot = await _open_hot_buffer(settings, log)
        provider = build_meter_provider(settings, spool=spool, hot=hot)
        export = cls(provider=provider, meter=get_meter(provider), spool=spool, hot=hot)
        if hot is not None:
            register_hot_metrics(export.meter, hot)
        if spool is not None:
            spool.register_metrics(export.meter)
            export.sender = build_replay_sender(settings)
            export.replayer = Replayer(spool, export.sender, _replay_policy(settings))
        if settings.events_enabled:
            try:
                export.events = await EventExport.open(settings, _replay_policy(settings))
            except Exception as exc:
                log.error("event_spool.unavailable", error_type=type(exc).__name__)
        return export

    async def close(self) -> None:
        # The provider's final flush may still spool, so the spool closes last.
        shutdown_meter_provider(self.provider)
        if self.replayer is not None:
            await asyncio.to_thread(self.replayer.close)
        if self.sender is not None:
            self.sender.close()
        if self.spool is not None:
            await asyncio.to_thread(self.spool.queue.close)
        if self.hot is not None:
            await asyncio.to_thread(self.hot.close)
        if self.events is not None:
            await self.events.close()


def _health_monitor(settings: CollectorSettings, spool: MetricSpool | None) -> HealthMonitor:
    pki_dir = settings.backend.pki_dir
    return HealthMonitor(
        heartbeat_interval_s=HEARTBEAT_INTERVAL_S,
        cycle_s=SCHEDULER_CYCLE_S,
        renew_before_s=settings.backend.renew_before_days * 24 * 60 * 60,
        certificate_remaining_s=lambda: seconds_remaining(pki_dir),
        spool_oldest_age_s=spool.oldest_age_s if spool is not None else None,
        spool_max_age_s=settings.spool.max_age_s,
    )


# Other settings are owned by process-lifetime services such as enrollment,
# the exporter, and the queues. Reject mixed edits as one configuration.
_LIVE_FIELDS = frozenset({
    "scan_level_max", "max_concurrent_probes", "cpu_pool_workers",
    "wifi", "icmp", "mtr", "tcp", "http", "dns", "latency", "host",
})


@dataclass
class _RunningChecks:
    settings: CollectorSettings
    metrics: CheckMetrics
    log: structlog.BoundLogger
    health: HealthMonitor
    publish_heartbeat: Callable[[], Awaitable[None]] | None
    checks: list[BaseCheck] = field(init=False)

    def __post_init__(self) -> None:
        self._activate(self.settings)

    def _activate(self, settings: CollectorSettings) -> None:
        staged = self.metrics.stage()
        checks = _build_checks(
            settings,
            staged.meter,
            self.log,
            semaphore=asyncio.Semaphore(settings.max_concurrent_probes),
            on_heartbeat=self.health.mark_heartbeat,
            publish_heartbeat=self.publish_heartbeat,
        )
        if settings.cpu_pool_workers != self.settings.cpu_pool_workers:
            thread_pool.configure(settings.cpu_pool_workers)
        self.checks = checks
        self.settings = settings
        self.metrics.activate(staged)

    async def reload(self) -> list[BaseCheck] | None:
        try:
            candidate = await asyncio.to_thread(load_settings, require_config_file=True)
        except ConfigError as exc:
            self.log.warning("config.reload_rejected", reason=str(exc))
            return None

        changed = {
            name for name, value in candidate if value != getattr(self.settings, name)
        }
        if not changed:
            return None
        if restart_fields := changed - _LIVE_FIELDS:
            self.log.warning("config.reload_requires_restart", fields=sorted(restart_fields))
            return None

        old_checks = self.checks
        try:
            self._activate(candidate)
        except Exception as exc:
            # Keep the old checks and observations if preparation failed.
            self.log.warning("config.reload_rejected", error_type=type(exc).__name__)
            return None
        await _close_checks(old_checks, self.log)
        self.log.info("config.reloaded", fields=sorted(changed))
        return self.checks


async def main(*, stop_event: asyncio.Event | None = None) -> int | None:
    """Run until stopped. Returns `RESTART_EXIT_CODE` when a renewed
    certificate needs a fresh process to load it, else `None`."""
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"invalid collector configuration: {exc}", file=sys.stderr)
        sys.exit(1)

    _configure_logging(settings.log_level)
    log = structlog.get_logger().bind(collector_id=settings.collector_id, site_id=settings.site_id)

    # Finish or discard a certificate swap a crash interrupted, before
    # anything reads the PKI directory.
    await asyncio.to_thread(recover_pending, settings.backend.pki_dir)
    log.info("pki.enroll.starting")
    await ensure_enrolled(settings)

    export = await _Export.open(settings, log)
    meter = export.meter
    thread_pool.configure(settings.cpu_pool_workers)

    health = _health_monitor(settings, export.spool)
    health.register_metrics(meter)

    running = _RunningChecks(
        settings,
        CheckMetrics(meter),
        log,
        health,
        export.events.publish_heartbeat if export.events is not None else None,
    )

    if stop_event is None:
        stop_event = asyncio.Event()
    _install_shutdown_signals(stop_event)
    reload = CheckReload(running.reload)
    remove_reload_handler = install_sighup_reload(reload.requested.set)
    stop = stop_event
    restart_requested = False

    def _on_renewed() -> None:
        nonlocal restart_requested
        restart_requested = True
        stop.set()

    log.info("collector.started", heartbeat_interval_s=HEARTBEAT_INTERVAL_S)
    try:
        async with asyncio.TaskGroup() as tg:
            tg.create_task(
                run_scheduler(
                    running.checks,
                    cycle_s=SCHEDULER_CYCLE_S,
                    stop_event=stop_event,
                    meter=meter,
                    on_cycle=health.record_cycle,
                    reload=reload,
                ),
                name="scheduler",
            )
            tg.create_task(
                renewal_loop(settings, stop_event=stop_event, on_renewed=_on_renewed),
                name="pki_renewal",
            )
            tg.create_task(loop_latency_watchdog(stop_event=stop_event), name="loop_watchdog")
            if export.replayer is not None:
                tg.create_task(export.replayer.run(stop_event=stop_event), name="spool_replay")
            if export.events is not None:
                tg.create_task(export.events.run(stop_event=stop_event), name="event_replay")
    finally:
        if remove_reload_handler is not None:
            remove_reload_handler()
        await _close_checks(running.checks, log)
        await export.close()
        thread_pool.shutdown()
        log.info("collector.shutdown")
    if restart_requested:
        log.info("collector.restart_for_renewed_certificate", exit_code=RESTART_EXIT_CODE)
        return RESTART_EXIT_CODE
    return None


if __name__ == "__main__":
    _install_uvloop()
    try:
        sys.exit(asyncio.run(main()) or 0)
    except KeyboardInterrupt:
        pass
