"""Tests for collector.updater.__main__ — one update pass end to end (#33)."""
from __future__ import annotations

import json
import os
import sys
import urllib.error
from datetime import UTC, datetime

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from collector.tests.updater.helpers import NEW, OLD, FakeClock, FakeSystemd, signed
from collector.updater import __main__ as updater_main
from collector.updater.__main__ import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_REJECTED,
    EXIT_ROLLED_BACK,
    EXIT_TEMPFAIL,
    ConfigError,
    HttpsFetcher,
    RunContext,
    Unavailable,
    detect_platform,
    load_config,
    parse_config,
    run_once,
)
from collector.updater.installer import HealthPolicy, Installer, InstallError
from collector.updater.manifest import ManifestError, key_id, parse_canonical
from collector.updater.trust_store import TrustStore

NOW = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)
_UID = getattr(os, "getuid", lambda: 0)()


pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the updater runs only on Linux field collectors"
)


class FakeFetcher:
    def __init__(self, manifest: bytes | None, artifact: bytes = NEW) -> None:
        self._manifest = manifest
        self._artifact = artifact
        self.artifact_requests: list[tuple[str, str]] = []

    def manifest(self, platform):  # pylint: disable=unused-argument
        return self._manifest

    def artifact(self, platform, version):
        self.artifact_requests.append((platform, version))
        yield self._artifact


@pytest.fixture(name="private")
def _private():
    return Ed25519PrivateKey.generate()


def _context(tmp_path, private, fetcher, *, rollback=frozenset(), broken=()):
    root = str(tmp_path / "opt")
    systemd = FakeSystemd(root)
    systemd.broken.update(broken)
    clock = FakeClock()
    installer = Installer(
        root,
        run=systemd,
        health=HealthPolicy(timeout_s=30, stable_s=5, interval_s=1),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    installer.stage(parse_canonical(signed(private, OLD, collector_version="2.3.1")), [OLD])
    installer.activate("2.3.1")
    config = parse_config(
        {"base_url": "https://hub.internal:8443", "allowed_rollback_versions": sorted(rollback)}
    )
    trust = TrustStore(keys={key_id(private.public_key()): private.public_key()})
    return RunContext(
        config=config,
        installer=installer,
        fetcher=fetcher,
        trust=trust,
        platform="linux/amd64",
        now=NOW,
    )


def test_newer_signed_release_is_installed(tmp_path, private):
    fetcher = FakeFetcher(signed(private, NEW))
    ctx = _context(tmp_path, private, fetcher)

    assert run_once(ctx) == EXIT_OK

    assert ctx.installer.current_version() == "2.4.0"
    # The artifact path is derived from the *signed* version.
    assert fetcher.artifact_requests == [("linux/amd64", "2.4.0")]


def test_no_published_release_is_a_no_op(tmp_path, private):
    ctx = _context(tmp_path, private, FakeFetcher(None))
    assert run_once(ctx) == EXIT_OK
    assert ctx.installer.current_version() == "2.3.1"


def test_same_version_is_up_to_date(tmp_path, private):
    fetcher = FakeFetcher(signed(private, OLD, collector_version="2.3.1"))
    ctx = _context(tmp_path, private, fetcher)
    assert run_once(ctx) == EXIT_OK
    assert not fetcher.artifact_requests


def test_rejected_manifest_downloads_nothing(tmp_path, private):
    forger = Ed25519PrivateKey.generate()
    fetcher = FakeFetcher(signed(forger))
    ctx = _context(tmp_path, private, fetcher)

    with pytest.raises(ManifestError) as exc_info:
        run_once(ctx)
    assert exc_info.value.reason == "untrusted_key"
    assert not fetcher.artifact_requests
    assert ctx.installer.current_version() == "2.3.1"


def test_unauthorized_rollback_is_rejected(tmp_path, private):
    fetcher = FakeFetcher(signed(private, OLD, collector_version="2.3.0", rollback=True))
    ctx = _context(tmp_path, private, fetcher)
    with pytest.raises(ManifestError) as exc_info:
        run_once(ctx)
    assert exc_info.value.reason == "rollback_not_authorized"


def test_authorized_rollback_is_installed(tmp_path, private):
    fetcher = FakeFetcher(signed(private, OLD, collector_version="2.3.0", rollback=True), OLD)
    ctx = _context(tmp_path, private, fetcher, rollback={"2.3.0"})
    assert run_once(ctx) == EXIT_OK
    assert ctx.installer.current_version() == "2.3.0"


def test_tampered_artifact_is_not_installed(tmp_path, private):
    fetcher = FakeFetcher(signed(private, NEW), artifact=NEW[:-1] + b"!")
    ctx = _context(tmp_path, private, fetcher)
    with pytest.raises(InstallError) as exc_info:
        run_once(ctx)
    assert exc_info.value.reason == "artifact_digest_mismatch"
    assert ctx.installer.current_version() == "2.3.1"


def test_unhealthy_release_is_rolled_back(tmp_path, private):
    ctx = _context(tmp_path, private, FakeFetcher(signed(private, NEW)), broken={NEW})
    with pytest.raises(InstallError) as exc_info:
        run_once(ctx)
    assert exc_info.value.rolled_back
    assert ctx.installer.current_version() == "2.3.1"


# ------------------------------------------------------------------ main()


def _patch_run(monkeypatch, exc):
    def boom(_ctx):
        raise exc

    monkeypatch.setattr(updater_main, "run_once", boom)
    monkeypatch.setattr(updater_main, "load_config", lambda path: parse_config(
        {"base_url": "https://hub.internal:8443"}
    ))
    monkeypatch.setattr(updater_main.TrustStore, "load", classmethod(lambda cls, d: cls()))
    monkeypatch.setattr(updater_main, "detect_platform", lambda: "linux/amd64")


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (ManifestError("bad_signature"), EXIT_REJECTED),
        (InstallError("health_check_failed", rolled_back=True), EXIT_ROLLED_BACK),
        (InstallError("rollback_unhealthy"), 4),
        (InstallError("busy"), EXIT_TEMPFAIL),
        (Unavailable("ConnectionRefusedError"), EXIT_TEMPFAIL),
        (ConfigError("broken"), EXIT_ERROR),
    ],
)
def test_main_maps_outcomes_to_exit_codes(monkeypatch, exc, code):
    _patch_run(monkeypatch, exc)
    assert updater_main.main([]) == code


def test_main_rejects_unexpected_arguments():
    assert updater_main.main(["--url", "https://evil"]) == EXIT_ERROR


# ------------------------------------------------------------------ config


def _write_config(tmp_path, values, mode=0o644):
    path = tmp_path / "updater.json"
    path.write_text(json.dumps(values))
    path.chmod(mode)
    return str(path)


def test_load_config_reads_a_secure_file(tmp_path):
    path = _write_config(
        tmp_path,
        {"base_url": "https://hub.internal:8443/", "allowed_rollback_versions": ["2.3.0"]},
    )
    config = load_config(path, owner_uid=_UID)
    assert config.base_url == "https://hub.internal:8443"
    assert config.allowed_rollback_versions == frozenset({"2.3.0"})


def test_writable_config_is_refused(tmp_path):
    path = _write_config(tmp_path, {"base_url": "https://hub.internal"}, mode=0o666)
    with pytest.raises(ConfigError):
        load_config(path, owner_uid=_UID)


def test_foreign_owned_config_is_refused(tmp_path):
    path = _write_config(tmp_path, {"base_url": "https://hub.internal"})
    with pytest.raises(ConfigError):
        load_config(path, owner_uid=_UID + 1)


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"base_url": "http://hub.internal"},
        {"base_url": "https://user:pw@hub.internal"},
        {"base_url": "https://hub.internal?x=1"},
        {"base_url": "https://hub.internal", "unknown": 1},
        {"base_url": "https://hub.internal", "allowed_rollback_versions": ["v2"]},
        {"base_url": "https://hub.internal", "client_cert_file": "/c.pem"},
        {"base_url": "https://hub.internal", "health_timeout_s": 0},
        {"base_url": "https://hub.internal", "health_timeout_s": True},
        [],
    ],
)
def test_invalid_config_is_refused(raw):
    with pytest.raises(ConfigError):
        parse_config(raw)


def test_platform_detection(monkeypatch):
    monkeypatch.setattr(updater_main.sys, "platform", "linux")
    monkeypatch.setattr(updater_main.platform_module, "machine", lambda: "aarch64")
    assert detect_platform() == "linux/arm64"
    monkeypatch.setattr(updater_main.platform_module, "machine", lambda: "armv7l")
    with pytest.raises(ConfigError):
        detect_platform()
    monkeypatch.setattr(updater_main.sys, "platform", "win32")
    with pytest.raises(ConfigError):
        detect_platform()


# ------------------------------------------------------------------ fetcher


class _Response:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self, size: int) -> bytes:
        chunk, self._data = self._data[:size], self._data[size:]
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fetcher(monkeypatch, responses):
    fetcher = HttpsFetcher(parse_config({"base_url": "https://hub.internal:8443"}))
    opened = []

    def fake_open(url, timeout):  # pylint: disable=unused-argument
        opened.append(url)
        result = responses[url] if isinstance(responses, dict) else responses
        if isinstance(result, Exception):
            raise result
        return _Response(result)

    monkeypatch.setattr(fetcher._opener, "open", fake_open)  # pylint: disable=protected-access
    return fetcher, opened


def test_fetcher_uses_the_fixed_contract_paths(monkeypatch):
    base = "https://hub.internal:8443/api/v1/collector/updates/linux-amd64"
    fetcher, opened = _fetcher(
        monkeypatch, {f"{base}/latest": b"{}", f"{base}/2.4.0/artifact": b"x" * 100_000}
    )

    assert fetcher.manifest("linux/amd64") == b"{}"
    assert b"".join(fetcher.artifact("linux/amd64", "2.4.0")) == b"x" * 100_000
    assert opened == [f"{base}/latest", f"{base}/2.4.0/artifact"]


def test_fetcher_bounds_the_manifest_read(monkeypatch):
    fetcher, _ = _fetcher(monkeypatch, b"x" * 10_000)
    with pytest.raises(ManifestError) as exc_info:
        fetcher.manifest("linux/amd64")
    assert exc_info.value.reason == "too_large"


def test_fetcher_refuses_an_unvalidated_version(monkeypatch):
    fetcher, opened = _fetcher(monkeypatch, b"")
    with pytest.raises(ManifestError):
        list(fetcher.artifact("linux/amd64", "../../etc/passwd"))
    assert not opened


def test_fetcher_maps_http_errors(monkeypatch):
    def http_error(code):
        return urllib.error.HTTPError("https://x", code, "msg", {}, None)

    fetcher, _ = _fetcher(monkeypatch, http_error(404))
    assert fetcher.manifest("linux/amd64") is None
    fetcher, _ = _fetcher(monkeypatch, http_error(503))
    with pytest.raises(Unavailable):
        fetcher.manifest("linux/amd64")
    fetcher, _ = _fetcher(monkeypatch, http_error(403))
    with pytest.raises(ManifestError):
        fetcher.manifest("linux/amd64")
    fetcher, _ = _fetcher(monkeypatch, urllib.error.URLError("refused"))
    with pytest.raises(Unavailable):
        fetcher.manifest("linux/amd64")


def test_redirects_are_not_followed():
    redirect = updater_main._NoRedirect()  # pylint: disable=protected-access
    assert redirect.redirect_request(None, None, 302, "Found", {}, "https://elsewhere") is None


def test_unreadable_tls_material_is_a_config_error(tmp_path):
    config = parse_config({"base_url": "https://hub.internal", "ca_file": str(tmp_path / "nope")})
    with pytest.raises(ConfigError):
        HttpsFetcher(config)
