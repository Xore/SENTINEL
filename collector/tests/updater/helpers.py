"""Shared builders for updater tests: sign real manifests with throwaway keys."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from collector.updater.installer import ARTIFACT_NAME, CommandResult
from collector.updater.manifest import key_id

GOLDEN_DIR = (
    Path(__file__).resolve().parents[3]
    / "backend" / "api" / "internal" / "updatemanifest" / "testdata"
)
ARTIFACT = b"#!/bin/sh\necho sentinel collector test build\n"


def public_pem(private: Ed25519PrivateKey) -> bytes:
    return private.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)


def unsigned_fields(artifact: bytes = ARTIFACT, **overrides) -> dict:
    fields = {
        "collector_version": "2.4.0",
        "expires_at": "2026-11-30T00:00:00Z",
        "min_supported_from_version": "2.0.0",
        "not_before": "2026-11-01T00:00:00Z",
        "platform": "linux/amd64",
        "rollback": False,
        "schema_version": 1,
        "sha256": hashlib.sha256(artifact).hexdigest(),
        "size_bytes": len(artifact),
    }
    fields.update(overrides)
    return fields


def canonical(values: dict) -> bytes:
    return json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sign(private: Ed25519PrivateKey, fields: dict) -> bytes:
    """A complete canonical manifest, signed the way the release CLI signs."""
    payload = dict(fields)
    payload["signing_key_id"] = key_id(private.public_key())
    signature = private.sign(canonical(payload))
    payload["signature"] = base64.b64encode(signature).decode()
    return canonical(payload) + b"\n"


def signed(private: Ed25519PrivateKey, artifact: bytes = ARTIFACT, **overrides) -> bytes:
    return sign(private, unsigned_fields(artifact, **overrides))


OLD = b"old collector build\n"
NEW = b"new collector build, version 2.4.0\n"


class FakeSystemd:
    """Scripted `systemctl`: the unit becomes `active`, or crash-loops when
    the running binary's bytes are in `broken`."""

    def __init__(self, installer_root: str) -> None:
        self.root = installer_root
        self.calls: list[list[str]] = []
        self.broken: set[bytes] = set()
        self.restart_fails = False
        self.restarts = 0

    def _running(self) -> bytes:
        with open(os.path.join(self.root, "current", ARTIFACT_NAME), "rb") as handle:
            return handle.read()

    def __call__(self, argv: list[str]) -> CommandResult:
        self.calls.append(argv)
        verb = argv[1]
        if verb == "restart":
            return CommandResult(1 if self.restart_fails else 0, "")
        if verb == "is-active":
            if self._running() in self.broken:
                self.restarts += 1
                return CommandResult(3, "activating")
            return CommandResult(0, "active")
        if verb == "show":
            return CommandResult(0, str(self.restarts))
        raise AssertionError(argv)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
