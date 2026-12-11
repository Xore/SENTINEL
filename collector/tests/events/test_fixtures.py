"""Shared event-envelope fixtures: the Python side of the Go/Python compatibility test.

Three fixture sets live under docs/contracts/fixtures/event-envelope/:

- `valid/`: accepted by the schema and by both consumers. The `py-*` files are
  exactly what `EventEnvelope` emits for the cases below.
- `invalid/`: rejected by the schema AND by both consumers. Each breaks exactly
  one schema rule, and the schema and decoder must both name `schema_field`.
- `invalid-decoder/`: accepted by the schema but rejected by both decoders, for
  rules the schema cannot express. Each breaks exactly one decoder rule.

`manifest.json` lists the expected error field for every invalid fixture. The Go
test (compat_test.go) reads the same manifest.

To regenerate after an intentional contract change (from the repository root):

    PYTHONPATH=. python -m collector.tests.events.test_fixtures --write
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from referencing import Registry, Resource

from collector.events import EventEnvelope, EventEnvelopeError, Producer, canonical_json

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACTS = REPO_ROOT / "docs" / "contracts"
SCHEMA_PATH = CONTRACTS / "event-envelope.schema.json"
FIXTURE_ROOT = CONTRACTS / "fixtures" / "event-envelope"
MANIFEST_PATH = FIXTURE_ROOT / "manifest.json"

_HEARTBEAT_ID = "3f1c9a7e-2b4d-4c6e-9f80-1a2b3c4d5e6f"
_ANOMALY_ID = "5b7e2f1a-9c3d-4e8f-a1b2-c3d4e5f6a7b8"
_RCA_ID = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
_OTHER_ID = "00000000-0000-4000-8000-000000000000"

_BEFORE_MIDNIGHT = datetime(2026, 11, 30, 23, 59, 59, 500000, tzinfo=UTC)
_AFTER_MIDNIGHT = datetime(2026, 12, 1, 0, 0, 0, 250000, tzinfo=UTC)

# Schema-invalid fixture -> (field the schema reports, field the decoder reports).
SCHEMA_EXPECTATIONS: dict[str, tuple[str, str]] = {
    "collector-id-null.json": ("collector_id", "collector_id"),
    "content-sha256-uppercase.json": ("content_sha256", "content_sha256"),
    "correlation-id-not-uuid.json": ("correlation_id", "correlation_id"),
    "event-id-uppercase.json": ("event_id", "event_id"),
    "event-id-uuid-version-1.json": ("event_id", "event_id"),
    "event-type-without-dot.json": ("event_type", "event_type"),
    "missing-event-id.json": ("event_id", "event_id"),
    "missing-multiple-fields.json": ("schema_version", "event_id"),
    "missing-payload.json": ("payload", "payload"),
    "observed-at-missing-designator.json": ("observed_at", "observed_at"),
    "observed-at-month-13.json": ("observed_at", "observed_at"),
    "occurred-at-non-utc-offset.json": ("occurred_at", "occurred_at"),
    "payload-is-array.json": ("payload", "payload"),
    "producer-extra-field.json": ("producer", "producer"),
    "producer-missing-version.json": ("producer", "producer"),
    "schema-version-2.json": ("schema_version", "schema_version"),
    "schema-version-string.json": ("schema_version", "schema_version"),
    "site-id-too-long.json": ("site_id", "site_id"),
    "site-id-uppercase.json": ("site_id", "site_id"),
    "tenant-id-empty.json": ("tenant_id", "tenant_id"),
    # The schema reports the member name; the decoder reports the document.
    "unknown-top-level-field.json": ("extra", "document"),
}

# Decoder-only fixture -> field the decoder reports. The schema must accept each.
DECODER_EXPECTATIONS: dict[str, str] = {
    "checksum-mismatch.json": "content_sha256",
    "duplicate-key-payload.json": "document",
    "duplicate-key-top-level.json": "document",
    "float-payload-number.json": "payload",
    "idempotency-key-mismatch.json": "idempotency_key",
    "lone-surrogate.json": "document",
    "out-of-range-integer.json": "payload",
    "payload-depth-65.json": "payload",
}


def _nested_payload(depth: int) -> dict[str, Any]:
    value: Any = 1
    for level in range(depth - 1):
        value = [value] if level % 2 == 0 else {"x": value}
    return {"x": value}


def _valid_cases() -> dict[str, EventEnvelope]:
    """Name -> envelope. Names become file names under valid/."""
    return {
        "py-anomaly-detected.json": EventEnvelope.create(
            event_id=_ANOMALY_ID,
            event_type="anomaly.detected",
            site_id="site-a",
            collector_id="collector-01",
            tenant_id="tenant-acme",
            correlation_id=_RCA_ID,
            producer=Producer(service="collector", version="2.0.0"),
            occurred_at=_BEFORE_MIDNIGHT,
            observed_at=_AFTER_MIDNIGHT,
            payload={
                "score": 87,
                "metric": "latency_ms",
                "window": {"start_ms": 1, "end_ms": 9007199254740991},
                "tags": ["link", "uplink"],
                # Canonicalization stress: non-BMP key sorts before U+FFFF in
                # UTF-16 but after it in code-point order; U+2028 is not escaped;
                # control characters use lower-case \\u escapes.
                "￿": "bmp-high",
                "\U0001f600": "astral",
                "note": 'naive é   quote" back\\slash \u0001 tab\t',
                "delta": -42,
            },
        ),
        "py-rca-result-minimal-collector.json": EventEnvelope.create(
            event_id=_RCA_ID,
            event_type="rca.result",
            site_id="site-b",
            collector_id="collector-02",
            occurred_at=_AFTER_MIDNIGHT,
            observed_at=_AFTER_MIDNIGHT,
            payload={"nested": {"empty_object": {}, "empty_array": []}, "flag": False},
        ),
        "py-payload-depth-64.json": EventEnvelope.create(
            event_id=_HEARTBEAT_ID,
            event_type="federation.heartbeat",
            site_id="site-c",
            occurred_at=_AFTER_MIDNIGHT,
            observed_at=_AFTER_MIDNIGHT,
            payload=_nested_payload(64),
        ),
        "py-heartbeat-no-optional-fields.json": EventEnvelope.create(
            event_id=_HEARTBEAT_ID,
            event_type="federation.heartbeat",
            site_id="site-c",
            occurred_at=_AFTER_MIDNIGHT,
            observed_at=_AFTER_MIDNIGHT,
            payload={},
        ),
    }


def _valid_base() -> dict[str, Any]:
    return _valid_cases()["py-heartbeat-no-optional-fields.json"].to_dict()


def _schema_mutations() -> dict[str, dict[str, Any]]:
    """Each case breaks exactly one schema rule. The idempotency key is kept equal
    to event_id wherever event_id changes, so no decoder-only rule fires too.
    """
    base = _valid_base()
    cases: dict[str, dict[str, Any]] = {}

    def case(name: str, mutate: Any) -> None:
        obj = copy.deepcopy(base)
        mutate(obj)
        cases[name] = obj

    def new_event_id(obj: dict[str, Any], value: str) -> None:
        obj.update(event_id=value, idempotency_key=value)

    cases["missing-multiple-fields.json"] = {
        k: v for k, v in base.items() if k not in {"event_id", "schema_version"}
    }
    case("missing-event-id.json", lambda o: o.pop("event_id"))
    case("missing-payload.json", lambda o: o.pop("payload"))
    case("unknown-top-level-field.json", lambda o: o.update(extra=True))
    case(
        "event-id-uuid-version-1.json",
        lambda o: new_event_id(o, "3f1c9a7e-2b4d-1c6e-9f80-1a2b3c4d5e6f"),
    )
    case("event-id-uppercase.json", lambda o: new_event_id(o, _HEARTBEAT_ID.upper()))
    case("schema-version-2.json", lambda o: o.update(schema_version=2))
    case("schema-version-string.json", lambda o: o.update(schema_version="1"))
    case(
        "occurred-at-non-utc-offset.json",
        lambda o: o.update(occurred_at="2026-12-01T10:00:00.000000+02:00"),
    )
    case(
        "observed-at-missing-designator.json",
        lambda o: o.update(observed_at="2026-12-01T00:00:00.250000"),
    )
    case("observed-at-month-13.json", lambda o: o.update(observed_at="2026-13-01T00:00:00.000000Z"))
    case("site-id-uppercase.json", lambda o: o.update(site_id="Site-C"))
    case("site-id-too-long.json", lambda o: o.update(site_id="a" * 64))
    case("tenant-id-empty.json", lambda o: o.update(tenant_id=""))
    case("collector-id-null.json", lambda o: o.update(collector_id=None))
    case("event-type-without-dot.json", lambda o: o.update(event_type="anomaly"))
    case(
        "content-sha256-uppercase.json",
        lambda o: o.update(content_sha256=o["content_sha256"].upper()),
    )
    case("payload-is-array.json", lambda o: o.update(payload=[1, 2]))
    case("producer-missing-version.json", lambda o: o.update(producer={"service": "collector"}))
    case(
        "producer-extra-field.json",
        lambda o: o.update(producer={"service": "collector", "version": "2.0.0", "host": "x"}),
    )
    case("correlation-id-not-uuid.json", lambda o: o.update(correlation_id="not-a-uuid"))
    return cases


def _decoder_only_cases() -> dict[str, bytes]:
    """Documents that are schema-valid and break exactly one decoder rule."""
    base_text = (
        _valid_cases()["py-heartbeat-no-optional-fields.json"].to_json_bytes().decode("utf-8")
    )

    def replace_once(old: str, new: str) -> bytes:
        assert base_text.count(old) == 1, old
        return base_text.replace(old, new).encode("utf-8")

    mismatch = copy.deepcopy(_valid_base())
    mismatch["idempotency_key"] = _OTHER_ID
    too_deep = _valid_base()
    too_deep["payload"] = _nested_payload(65)
    # This fixture uses only ASCII keys and an integer, so compact sorted
    # JSON gives the canonical bytes even beyond the producer's depth limit.
    payload_bytes = json.dumps(too_deep["payload"], separators=(",", ":")).encode()
    too_deep["content_sha256"] = hashlib.sha256(payload_bytes).hexdigest()
    checksum = copy.deepcopy(_valid_base())
    checksum["content_sha256"] = "0" * 64
    return {
        "idempotency-key-mismatch.json": canonical_json(mismatch).encode("utf-8"),
        "payload-depth-65.json": json.dumps(
            too_deep, separators=(",", ":"), sort_keys=True
        ).encode(),
        "checksum-mismatch.json": canonical_json(checksum).encode("utf-8"),
        "duplicate-key-top-level.json": replace_once(
            '"site_id":"site-c"', '"site_id":"site-c","site_id":"site-c"'
        ),
        "duplicate-key-payload.json": replace_once('"payload":{}', '"payload":{"k":1,"k":1}'),
        "float-payload-number.json": replace_once('"payload":{}', '"payload":{"x":1.5}'),
        "out-of-range-integer.json": replace_once(
            '"payload":{}', '"payload":{"x":9007199254740992}'
        ),
        "lone-surrogate.json": replace_once('"payload":{}', '"payload":{"s":"\\ud800"}'),
    }


def _manifest_text() -> str:
    manifest = {
        "invalid": {
            name: {"schema_field": schema_field, "decoder_field": decoder_field}
            for name, (schema_field, decoder_field) in SCHEMA_EXPECTATIONS.items()
        },
        "invalid_decoder": {
            name: {"decoder_field": field_name} for name, field_name in DECODER_EXPECTATIONS.items()
        },
    }
    return json.dumps(manifest, indent=2, sort_keys=True) + "\n"


def expected_fixture_files() -> dict[Path, bytes]:
    """Every fixture path -> exact bytes the Python producer emits for it."""
    files: dict[Path, bytes] = {MANIFEST_PATH: _manifest_text().encode("utf-8")}
    for name, envelope in _valid_cases().items():
        files[FIXTURE_ROOT / "valid" / name] = envelope.to_json_bytes() + b"\n"
    for name, obj in _schema_mutations().items():
        files[FIXTURE_ROOT / "invalid" / name] = canonical_json(obj).encode("utf-8") + b"\n"
    for name, data in _decoder_only_cases().items():
        files[FIXTURE_ROOT / "invalid-decoder" / name] = data + b"\n"
    return files


def _load_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _schema_errors(data: bytes) -> list[jsonschema.ValidationError]:
    validator = jsonschema.Draft202012Validator(
        _load_schema(), format_checker=jsonschema.FormatChecker()
    )
    return sorted(validator.iter_errors(json.loads(data)), key=str)


def _fixtures(kind: str) -> list[Path]:
    return sorted((FIXTURE_ROOT / kind).glob("*.json"))


def _write_fixtures() -> None:
    expected = expected_fixture_files()
    for path, data in expected.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    for path in FIXTURE_ROOT.rglob("*.json"):
        if path not in expected:
            path.unlink()


# --- tests -----------------------------------------------------------------


def test_checked_in_fixtures_are_exactly_what_the_producer_emits() -> None:
    expected = expected_fixture_files()
    on_disk = {path for path in FIXTURE_ROOT.rglob("*") if path.is_file()}
    assert on_disk == set(expected), "fixture set differs; regenerate with --write"
    for path, data in expected.items():
        assert path.read_bytes() == data, f"{path.name} is stale; regenerate with --write"


def test_valid_fixtures_satisfy_the_schema_and_the_python_consumer() -> None:
    fixtures = _fixtures("valid")
    assert len(fixtures) >= 3
    for path in fixtures:
        data = path.read_bytes()
        errors = _schema_errors(data)
        assert not errors, f"{path.name} violates the schema: {errors[0].message}"
        envelope = EventEnvelope.from_json_bytes(data)
        assert envelope.to_json_bytes() + b"\n" == data, f"{path.name} does not round-trip"


def test_manifest_lists_exactly_the_invalid_fixture_files() -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert set(manifest["invalid"]) == {p.name for p in _fixtures("invalid")}
    assert set(manifest["invalid_decoder"]) == {p.name for p in _fixtures("invalid-decoder")}


@pytest.mark.parametrize("name", sorted(SCHEMA_EXPECTATIONS))
def test_schema_invalid_fixtures_break_one_rule_and_name_the_field(name: str) -> None:
    schema_field, decoder_field = SCHEMA_EXPECTATIONS[name]
    data = (FIXTURE_ROOT / "invalid" / name).read_bytes()
    errors = _schema_errors(data)
    assert errors, f"{name} passes the schema"
    assert any(
        schema_field in error.message or schema_field in error.json_path for error in errors
    ), f"schema does not report {schema_field!r}: {[e.message for e in errors]}"
    with pytest.raises(EventEnvelopeError) as info:
        EventEnvelope.from_json_bytes(data)
    assert str(info.value).startswith(decoder_field + ": "), str(info.value)


@pytest.mark.parametrize("name", sorted(DECODER_EXPECTATIONS))
def test_decoder_only_fixtures_pass_the_schema_and_fail_the_decoder(name: str) -> None:
    data = (FIXTURE_ROOT / "invalid-decoder" / name).read_bytes()
    assert not _schema_errors(data), f"{name} should be schema-valid"
    with pytest.raises(EventEnvelopeError) as info:
        EventEnvelope.from_json_bytes(data)
    assert str(info.value).startswith(DECODER_EXPECTATIONS[name] + ": "), str(info.value)


def test_schema_is_draft_2020_12_and_matches_the_version_constant() -> None:
    schema = _load_schema()
    jsonschema.Draft202012Validator.check_schema(schema)
    assert schema["properties"]["schema_version"] == {"type": "integer", "const": 1}


def test_typed_payload_contracts() -> None:
    directory = CONTRACTS / "event-payloads" / "v1"
    cases = json.loads((CONTRACTS / "fixtures" / "event-payloads-v1.json").read_bytes())
    identifiers = json.loads((REPO_ROOT / "contracts" / "identifiers-v1.schema.json").read_bytes())
    registry = Registry().with_resource(identifiers["$id"], Resource.from_contents(identifiers))
    assert {path.name for path in directory.glob("*.json")} == {
        f"{name}.schema.json" for name in cases
    }
    validators = {}
    for name, examples in cases.items():
        schema = json.loads((directory / f"{name}.schema.json").read_bytes())
        jsonschema.Draft202012Validator.check_schema(schema)
        validator = jsonschema.Draft202012Validator(
            schema, registry=registry, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
        )
        validators[name] = validator
        assert examples["valid"] and examples["invalid"]
        for payload in examples["valid"]:
            validator.validate(payload)
        for payload in examples["invalid"]:
            assert not validator.is_valid(payload), (name, payload)

    for path in (FIXTURE_ROOT / "valid").glob("*.json"):
        envelope = json.loads(path.read_bytes())
        validators[envelope["event_type"]].validate(envelope["payload"])


if __name__ == "__main__":
    if "--write" not in sys.argv:
        raise SystemExit("pass --write to regenerate the fixtures")
    _write_fixtures()
    print(f"wrote {len(expected_fixture_files())} files under {FIXTURE_ROOT}")
