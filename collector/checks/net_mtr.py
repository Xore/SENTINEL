"""MTR-style hop tracing (net_mtr, #38): native raw-ICMP TTL-exceeded
tracing to each configured target, with per-hop RTT and loss. No external
`mtr`/`traceroute` binary. Requires `CAP_NET_RAW` (or root); Linux only.

How a trace runs. Each probe *round* sends one ICMP echo request for every
TTL from 1 to the current hop limit at once, then collects replies for
`mtr.timeout_s`:

* `Time Exceeded` (type 11) from a router: the hop at that TTL;
* `Destination Unreachable` (type 3): the path ends at that TTL;
* `Echo Reply` from the destination: reached. Later rounds stop at the
  first TTL that reached it.

A reply is matched to its probe by the echo identifier and sequence that
the router quotes back (or the echo reply carries), so concurrent traces and
the plain ICMP check never steal each other's replies. The sequence encodes
`(round, ttl)`. One round costs one timeout, not one per hop.

Label policy (recorded in METRICS.md "Phase C6 MTR families"): the per-hop
label is the hop **index**, bounded by `mtr.max_hops`. A hop **address**
is unbounded and never becomes a label. Route changes are counted instead,
and the hop list appears only in the `mtr.path_changed` log line.

Intermediate routers often rate-limit Time Exceeded replies, so loss at a
middle hop with none at the destination is not forward loss — the classic
mtr caveat, and why path comparison treats a silent hop as unknown.
"""
from __future__ import annotations

import asyncio
import socket
import struct
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

import structlog
from opentelemetry.metrics import CallbackOptions, Meter, Observation

from collector.checks import BaseCheck, CheckResult
from collector.checks.net_icmp import (
    _build_echo_request,
    resolve_ipv4,
    target_identifier,
)
from collector.config import CollectorSettings, IcmpTarget
from collector.utils.thread_pool import run_in_thread

log = structlog.get_logger()

ICMP_ECHO_REPLY = 0
ICMP_DEST_UNREACHABLE = 3
ICMP_TIME_EXCEEDED = 11
_SEQ_TTL_BITS = 6  # TTL <= MTR_MAX_HOPS (32) fits in 6 bits


def encode_sequence(probe_round: int, ttl: int) -> int:
    return ((probe_round << _SEQ_TTL_BITS) | ttl) & 0xFFFF


def decode_sequence(sequence: int) -> tuple[int, int]:
    return sequence >> _SEQ_TTL_BITS, sequence & ((1 << _SEQ_TTL_BITS) - 1)


@dataclass(frozen=True)
class IcmpReply:
    kind: int  # ICMP_ECHO_REPLY / ICMP_TIME_EXCEEDED / ICMP_DEST_UNREACHABLE
    sequence: int


def _icmp_header(packet: bytes) -> tuple[int, bytes] | None:
    """`(icmp_type, rest)` of an IPv4 datagram carrying ICMP, or `None`."""
    if len(packet) < 28:
        return None
    ihl = (packet[0] & 0x0F) * 4
    if ihl < 20 or len(packet) < ihl + 8:
        return None
    return packet[ihl], packet[ihl:]


def _quoted_probe(inner: bytes, identifier: int) -> int | None:
    """The sequence of our echo request quoted inside an ICMP error."""
    quoted = _icmp_header(inner)
    if quoted is None or inner[9] != socket.IPPROTO_ICMP:
        return None
    o_type, _o_code, _o_sum, o_id, o_seq = struct.unpack("!BBHHH", quoted[1][:8])
    return o_seq if o_type == 8 and o_id == identifier else None


def parse_reply(packet: bytes, identifier: int) -> IcmpReply | None:
    """Our probe's reply inside a raw IPv4 datagram, or `None` for anything
    else (another process's ICMP, truncated or malformed packets)."""
    header = _icmp_header(packet)
    if header is None:
        return None
    icmp_type, icmp = header
    _type, _code, _sum, field1, field2 = struct.unpack("!BBHHH", icmp[:8])
    if icmp_type == ICMP_ECHO_REPLY:
        return IcmpReply(ICMP_ECHO_REPLY, field2) if field1 == identifier else None
    if icmp_type not in (ICMP_TIME_EXCEEDED, ICMP_DEST_UNREACHABLE):
        return None
    sequence = _quoted_probe(icmp[8:], identifier)
    return None if sequence is None else IcmpReply(icmp_type, sequence)


@dataclass
class Hop:
    index: int
    sent: int = 0
    rtts_s: list[float] = field(default_factory=list)
    addresses: dict[str, int] = field(default_factory=dict)

    @property
    def loss_ratio(self) -> float:
        return 1.0 - len(self.rtts_s) / self.sent if self.sent else 1.0

    @property
    def rtt_s(self) -> float | None:
        return sum(self.rtts_s) / len(self.rtts_s) if self.rtts_s else None

    @property
    def address(self) -> str | None:
        """The address that answered most often at this TTL (load-balanced
        paths can answer from more than one)."""
        if not self.addresses:
            return None
        return max(sorted(self.addresses), key=lambda a: self.addresses[a])


@dataclass
class Trace:
    hops: list[Hop]
    reached: bool

    @property
    def path(self) -> tuple[str | None, ...]:
        return tuple(hop.address for hop in self.hops)


SocketFactory = Callable[[], socket.socket]


def _raw_icmp_socket() -> socket.socket:
    return socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)


class _Tracer:  # pylint: disable=too-many-instance-attributes
    """One trace's state: what was sent at which TTL, and what came back."""

    def __init__(
        self,
        sock: socket.socket,
        *,
        destination_ip: str,
        identifier: int,
        max_hops: int,
        clock: Callable[[], float],
    ) -> None:
        self.sock = sock
        self.destination_ip = destination_ip
        self.identifier = identifier
        self.clock = clock
        self.hops = {ttl: Hop(ttl) for ttl in range(1, max_hops + 1)}
        self.limit = max_hops
        self.reached_ttl: int | None = None
        self.ended_ttl: int | None = None  # a Destination Unreachable ends the path

    def send_round(self, probe_round: int) -> dict[int, float]:
        sent_at: dict[int, float] = {}
        for ttl in range(1, self.limit + 1):
            packet = _build_echo_request(
                self.identifier, encode_sequence(probe_round, ttl), b"sentinel-mtr"
            )
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, ttl)
            sent_at[ttl] = self.clock()
            self.sock.sendto(packet, (self.destination_ip, 0))
            self.hops[ttl].sent += 1
        return sent_at

    def _accept(
        self,
        data: bytes,
        source: str,
        *,
        probe_round: int,
        sent_at: dict[int, float],
        pending: set[int],
    ) -> None:
        reply = parse_reply(data, self.identifier)
        if reply is None:
            return
        reply_round, ttl = decode_sequence(reply.sequence)
        if reply_round != probe_round or ttl not in pending:
            return  # a late reply from an earlier round, or a duplicate
        pending.discard(ttl)
        hop = self.hops[ttl]
        hop.rtts_s.append(self.clock() - sent_at[ttl])
        hop.addresses[source] = hop.addresses.get(source, 0) + 1
        if reply.kind == ICMP_ECHO_REPLY and source == self.destination_ip:
            self.reached_ttl = min(ttl, self.reached_ttl or ttl)
        elif reply.kind == ICMP_DEST_UNREACHABLE:
            self.ended_ttl = min(ttl, self.ended_ttl or ttl)

    def collect_round(self, probe_round: int, sent_at: dict[int, float], timeout_s: float) -> None:
        deadline = self.clock() + timeout_s
        pending = set(sent_at)
        while pending:
            remaining = deadline - self.clock()
            if remaining <= 0:
                return
            self.sock.settimeout(remaining)
            try:
                data, address = self.sock.recvfrom(2048)
            except TimeoutError:
                return
            self._accept(
                data, address[0], probe_round=probe_round, sent_at=sent_at, pending=pending
            )
        stop = self.reached_ttl or self.ended_ttl
        if stop is not None:
            self.limit = min(self.limit, stop)

    def result(self, max_hops: int) -> Trace:
        stop = self.reached_ttl or self.ended_ttl
        if stop is not None:
            self.limit = min(self.limit, stop)
        last = min(self.limit, stop or max_hops)
        return Trace(
            hops=[self.hops[t] for t in range(1, last + 1)], reached=self.reached_ttl is not None
        )


def trace_blocking(
    destination_ip: str,
    *,
    identifier: int,
    max_hops: int,
    probes: int,
    timeout_s: float,
    socket_factory: SocketFactory = _raw_icmp_socket,
    clock: Callable[[], float] = time.monotonic,
) -> Trace:
    """Run one trace. Blocking: call it off the event loop."""
    sock = socket_factory()
    try:
        tracer = _Tracer(
            sock, destination_ip=destination_ip, identifier=identifier, max_hops=max_hops,
            clock=clock,
        )
        for probe_round in range(probes):
            tracer.collect_round(probe_round, tracer.send_round(probe_round), timeout_s)
            stop = tracer.reached_ttl or tracer.ended_ttl
            if stop is not None:
                tracer.limit = min(tracer.limit, stop)
        return tracer.result(max_hops)
    finally:
        sock.close()


def path_changed(previous: tuple[str | None, ...], current: tuple[str | None, ...]) -> bool:
    """A different route: another hop count, or a hop that answered from a
    different address. A silent hop (`None`, often ICMP rate limiting) on
    either side is unknown, not a change."""
    if len(previous) != len(current):
        return True
    pairs = zip(previous, current, strict=True)
    return any(a is not None and b is not None and a != b for a, b in pairs)


class MtrCheck(BaseCheck):  # pylint: disable=too-many-instance-attributes
    """One target's hop trace."""

    name = "net_mtr"
    scan_level = 2  # sends probes into the network path, beyond the target

    def __init__(
        self,
        config: CollectorSettings,
        meter: Meter | None,
        target: IcmpTarget,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        tracer: Callable[..., Trace] = trace_blocking,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        super().__init__(config, meter, semaphore=semaphore)
        self.target = target
        self.interval_s = float(config.mtr.interval_s)
        # Distinct from the plain ICMP check's identifier for the same host.
        self._identifier = target_identifier(f"mtr:{target.host}")
        self._monotonic = monotonic
        self._tracer = tracer
        self._trace: Trace | None = None
        self._traced_at: float | None = None
        self._baseline: tuple[str | None, ...] | None = None
        self._labels = {"target_id": target.target_id}
        self._path_changes = (
            meter.create_counter(
                "sentinel_collector_mtr_path_changes_total",
                description="Times the traced route to the target changed",
                unit="1",
            )
            if meter is not None
            else None
        )
        if meter is not None:
            self._register(meter)

    def is_enabled(self) -> bool:
        return super().is_enabled() and self.config.mtr.enabled

    # -------------------------------------------------------------- gauges

    def _current(self) -> Trace | None:
        if self._trace is None or self._traced_at is None:
            return None
        if self._monotonic() - self._traced_at > 2 * self.interval_s:
            return None
        return self._trace

    def _per_hop(
        self, pick: Callable[[Hop], float | None]
    ) -> Callable[[CallbackOptions], Iterable[Observation]]:
        def callback(_options: CallbackOptions) -> Iterable[Observation]:
            trace = self._current()
            if trace is None:
                return []
            observations = []
            for hop in trace.hops:
                value = pick(hop)
                if value is not None:
                    observations.append(
                        Observation(value, {**self._labels, "hop": str(hop.index)})
                    )
            return observations

        return callback

    def _per_target(
        self, pick: Callable[[Trace], float | None]
    ) -> Callable[[CallbackOptions], Iterable[Observation]]:
        def callback(_options: CallbackOptions) -> Iterable[Observation]:
            trace = self._current()
            value = None if trace is None else pick(trace)
            return [] if value is None else [Observation(value, self._labels)]

        return callback

    def _register(self, meter: Meter) -> None:
        meter.create_observable_gauge(
            "sentinel_collector_mtr_hop_rtt_seconds",
            callbacks=[self._per_hop(lambda hop: hop.rtt_s)],
            description="Mean round-trip time to the hop at this TTL",
            unit="s",
        )
        meter.create_observable_gauge(
            "sentinel_collector_mtr_hop_loss_ratio",
            callbacks=[self._per_hop(lambda hop: hop.loss_ratio)],
            description="Share of probes the hop at this TTL did not answer",
            unit="1",
        )
        meter.create_observable_gauge(
            "sentinel_collector_mtr_destination_reached",
            callbacks=[self._per_target(lambda trace: 1.0 if trace.reached else 0.0)],
            description="1 when the trace reached the target",
            unit="1",
        )
        meter.create_observable_gauge(
            "sentinel_collector_mtr_hop_count",
            callbacks=[
                self._per_target(lambda trace: float(len(trace.hops)) if trace.reached else None)
            ],
            description="Hops to the target (reported only when it was reached)",
            unit="1",
        )

    # -------------------------------------------------------------- run

    def _note_path(self, trace: Trace) -> bool:
        """Compare a reached trace with the baseline route: the last address
        known at every hop. A hop that is silent this time keeps its known
        address, so a reroute behind a rate-limited hop is still caught."""
        if not trace.reached:
            return False
        baseline = self._baseline
        if baseline is None:
            self._baseline = trace.path
            return False
        changed = path_changed(baseline, trace.path)
        if changed:
            log.info(
                "mtr.path_changed",
                target_id=self.target.target_id,
                previous=[a or "*" for a in baseline],
                current=[a or "*" for a in trace.path],
            )
            if self._path_changes is not None:
                self._path_changes.add(1, attributes=self._labels)
            self._baseline = trace.path
        else:
            merged = zip(baseline, trace.path, strict=True)
            self._baseline = tuple(new if new is not None else old for old, new in merged)
        return changed

    async def run(self) -> CheckResult:
        if sys.platform != "linux":
            return CheckResult(ok=False, error=f"unsupported platform: {sys.platform}")
        mtr = self.config.mtr
        try:
            destination = await resolve_ipv4(self.target.host, timeout_s=mtr.timeout_s * 2)
            trace = await run_in_thread(
                self._tracer,
                destination,
                identifier=self._identifier,
                max_hops=mtr.max_hops,
                probes=mtr.probes_per_hop,
                timeout_s=mtr.timeout_s,
            )
        except Exception as exc:  # BaseCheck.run() must never raise
            self._trace = None
            log.warning(
                "check.degraded", check=self.name, target_id=self.target.target_id,
                error_type=type(exc).__name__,
            )
            return CheckResult(
                ok=False, labels=self._labels,
                error=f"{self.target.target_id}: {type(exc).__name__}",
            )

        changed = self._note_path(trace)
        self._trace, self._traced_at = trace, self._monotonic()
        metrics = {
            "mtr_destination_reached": 1.0 if trace.reached else 0.0,
            "mtr_hops": float(len(trace.hops)),
        }
        if changed:
            metrics["mtr_path_changed"] = 1.0
        if not trace.reached:
            return CheckResult(
                ok=False, metrics=metrics, labels=self._labels,
                error=f"{self.target.target_id}: destination not reached",
            )
        return CheckResult(ok=True, metrics=metrics, labels=self._labels)
