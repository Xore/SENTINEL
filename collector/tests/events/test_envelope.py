"""Producer-side rules for the durable event envelope (EVENTS.md, schema v1)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from collector.events import EventEnvelope, EventEnvelopeError, Producer, canonical_json

EVENT_ID = "5b7e2f1a-9c3d-4e8f-a1b2-c3d4e5f6a7b8"
WHEN = datetime(2026, 12, 1, 10, 0, 0, 123456, tzinfo=UTC)


def _envelope(**overrides: Any) -> EventEnvelope:
    kwargs: dict[str, Any] = {
        "event_type": "anomaly.detected",
        "site_id": "site-a",
        "payload": {"score": 3},
        "occurred_at": WHEN,
        "observed_at": WHEN,
        "event_id": EVENT_ID,
    }
    kwargs.update(overrides)
    return EventEnvelope.create(**kwargs)


def _raw(**overrides: Any) -> dict[str, Any]:
    obj = _envelope().to_dict()
    obj.update(overrides)
    return obj


# --- construction and serialization ----------------------------------------


def test_create_generates_a_v4_event_id_and_idempotency_key_equals_it() -> None:
    envelope = EventEnvelope.create(
        event_type="rca.result",
        site_id="site-a",
        payload={},
        occurred_at=WHEN,
    )
    assert envelope.event_id[14] == "4"
    assert envelope.idempotency_key == envelope.event_id


def test_content_sha256_is_sha256_of_the_rfc8785_payload() -> None:
    payload = {"b": 2, "a": [1, "x"]}
    envelope = _envelope(payload=payload)
    expected = hashlib.sha256(b'{"a":[1,"x"],"b":2}').hexdigest()
    assert envelope.content_sha256 == expected


def test_content_sha256_ignores_member_order_but_not_values() -> None:
    first = _envelope(payload={"a": 1, "b": 2})
    reordered = _envelope(payload={"b": 2, "a": 1})
    changed = _envelope(payload={"a": 1, "b": 3})
    assert first.content_sha256 == reordered.content_sha256
    assert first.content_sha256 != changed.content_sha256


def test_serialization_is_deterministic_and_round_trips() -> None:
    envelope = _envelope(
        tenant_id="tenant-a",
        collector_id="collector-01",
        correlation_id="0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b",
        producer=Producer(service="collector", version="2.0.0"),
        observed_at=WHEN + timedelta(seconds=2),
    )
    data = envelope.to_json_bytes()
    assert data == envelope.to_json_bytes()
    assert EventEnvelope.from_json_bytes(data) == envelope


def test_timestamps_are_rfc3339_utc_with_z() -> None:
    obj = _envelope().to_dict()
    assert obj["occurred_at"] == "2026-12-01T10:00:00.123456Z"


def test_non_utc_aware_datetime_is_rejected_rather_than_converted() -> None:
    cet = timezone(timedelta(hours=1))
    local = datetime(2026, 12, 1, 11, 0, 0, 123456, tzinfo=cet)
    with pytest.raises(EventEnvelopeError, match="must be in UTC"):
        _envelope(occurred_at=local)


@pytest.mark.parametrize(
    "bad",
    [
        datetime(2026, 12, 1, 10, 0, 0),  # naive
        datetime(999, 12, 1, tzinfo=UTC),  # year is not four digits
        "2026-12-01T10:00:00Z",  # not a datetime
    ],
)
def test_timestamps_must_be_aware_utc_datetimes(bad: Any) -> None:
    with pytest.raises(EventEnvelopeError):
        _envelope(occurred_at=bad)


# --- identity and field rules ---------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"event_id": "5B7E2F1A-9C3D-4E8F-A1B2-C3D4E5F6A7B8"},  # upper-case
        {"event_id": "5b7e2f1a-9c3d-1e8f-a1b2-c3d4e5f6a7b8"},  # version 1
        {"event_id": "not-a-uuid"},
        {"site_id": "Site-A"},
        {"site_id": "a" * 64},
        {"site_id": "site-a\n"},  # regex `$` must not accept a trailing newline
        {"collector_id": ""},
        {"tenant_id": "bad_tenant"},
        {"event_type": "anomaly"},
        {"event_type": "x" * 130},
        {"correlation_id": "nope"},
    ],
)
def test_identifier_rules_reject_out_of_contract_values(overrides: dict[str, Any]) -> None:
    with pytest.raises(EventEnvelopeError):
        _envelope(**overrides)


def test_producer_fields_are_bounded() -> None:
    with pytest.raises(EventEnvelopeError, match="producer.version"):
        Producer(service="collector", version="")
    with pytest.raises(EventEnvelopeError, match="producer.service"):
        Producer(service="s" * 65, version="1")


def test_payload_must_be_an_object() -> None:
    with pytest.raises(EventEnvelopeError, match="payload: must be a JSON object"):
        _envelope(payload=[1, 2])  # type: ignore[arg-type]


# --- canonicalization ------------------------------------------------------


def test_numbers_must_be_integers_in_the_safe_range() -> None:
    with pytest.raises(EventEnvelopeError, match="integers"):
        _envelope(payload={"latency": 1.5})
    with pytest.raises(EventEnvelopeError, match="2\\*\\*53"):
        _envelope(payload={"big": 2**53})
    assert _envelope(payload={"max": 2**53 - 1, "min": -(2**53 - 1)}).content_sha256


def test_nan_and_infinity_are_rejected() -> None:
    with pytest.raises(EventEnvelopeError):
        _envelope(payload={"x": float("nan")})


def test_lone_surrogates_are_rejected() -> None:
    with pytest.raises(EventEnvelopeError, match="valid Unicode"):
        _envelope(payload={"bad": "\ud800"})


def test_object_members_sort_by_utf16_code_units() -> None:
    # U+1F600 encodes as D83D DE00, which is below U+FFFF in UTF-16 order.
    assert canonical_json({"￿": 1, "\U0001f600": 2}) == '{"\U0001f600":2,"￿":1}'


def test_control_characters_are_escaped_but_other_characters_are_literal() -> None:
    assert canonical_json('\x01\x1f\t\n"\\\x7f ') == '"\\u0001\\u001f\\t\\n\\"\\\\\x7f "'


# --- parsing rules ---------------------------------------------------------


def test_from_json_rejects_duplicate_keys_at_any_depth() -> None:
    data = b'{"schema_version":1,"payload":{"a":1,"a":2}}'
    with pytest.raises(EventEnvelopeError, match="duplicate object member name"):
        EventEnvelope.from_json_bytes(data)


def test_from_json_rejects_float_literals_in_the_payload() -> None:
    obj = _raw(payload={"latency": 1.0})
    with pytest.raises(EventEnvelopeError, match="integers"):
        EventEnvelope.from_json_bytes(json.dumps(obj).encode())


def test_from_json_rejects_a_checksum_that_does_not_match_the_payload() -> None:
    obj = _raw(content_sha256="0" * 64)
    with pytest.raises(EventEnvelopeError, match="content_sha256"):
        EventEnvelope.from_dict(obj)


def test_from_dict_rejects_an_idempotency_key_that_differs_from_event_id() -> None:
    obj = _raw(idempotency_key="some-other-key-0001")
    with pytest.raises(EventEnvelopeError, match="idempotency_key: must equal event_id"):
        EventEnvelope.from_dict(obj)


@pytest.mark.parametrize(
    "overrides",
    [
        {"schema_version": True},  # bool is an int subclass
        {"schema_version": 1.0},
        {"schema_version": 2},
        {"extra": "field"},
        {"producer": None},
        {"collector_id": None},
        {"producer": {"service": "collector"}},
    ],
)
def test_from_dict_rejects_schema_violations(overrides: dict[str, Any]) -> None:
    obj = _raw()
    obj.update(overrides)
    with pytest.raises(EventEnvelopeError):
        EventEnvelope.from_dict(obj)


def test_from_dict_rejects_a_missing_required_field() -> None:
    obj = _raw()
    del obj["site_id"]
    with pytest.raises(EventEnvelopeError, match="site_id"):
        EventEnvelope.from_dict(obj)


def test_from_json_bytes_rejects_non_utf8_and_non_objects() -> None:
    with pytest.raises(EventEnvelopeError, match="UTF-8"):
        EventEnvelope.from_json_bytes(b"\xff\xfe{}")
    with pytest.raises(EventEnvelopeError):
        EventEnvelope.from_json_bytes(b"[]")
    with pytest.raises(EventEnvelopeError, match="not valid JSON"):
        EventEnvelope.from_json_bytes(b"{")


def test_unknown_payload_fields_are_accepted_as_additive_changes() -> None:
    envelope = _envelope(payload={"score": 3, "future_field": {"nested": [1, 2]}})
    assert EventEnvelope.from_json_bytes(envelope.to_json_bytes()) == envelope


def test_anomaly_payload_canonical_form_matches_the_go_consumer() -> None:
    # Same literal as TestAnomalyFixtureFieldsAndCanonicalPayload in
    # backend/ingest/internal/envelope/compat_test.go.
    payload = {
        "delta": -42,
        "metric": "latency_ms",
        "note": 'naive é   quote" back\\slash \u0001 tab\t',
        "score": 87,
        "tags": ["link", "uplink"],
        "window": {"end_ms": 9007199254740991, "start_ms": 1},
        "\U0001f600": "astral",
        "￿": "bmp-high",
    }
    expected = (
        '{"delta":-42,"metric":"latency_ms",'
        '"note":"naive \u00e9 \u2028 quote\\" back\\\\slash \\u0001 tab\\t",'
        '"score":87,"tags":["link","uplink"],'
        '"window":{"end_ms":9007199254740991,"start_ms":1},'
        '"\U0001f600":"astral","\uffff":"bmp-high"}'
    )
    assert canonical_json(payload) == expected


TOKEN = "SECRETTOKEN7"


def _doc(payload_text: str = '{"score":3}', extra_member: str = "") -> bytes:
    """A serialized envelope with the payload (or an extra member) swapped in."""
    text = _envelope().to_json_bytes().decode("utf-8")
    text = text.replace('"payload":{"score":3}', f'"payload":{payload_text}')
    if extra_member:
        text = text[:-1] + "," + extra_member + "}"
    return text.encode("utf-8")


@pytest.mark.parametrize(
    ("data", "field_name"),
    [
        (_doc(extra_member=f'"{TOKEN}":1'), "document"),
        (_doc(payload_text=f'{{"{TOKEN}":1,"{TOKEN}":2}}'), "document"),
        (_doc(payload_text='{"x":7.123456789}'), "payload"),
        (_doc(payload_text='{"x":90071992547409920001}'), "payload"),
        (_doc(payload_text='{"x":"\\ud800"}'), "document"),
        (f'{{"{TOKEN}": }}'.encode(), "document"),
    ],
)
def test_error_messages_name_the_field_without_echoing_the_input(
    data: bytes, field_name: str
) -> None:
    with pytest.raises(EventEnvelopeError) as info:
        EventEnvelope.from_json_bytes(data)
    message = str(info.value)
    assert message.startswith(field_name + ": "), message
    for secret in (TOKEN, "7.123456789", "90071992547409920001"):
        assert secret not in message


@pytest.mark.parametrize(
    ("overrides", "field_name"),
    [
        ({"schema_version": TOKEN}, "schema_version"),
        ({"occurred_at": TOKEN}, "occurred_at"),
        ({"producer": {"service": "s", "version": "1", TOKEN: "x"}}, "producer"),
        ({TOKEN: 1}, "document"),
    ],
)
def test_dict_errors_name_the_field_without_echoing_the_input(
    overrides: dict[str, Any], field_name: str
) -> None:
    obj = _raw()
    obj.update(overrides)
    with pytest.raises(EventEnvelopeError) as info:
        EventEnvelope.from_dict(obj)
    assert str(info.value).startswith(field_name + ": "), str(info.value)
    assert TOKEN not in str(info.value)


def test_site_id_error_does_not_echo_the_rejected_value() -> None:
    with pytest.raises(EventEnvelopeError) as info:
        _envelope(site_id=TOKEN.upper())
    assert str(info.value).startswith("site_id: ")
    assert TOKEN.upper() not in str(info.value)


@pytest.mark.parametrize("escape", ["\\ud800", "\\udc00", "\\ud800x", "\\ud800\\u0041"])
def test_lone_surrogate_escapes_are_rejected_in_documents(escape: str) -> None:
    with pytest.raises(EventEnvelopeError, match="lone surrogate"):
        EventEnvelope.from_json_bytes(_doc(payload_text='{"s":"' + escape + '"}'))


def test_valid_surrogate_pair_escape_is_accepted_and_decodes_to_the_code_point() -> None:
    emoji = "\U0001f600"
    data = _envelope(payload={"s": emoji}).to_json_bytes()
    escaped = data.replace(emoji.encode("utf-8"), b"\\ud83d\\ude00")
    assert escaped != data
    assert EventEnvelope.from_json_bytes(escaped).payload == {"s": emoji}


def test_escaped_backslash_before_u_is_not_a_surrogate_escape() -> None:
    envelope = _envelope(payload={"s": "\\ud800"})
    assert EventEnvelope.from_json_bytes(envelope.to_json_bytes()) == envelope


def test_integer_literal_beyond_the_decoder_digit_limit_is_wrapped() -> None:
    with pytest.raises(EventEnvelopeError, match="document"):
        EventEnvelope.from_json_bytes(_doc(payload_text='{"x":' + "1" * 5000 + "}"))


@pytest.mark.parametrize("key", ["short", "x" * 129])
def test_idempotency_key_pattern_and_length_are_enforced(key: str) -> None:
    # Checked before equality with event_id, so the pattern error is the one reported.
    obj = _raw(idempotency_key=key)
    with pytest.raises(EventEnvelopeError) as info:
        EventEnvelope.from_dict(obj)
    assert str(info.value) == "idempotency_key: does not match the contract"


def test_deeply_nested_document_is_a_contract_error_not_a_recursion_error() -> None:
    depth = 200_000
    data = _doc(payload_text="[" * depth + "]" * depth)
    with pytest.raises(EventEnvelopeError, match="nesting too deep"):
        EventEnvelope.from_json_bytes(data)


def test_nesting_too_deep_for_the_canonicalizer_is_a_payload_error() -> None:
    # Parses as JSON, but canonical_json recurses past the interpreter limit.
    depth = 900
    data = _doc(payload_text='{"x":' + "[" * depth + "]" * depth + "}")
    with pytest.raises(EventEnvelopeError, match="^payload: nesting too deep$"):
        EventEnvelope.from_json_bytes(data)
