"""Tests for collector.updater.trust_store (#33)."""
from __future__ import annotations

import os
import sys

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from collector.tests.updater.helpers import GOLDEN_DIR, public_pem
from collector.updater.manifest import ManifestError, key_id
from collector.updater.trust_store import TrustStore, TrustStoreError

UID = os.getuid() if hasattr(os, "getuid") else 0


pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the updater runs only on Linux field collectors"
)


def _store_dir(tmp_path, *keys):
    directory = tmp_path / "keys"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    for index, key in enumerate(keys):
        path = directory / f"release-{index}.pem"
        path.write_bytes(public_pem(key))
        path.chmod(0o644)
    return directory


def _reason(exc_info) -> str:
    return exc_info.value.reason


def test_loads_keys_indexed_by_contract_key_id(tmp_path):
    first, second = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    store = TrustStore.load(str(_store_dir(tmp_path, first, second)), owner_uid=UID)

    assert store.key_ids() == sorted([key_id(first.public_key()), key_id(second.public_key())])
    assert key_id(store.get(key_id(first.public_key()))) == key_id(first.public_key())


def test_golden_public_key_loads(tmp_path):
    directory = tmp_path / "keys"
    directory.mkdir()
    directory.chmod(0o755)
    (directory / "golden.pem").write_bytes((GOLDEN_DIR / "golden-public-key.pem").read_bytes())
    (directory / "golden.pem").chmod(0o644)

    assert TrustStore.load(str(directory), owner_uid=UID).key_ids() == ["56475aa75463474c"]


def test_unknown_key_id_is_untrusted(tmp_path):
    store = TrustStore.load(str(_store_dir(tmp_path, Ed25519PrivateKey.generate())), owner_uid=UID)
    with pytest.raises(ManifestError) as exc_info:
        store.get("0" * 16)
    assert _reason(exc_info) == "untrusted_key"


def test_non_pem_files_are_ignored(tmp_path):
    directory = _store_dir(tmp_path, Ed25519PrivateKey.generate())
    (directory / "README").write_text("not a key")
    assert len(TrustStore.load(str(directory), owner_uid=UID).key_ids()) == 1


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        (lambda d: d.chmod(0o775), "trust_store_mode"),
        (lambda d: d.chmod(0o757), "trust_store_mode"),
        (lambda d: (d / "release-0.pem").chmod(0o664), "trust_store_mode"),
        (lambda d: (d / "release-0.pem").chmod(0o646), "trust_store_mode"),
    ],
)
def test_writable_store_is_refused(tmp_path, setup, reason):
    directory = _store_dir(tmp_path, Ed25519PrivateKey.generate())
    setup(directory)
    with pytest.raises(TrustStoreError) as exc_info:
        TrustStore.load(str(directory), owner_uid=UID)
    assert _reason(exc_info) == reason


def test_wrong_owner_is_refused(tmp_path):
    directory = _store_dir(tmp_path, Ed25519PrivateKey.generate())
    with pytest.raises(TrustStoreError) as exc_info:
        TrustStore.load(str(directory), owner_uid=UID + 1)
    assert _reason(exc_info) == "trust_store_owner"


def test_symlinked_key_is_refused(tmp_path):
    directory = _store_dir(tmp_path)
    elsewhere = tmp_path / "elsewhere.pem"
    elsewhere.write_bytes(public_pem(Ed25519PrivateKey.generate()))
    os.symlink(elsewhere, directory / "planted.pem")
    with pytest.raises(TrustStoreError) as exc_info:
        TrustStore.load(str(directory), owner_uid=UID)
    assert _reason(exc_info) == "trust_store_unreadable"


def test_symlinked_directory_is_refused(tmp_path):
    real = _store_dir(tmp_path, Ed25519PrivateKey.generate())
    link = tmp_path / "linked"
    os.symlink(real, link)
    with pytest.raises(TrustStoreError) as exc_info:
        TrustStore.load(str(link), owner_uid=UID)
    assert _reason(exc_info) == "trust_store_not_directory"


def test_duplicate_key_is_refused(tmp_path):
    key = Ed25519PrivateKey.generate()
    with pytest.raises(TrustStoreError) as exc_info:
        TrustStore.load(str(_store_dir(tmp_path, key, key)), owner_uid=UID)
    assert _reason(exc_info) == "trust_store_duplicate_key"


def test_one_bad_key_fails_the_whole_store(tmp_path):
    directory = _store_dir(tmp_path, Ed25519PrivateKey.generate())
    (directory / "broken.pem").write_text(
        "-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----\n"
    )
    (directory / "broken.pem").chmod(0o644)
    with pytest.raises(TrustStoreError) as exc_info:
        TrustStore.load(str(directory), owner_uid=UID)
    assert _reason(exc_info) == "trust_store_bad_key"


@pytest.mark.parametrize("make", ["missing", "empty"])
def test_missing_or_empty_store_is_refused(tmp_path, make):
    directory = tmp_path / "keys"
    if make == "empty":
        directory.mkdir()
        directory.chmod(0o755)
    with pytest.raises(TrustStoreError):
        TrustStore.load(str(directory), owner_uid=UID)


def test_oversize_key_file_is_refused(tmp_path):
    directory = _store_dir(tmp_path)
    (directory / "big.pem").write_bytes(b"x" * 5000)
    (directory / "big.pem").chmod(0o644)
    with pytest.raises(TrustStoreError) as exc_info:
        TrustStore.load(str(directory), owner_uid=UID)
    assert _reason(exc_info) == "trust_store_key_too_large"
