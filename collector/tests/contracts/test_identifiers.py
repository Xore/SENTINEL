"""CON-05: the shared identifier contract is the source of truth for IDs.

`contracts/identifiers-v1.schema.json` defines every identifier format SENTINEL
uses (ADR 0009). `docs/contracts/fixtures/identifiers/` holds valid and invalid
values for each definition. These tests check that:

* every `$defs` entry has a fixture file, and the reverse;
* every fixture value gets the verdict its file records;
* the envelope schema, the OpenAPI document and the metric catalog carry the
  same patterns as the shared definitions (they are copies because their
  validators load them in isolation);
* the identifiers the collector mints (event IDs, from the real envelope
  factory and the real spool) validate against the shared definitions;
* the collector's own DNS-label and UUID checks agree with the fixtures.

Pattern matching uses `re.fullmatch`. JSON Schema `pattern` is anchored, and
Python's `re.search` would let `$` match before a trailing newline, which is
not what the Go and ECMA engines do.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from collector import validation
from collector.events import envelope as event_envelope
from collector.events.envelope import EventEnvelope
from collector.store.sqlite_queue import SqliteQueue
from collector.transport.spool import MetricSpool

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACTS = REPO_ROOT / "contracts"
DOCS_CONTRACTS = REPO_ROOT / "docs" / "contracts"
SHARED_SCHEMA_PATH = CONTRACTS / "identifiers-v1.schema.json"
FIXTURE_ROOT = DOCS_CONTRACTS / "fixtures" / "identifiers"
ENVELOPE_SCHEMA_PATH = DOCS_CONTRACTS / "event-envelope.schema.json"
OPENAPI_PATH = CONTRACTS / "api" / "openapi-v1.json"
CATALOG_PATH = CONTRACTS / "metrics" / "catalog-v1.json"

DNS_DEFS = ("dns_label", "site_id", "tenant_id", "collector_id", "target_id")
UUID_DEFS = ("uuid",)


def _load(path: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


SHARED: dict[str, Any] = _load(SHARED_SCHEMA_PATH)
DEFS: dict[str, Any] = SHARED["$defs"]


def _fullmatch_pattern(validator: Any, patrn: str, instance: Any, schema: Any) -> Any:
    """Replacement for jsonschema's `pattern` keyword: anchored, whole-string."""
    del validator, schema  # unused: only the keyword's arguments matter here
    if isinstance(instance, str) and re.fullmatch(patrn, instance) is None:
        yield jsonschema.ValidationError(f"{instance!r} does not match {patrn!r}")


_Validator = jsonschema.validators.extend(
    jsonschema.Draft202012Validator, validators={"pattern": _fullmatch_pattern}
)


def _pattern(def_name: str) -> str:
    """The pattern a definition enforces, following $ref to its base definition."""
    definition = DEFS[def_name]
    while "$ref" in definition:
        definition = DEFS[definition["$ref"].rsplit("/", 1)[-1]]
    pattern: str = definition["pattern"]
    return pattern


def _accepts(def_name: str, value: str) -> bool:
    root = {**SHARED, "$ref": f"#/$defs/{def_name}"}
    return bool(_Validator(root).is_valid(value))


def _fixture(name: str) -> dict[str, Any]:
    fixture: dict[str, Any] = _load(FIXTURE_ROOT / f"{name}.json")
    return fixture


def _fixture_names() -> list[str]:
    return sorted(path.stem for path in FIXTURE_ROOT.glob("*.json"))


# --- the contract and its fixtures -------------------------------------------


def test_every_def_has_a_fixture_file_and_every_fixture_has_a_def() -> None:
    assert sorted(DEFS) == _fixture_names()


@pytest.mark.parametrize("def_name", sorted(DEFS))
def test_fixture_file_names_its_identifier(def_name: str) -> None:
    assert _fixture(def_name)["identifier"] == def_name


@pytest.mark.parametrize("def_name", sorted(DEFS))
def test_fixture_values_get_their_recorded_verdict(def_name: str) -> None:
    fixture = _fixture(def_name)
    assert fixture["valid"], "every identifier needs at least one valid case"
    assert fixture["invalid"], "every identifier needs at least one invalid case"
    for value in fixture["valid"]:
        assert _accepts(def_name, value), f"valid {value!r} rejected by {def_name}"
    for value in fixture["invalid"]:
        assert not _accepts(def_name, value), f"invalid {value!r} accepted by {def_name}"


def test_uuid_definition_accepts_only_v4_and_v7() -> None:
    assert _accepts("uuid", "3f1c9a7e-2b4d-4c8e-9a1f-0d2e4b6c8a10")
    assert _accepts("uuid", "0190d6a4-3c1e-7b2a-9f00-5d6e7f8a9b0c")
    assert not _accepts("uuid", "123e4567-e89b-12d3-a456-426614174000")


# --- copies in other documents must match the shared definitions -------------


def _envelope_defs() -> dict[str, Any]:
    defs: dict[str, Any] = _load(ENVELOPE_SCHEMA_PATH)["$defs"]
    return defs


def test_envelope_schema_patterns_match_shared_definitions() -> None:
    defs = _envelope_defs()
    assert defs["dns_label"]["pattern"] == _pattern("dns_label")
    assert defs["uuid"]["pattern"] == _pattern("uuid")


def test_openapi_id_schemas_match_shared_definitions() -> None:
    schemas: dict[str, Any] = _load(OPENAPI_PATH)["components"]["schemas"]
    assert schemas["SiteId"]["pattern"] == _pattern("site_id")
    assert schemas["CollectorId"]["pattern"] == _pattern("collector_id")
    assert schemas["Uuid"]["pattern"] == _pattern("uuid")


def test_metric_catalog_label_patterns_match_shared_definitions() -> None:
    catalog = _load(CATALOG_PATH)
    labels = catalog["label_definitions"]
    dns_pattern = _pattern("dns_label")
    for name in ("site_id", "collector_id", "target_id"):
        assert labels[name]["pattern"] == dns_pattern, name
    for attribute in catalog["resource_attributes"]:
        if attribute["metric_label"] in ("site_id", "collector_id"):
            assert attribute["pattern"] == dns_pattern, attribute["metric_label"]


# --- the collector's own checks ----------------------------------------------


def _dns_fixture_values() -> list[tuple[str, bool]]:
    fixture = _fixture("dns_label")
    return [(v, True) for v in fixture["valid"]] + [(v, False) for v in fixture["invalid"]]


@pytest.mark.parametrize(
    ("value", "valid"),
    # Trailing-newline values are covered by the xfail test below.
    [(v, ok) for v, ok in _dns_fixture_values() if not v.endswith("\n")],
)
def test_collector_config_dns_label_agrees_with_contract(value: str, valid: bool) -> None:
    assert (validation.DNS_LABEL_RE.match(value) is not None) is valid, value


@pytest.mark.parametrize(("value", "valid"), _dns_fixture_values())
def test_envelope_dns_label_check_agrees_with_contract(value: str, valid: bool) -> None:
    pattern = event_envelope._DNS_LABEL_RE  # pylint: disable=protected-access
    assert (pattern.fullmatch(value) is not None) is valid, value


def _uuid_fixture_values() -> list[tuple[str, bool]]:
    fixture = _fixture("uuid")
    return [(v, True) for v in fixture["valid"]] + [(v, False) for v in fixture["invalid"]]


@pytest.mark.parametrize(("value", "valid"), _uuid_fixture_values())
def test_envelope_uuid_check_agrees_with_contract(value: str, valid: bool) -> None:
    pattern = event_envelope._UUID_RE  # pylint: disable=protected-access
    assert (pattern.fullmatch(value) is not None) is valid, value


@pytest.mark.xfail(
    strict=True,
    reason=(
        "validation.DNS_LABEL_RE is anchored with '$' and matched with re.match, "
        "so it accepts a trailing newline that the contract rejects. Reported on #236; "
        "fix by using fullmatch, then remove this marker."
    ),
)
def test_collector_config_dns_label_rejects_trailing_newline() -> None:
    assert validation.DNS_LABEL_RE.match("site-a\n") is None


# --- identifiers the collector mints -----------------------------------------


def test_envelope_factory_mints_schema_valid_event_ids() -> None:
    now = datetime.now(UTC)
    for _ in range(200):
        event = EventEnvelope.create(
            event_type="federation.heartbeat",
            site_id="site-a",
            payload={},
            occurred_at=now,
        )
        assert _accepts("event_id", event.event_id), event.event_id
        assert _accepts("uuid", event.event_id), event.event_id


def test_spool_mints_schema_valid_event_ids(tmp_path: Path) -> None:
    queue = SqliteQueue(str(tmp_path / "queue.db"))
    spool = MetricSpool(queue, site_id="site-a", collector_id="dev-node-1", max_age_s=3600)
    try:
        for index in range(20):
            assert spool.store(f"payload-{index}".encode()), index
        minted = queue.peek(limit=20)
    finally:
        queue.close()
    assert len(minted) == 20
    for envelope in minted:
        assert _accepts("event_id", envelope.event_id), envelope.event_id
