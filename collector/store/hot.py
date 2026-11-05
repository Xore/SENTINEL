"""Hot ring buffer: the last 30 minutes of exported metric samples (#35).

An LMDB environment under `<data_dir>/hot.lmdb` holding one record per
exported data point, keyed by time, so an on-site engineer can see what the
collector measured recently without the hub:

    python -m collector.store.hot --metric sentinel_collector_icmp_loss_ratio

It is recall only. Outage durability belongs to the SQLite export spool
(`collector.transport.spool`); losing this buffer loses nothing the hub
needs, so a buffer that cannot be opened is rebuilt, and a write that fails
is dropped without ever failing the export it rides along with.

Bounds — every write enforces all three:

* time: records older than `window_s` are pruned;
* count: at most `max_records` records, oldest evicted first;
* bytes: the LMDB map is fixed at `map_size_bytes`; when it is full the
  oldest half of the records is dropped until the write fits.

Keys are `(time_unix_nano, sequence)` packed big-endian, so LMDB's byte
order is time order and pruning walks from the first key. Values are compact
JSON: metric name, unit, kind, the point's own attributes (already bounded
by the metric contract; resource identity is not repeated per record), and
the value — or count/sum/min/max for histograms.

Opened with `metasync=False`: a system crash can lose the last commit but
never the database's integrity, and the buffer costs one fsync per export
interval on an SD card.
"""
from __future__ import annotations

import argparse
import contextlib
import itertools
import json
import os
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import lmdb
import structlog
from opentelemetry.metrics import CallbackOptions, Meter, Observation
from opentelemetry.sdk.metrics.export import (
    Gauge,
    Histogram,
    MetricExporter,
    MetricExportResult,
    MetricsData,
    Sum,
)

log = structlog.get_logger()

_KEY = struct.Struct(">QI")
_MAX_VALUE_BYTES = 4096
_LMDB_FILES = ("data.mdb", "lock.mdb")


@dataclass(frozen=True)
class Sample:
    time_unix_nano: int
    name: str
    unit: str
    kind: str
    attributes: dict[str, str]
    value: float | None = None
    count: int | None = None
    sum: float | None = None
    min: float | None = None
    max: float | None = None

    def to_json(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


def _encode(sample: Sample) -> bytes:
    body: dict[str, Any] = {
        "n": sample.name,
        "u": sample.unit,
        "k": sample.kind,
        "a": sample.attributes,
    }
    for short, value in (
        ("v", sample.value),
        ("c", sample.count),
        ("s", sample.sum),
        ("mn", sample.min),
        ("mx", sample.max),
    ):
        if value is not None:
            body[short] = value
    return json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _decode(key: bytes, value: bytes) -> Sample | None:
    try:
        timestamp, _seq = _KEY.unpack(key)
        body = json.loads(value)
        return Sample(
            time_unix_nano=timestamp,
            name=body["n"],
            unit=body.get("u", ""),
            kind=body["k"],
            attributes=dict(body.get("a", {})),
            value=body.get("v"),
            count=body.get("c"),
            sum=body.get("s"),
            min=body.get("mn"),
            max=body.get("mx"),
        )
    except (struct.error, ValueError, KeyError, TypeError):
        return None  # an unreadable record is skipped, never fatal


def samples_from(metrics_data: MetricsData) -> Iterator[Sample]:
    """Flatten an SDK export batch into samples. Unknown point types are
    skipped rather than guessed at."""
    for resource_metrics in metrics_data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                data = metric.data
                kind = (
                    "gauge" if isinstance(data, Gauge)
                    else "sum" if isinstance(data, Sum)
                    else "histogram" if isinstance(data, Histogram)
                    else None
                )
                if kind is None:
                    continue
                for point in data.data_points:
                    attributes = {str(k): str(v) for k, v in (point.attributes or {}).items()}
                    if kind == "histogram":
                        yield Sample(
                            time_unix_nano=point.time_unix_nano,
                            name=metric.name,
                            unit=metric.unit or "",
                            kind=kind,
                            attributes=attributes,
                            count=point.count,
                            sum=point.sum,
                            min=point.min,
                            max=point.max,
                        )
                    else:
                        yield Sample(
                            time_unix_nano=point.time_unix_nano,
                            name=metric.name,
                            unit=metric.unit or "",
                            kind=kind,
                            attributes=attributes,
                            value=point.value,
                        )


class HotBuffer:
    """The LMDB ring. Thread-safe: writes come from the SDK's export
    thread, reads from the telemetry callback or another process."""

    def __init__(
        self,
        path: str,
        *,
        window_s: float = 30 * 60,
        map_size_bytes: int = 64 * 1024 * 1024,
        max_records: int = 200_000,
        readonly: bool = False,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self._window_ns = int(window_s * 1e9)
        self._max_records = max_records
        self._clock = clock
        self._seq = itertools.count()
        self._lock = threading.Lock()
        self._env = lmdb.open(
            path,
            map_size=map_size_bytes,
            subdir=True,
            readonly=readonly,
            create=not readonly,
            max_dbs=0,
            metasync=False,
            sync=True,
            lock=True,
            readahead=False,
            meminit=False,
        )

    @classmethod
    def open_or_rebuild(cls, path: str, **kwargs: Any) -> HotBuffer:
        """Open the buffer, recreating it if the existing one is unusable."""
        os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
        try:
            return cls(path, **kwargs)
        except lmdb.Error as exc:
            log.warning("hot_buffer.rebuilt", reason=type(exc).__name__)
            # Remove only LMDB's own files: a misconfigured `hot.path` must
            # never cost anything else in that directory.
            for name in _LMDB_FILES:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(os.path.join(path, name))
            return cls(path, **kwargs)

    # -------------------------------------------------------------- write

    def _now_ns(self) -> int:
        return int(self._clock() * 1e9)

    def _prune(self, txn: lmdb.Transaction, cutoff_ns: int) -> int:
        removed = 0
        cursor = txn.cursor()
        if not cursor.first():
            return 0
        entries = txn.stat()["entries"]
        while True:
            timestamp, _ = _KEY.unpack(cursor.key())
            if timestamp >= cutoff_ns and entries - removed <= self._max_records:
                break
            if not cursor.delete():
                break
            removed += 1
            if cursor.key() == b"":
                break
        return removed

    def _drop_oldest_half(self) -> None:
        with self._env.begin(write=True) as txn:
            target = txn.stat()["entries"] // 2
            cursor = txn.cursor()
            if cursor.first():
                for _ in range(target):
                    if not cursor.delete() or cursor.key() == b"":
                        break

    def append(self, samples: list[Sample]) -> int:
        """Store `samples` and enforce the bounds. Returns how many were
        stored. Blocking."""
        rows = []
        for sample in samples:
            value = _encode(sample)
            if len(value) > _MAX_VALUE_BYTES:
                continue  # never let one odd point crowd out the window
            rows.append((_KEY.pack(sample.time_unix_nano, next(self._seq) & 0xFFFFFFFF), value))
        with self._lock:
            while True:
                try:
                    with self._env.begin(write=True) as txn:
                        for key, value in rows:
                            txn.put(key, value, overwrite=True)
                        self._prune(txn, self._now_ns() - self._window_ns)
                    return len(rows)
                except lmdb.MapFullError:
                    # Page fragmentation means freed space is not all usable
                    # at once; keep halving until the batch fits. A batch
                    # that does not fit an empty map is too big to keep.
                    if self.count() == 0:
                        raise
                    self._drop_oldest_half()

    # -------------------------------------------------------------- read

    def query(
        self,
        *,
        name: str | None = None,
        since_ns: int | None = None,
        limit: int | None = None,
    ) -> list[Sample]:
        """Samples in time order, optionally for one metric and/or since a
        time (default: the whole window)."""
        start = since_ns if since_ns is not None else self._now_ns() - self._window_ns
        result: list[Sample] = []
        with self._env.begin() as txn:
            cursor = txn.cursor()
            if not cursor.set_range(_KEY.pack(max(start, 0), 0)):
                return result
            for key, value in cursor:
                sample = _decode(key, value)
                if sample is None or (name is not None and sample.name != name):
                    continue
                result.append(sample)
                if limit is not None and len(result) >= limit:
                    break
        return result

    def latest(self) -> dict[tuple[str, tuple[tuple[str, str], ...]], Sample]:
        """The newest sample of every series in the window."""
        newest: dict[tuple[str, tuple[tuple[str, str], ...]], Sample] = {}
        for sample in self.query():
            newest[(sample.name, tuple(sorted(sample.attributes.items())))] = sample
        return newest

    def count(self) -> int:
        return int(self._env.stat()["entries"])

    def used_bytes(self) -> int:
        info, st = self._env.info(), self._env.stat()
        return int((info["last_pgno"] + 1) * st["psize"])

    def close(self) -> None:
        self._env.close()


class HotBufferExporter(MetricExporter):
    """Records every export batch into the hot buffer, then delegates. A
    recording failure is logged and counted, never propagated: recall must
    not cost a single delivered sample."""

    def __init__(self, inner: MetricExporter, buffer: HotBuffer) -> None:
        super().__init__(
            preferred_temporality=inner._preferred_temporality,  # pylint: disable=protected-access
            preferred_aggregation=inner._preferred_aggregation,  # pylint: disable=protected-access
        )
        self._inner = inner
        self._buffer = buffer
        self.write_failures = 0

    def export(
        self, metrics_data: MetricsData, timeout_millis: float = 10_000, **kwargs: Any
    ) -> MetricExportResult:
        try:
            self._buffer.append(list(samples_from(metrics_data)))
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.write_failures += 1
            log.warning("hot_buffer.write_failed", error_type=type(exc).__name__)
        return self._inner.export(metrics_data, timeout_millis=timeout_millis, **kwargs)

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        return self._inner.force_flush(timeout_millis=timeout_millis)

    def shutdown(self, timeout_millis: float = 30_000, **kwargs: Any) -> None:
        self._inner.shutdown(timeout_millis=timeout_millis, **kwargs)


def register_metrics(meter: Meter, buffer: HotBuffer) -> None:
    """`sentinel_collector_hot_buffer_records` / `_bytes` gauges."""

    def _gauge(fn: Callable[[], float]) -> Callable[[CallbackOptions], list[Observation]]:
        def callback(_options: CallbackOptions) -> list[Observation]:
            try:
                return [Observation(fn())]
            except lmdb.Error:
                return []

        return callback

    meter.create_observable_gauge(
        "sentinel_collector_hot_buffer_records",
        callbacks=[_gauge(lambda: float(buffer.count()))],
        description="Samples held in the recent-sample hot buffer",
        unit="1",
    )
    meter.create_observable_gauge(
        "sentinel_collector_hot_buffer_bytes",
        callbacks=[_gauge(lambda: float(buffer.used_bytes()))],
        description="Bytes used by the recent-sample hot buffer",
        unit="By",
    )


# ------------------------------------------------------------------ CLI


def _format(sample: Sample) -> str:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(sample.time_unix_nano / 1e9))
    labels = ",".join(f'{k}="{v}"' for k, v in sorted(sample.attributes.items()))
    series = f"{sample.name}{{{labels}}}" if labels else sample.name
    if sample.kind == "histogram":
        reading = f"count={sample.count} sum={sample.sum}"
    else:
        reading = f"{sample.value}"
    return f"{stamp}  {series}  {reading}"


def main(argv: list[str] | None = None) -> int:
    """Print the recent samples on this collector, read-only."""
    from collector.config import (  # pylint: disable=import-outside-toplevel
        ConfigError,
        load_settings,
    )

    parser = argparse.ArgumentParser(
        prog="python -m collector.store.hot",
        description="Show what this collector measured recently (the hot buffer).",
    )
    parser.add_argument("--path", help="hot buffer directory (default: from collector config)")
    parser.add_argument("--metric", help="only this metric name")
    parser.add_argument("--minutes", type=float, default=None, help="only the last N minutes")
    parser.add_argument("--latest", action="store_true", help="newest sample per series only")
    parser.add_argument("--json", action="store_true", help="one JSON object per line")
    args = parser.parse_args(argv)

    path = args.path
    if path is None:
        try:
            path = load_settings(collector_id="local-reader").hot_path()
        except ConfigError as exc:
            print(f"invalid collector configuration: {exc}", file=sys.stderr)
            return 1
    if not os.path.isdir(path):
        print(f"no hot buffer at {path}", file=sys.stderr)
        return 1
    buffer = HotBuffer(path, readonly=True, window_s=HOT_READ_WINDOW_S)
    try:
        since = None if args.minutes is None else int((time.time() - args.minutes * 60) * 1e9)
        samples = buffer.query(name=args.metric, since_ns=since)
        if args.latest:
            samples = sorted(
                (s for s in buffer.latest().values() if args.metric in (None, s.name)),
                key=lambda s: (s.name, sorted(s.attributes.items())),
            )
    finally:
        buffer.close()
    for sample in samples:
        print(json.dumps(sample.to_json(), sort_keys=True) if args.json else _format(sample))
    return 0


# The reader shows whatever is stored; the writer enforces the window.
HOT_READ_WINDOW_S = 24 * 60 * 60

if __name__ == "__main__":
    sys.exit(main())
