"""Signed collector updater (ADR 0006, issue #33).

A separate, privileged entry point (`python -m collector.updater`) that runs
as root from `analyselaptop-updater.service`. It shares a source root with
the collector but none of its runtime privileges or inputs: the unprivileged
collector never supplies a manifest, URL, path, command, or update
instruction.

Release-side authority: `docs/contracts/COLLECTOR-UPDATE-MANIFEST-V1.md`.

Modules:

* `manifest` — canonical parse, schema validation, Ed25519 verification and
  local policy (platform, monotonic version, compatibility, rollback);
* `trust_store` — the root-owned directory of trusted release public keys;
* `installer` — stream-verified staging, atomic versioned-symlink switch,
  service restart, bounded health check and automatic rollback.
"""
