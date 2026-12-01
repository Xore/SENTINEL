"""Shared event-envelope fixtures: the Python side of the Go/Python compatibility test.

`docs/contracts/fixtures/event-envelope/valid/*.json` must be accepted, and
`invalid/*.json` rejected, by BOTH this module and
`backend/ingest/internal/envelope` (see its compat_test.go). The valid files are
exactly what `EventEnvelope` emits for the cases below, so the Go side also checks
the Python canonicalization and checksum.

To regenerate after an intentional contract change (from the repository root):

    PYTHONPATH=. python -m collector.tests.events.test_fixtures --write
"""

from __future__ import annotations

import copy
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from collector.events import EventEnvelope, EventEnvelopeError, Producer, canonical_json

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACTS = REPO_ROOT / "docs" / "contracts"
SCHEMA_PATH = CONTRACTS / "event-envelope.schema.json"
FIXTURE_ROOT = CONTRACTS / "fixtures" / "event-envelope"

_HEARTBEAT_ID = "3f1c9a7e-2b4d-4c6e-9f80-1a2b3c4d5e6f"
_ANOMALY_ID = "5b7e2f1a-9c3d-4e8f-a1b2-c3d4e5f6a7b8"
_RCA_ID = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"

_BEFORE_MIDNIGHT = datetime(2026, 11, 30, 23, 59, 59, 500000, tzinfo=UTC)
_AFTER_MIDNIGHT = datetime(2026, 12, 1, 0, 0, 0, 250000, tzinfo=UTC)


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


def _mutations() -> dict[str, dict[str, Any]]:
    """Each invalid case breaks exactly one rule of the contract."""
    base = _valid_base()
    cases: dict[str, dict[str, Any]] = {}

    def case(name: str, mutate: Any) -> None:
        obj = copy.deepcopy(base)
        mutate(obj)
        cases[name] = obj

    case("missing-event-id.json", lambda o: o.pop("event_id"))
    case("missing-payload.json", lambda o: o.pop("payload"))
    case("unknown-top-level-field.json", lambda o: o.update(extra=True))
    case(
        "event-id-uuid-version-1.json",
        lambda o: o.update(event_id="3f1c9a7e-2b4d-1c6e-9f80-1a2b3c4d5e6f"),
    )
    case("event-id-uppercase.json", lambda o: o.update(event_id=_HEARTBEAT_ID.upper()))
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
    case("idempotency-key-too-short.json", lambda o: o.update(idempotency_key="short-key"))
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


def expected_fixture_files() -> dict[Path, bytes]:
    """Every fixture path -> exact bytes the Python producer emits for it."""
    files: dict[Path, bytes] = {}
    for name, envelope in _valid_cases().items():
        files[FIXTURE_ROOT / "valid" / name] = envelope.to_json_bytes() + b"\n"
    for name, obj in _mutations().items():
        files[FIXTURE_ROOT / "invalid" / name] = canonical_json(obj).encode("utf-8") + b"\n"
    return files


def _load_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _schema_validator() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(
        _load_schema(), format_checker=jsonschema.FormatChecker()
    )


def _fixtures(kind: str) -> list[Path]:
    return sorted((FIXTURE_ROOT / kind).glob("*.json"))


def _write_fixtures() -> None:
    for path, data in expected_fixture_files().items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


# --- tests -----------------------------------------------------------------


def test_checked_in_fixtures_are_exactly_what_the_producer_emits() -> None:
    expected = expected_fixture_files()
    on_disk = set(_fixtures("valid")) | set(_fixtures("invalid"))
    assert on_disk == set(expected), "fixture set differs; regenerate with --write"
    for path, data in expected.items():
        assert path.read_bytes() == data, f"{path.name} is stale; regenerate with --write"


def test_valid_fixtures_satisfy_the_schema_and_the_python_consumer() -> None:
    validator = _schema_validator()
    fixtures = _fixtures("valid")
    assert len(fixtures) >= 3
    for path in fixtures:
        data = path.read_bytes()
        errors = sorted(validator.iter_errors(json.loads(data)), key=str)
        assert not errors, f"{path.name} violates the schema: {errors[0].message}"
        envelope = EventEnvelope.from_json_bytes(data)
        assert envelope.to_json_bytes() + b"\n" == data, f"{path.name} does not round-trip"


@pytest.mark.parametrize("name", sorted(_mutations()))
def test_invalid_fixtures_violate_the_schema_and_the_python_consumer(name: str) -> None:
    path = FIXTURE_ROOT / "invalid" / name
    data = path.read_bytes()
    assert not _schema_validator().is_valid(json.loads(data)), f"{path.name} passes the schema"
    with pytest.raises(EventEnvelopeError):
        EventEnvelope.from_json_bytes(data)


def test_schema_is_draft_2020_12_and_matches_the_version_constant() -> None:
    schema = _load_schema()
    jsonschema.Draft202012Validator.check_schema(schema)
    assert schema["properties"]["schema_version"] == {"type": "integer", "const": 1}


if __name__ == "__main__":
    if "--write" not in sys.argv:
        raise SystemExit("pass --write to regenerate the fixtures")
    _write_fixtures()
    print(f"wrote {len(expected_fixture_files())} fixtures under {FIXTURE_ROOT}")
