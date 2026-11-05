"""The root-owned trust store of release public keys.

A directory (default `/etc/analyselaptop/update-keys/`) holding one PKIX PEM
Ed25519 public key per `*.pem` file — the provisioned initial trust root,
plus any keys added for rotation. Keys are indexed by their contract key ID,
so a manifest signed by a key absent from this directory is rejected.

Because a writable trust store would let anyone who can write it sign
releases, it is refused unless the directory and every key file:

* are owned by the expected owner (root in production);
* are not group- or other-writable;
* are regular files/directories, not symlinks.

Any malformed key, duplicate key ID, or permission problem fails the whole
load rather than silently trusting a subset.
"""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from collector.updater.manifest import ManifestError, key_id, load_public_key_pem

DEFAULT_TRUST_DIR = "/etc/analyselaptop/update-keys"
MAX_KEYS = 16
MAX_KEY_FILE_BYTES = 4096


class TrustStoreError(ManifestError):
    """The trust store itself is unusable."""


def _check_secure(path: str, st: os.stat_result, *, owner_uid: int, kind: str) -> None:
    if st.st_uid != owner_uid:
        raise TrustStoreError("trust_store_owner", f"{kind} not owned by uid {owner_uid}")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise TrustStoreError("trust_store_mode", f"{kind} is group/other-writable: {path}")


@dataclass(frozen=True)
class TrustStore:
    keys: dict[str, Ed25519PublicKey] = field(default_factory=dict)

    @classmethod
    def load(cls, directory: str = DEFAULT_TRUST_DIR, *, owner_uid: int = 0) -> TrustStore:
        try:
            dir_stat = os.lstat(directory)
        except OSError:
            raise TrustStoreError("trust_store_missing", directory) from None
        if not stat.S_ISDIR(dir_stat.st_mode):
            raise TrustStoreError("trust_store_not_directory", directory)
        _check_secure(directory, dir_stat, owner_uid=owner_uid, kind="directory")

        keys: dict[str, Ed25519PublicKey] = {}
        names = sorted(name for name in os.listdir(directory) if name.endswith(".pem"))
        if len(names) > MAX_KEYS:
            raise TrustStoreError("trust_store_too_many_keys")
        for name in names:
            path = os.path.join(directory, name)
            # O_NOFOLLOW: a symlink planted in place of a key is refused at open.
            try:
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            except OSError:
                raise TrustStoreError("trust_store_unreadable", name) from None
            try:
                file_stat = os.fstat(fd)
                if not stat.S_ISREG(file_stat.st_mode):
                    raise TrustStoreError("trust_store_not_file", name)
                _check_secure(path, file_stat, owner_uid=owner_uid, kind="key file")
                data = os.read(fd, MAX_KEY_FILE_BYTES + 1)
            finally:
                os.close(fd)
            if len(data) > MAX_KEY_FILE_BYTES:
                raise TrustStoreError("trust_store_key_too_large", name)
            try:
                key = load_public_key_pem(data)
            except ManifestError:
                raise TrustStoreError("trust_store_bad_key", name) from None
            kid = key_id(key)
            if kid in keys:
                raise TrustStoreError("trust_store_duplicate_key", kid)
            keys[kid] = key
        if not keys:
            raise TrustStoreError("trust_store_empty", directory)
        return cls(keys=keys)

    def get(self, signing_key_id: str) -> Ed25519PublicKey:
        try:
            return self.keys[signing_key_id]
        except KeyError:
            raise ManifestError("untrusted_key") from None

    def key_ids(self) -> list[str]:
        return sorted(self.keys)
