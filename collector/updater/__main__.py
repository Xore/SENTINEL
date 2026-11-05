"""`python -m collector.updater` — one update pass, run by
`analyselaptop-updater.timer` through `analyselaptop-updater.service`.

1. read the root-owned updater config (`/etc/analyselaptop/updater.json`);
2. GET the fixed manifest path for this node's detected platform;
3. verify it (contract steps 1-5) against the root-owned trust store and
   the version the `current` symlink names;
4. GET the fixed artifact path derived from the *signed* version, streaming
   it into staging with the signed size enforced (steps 6-7);
5. hand it to the atomic installer (step 8).

Exit codes: 0 up to date or updated; 1 configuration or unexpected error;
2 manifest/artifact rejected; 3 install failed and the previous release was
restored; 4 the restored release is unhealthy too (needs an operator);
75 temporary (busy, or the hub unreachable) — the timer retries later.
"""
from __future__ import annotations

import json
import os
import platform as platform_module
import ssl
import stat
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol
from urllib.parse import quote, urlparse

import structlog

from collector.updater.installer import (
    DEFAULT_INSTALL_ROOT,
    DEFAULT_SERVICE,
    HealthPolicy,
    Installer,
    InstallError,
)
from collector.updater.manifest import (
    MAX_MANIFEST_BYTES,
    LocalPolicy,
    ManifestError,
    parse_version,
    verify,
)
from collector.updater.trust_store import DEFAULT_TRUST_DIR, TrustStore

log = structlog.get_logger()

DEFAULT_CONFIG_PATH = "/etc/analyselaptop/updater.json"
MAX_CONFIG_BYTES = 16 * 1024
_CHUNK = 64 * 1024

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REJECTED = 2
EXIT_ROLLED_BACK = 3
EXIT_ROLLBACK_FAILED = 4
EXIT_TEMPFAIL = 75

_MACHINES = {
    "x86_64": "linux/amd64",
    "amd64": "linux/amd64",
    "aarch64": "linux/arm64",
    "arm64": "linux/arm64",
}


class ConfigError(ValueError):
    pass


class Unavailable(Exception):
    """The hub could not be reached or answered with a server error."""


@dataclass(frozen=True)
class UpdaterConfig:  # pylint: disable=too-many-instance-attributes
    base_url: str
    ca_file: str | None = None
    client_cert_file: str | None = None
    client_key_file: str | None = None
    trust_dir: str = DEFAULT_TRUST_DIR
    install_root: str = DEFAULT_INSTALL_ROOT
    service: str = DEFAULT_SERVICE
    allowed_rollback_versions: frozenset[str] = field(default_factory=frozenset)
    request_timeout_s: float = 30.0
    health_timeout_s: float = 90.0
    health_stable_s: float = 15.0


_CONFIG_KEYS: dict[str, type | tuple[type, ...]] = {
    "base_url": str,
    "ca_file": str,
    "client_cert_file": str,
    "client_key_file": str,
    "trust_dir": str,
    "install_root": str,
    "service": str,
    "allowed_rollback_versions": list,
    "request_timeout_s": (int, float),
    "health_timeout_s": (int, float),
    "health_stable_s": (int, float),
}


def load_config(path: str = DEFAULT_CONFIG_PATH, *, owner_uid: int = 0) -> UpdaterConfig:
    """The config decides where the updater fetches from and what it may
    roll back to, so it gets the same ownership rule as the trust store."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise ConfigError(f"cannot open {path}: {exc.strerror}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != owner_uid:
            raise ConfigError(f"{path} must be a regular file owned by uid {owner_uid}")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ConfigError(f"{path} must not be group/other-writable")
        data = os.read(fd, MAX_CONFIG_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_CONFIG_BYTES:
        raise ConfigError(f"{path} is too large")
    try:
        raw = json.loads(data)
    except ValueError:
        raise ConfigError(f"{path} is not valid JSON") from None
    return parse_config(raw)


def _check_base_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ConfigError("base_url must be an https:// URL")
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ConfigError("base_url must not carry credentials, a query or a fragment")


def parse_config(raw: object) -> UpdaterConfig:
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    unknown = set(raw) - set(_CONFIG_KEYS)
    if unknown:
        raise ConfigError(f"unknown config keys: {sorted(unknown)}")
    for key, expected in _CONFIG_KEYS.items():
        if key in raw and (isinstance(raw[key], bool) or not isinstance(raw[key], expected)):
            raise ConfigError(f"{key} has the wrong type")
    if "base_url" not in raw:
        raise ConfigError("base_url is required")
    _check_base_url(raw["base_url"])
    if ("client_cert_file" in raw) != ("client_key_file" in raw):
        raise ConfigError("client_cert_file and client_key_file go together")
    rollback = raw.get("allowed_rollback_versions", [])
    for version in rollback:
        if not isinstance(version, str):
            raise ConfigError("allowed_rollback_versions must be version strings")
        try:
            parse_version(version)
        except ManifestError:
            raise ConfigError(f"invalid rollback version {version!r}") from None
    for key in ("request_timeout_s", "health_timeout_s", "health_stable_s"):
        if key in raw and raw[key] <= 0:
            raise ConfigError(f"{key} must be positive")
    values = {k: v for k, v in raw.items() if k != "allowed_rollback_versions"}
    values["base_url"] = raw["base_url"].rstrip("/")
    return UpdaterConfig(**values, allowed_rollback_versions=frozenset(rollback))


def detect_platform() -> str:
    """The contract platform of this node; only Linux amd64/arm64 qualify."""
    if not sys.platform.startswith("linux"):
        raise ConfigError(f"unsupported OS {sys.platform!r}")
    machine = platform_module.machine().lower()
    if machine not in _MACHINES:
        raise ConfigError(f"unsupported machine {machine!r}")
    return _MACHINES[machine]


class Fetcher(Protocol):
    def manifest(self, platform: str) -> bytes | None: ...

    def artifact(self, platform: str, version: str) -> Iterator[bytes]: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The paths are fixed; a redirect would be a URL chosen by the server."""

    # The stdlib fixes this signature.
    # pylint: disable-next=too-many-positional-arguments
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


class HttpsFetcher:
    """GETs the two fixed contract paths, nothing else."""

    def __init__(self, config: UpdaterConfig) -> None:
        try:
            context = ssl.create_default_context(cafile=config.ca_file)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            if config.client_cert_file and config.client_key_file:
                context.load_cert_chain(config.client_cert_file, config.client_key_file)
        except (OSError, ssl.SSLError) as exc:
            raise ConfigError(f"cannot load TLS material: {type(exc).__name__}") from None
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=context), _NoRedirect()
        )
        self._base = config.base_url
        self._timeout = config.request_timeout_s

    @staticmethod
    def _segment(platform: str) -> str:
        return quote(platform.replace("/", "-"), safe="")

    def _open(self, path: str):
        try:
            return self._opener.open(self._base + path, timeout=self._timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code >= 500 or exc.code == 429:
                raise Unavailable(f"http_{exc.code}") from None
            raise ManifestError("http_rejected", f"status {exc.code}") from None
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise Unavailable(type(exc).__name__) from None

    def manifest(self, platform: str) -> bytes | None:
        response = self._open(f"/api/v1/collector/updates/{self._segment(platform)}/latest")
        if response is None:
            return None
        with response:
            data = response.read(MAX_MANIFEST_BYTES + 1)
        if len(data) > MAX_MANIFEST_BYTES:
            raise ManifestError("too_large")
        return data

    def artifact(self, platform: str, version: str) -> Iterator[bytes]:
        parse_version(version)
        response = self._open(
            f"/api/v1/collector/updates/{self._segment(platform)}/{version}/artifact"
        )
        if response is None:
            raise ManifestError("artifact_missing")
        with response:
            while chunk := response.read(_CHUNK):
                yield chunk


@dataclass
class RunContext:
    config: UpdaterConfig
    installer: Installer
    fetcher: Fetcher
    trust: TrustStore
    platform: str
    now: datetime


def run_once(ctx: RunContext) -> int:
    installer = ctx.installer
    with installer.locked():
        installer.recover()
        current = installer.current_version()
        if current is None:
            log.error("updater.not_installed")
            return EXIT_ERROR
        data = ctx.fetcher.manifest(ctx.platform)
        if data is None:
            log.info("updater.no_release", platform=ctx.platform)
            return EXIT_OK
        policy = LocalPolicy(
            platform=ctx.platform,
            current_version=current,
            allowed_rollback_versions=ctx.config.allowed_rollback_versions,
        )
        try:
            manifest = verify(data, keys=ctx.trust, policy=policy, now=ctx.now)
        except ManifestError as exc:
            if exc.reason == "not_newer":
                log.info("updater.up_to_date", version=current)
                return EXIT_OK
            raise
        log.info(
            "updater.manifest_verified",
            version=manifest.collector_version,
            rollback=manifest.rollback,
            key_id=manifest.signing_key_id,
        )
        installer.apply(manifest, ctx.fetcher.artifact(ctx.platform, manifest.collector_version))
        return EXIT_OK


def exit_code(exc: Exception) -> int:
    """Log one bounded line for a failed pass and map it to its exit code."""
    if isinstance(exc, ConfigError):
        log.error("updater.config_error", error=str(exc))
        return EXIT_ERROR
    if isinstance(exc, Unavailable):
        log.warning("updater.hub_unavailable", reason=str(exc))
        return EXIT_TEMPFAIL
    if isinstance(exc, ManifestError):
        log.error("updater.rejected", reason=exc.reason)
        return EXIT_REJECTED
    if isinstance(exc, InstallError) and exc.reason == "busy":
        log.warning("updater.busy")
        return EXIT_TEMPFAIL
    reason = exc.reason if isinstance(exc, InstallError) else type(exc).__name__
    rolled_back = isinstance(exc, InstallError) and exc.rolled_back
    log.error("updater.install_failed", reason=reason, rolled_back=rolled_back)
    if reason == "rollback_unhealthy":
        return EXIT_ROLLBACK_FAILED
    return EXIT_ROLLED_BACK if rolled_back else EXIT_ERROR


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    config_path = DEFAULT_CONFIG_PATH
    if args[:1] == ["--config"] and len(args) == 2:
        config_path = args[1]
    elif args:
        print("usage: python -m collector.updater [--config PATH]", file=sys.stderr)
        return EXIT_ERROR
    try:
        config = load_config(config_path)
        ctx = RunContext(
            config=config,
            installer=Installer(
                config.install_root,
                service=config.service,
                health=HealthPolicy(
                    timeout_s=config.health_timeout_s, stable_s=config.health_stable_s
                ),
            ),
            fetcher=HttpsFetcher(config),
            trust=TrustStore.load(config.trust_dir),
            platform=detect_platform(),
            now=datetime.now(UTC),
        )
        return run_once(ctx)
    except (ConfigError, Unavailable, ManifestError, InstallError) as exc:
        return exit_code(exc)


if __name__ == "__main__":
    sys.exit(main())
