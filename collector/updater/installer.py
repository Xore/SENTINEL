"""ADR 0006's atomic installer: stream-verified staging, versioned-symlink
switch, named-service restart, bounded health check, automatic rollback.

On-disk layout under the install root (default `/opt/analyselaptop`), all
root-owned:

    releases/<version>/analyselaptop-collector   the binary, mode 0755
    current  -> releases/<version>               what the service runs
    previous -> releases/<version>               the rollback target
    staging/                                     mode 0700, same filesystem
    .updater.lock                                one updater at a time

The installed version is read from the `current` symlink — there is no
second state file that could disagree with what actually runs.

Crash safety: every visible change is one `rename(2)` (`os.replace`) on the
same filesystem, followed by a directory fsync. A crash leaves either the
old or the new symlink, never a half-written binary under `releases/` or a
dangling `current`. Leftover `*.partial` files and `.tmp` directories are
removed by `recover()` on the next run.

The only command ever executed is `systemctl` with a fixed argument list for
the one configured unit; nothing here takes a shell, URL or path from the
collector.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

import structlog

from collector.updater.manifest import Manifest, ManifestError, parse_version
from collector.validation import validate_service_name

log = structlog.get_logger()

ARTIFACT_NAME = "analyselaptop-collector"
DEFAULT_INSTALL_ROOT = "/opt/analyselaptop"
DEFAULT_SERVICE = "analyselaptop-collector.service"
_SYSTEMCTL_TIMEOUT_S = 60.0


class InstallError(Exception):
    """An install step failed. `reason` is a fixed code; `rolled_back` says
    whether the previous release is running again."""

    def __init__(self, reason: str, *, rolled_back: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.rolled_back = rolled_back


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str


Runner = Callable[[list[str]], CommandResult]


def systemctl_runner(argv: list[str]) -> CommandResult:
    """Run a fixed `systemctl` argv — no shell, bounded time, scrubbed env."""
    if not argv or argv[0] != "systemctl":
        raise ValueError("only systemctl may be run")
    try:
        completed = subprocess.run(  # noqa: S603 — fixed argv, no shell
            argv,
            capture_output=True,
            text=True,
            timeout=_SYSTEMCTL_TIMEOUT_S,
            check=False,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return CommandResult(returncode=-1, stdout="")
    return CommandResult(returncode=completed.returncode, stdout=completed.stdout.strip())


# The updater runs only on Linux field collectors (ADR 0006); Windows is a
# development platform where the module must still import.
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


def _fsync_dir(path: str) -> None:
    if sys.platform == "win32":
        return  # no directory handles to fsync
    fd = os.open(path, os.O_RDONLY | _O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class HealthPolicy:
    """`stable_s` of continuous `active` state with no automatic restart,
    reached within `timeout_s` of the restart."""

    timeout_s: float = 90.0
    stable_s: float = 15.0
    interval_s: float = 1.0


class Installer:  # pylint: disable=too-many-instance-attributes
    def __init__(
        self,
        root: str = DEFAULT_INSTALL_ROOT,
        *,
        service: str = DEFAULT_SERVICE,
        run: Runner = systemctl_runner,
        health: HealthPolicy | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        validate_service_name(service)
        if not service.endswith(".service"):
            raise ValueError("service must be a .service unit")
        self.root = root
        self.service = service
        self._run = run
        self._health = health or HealthPolicy()
        self._monotonic = monotonic
        self._sleep = sleep
        self.releases = os.path.join(root, "releases")
        self.staging = os.path.join(root, "staging")
        self.current_link = os.path.join(root, "current")
        self.previous_link = os.path.join(root, "previous")

    # ---------------------------------------------------------------- state

    def _link_version(self, link: str) -> str | None:
        try:
            target = os.readlink(link)
        except FileNotFoundError:
            return None
        head, version = os.path.split(target.rstrip("/"))
        if head != "releases":
            raise InstallError("unexpected_link_target")
        try:
            parse_version(version)
        except ManifestError:
            raise InstallError("unexpected_link_target") from None
        if not os.path.isfile(os.path.join(self.releases, version, ARTIFACT_NAME)):
            raise InstallError("dangling_link")
        return version

    def current_version(self) -> str | None:
        return self._link_version(self.current_link)

    def previous_version(self) -> str | None:
        return self._link_version(self.previous_link)

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """Exclusive, non-blocking: a second updater run exits as busy."""
        if sys.platform == "win32":
            raise InstallError("unsupported_platform")
        import fcntl  # pylint: disable=import-outside-toplevel

        os.makedirs(self.root, mode=0o755, exist_ok=True)
        fd = os.open(os.path.join(self.root, ".updater.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise InstallError("busy") from None
                raise
            yield
        finally:
            os.close(fd)

    def recover(self) -> None:
        """Remove what an interrupted run left behind."""
        if os.path.isdir(self.staging):
            for name in os.listdir(self.staging):
                if name.endswith(".partial"):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(os.path.join(self.staging, name))
        if os.path.isdir(self.releases):
            for name in os.listdir(self.releases):
                if name.startswith(".") and name.endswith(".tmp"):
                    shutil.rmtree(os.path.join(self.releases, name), ignore_errors=True)
        for name in os.listdir(self.root) if os.path.isdir(self.root) else []:
            if name.startswith(".link-") and os.path.islink(os.path.join(self.root, name)):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(os.path.join(self.root, name))

    # ---------------------------------------------------------------- staging

    def stage(self, manifest: Manifest, chunks: Iterable[bytes]) -> str:
        """Steps 6-7: stream the artifact into the install filesystem,
        enforcing the signed size *while* streaming, then compare SHA-256.
        Returns the verified release directory."""
        version = manifest.collector_version
        parse_version(version)
        os.makedirs(self.staging, mode=0o700, exist_ok=True)
        os.chmod(self.staging, 0o700)
        os.makedirs(self.releases, mode=0o755, exist_ok=True)
        partial = os.path.join(self.staging, f"{version}.{uuid.uuid4().hex}.partial")
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600)
        try:
            digest = hashlib.sha256()
            written = 0
            with os.fdopen(fd, "wb") as out:
                for chunk in chunks:
                    written += len(chunk)
                    if written > manifest.size_bytes:
                        raise InstallError("artifact_too_large")
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            if written != manifest.size_bytes:
                raise InstallError("artifact_size_mismatch")
            if digest.hexdigest() != manifest.sha256:
                raise InstallError("artifact_digest_mismatch")
            os.chmod(partial, 0o755)
            return self._promote(partial, manifest)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(partial)
            raise

    def _promote(self, partial: str, manifest: Manifest) -> str:
        version = manifest.collector_version
        final = os.path.join(self.releases, version)
        if os.path.isdir(final):
            if _file_matches(os.path.join(final, ARTIFACT_NAME), manifest):
                os.unlink(partial)
                return final
            # Same version, different bytes: never trust it. Move it aside
            # atomically so the verified artifact can take the name.
            aside = os.path.join(self.releases, f".rejected-{version}-{uuid.uuid4().hex}.tmp")
            os.replace(final, aside)
            shutil.rmtree(aside, ignore_errors=True)
        tmp_dir = os.path.join(self.releases, f".{version}.{uuid.uuid4().hex}.tmp")
        os.mkdir(tmp_dir, 0o755)
        os.replace(partial, os.path.join(tmp_dir, ARTIFACT_NAME))
        _fsync_dir(tmp_dir)
        os.replace(tmp_dir, final)
        _fsync_dir(self.releases)
        _fsync_dir(self.staging)
        return final

    # ---------------------------------------------------------------- switch

    def _point(self, link: str, version: str) -> None:
        tmp = os.path.join(self.root, f".link-{uuid.uuid4().hex}")
        os.symlink(os.path.join("releases", version), tmp)
        os.replace(tmp, link)
        _fsync_dir(self.root)

    def activate(self, version: str) -> str | None:
        """Make `version` current; the old current becomes `previous`.
        Returns the old current version."""
        parse_version(version)
        if not os.path.isfile(os.path.join(self.releases, version, ARTIFACT_NAME)):
            raise InstallError("release_missing")
        old = self.current_version()
        if old is not None and old != version:
            self._point(self.previous_link, old)
        self._point(self.current_link, version)
        return old

    # ---------------------------------------------------------------- service

    def _systemctl(self, *args: str) -> CommandResult:
        return self._run(["systemctl", *args, self.service])

    def _restarts(self) -> int | None:
        result = self._run(["systemctl", "show", "-p", "NRestarts", "--value", self.service])
        if result.returncode != 0:
            return None
        try:
            return int(result.stdout)
        except ValueError:
            return None

    def restart_and_check(self) -> bool:
        """Restart the unit, then require `stable_s` of continuous `active`
        with no automatic restart, within `timeout_s`."""
        baseline = self._restarts()
        if self._systemctl("restart").returncode != 0:
            return False
        deadline = self._monotonic() + self._health.timeout_s
        stable_since: float | None = None
        while self._monotonic() < deadline:
            active = self._systemctl("is-active").stdout == "active"
            restarts = self._restarts()
            crashed = baseline is not None and restarts is not None and restarts > baseline
            if crashed:
                return False
            if active:
                now = self._monotonic()
                stable_since = now if stable_since is None else stable_since
                if now - stable_since >= self._health.stable_s:
                    return True
            else:
                stable_since = None
            self._sleep(self._health.interval_s)
        return False

    # ---------------------------------------------------------------- apply

    def apply(self, manifest: Manifest, chunks: Iterable[bytes]) -> str:
        """Stage, switch, restart, health-check; on failure switch back and
        restart the previous release. Returns the now-running version."""
        self.stage(manifest, chunks)
        old = self.activate(manifest.collector_version)
        log.info("updater.activated", version=manifest.collector_version, previous=old)
        if self.restart_and_check():
            self.prune()
            log.info("updater.healthy", version=manifest.collector_version)
            return manifest.collector_version
        log.error("updater.health_check_failed", version=manifest.collector_version)
        if old is None:
            raise InstallError("health_check_failed")
        self._point(self.current_link, old)
        self._point(self.previous_link, manifest.collector_version)
        if self.restart_and_check():
            log.warning("updater.rolled_back", version=old)
            raise InstallError("health_check_failed", rolled_back=True)
        log.critical("updater.rollback_unhealthy", version=old)
        raise InstallError("rollback_unhealthy")

    def prune(self) -> None:
        """Keep only `current` and `previous` (bounded disk on a Pi)."""
        keep = {self.current_version(), self.previous_version()}
        for name in os.listdir(self.releases):
            path = os.path.join(self.releases, name)
            if name not in keep and os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)


def _file_matches(path: str, manifest: Manifest) -> bool:
    try:
        with open(path, "rb") as handle:
            digest = hashlib.sha256()
            size = 0
            while block := handle.read(1 << 20):
                size += len(block)
                if size > manifest.size_bytes:
                    return False
                digest.update(block)
    except OSError:
        return False
    return size == manifest.size_bytes and digest.hexdigest() == manifest.sha256
