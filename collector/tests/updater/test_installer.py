"""Tests for collector.updater.installer — staging, atomic switch, restart,
health check and rollback (#33). systemctl is replaced by a scripted fake."""
from __future__ import annotations

import hashlib
import os
import sys
import threading
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from collector.tests.updater.helpers import NEW, OLD, FakeClock, FakeSystemd, signed
from collector.updater.installer import (
    ARTIFACT_NAME,
    CommandResult,
    HealthPolicy,
    Installer,
    InstallError,
    systemctl_runner,
)
from collector.updater.manifest import parse_canonical

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the updater runs only on Linux field collectors"
)


@pytest.fixture(name="private")
def _private():
    return Ed25519PrivateKey.generate()


def _manifest(private, artifact=NEW, **overrides):
    return parse_canonical(signed(private, artifact, **overrides))


def _installer(tmp_path, systemd=None, **health):
    root = str(tmp_path / "opt")
    clock = FakeClock()
    fake = systemd or FakeSystemd(root)
    installer = Installer(
        root,
        run=fake,
        health=HealthPolicy(**({"timeout_s": 30, "stable_s": 5, "interval_s": 1} | health)),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    return installer, fake


def _bootstrap(installer, private, version="2.3.1", artifact=OLD):
    installer.stage(_manifest(private, artifact, collector_version=version), [artifact])
    installer.activate(version)


def _chunks(data: bytes, size: int = 7):
    return (data[i : i + size] for i in range(0, len(data), size))


# ------------------------------------------------------------------ staging


def test_stage_streams_and_verifies_into_a_release_dir(tmp_path, private):
    installer, _ = _installer(tmp_path)
    final = installer.stage(_manifest(private), _chunks(NEW))

    binary = os.path.join(final, ARTIFACT_NAME)
    assert final.endswith(os.path.join("releases", "2.4.0"))
    assert Path(binary).read_bytes() == NEW
    assert os.stat(binary).st_mode & 0o777 == 0o755
    assert os.stat(installer.staging).st_mode & 0o777 == 0o700
    assert os.listdir(installer.staging) == []


def test_oversize_stream_is_cut_off_while_streaming(tmp_path, private):
    installer, _ = _installer(tmp_path)
    consumed = []

    def endless():
        while True:
            consumed.append(1)
            yield b"x" * 16

    with pytest.raises(InstallError) as exc_info:
        installer.stage(_manifest(private), endless())
    assert exc_info.value.reason == "artifact_too_large"
    assert len(consumed) <= len(NEW) // 16 + 2
    assert os.listdir(installer.staging) == []
    assert not os.path.exists(os.path.join(installer.releases, "2.4.0"))


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (NEW[:-1], "artifact_size_mismatch"),
        (NEW[:-1] + b"?", "artifact_digest_mismatch"),
    ],
)
def test_wrong_artifact_never_reaches_releases(tmp_path, private, body, reason):
    installer, _ = _installer(tmp_path)
    with pytest.raises(InstallError) as exc_info:
        installer.stage(_manifest(private), [body])
    assert exc_info.value.reason == reason
    assert os.listdir(installer.staging) == []
    assert os.listdir(installer.releases) == []


def test_interrupted_stream_leaves_nothing_behind(tmp_path, private):
    installer, _ = _installer(tmp_path)

    def dies():
        yield NEW[:5]
        raise ConnectionResetError

    with pytest.raises(ConnectionResetError):
        installer.stage(_manifest(private), dies())
    assert os.listdir(installer.staging) == []


def test_existing_identical_release_is_reused(tmp_path, private):
    installer, _ = _installer(tmp_path)
    first = installer.stage(_manifest(private), [NEW])
    inode = os.stat(os.path.join(first, ARTIFACT_NAME)).st_ino

    second = installer.stage(_manifest(private), [NEW])

    assert os.stat(os.path.join(second, ARTIFACT_NAME)).st_ino == inode


def test_tampered_existing_release_is_replaced(tmp_path, private):
    installer, _ = _installer(tmp_path)
    final = installer.stage(_manifest(private), [NEW])
    Path(final, ARTIFACT_NAME).write_bytes(b"tampered on disk")

    installer.stage(_manifest(private), [NEW])

    assert Path(final, ARTIFACT_NAME).read_bytes() == NEW
    assert [n for n in os.listdir(installer.releases) if n.startswith(".")] == []


# ------------------------------------------------------------------ switching


def test_activate_switches_current_and_keeps_previous(tmp_path, private):
    installer, _ = _installer(tmp_path)
    _bootstrap(installer, private)
    installer.stage(_manifest(private), [NEW])

    assert installer.activate("2.4.0") == "2.3.1"

    assert installer.current_version() == "2.4.0"
    assert installer.previous_version() == "2.3.1"
    assert os.readlink(installer.current_link) == os.path.join("releases", "2.4.0")


def test_activate_refuses_a_missing_release(tmp_path):
    installer, _ = _installer(tmp_path)
    with pytest.raises(InstallError) as exc_info:
        installer.activate("2.9.9")
    assert exc_info.value.reason == "release_missing"


def test_current_pointing_outside_releases_is_refused(tmp_path):
    installer, _ = _installer(tmp_path)
    os.makedirs(installer.root)
    os.symlink("/usr/bin", installer.current_link)
    with pytest.raises(InstallError) as exc_info:
        installer.current_version()
    assert exc_info.value.reason == "unexpected_link_target"


def test_recover_removes_interrupted_work(tmp_path, private):
    installer, _ = _installer(tmp_path)
    _bootstrap(installer, private)
    Path(installer.staging, "2.4.0.abc.partial").touch()
    os.mkdir(os.path.join(installer.releases, ".2.4.0.abc.tmp"))
    os.symlink("releases/2.4.0", os.path.join(installer.root, ".link-abc"))

    installer.recover()

    assert os.listdir(installer.staging) == []
    assert os.listdir(installer.releases) == ["2.3.1"]
    assert not os.path.lexists(os.path.join(installer.root, ".link-abc"))
    assert installer.current_version() == "2.3.1"


def test_lock_admits_one_updater(tmp_path):
    installer, _ = _installer(tmp_path)
    other, _ = _installer(tmp_path)
    entered = threading.Event()

    with installer.locked():
        entered.set()
        with pytest.raises(InstallError) as exc_info:
            with other.locked():
                pass
        assert exc_info.value.reason == "busy"
    with other.locked():
        pass


# ------------------------------------------------------------------ apply


def test_apply_installs_restarts_and_prunes(tmp_path, private):
    installer, systemd = _installer(tmp_path)
    _bootstrap(installer, private, "2.2.0", b"oldest build\n")
    _bootstrap(installer, private, "2.3.1", OLD)

    assert installer.apply(_manifest(private), _chunks(NEW)) == "2.4.0"

    assert installer.current_version() == "2.4.0"
    assert installer.previous_version() == "2.3.1"
    assert sorted(os.listdir(installer.releases)) == ["2.3.1", "2.4.0"]
    assert ["systemctl", "restart", "analyselaptop-collector.service"] in systemd.calls
    assert all(call[-1] == "analyselaptop-collector.service" for call in systemd.calls)


def test_crash_looping_release_is_rolled_back(tmp_path, private):
    installer, systemd = _installer(tmp_path)
    _bootstrap(installer, private)
    systemd.broken.add(NEW)

    with pytest.raises(InstallError) as exc_info:
        installer.apply(_manifest(private), [NEW])

    assert exc_info.value.reason == "health_check_failed"
    assert exc_info.value.rolled_back is True
    assert installer.current_version() == "2.3.1"
    assert installer.previous_version() == "2.4.0"


def test_failed_restart_is_rolled_back(tmp_path, private):
    installer, systemd = _installer(tmp_path)
    _bootstrap(installer, private)
    calls = {"n": 0}
    original = systemd.__call__

    def first_restart_fails(argv):
        if argv[1] == "restart":
            calls["n"] += 1
            if calls["n"] == 1:
                return CommandResult(1, "")
        return original(argv)

    installer._run = first_restart_fails  # pylint: disable=protected-access
    with pytest.raises(InstallError) as exc_info:
        installer.apply(_manifest(private), [NEW])
    assert exc_info.value.rolled_back is True
    assert installer.current_version() == "2.3.1"


def test_unhealthy_rollback_is_reported(tmp_path, private):
    installer, systemd = _installer(tmp_path)
    _bootstrap(installer, private)
    systemd.broken.update({NEW, OLD})

    with pytest.raises(InstallError) as exc_info:
        installer.apply(_manifest(private), [NEW])
    assert exc_info.value.reason == "rollback_unhealthy"
    assert installer.current_version() == "2.3.1"


def test_health_check_needs_continuous_stability(tmp_path, private):
    """An active unit that flaps back to activating must not pass."""
    installer, _ = _installer(tmp_path, stable_s=3, timeout_s=8)
    _bootstrap(installer, private)
    states = iter(["active", "active", "activating"] * 10)

    def flapping(argv):
        if argv[1] == "is-active":
            return CommandResult(0, next(states))
        return CommandResult(0, "0")

    installer._run = flapping  # pylint: disable=protected-access
    assert installer.restart_and_check() is False


def test_health_check_passes_after_stable_window(tmp_path, private):
    installer, _ = _installer(tmp_path, stable_s=3, timeout_s=10)
    _bootstrap(installer, private)
    assert installer.restart_and_check() is True


def test_only_systemctl_may_run():
    with pytest.raises(ValueError):
        systemctl_runner(["sh", "-c", "true"])


def test_systemctl_runner_survives_a_missing_binary(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    result = systemctl_runner(["systemctl", "is-active", "x.service"])
    assert isinstance(result.returncode, int)


@pytest.mark.parametrize("service", ["-evil.service", "a b.service", "collector.timer", ""])
def test_service_name_is_validated(tmp_path, service):
    with pytest.raises(ValueError):
        Installer(str(tmp_path), service=service)


def test_staged_binary_matches_signed_digest(tmp_path, private):
    installer, _ = _installer(tmp_path)
    final = installer.stage(_manifest(private), [NEW])
    digest = hashlib.sha256(Path(final, ARTIFACT_NAME).read_bytes()).hexdigest()
    assert digest == _manifest(private).sha256
