"""Collector update manifest v1 — the node-side verifier.

Mirrors `backend/api/internal/updatemanifest` byte for byte; the golden
fixtures in that package's `testdata/` are verified by both implementations.

Verification order (contract § "Verification order"), steps 1-5:

1. `parse_canonical` bounds the input size, accepts only the canonical
   compact sorted-key encoding, and rejects unknown, missing, duplicate or
   mistyped fields and trailing values;
2. the same call validates every field's domain;
3. the caller looks the `signing_key_id` up in the root-owned trust store;
4. `verify_signature` checks Ed25519 over the canonical payload;
5. `check_window` and `check_policy` enforce freshness, platform,
   compatibility, monotonic version, and separately authorized rollback.

Steps 6-8 (download, streamed size/digest check, install) live in
`collector.updater.installer`.

Every failure raises `ManifestError` with a bounded `reason` code, so logs
and exit paths never need to echo attacker-controlled manifest text.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_pem_public_key,
)

SCHEMA_VERSION = 1
MAX_ARTIFACT_SIZE = 256 * 1024 * 1024
MAX_VALIDITY = timedelta(days=31)
# A canonical v1 manifest is under 600 bytes; anything far larger is not one.
MAX_MANIFEST_BYTES = 4096
PLATFORMS = frozenset({"linux/amd64", "linux/arm64"})

_VERSION_RE = re.compile(r"2\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_KEY_ID_RE = re.compile(r"[0-9a-f]{16}")
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_SIGNATURE_SIZE = 64
_PUBLIC_KEY_SIZE = 32

# field -> exact JSON type. `bool` is checked before `int` because it is an
# `int` subclass in Python but a distinct JSON type.
_FIELDS: dict[str, type] = {
    "collector_version": str,
    "expires_at": str,
    "min_supported_from_version": str,
    "not_before": str,
    "platform": str,
    "rollback": bool,
    "schema_version": int,
    "sha256": str,
    "signature": str,
    "signing_key_id": str,
    "size_bytes": int,
}


class ManifestError(ValueError):
    """A manifest failed verification. `reason` is a fixed code."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(frozen=True)
class Manifest:  # pylint: disable=too-many-instance-attributes
    schema_version: int
    collector_version: str
    platform: str
    sha256: str
    size_bytes: int
    not_before: str
    expires_at: str
    min_supported_from_version: str
    rollback: bool
    signing_key_id: str
    signature: str

    def _fields(self, *, with_signature: bool) -> dict[str, Any]:
        values = {name: getattr(self, name) for name in _FIELDS}
        if not with_signature:
            del values["signature"]
        return values

    def canonical_payload(self) -> bytes:
        """The exact bytes the release key signs."""
        return _canonical(self._fields(with_signature=False))

    def canonical_bytes(self) -> bytes:
        """The only accepted on-disk encoding of the complete manifest."""
        return _canonical(self._fields(with_signature=True))

    @property
    def version(self) -> tuple[int, int, int]:
        return parse_version(self.collector_version)

    @property
    def not_before_at(self) -> datetime:
        return parse_contract_time(self.not_before)

    @property
    def expires_at_at(self) -> datetime:
        return parse_contract_time(self.expires_at)


def _canonical(values: dict[str, Any]) -> bytes:
    return json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def parse_version(value: str) -> tuple[int, int, int]:
    """A stable SENTINEL v2 version, exactly `2.x.y`."""
    if not isinstance(value, str) or not _VERSION_RE.fullmatch(value):
        raise ManifestError("invalid_version", "must be a stable 2.x.y version")
    major, minor, patch = (int(part) for part in value.split("."))
    return major, minor, patch


def parse_contract_time(value: str) -> datetime:
    """Exact UTC RFC 3339 seconds, `YYYY-MM-DDTHH:MM:SSZ`, nothing else."""
    try:
        parsed = datetime.strptime(value, _TIME_FORMAT).replace(tzinfo=UTC)
    except (TypeError, ValueError):
        raise ManifestError("invalid_time", "must be YYYY-MM-DDTHH:MM:SSZ") from None
    if parsed.strftime(_TIME_FORMAT) != value:  # rejects e.g. unpadded fields
        raise ManifestError("invalid_time", "must be YYYY-MM-DDTHH:MM:SSZ")
    return parsed


def key_id(public_key: Ed25519PublicKey) -> str:
    """First eight bytes of SHA-256 over the raw 32-byte key, as 16 hex chars."""
    raw = public_key.public_bytes(Encoding.Raw, PublicFormat.Raw)
    return hashlib.sha256(raw).hexdigest()[:16]


def _decode_signature(value: str) -> bytes:
    try:
        signature = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise ManifestError("invalid_signature_encoding") from None
    if len(signature) != _SIGNATURE_SIZE or base64.b64encode(signature).decode() != value:
        raise ManifestError("invalid_signature_encoding")
    return signature


def _reject_duplicates(pairs: Iterable[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ManifestError("not_canonical", "duplicate key")
        result[key] = value
    return result


def _check_shape(values: dict[str, Any]) -> None:
    keys = set(values)
    if keys - set(_FIELDS):
        raise ManifestError("unknown_field")
    if set(_FIELDS) - keys:
        raise ManifestError("missing_field")
    for name, expected in _FIELDS.items():
        value = values[name]
        if (expected is int and isinstance(value, bool)) or not isinstance(value, expected):
            raise ManifestError("invalid_type", name)


def _validate(values: dict[str, Any]) -> Manifest:
    _check_shape(values)
    manifest = Manifest(**values)
    if manifest.schema_version != SCHEMA_VERSION:
        raise ManifestError("unsupported_schema_version")
    current = parse_version(manifest.collector_version)
    if parse_version(manifest.min_supported_from_version) > current:
        raise ManifestError("invalid_min_supported", "exceeds collector_version")
    if manifest.platform not in PLATFORMS:
        raise ManifestError("unsupported_platform")
    if not _DIGEST_RE.fullmatch(manifest.sha256):
        raise ManifestError("invalid_sha256")
    if not 0 < manifest.size_bytes <= MAX_ARTIFACT_SIZE:
        raise ManifestError("invalid_size")
    not_before = parse_contract_time(manifest.not_before)
    expires_at = parse_contract_time(manifest.expires_at)
    if expires_at <= not_before:
        raise ManifestError("invalid_window", "expires_at must be after not_before")
    if expires_at - not_before > MAX_VALIDITY:
        raise ManifestError("invalid_window", "validity exceeds 31 days")
    if not _KEY_ID_RE.fullmatch(manifest.signing_key_id):
        raise ManifestError("invalid_key_id")
    _decode_signature(manifest.signature)
    return manifest


def parse_canonical(data: bytes, *, max_bytes: int = MAX_MANIFEST_BYTES) -> Manifest:
    """Steps 1-2: parse and validate. Only the canonical encoding, optionally
    surrounded by ASCII whitespace (the release CLI's final newline), is
    accepted."""
    if not isinstance(data, bytes):
        raise ManifestError("invalid_input")
    if len(data) > max_bytes:
        raise ManifestError("too_large")
    try:
        text = data.decode("utf-8")
        values = json.loads(text, object_pairs_hook=_reject_duplicates)
    except ManifestError:
        raise
    except (UnicodeDecodeError, ValueError):
        raise ManifestError("not_json") from None
    if not isinstance(values, dict):
        raise ManifestError("not_json", "top level must be an object")
    manifest = _validate(values)
    if data.strip() != manifest.canonical_bytes():
        raise ManifestError("not_canonical")
    return manifest


def load_public_key_pem(data: bytes) -> Ed25519PublicKey:
    """Exactly one PKIX `PUBLIC KEY` PEM block holding an Ed25519 key — the
    format the release CLI's `keygen` writes."""
    text = data.decode("ascii", errors="strict") if isinstance(data, bytes) else ""
    begin, end = "-----BEGIN PUBLIC KEY-----", "-----END PUBLIC KEY-----"
    if text.count(begin) != 1 or text.count(end) != 1 or text.strip()[-len(end):] != end:
        raise ManifestError("invalid_public_key", "need exactly one PUBLIC KEY block")
    if not text.strip().startswith(begin):
        raise ManifestError("invalid_public_key", "need exactly one PUBLIC KEY block")
    try:
        key = load_pem_public_key(data)
    except ValueError:
        raise ManifestError("invalid_public_key") from None
    if not isinstance(key, Ed25519PublicKey):
        raise ManifestError("invalid_public_key", "not Ed25519")
    return key


def verify_signature(manifest: Manifest, public_key: Ed25519PublicKey) -> None:
    """Step 4. The key must also be the one the manifest names."""
    if key_id(public_key) != manifest.signing_key_id:
        raise ManifestError("key_id_mismatch")
    try:
        public_key.verify(_decode_signature(manifest.signature), manifest.canonical_payload())
    except InvalidSignature:
        raise ManifestError("bad_signature") from None


def check_window(manifest: Manifest, now: datetime) -> None:
    """`not_before` is inclusive, `expires_at` exclusive."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if now < manifest.not_before_at:
        raise ManifestError("not_yet_valid")
    if now >= manifest.expires_at_at:
        raise ManifestError("expired")


@dataclass(frozen=True)
class LocalPolicy:
    """What this node accepts beyond a valid signature.

    `allowed_rollback_versions` is the separate, local authority a signed
    rollback manifest needs: an operator lists the exact versions this node
    may be rolled back to. Empty means no rollback is accepted.
    """

    platform: str
    current_version: str
    allowed_rollback_versions: frozenset[str] = frozenset()


def check_policy(manifest: Manifest, policy: LocalPolicy) -> None:
    """Step 5, minus freshness (see `check_window`)."""
    if manifest.platform != policy.platform:
        raise ManifestError("platform_mismatch")
    current = parse_version(policy.current_version)
    target = manifest.version
    if current < parse_version(manifest.min_supported_from_version):
        raise ManifestError("unsupported_upgrade_path")
    if manifest.rollback:
        if target >= current:
            raise ManifestError("rollback_not_lower")
        if manifest.collector_version not in policy.allowed_rollback_versions:
            raise ManifestError("rollback_not_authorized")
        return
    if target <= current:
        raise ManifestError("not_newer")


def verify(
    data: bytes,
    *,
    keys: Any,
    policy: LocalPolicy,
    now: datetime,
) -> Manifest:
    """Steps 1-5 in contract order. `keys` is a `TrustStore` (anything with
    `get(key_id) -> Ed25519PublicKey`)."""
    manifest = parse_canonical(data)
    public_key = keys.get(manifest.signing_key_id)
    verify_signature(manifest, public_key)
    check_window(manifest, now)
    check_policy(manifest, policy)
    return manifest


__all__ = [
    "MAX_ARTIFACT_SIZE",
    "MAX_MANIFEST_BYTES",
    "PLATFORMS",
    "LocalPolicy",
    "Manifest",
    "ManifestError",
    "check_policy",
    "check_window",
    "key_id",
    "load_public_key_pem",
    "parse_canonical",
    "parse_contract_time",
    "parse_version",
    "verify",
    "verify_signature",
]
