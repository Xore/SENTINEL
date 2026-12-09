"""Tests for collector.updater.manifest — the node-side v1 verifier (#33)."""
from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from collector.tests.updater.helpers import (
    GOLDEN_DIR,
    canonical,
    public_pem,
    sign,
    signed,
    unsigned_fields,
)
from collector.updater.manifest import (
    MAX_MANIFEST_BYTES,
    LocalPolicy,
    ManifestError,
    check_policy,
    check_window,
    key_id,
    load_public_key_pem,
    parse_canonical,
    parse_version,
    verify,
    verify_signature,
)
from collector.updater.trust_store import TrustStore

NOW = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)


@pytest.fixture(name="private")
def _private():
    return Ed25519PrivateKey.generate()


def _policy(**overrides) -> LocalPolicy:
    return dataclasses.replace(
        LocalPolicy(platform="linux/amd64", current_version="2.3.1"), **overrides
    )


def _reason(exc_info) -> str:
    return exc_info.value.reason


# ------------------------------------------------------------- golden fixtures


def test_golden_manifest_verifies_across_languages():
    """The Go release CLI produced these bytes; Python must accept them."""
    raw = (GOLDEN_DIR / "golden-manifest.json").read_bytes()
    key = load_public_key_pem((GOLDEN_DIR / "golden-public-key.pem").read_bytes())

    manifest = parse_canonical(raw)
    verify_signature(manifest, key)
    check_window(manifest, datetime(2026, 8, 1, tzinfo=UTC))

    assert key_id(key) == manifest.signing_key_id == "56475aa75463474c"
    assert manifest.canonical_payload() == (GOLDEN_DIR / "golden-payload.json").read_bytes().strip()
    assert manifest.canonical_bytes() == raw.strip()


def test_golden_artifact_matches_the_signed_digest():
    artifact = (GOLDEN_DIR / "golden-artifact.bin").read_bytes()
    manifest = parse_canonical((GOLDEN_DIR / "golden-manifest.json").read_bytes())

    assert len(artifact) == manifest.size_bytes
    assert hashlib.sha256(artifact).hexdigest() == manifest.sha256


def test_golden_manifest_with_any_flipped_field_fails_the_signature():
    raw = json.loads((GOLDEN_DIR / "golden-manifest.json").read_bytes())
    key = load_public_key_pem((GOLDEN_DIR / "golden-public-key.pem").read_bytes())
    raw["collector_version"] = "2.3.2"

    with pytest.raises(ManifestError) as exc_info:
        verify_signature(parse_canonical(canonical(raw)), key)
    assert _reason(exc_info) == "bad_signature"


# ------------------------------------------------------------- canonical form


def test_own_signed_manifest_round_trips(private):
    manifest = parse_canonical(signed(private))
    verify_signature(manifest, private.public_key())
    assert manifest.collector_version == "2.4.0"


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda b: b.replace(b",", b", ", 1), id="internal-whitespace"),
        pytest.param(lambda b: b.replace(b"{", b"{ ", 1), id="leading-inner-space"),
        pytest.param(lambda b: b.strip() + b"{}", id="trailing-value"),
        pytest.param(lambda b: b.strip()[:-1] + b',"extra":1}', id="unknown-field"),
        pytest.param(
            lambda b: json.dumps(
                dict(reversed(list(json.loads(b).items()))), separators=(",", ":")
            ).encode(),
            id="reordered-keys",
        ),
        pytest.param(lambda b: b.replace(b'"2.4.0"', b'"\\u0032.4.0"'), id="escaped-encoding"),
    ],
)
def test_non_canonical_encodings_are_rejected(private, mutate):
    with pytest.raises(ManifestError) as exc_info:
        parse_canonical(mutate(signed(private)))
    assert _reason(exc_info) in {"not_canonical", "not_json", "unknown_field"}


def test_surrounding_whitespace_is_allowed(private):
    parse_canonical(b"\n  " + signed(private).strip() + b"\r\n")


def test_duplicate_keys_are_rejected(private):
    data = signed(private).strip()
    duplicated = data[:-1] + b',"rollback":false}'
    with pytest.raises(ManifestError) as exc_info:
        parse_canonical(duplicated)
    assert _reason(exc_info) == "not_canonical"


def test_missing_field_is_rejected(private):
    values = json.loads(signed(private))
    del values["rollback"]
    with pytest.raises(ManifestError) as exc_info:
        parse_canonical(canonical(values))
    assert _reason(exc_info) == "missing_field"


def test_oversize_input_is_rejected_before_parsing():
    with pytest.raises(ManifestError) as exc_info:
        parse_canonical(b" " * (MAX_MANIFEST_BYTES + 1))
    assert _reason(exc_info) == "too_large"


@pytest.mark.parametrize("data", [b"\xff\xfe", b"[]", b"null", b"not json"])
def test_non_object_or_non_json_is_rejected(data):
    with pytest.raises(ManifestError):
        parse_canonical(data)


# ------------------------------------------------------------- field domains


def test_parse_version_rejects_trailing_newline():
    with pytest.raises(ManifestError) as exc_info:
        parse_version("2.0.0\n")
    assert _reason(exc_info) == "invalid_version"


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("collector_version", "invalid_version"),
        ("min_supported_from_version", "invalid_version"),
        ("sha256", "invalid_sha256"),
        ("signing_key_id", "invalid_key_id"),
    ],
)
def test_manifest_fields_reject_trailing_newline(field, reason):
    values = json.loads((GOLDEN_DIR / "golden-manifest.json").read_bytes())
    values[field] += "\n"

    with pytest.raises(ManifestError) as exc_info:
        parse_canonical(canonical(values))
    assert _reason(exc_info) == reason


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"schema_version": 2}, "unsupported_schema_version"),
        ({"schema_version": True}, "invalid_type"),
        ({"schema_version": 1.0}, "invalid_type"),
        ({"size_bytes": "38"}, "invalid_type"),
        ({"rollback": 0}, "invalid_type"),
        ({"collector_version": "v2.4.0"}, "invalid_version"),
        ({"collector_version": "3.0.0"}, "invalid_version"),
        ({"collector_version": "2.04.0"}, "invalid_version"),
        ({"collector_version": "2.4.0-rc1"}, "invalid_version"),
        ({"min_supported_from_version": "2.5.0"}, "invalid_min_supported"),
        ({"platform": "linux/arm/v7"}, "unsupported_platform"),
        ({"platform": "windows/amd64"}, "unsupported_platform"),
        ({"sha256": "A" * 64}, "invalid_sha256"),
        ({"size_bytes": 0}, "invalid_size"),
        ({"size_bytes": 256 * 1024 * 1024 + 1}, "invalid_size"),
        ({"not_before": "2026-11-01T00:00:00+00:00"}, "invalid_time"),
        ({"not_before": "2026-11-01 00:00:00Z"}, "invalid_time"),
        ({"expires_at": "2026-11-01T00:00:00Z"}, "invalid_window"),
        ({"expires_at": "2026-12-02T00:00:01Z"}, "invalid_window"),
    ],
)
def test_field_domains(private, override, reason):
    with pytest.raises(ManifestError) as exc_info:
        parse_canonical(signed(private, **override))
    assert _reason(exc_info) == reason


def test_validity_of_exactly_31_days_is_allowed(private):
    parse_canonical(
        signed(private, not_before="2026-11-01T00:00:00Z", expires_at="2026-12-02T00:00:00Z")
    )


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("signing_key_id", "ABCDEF0123456789", "invalid_key_id"),
        ("signing_key_id", "abc", "invalid_key_id"),
        ("signature", "not base64!", "invalid_signature_encoding"),
        ("signature", "AAAA", "invalid_signature_encoding"),
    ],
)
def test_key_id_and_signature_domains(private, field, value, reason):
    values = json.loads(signed(private))
    values[field] = value
    with pytest.raises(ManifestError) as exc_info:
        parse_canonical(canonical(values))
    assert _reason(exc_info) == reason


def test_unpadded_signature_is_rejected(private):
    values = json.loads(signed(private))
    values["signature"] = values["signature"].rstrip("=")
    with pytest.raises(ManifestError) as exc_info:
        parse_canonical(canonical(values))
    assert _reason(exc_info) == "invalid_signature_encoding"


# ------------------------------------------------------------- signatures


def test_wrong_key_is_rejected_by_key_id(private):
    manifest = parse_canonical(signed(private))
    with pytest.raises(ManifestError) as exc_info:
        verify_signature(manifest, Ed25519PrivateKey.generate().public_key())
    assert _reason(exc_info) == "key_id_mismatch"


def test_forged_signature_with_right_key_id_is_rejected(private):
    other = Ed25519PrivateKey.generate()
    fields = unsigned_fields()
    forged = json.loads(sign(other, fields))
    forged["signing_key_id"] = key_id(private.public_key())
    manifest = parse_canonical(canonical(forged))

    with pytest.raises(ManifestError) as exc_info:
        verify_signature(manifest, private.public_key())
    assert _reason(exc_info) == "bad_signature"


@pytest.mark.parametrize(
    "pem",
    [
        b"",
        b"-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----\n",
        b"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n",
    ],
)
def test_bad_public_key_pem_is_rejected(pem):
    with pytest.raises(ManifestError):
        load_public_key_pem(pem)


def test_two_pem_blocks_are_rejected(private):
    pem = public_pem(private)
    with pytest.raises(ManifestError):
        load_public_key_pem(pem + pem)


def test_non_ed25519_key_is_rejected():
    pem = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        Encoding.PEM, PublicFormat.SubjectPublicKeyInfo
    )
    with pytest.raises(ManifestError) as exc_info:
        load_public_key_pem(pem)
    assert _reason(exc_info) == "invalid_public_key"


# ------------------------------------------------------------- window and policy


def test_window_is_inclusive_then_exclusive(private):
    manifest = parse_canonical(signed(private))

    check_window(manifest, datetime(2026, 11, 1, tzinfo=UTC))
    with pytest.raises(ManifestError, match="not_yet_valid"):
        check_window(manifest, datetime(2026, 11, 1, tzinfo=UTC) - timedelta(seconds=1))
    with pytest.raises(ManifestError, match="expired"):
        check_window(manifest, datetime(2026, 11, 30, tzinfo=UTC))


def test_naive_now_is_a_programming_error(private):
    with pytest.raises(ValueError):
        check_window(parse_canonical(signed(private)), datetime(2026, 11, 4))


@pytest.mark.parametrize(
    ("override", "policy", "reason"),
    [
        ({"platform": "linux/arm64"}, {}, "platform_mismatch"),
        ({"collector_version": "2.3.1"}, {}, "not_newer"),
        ({"collector_version": "2.3.0"}, {}, "not_newer"),
        ({"min_supported_from_version": "2.3.2"}, {}, "unsupported_upgrade_path"),
        ({"collector_version": "2.3.0", "rollback": True}, {}, "rollback_not_authorized"),
        (
            {"collector_version": "2.4.0", "rollback": True},
            {"allowed_rollback_versions": frozenset({"2.4.0"})},
            "rollback_not_lower",
        ),
    ],
)
def test_policy_rejections(private, override, policy, reason):
    manifest = parse_canonical(signed(private, **override))
    with pytest.raises(ManifestError) as exc_info:
        check_policy(manifest, _policy(**policy))
    assert _reason(exc_info) == reason


def test_authorized_rollback_is_accepted(private):
    manifest = parse_canonical(signed(private, collector_version="2.3.0", rollback=True))
    check_policy(manifest, _policy(allowed_rollback_versions=frozenset({"2.3.0"})))


def test_newer_release_from_a_supported_version_is_accepted(private):
    check_policy(parse_canonical(signed(private)), _policy())


def test_version_comparison_is_numeric(private):
    manifest = parse_canonical(signed(private, collector_version="2.10.0"))
    check_policy(manifest, _policy(current_version="2.9.9"))


# ------------------------------------------------------------- full order


def test_verify_runs_every_step(private):
    store = TrustStore(keys={key_id(private.public_key()): private.public_key()})
    manifest = verify(signed(private), keys=store, policy=_policy(), now=NOW)
    assert manifest.collector_version == "2.4.0"


def test_untrusted_key_is_rejected(private):
    store = TrustStore(keys={})
    with pytest.raises(ManifestError) as exc_info:
        verify(signed(private), keys=store, policy=_policy(), now=NOW)
    assert _reason(exc_info) == "untrusted_key"


def test_signature_is_checked_before_freshness(private):
    """A forged, expired manifest must report the forgery, not the date."""
    store = TrustStore(keys={key_id(private.public_key()): private.public_key()})
    values = json.loads(signed(private))
    values["size_bytes"] += 1
    with pytest.raises(ManifestError) as exc_info:
        verify(canonical(values), keys=store, policy=_policy(), now=NOW + timedelta(days=365))
    assert _reason(exc_info) == "bad_signature"
