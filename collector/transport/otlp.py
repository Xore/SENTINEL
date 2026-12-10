"""OTLP/gRPC metric export — wires an mTLS-secured `OTLPMetricExporter` into
an OpenTelemetry `MeterProvider` for the collector's self-metrics and check
metrics. With a `MetricSpool`, failed exports are kept on disk and replayed
(`collector.transport.spool`, issue #32).
"""
from __future__ import annotations

from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics import Meter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricExporter, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource

import collector
from collector.config import CollectorSettings
from collector.store.hot import HotBuffer, HotBufferExporter
from collector.transport.mtls import load_channel_credentials
from collector.transport.spool import GrpcSender, MetricSpool, SpoolingMetricExporter

METER_NAME = "analyselaptop.collector"

# docs/contracts/METRICS.md's required-attributes table.
SERVICE_NAME = "sentinel-collector"


def build_meter_provider(
    settings: CollectorSettings,
    *,
    spool: MetricSpool | None = None,
    hot: HotBuffer | None = None,
) -> MeterProvider:
    """Build a MeterProvider that exports via OTLP/gRPC with mTLS to `backend.url`.

    With `spool`, an export the hub does not accept is committed to the spool
    instead of being dropped. With `hot`, every batch is also recorded in the
    recent-sample hot buffer.

    Raises `collector.transport.mtls.MtlsCredentialError` if the collector
    has not been enrolled yet (see `collector.pki.enroll.ensure_enrolled`).
    """
    credentials = load_channel_credentials(settings.backend.pki_dir)
    exporter: MetricExporter = OTLPMetricExporter(
        endpoint=settings.backend.url, credentials=credentials
    )
    if spool is not None:
        exporter = SpoolingMetricExporter(exporter, spool)
    if hot is not None:
        # Outermost: every batch is recorded locally whatever its delivery fate.
        exporter = HotBufferExporter(exporter, hot)
    reader = PeriodicExportingMetricReader(exporter)
    # Keep SDK defaults and OTEL_RESOURCE_ATTRIBUTES outside the metric catalog.
    resource = Resource(
        {
            # Dotted "service.name"/"service.version" are standard OTel
            # semantic-convention resource attributes with dedicated
            # promotion handling in the OTLP/Prometheus remote-write path
            # (service.name -> the `job` label, always; also -> the
            # generically-converted `service_name` label when
            # resource_to_telemetry_conversion is enabled — see
            # docs/contracts/METRICS.md's required-attributes table, which
            # specifies the resulting underscored `service_name` label).
            "service.name": SERVICE_NAME,
            "service.version": collector.__version__,
            # Underscored, not OTel's usual dotted resource-attribute style
            # ("collector.id") — Prometheus/VictoriaMetrics label names can't
            # contain dots, and every metric in this project's naming
            # convention (docs/contracts/METRICS.md) uses
            # {collector_id, site_id} as the label names directly (no
            # promotion/sanitization involved). Confirmed via the Phase 1
            # hub integration test: dotted names were silently dropped by
            # the remote-write exporter's resource-to-label conversion
            # instead of being sanitized.
            "collector_id": settings.collector_id,
            "site_id": settings.site_id,
        }
    )
    return MeterProvider(metric_readers=[reader], resource=resource)


def build_replay_sender(settings: CollectorSettings) -> GrpcSender:
    """The sender the spool replayer uses: its own mTLS channel to the same
    `backend.url` the live exporter targets."""
    return GrpcSender(
        settings.backend.url,
        load_channel_credentials(settings.backend.pki_dir),
        timeout_s=settings.spool.send_timeout_s,
    )


def get_meter(provider: MeterProvider) -> Meter:
    return provider.get_meter(METER_NAME)


def shutdown_meter_provider(provider: MeterProvider) -> None:
    provider.shutdown()
