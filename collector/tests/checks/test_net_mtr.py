"""Tests for MTR-style hop tracing (#38)."""
from __future__ import annotations

import socket
import struct
import sys

import pytest
from collector.checks import net_mtr
from collector.checks.net_icmp import _build_echo_request
from collector.checks.net_mtr import (
    ICMP_DEST_UNREACHABLE,
    ICMP_ECHO_REPLY,
    ICMP_TIME_EXCEEDED,
    Hop,
    MtrCheck,
    Trace,
    decode_sequence,
    encode_sequence,
    parse_reply,
    path_changed,
    trace_blocking,
)
from collector.config import ConfigError, load_settings
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

IDENT = 0x4242
DEST = "198.51.100.7"


def _ip(payload: bytes, src: str, proto: int = socket.IPPROTO_ICMP, ihl: int = 5) -> bytes:
    header = struct.pack(
        "!BBHHHBBH4s4s", 0x40 | ihl, 0, 20 + len(payload), 0, 0, 64, proto, 0,
        socket.inet_aton(src), socket.inet_aton(DEST),
    )
    return header + b"\x00" * (ihl * 4 - 20) + payload


def _echo_reply(identifier: int, sequence: int) -> bytes:
    return _ip(struct.pack("!BBHHH", ICMP_ECHO_REPLY, 0, 0, identifier, sequence), DEST)


def _quoting(kind: int, router: str, probe: bytes) -> bytes:
    original = _ip(probe[:8], "192.0.2.10")
    return _ip(struct.pack("!BBHHH", kind, 0, 0, 0, 0) + original, router)


class FakeNetwork:
    """A raw ICMP socket in front of a scripted path. `route[i]` answers TTL
    i+1 with Time Exceeded (None: silent); the destination answers beyond
    it. `drop` lists (round, ttl) probes whose reply is lost."""

    def __init__(self, route, *, unreachable_at=None, drop=(), noise=True):
        self.route = route
        self.unreachable_at = unreachable_at
        self.drop = set(drop)
        self.noise = noise
        self.ttl = 64
        self.queue: list[tuple[bytes, tuple[str, int]]] = []
        self.sent: list[int] = []
        self.closed = False

    def __call__(self):
        return self

    def setsockopt(self, level, option, value):
        assert (level, option) == (socket.IPPROTO_IP, socket.IP_TTL)
        self.ttl = value

    def settimeout(self, _value):
        pass

    def sendto(self, packet, address):
        assert address == (DEST, 0)
        _t, _c, _s, ident, seq = struct.unpack("!BBHHH", packet[:8])
        ttl = self.ttl
        self.sent.append(ttl)
        if self.noise:  # someone else's ping reply on the same raw socket
            self.queue.append((_echo_reply(ident ^ 0xFFFF, seq), ("203.0.113.9", 0)))
        if decode_sequence(seq) in self.drop:
            return
        if self.unreachable_at is not None and ttl >= self.unreachable_at:
            router = self.route[self.unreachable_at - 1]
            self.queue.append((_quoting(ICMP_DEST_UNREACHABLE, router, packet), (router, 0)))
        elif ttl <= len(self.route):
            router = self.route[ttl - 1]
            if router is not None:
                self.queue.append((_quoting(ICMP_TIME_EXCEEDED, router, packet), (router, 0)))
        else:
            self.queue.append((_echo_reply(ident, seq), (DEST, 0)))

    def recvfrom(self, _size):
        if not self.queue:
            raise TimeoutError()
        return self.queue.pop(0)

    def close(self):
        self.closed = True


def _trace(network, *, max_hops=30, probes=3):
    return trace_blocking(
        DEST, identifier=IDENT, max_hops=max_hops, probes=probes, timeout_s=0.5,
        socket_factory=network,
    )


# ------------------------------------------------------------------ parsing


def test_sequence_round_trips():
    for probe_round in range(10):
        for ttl in range(1, 33):
            assert decode_sequence(encode_sequence(probe_round, ttl)) == (probe_round, ttl)


def test_parse_reply_matches_only_our_identifier():
    probe = _build_echo_request(IDENT, encode_sequence(1, 4), b"x")
    exceeded = parse_reply(_quoting(ICMP_TIME_EXCEEDED, "10.0.0.1", probe), IDENT)
    assert exceeded is not None and exceeded.kind == ICMP_TIME_EXCEEDED
    assert decode_sequence(exceeded.sequence) == (1, 4)
    assert parse_reply(_quoting(ICMP_TIME_EXCEEDED, "10.0.0.1", probe), IDENT + 1) is None
    assert parse_reply(_echo_reply(IDENT, 7), IDENT).kind == ICMP_ECHO_REPLY
    assert parse_reply(_echo_reply(IDENT + 1, 7), IDENT) is None


@pytest.mark.parametrize(
    "packet",
    [
        b"",
        b"\x45" + b"\x00" * 10,
        _ip(struct.pack("!BBHHH", 5, 0, 0, 0, 0), "10.0.0.1"),  # redirect: ignored
        _ip(struct.pack("!BBHHH", ICMP_TIME_EXCEEDED, 0, 0, 0, 0) + b"short", "10.0.0.1"),
        # Quoted datagram that is not ICMP (someone's UDP traceroute).
        _ip(
            struct.pack("!BBHHH", ICMP_TIME_EXCEEDED, 0, 0, 0, 0)
            + _ip(b"\x00" * 8, "192.0.2.10", proto=socket.IPPROTO_UDP),
            "10.0.0.1",
        ),
    ],
)
def test_parse_reply_ignores_other_packets(packet):
    assert parse_reply(packet, IDENT) is None


def test_parse_reply_honours_ip_options():
    probe = _build_echo_request(IDENT, encode_sequence(0, 2), b"x")
    original = _ip(probe[:8], "192.0.2.10", ihl=6)
    packet = _ip(struct.pack("!BBHHH", ICMP_TIME_EXCEEDED, 0, 0, 0, 0) + original, "10.0.0.1",
                 ihl=7)
    reply = parse_reply(packet, IDENT)
    assert reply is not None and decode_sequence(reply.sequence) == (0, 2)


# ------------------------------------------------------------------ tracing


def test_trace_reaches_destination_and_stops_probing_past_it():
    network = FakeNetwork(["10.0.0.1", None, "10.0.2.1"])
    trace = _trace(network, max_hops=30, probes=3)

    assert trace.reached
    assert trace.path == ("10.0.0.1", None, "10.0.2.1", DEST)
    assert [h.loss_ratio for h in trace.hops] == [0.0, 1.0, 0.0, 0.0]
    assert all(h.rtt_s is not None and h.rtt_s >= 0 for h in trace.hops if h.loss_ratio < 1)
    # Round 0 probes all 30 TTLs; once TTL 4 reaches it, later rounds stop there.
    assert network.sent.count(30) == 1 and network.sent.count(4) == 3
    assert max(network.sent[30:]) == 4
    assert network.closed


def test_partial_loss_at_a_hop():
    network = FakeNetwork(["10.0.0.1", "10.0.1.1"], drop={(0, 2), (1, 2)})
    trace = _trace(network, probes=3)
    assert trace.hops[1].loss_ratio == pytest.approx(2 / 3)
    assert trace.hops[0].loss_ratio == 0.0


def test_unreached_destination_reports_every_hop():
    network = FakeNetwork(["10.0.0.1"] + [None] * 40)
    trace = _trace(network, max_hops=8, probes=1)
    assert not trace.reached
    assert len(trace.hops) == 8
    assert trace.path == ("10.0.0.1",) + (None,) * 7


def test_destination_unreachable_ends_the_path():
    network = FakeNetwork(["10.0.0.1", "10.0.1.1", "10.0.2.1"], unreachable_at=2)
    trace = _trace(network, probes=2)
    assert not trace.reached
    assert trace.path == ("10.0.0.1", "10.0.1.1")


def test_most_common_responder_names_a_load_balanced_hop():
    hop = Hop(index=3, sent=3, rtts_s=[0.01] * 3, addresses={"10.0.0.9": 1, "10.0.0.2": 2})
    assert hop.address == "10.0.0.2"


@pytest.mark.parametrize(
    ("previous", "current", "changed"),
    [
        (("a", "b", "d"), ("a", "b", "d"), False),
        (("a", None, "d"), ("a", "b", "d"), False),  # silent hop is unknown
        (("a", "b", "d"), ("a", "c", "d"), True),
        (("a", "b", "d"), ("a", "d"), True),
    ],
)
def test_path_change_rules(previous, current, changed):
    assert path_changed(previous, current) is changed


@pytest.mark.skipif(sys.platform != "linux", reason="raw ICMP tracing is Linux-only")
def test_real_trace_to_localhost():
    try:
        trace = trace_blocking("127.0.0.1", identifier=0x5151, max_hops=4, probes=2,
                               timeout_s=1.0)
    except PermissionError:
        pytest.skip("raw sockets need CAP_NET_RAW")
    assert trace.reached and trace.path == ("127.0.0.1",)
    assert trace.hops[0].loss_ratio == 0.0


# ------------------------------------------------------------------ the check


def _settings(**mtr):
    values = {"targets": [{"target_id": "upstream", "host": DEST}], "interval_s": 60}
    values.update(mtr)
    return load_settings(collector_id="node-1", scan_level_max=2, mtr=values)


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _points(reader):
    data = reader.get_metrics_data()
    out: dict[str, list] = {}
    for rm in (data.resource_metrics if data else []):
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                out[metric.name] = sorted(
                    (dict(p.attributes).get("hop", ""), p.value) for p in metric.data.data_points
                )
    return out


def _check(settings, traces, clock=None):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    queue = list(traces)

    def tracer(destination, **_kwargs):
        assert destination == DEST
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    check = MtrCheck(settings, provider.get_meter("t"), settings.mtr.targets[0], tracer=tracer,
                     monotonic=clock or _Clock())
    return check, reader, provider


def _route(*addresses, reached=True):
    return Trace(
        hops=[
            Hop(index=i + 1, sent=3, rtts_s=[] if a is None else [0.001 * (i + 1)] * 3,
                addresses={} if a is None else {a: 3})
            for i, a in enumerate(addresses)
        ],
        reached=reached,
    )


@pytest.fixture(autouse=True)
def _on_linux(monkeypatch):
    monkeypatch.setattr(net_mtr.sys, "platform", "linux")


async def test_per_hop_series_use_the_hop_index_never_the_address():
    check, reader, provider = _check(_settings(), [_route("10.0.0.1", None, DEST)])
    result = await check.run()
    points = _points(reader)
    data = repr(reader.get_metrics_data())
    provider.shutdown()

    assert result.ok and result.labels == {"target_id": "upstream"}
    assert points["sentinel_collector_mtr_hop_loss_ratio"] == [("1", 0.0), ("2", 1.0), ("3", 0.0)]
    assert [h for h, _ in points["sentinel_collector_mtr_hop_rtt_seconds"]] == ["1", "3"]
    assert points["sentinel_collector_mtr_hop_count"] == [("", 3.0)]
    assert points["sentinel_collector_mtr_destination_reached"] == [("", 1.0)]
    assert "10.0.0.1" not in data and DEST not in data


async def test_path_change_is_counted_and_logged(capsys):
    check, reader, provider = _check(
        _settings(),
        [
            _route("10.0.0.1", "10.0.1.1", DEST),
            _route("10.0.0.1", None, DEST),  # silent hop: not a change
            _route("10.0.0.1", "10.9.9.9", DEST),  # rerouted behind the silent hop
            _route("10.0.0.1", "10.9.9.9", DEST),  # the new route is the baseline now
            _route("10.0.0.1", "10.9.9.9", "10.5.5.5", DEST, reached=False),  # unreached: ignored
        ],
    )
    results = [await check.run() for _ in range(5)]
    points = _points(reader)
    provider.shutdown()

    assert [r.metrics.get("mtr_path_changed") for r in results] == [None, None, 1.0, None, None]
    assert points["sentinel_collector_mtr_path_changes_total"] == [("", 1)]
    assert "mtr.path_changed" in capsys.readouterr().out


async def test_unreached_target_reports_no_hop_count():
    check, reader, provider = _check(_settings(), [_route("10.0.0.1", None, reached=False)])
    result = await check.run()
    points = _points(reader)
    provider.shutdown()
    assert not result.ok
    assert points["sentinel_collector_mtr_destination_reached"] == [("", 0.0)]
    assert "sentinel_collector_mtr_hop_count" not in points


async def test_failed_trace_clears_the_series():
    check, reader, provider = _check(
        _settings(), [_route("10.0.0.1", DEST), PermissionError("raw socket")]
    )
    await check.run()
    result = await check.run()
    points = _points(reader)
    provider.shutdown()
    assert not result.ok and result.error == "upstream: PermissionError"
    assert not points


async def test_stale_trace_stops_reporting():
    clock = _Clock()
    check, reader, provider = _check(_settings(interval_s=60), [_route(DEST)], clock)
    await check.run()
    clock.now += 121
    points = _points(reader)
    provider.shutdown()
    assert not points


async def test_unsupported_platform(monkeypatch):
    monkeypatch.setattr(net_mtr.sys, "platform", "win32")
    check, _reader, provider = _check(_settings(), [])
    result = await check.run()
    provider.shutdown()
    assert not result.ok


def test_identifier_differs_from_the_plain_icmp_check():
    from collector.checks.net_icmp import (
        target_identifier,  # pylint: disable=import-outside-toplevel
    )

    check, _reader, provider = _check(_settings(), [])
    provider.shutdown()
    assert check._identifier != target_identifier(DEST)  # pylint: disable=protected-access


@pytest.mark.parametrize(
    "mtr",
    [
        {"max_hops": 33},
        {"probes_per_hop": 11},
        {"interval_s": 30},
        {"targets": ["10.0.0.1"]},  # a bare host has no target_id label
        {"targets": [{"target_id": f"t{i}", "host": "192.0.2.1"} for i in range(9)]},
        {"targets": [{"target_id": "a", "host": "2001:db8::1"}]},
    ],
)
def test_config_bounds(mtr):
    with pytest.raises(ConfigError):
        load_settings(collector_id="node-1", mtr=mtr)
