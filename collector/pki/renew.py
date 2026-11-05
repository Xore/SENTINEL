"""Certificate auto-renewal (#34, ADR 0014).

The collector's leaf certificate is valid for 90 days. When fewer than
`backend.renew_before_days` (default 14) remain, the collector generates a
**new** key, sends a CSR in the enrollment wire format to `/api/pki/renew`
over mTLS with its *current* certificate, verifies what comes back, and
swaps the files on disk crash-safely. Enrollment tokens are single-use, so
renewal never sends the bootstrap token.

The running gRPC channels hold the old credentials, so a successful renewal
asks the process to restart (`RESTART_EXIT_CODE`); systemd's
`Restart=on-failure` brings it back on the new certificate, and anything
exported in between is kept by the durable spool.

Crash safety. The three files are written as `*.new`, fsynced, then renamed
key → cert → CA. `recover_pending()` (run before anything loads the PKI)
finishes an interrupted swap or discards an unusable one, so the directory
always ends with a key and certificate that belong together.

If the hub committed a renewal but its response was lost, the old
certificate is still accepted for one more renewal (the hub keeps the
previous serial), so the next check simply renews again.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import ssl
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp
import structlog
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from collector.config import CollectorSettings
from collector.pki.enroll import (
    _MAX_BACKOFF_S,
    _RETRYABLE_STATUSES,
    CA_FILENAME,
    CERT_FILENAME,
    KEY_FILENAME,
    EnrollmentError,
    _build_csr_pem,
    _generate_private_key,
    _HttpEnrollError,
    _post_csr,
    _verify_certificate_identity,
)

log = structlog.get_logger()

# EX_TEMPFAIL: "restart me" for systemd's Restart=on-failure.
RESTART_EXIT_CODE = 75
_NEW = ".new"
_REQUEST_TIMEOUT_S = 30.0
_FILES = (KEY_FILENAME, CERT_FILENAME, CA_FILENAME)


class RenewalError(Exception):
    """A renewal attempt failed. `retryable` says whether retrying soon may
    help (network, 408/425/429/5xx) or the hub refused it outright."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


def _utcnow() -> datetime:
    return datetime.now(UTC)


def certificate_not_after(pki_dir: str | os.PathLike[str]) -> datetime | None:
    """`NotAfter` of the installed leaf, or `None` if absent/unreadable."""
    try:
        cert = x509.load_pem_x509_certificate((Path(pki_dir) / CERT_FILENAME).read_bytes())
    except (OSError, ValueError):
        return None
    return cert.not_valid_after_utc


def seconds_remaining(pki_dir: str | os.PathLike[str], now: datetime | None = None) -> float | None:
    not_after = certificate_not_after(pki_dir)
    if not_after is None:
        return None
    return (not_after - (now or _utcnow())).total_seconds()


def needs_renewal(settings: CollectorSettings, now: datetime | None = None) -> bool:
    remaining = seconds_remaining(settings.backend.pki_dir, now)
    if remaining is None:
        return False  # nothing to renew; enrollment owns a missing identity
    return remaining < timedelta(days=settings.backend.renew_before_days).total_seconds()


# ------------------------------------------------------------------ files


def _fsync_dir(path: Path) -> None:
    if sys.platform == "win32":
        return  # Windows has no directory handles to fsync
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_new(path: Path, data: bytes, mode: int) -> None:
    tmp = path.with_name(path.name + _NEW)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, mode)


def _key_matches_cert(key_pem: bytes, cert_pem: bytes) -> bool:
    try:
        key = serialization.load_pem_private_key(key_pem, password=None)
        cert = x509.load_pem_x509_certificate(cert_pem)
    except (ValueError, TypeError):
        return False
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    der = serialization.Encoding.DER
    return key.public_key().public_bytes(der, spki) == cert.public_key().public_bytes(der, spki)


def install(pki_dir: Path, key_pem: bytes, cert_pem: bytes, ca_pem: bytes) -> None:
    """Crash-safe swap: write every `*.new`, then rename key → cert → CA."""
    _write_new(pki_dir / KEY_FILENAME, key_pem, 0o600)
    _write_new(pki_dir / CERT_FILENAME, cert_pem, 0o644)
    _write_new(pki_dir / CA_FILENAME, ca_pem, 0o644)
    _fsync_dir(pki_dir)
    _finish(pki_dir)


def _finish(pki_dir: Path) -> None:
    for name in _FILES:
        pending = pki_dir / (name + _NEW)
        if pending.exists():
            os.replace(pending, pki_dir / name)
    _fsync_dir(pki_dir)


def _discard(pki_dir: Path) -> None:
    for name in _FILES:
        with contextlib.suppress(FileNotFoundError):
            (pki_dir / (name + _NEW)).unlink()


def recover_pending(pki_dir: str | os.PathLike[str]) -> str:
    """Finish or discard an interrupted swap. Returns what it did:
    `none`, `completed` or `discarded`.

    The swap renames the key first, so after a crash the certificate that
    belongs with the live key is either the pending one or the installed
    one. Only a pending certificate that matches whichever key will be live
    is ever installed.
    """
    d = Path(pki_dir)
    pending_cert = d / (CERT_FILENAME + _NEW)
    pending_key = d / (KEY_FILENAME + _NEW)
    if not pending_cert.exists():
        if pending_key.exists():  # crashed while writing: nothing was renamed
            _discard(d)
            return "discarded"
        return "none"
    key_path = pending_key if pending_key.exists() else d / KEY_FILENAME
    try:
        usable = _key_matches_cert(key_path.read_bytes(), pending_cert.read_bytes())
    except OSError:
        usable = False
    if not usable:
        _discard(d)
        log.warning("pki.renew.recovery_discarded", pki_dir=str(d))
        return "discarded"
    _finish(d)
    log.info("pki.renew.recovery_completed", pki_dir=str(d))
    return "completed"


# ------------------------------------------------------------------ network


def _client_ssl_context(pki_dir: Path) -> ssl.SSLContext:
    """Same server trust as enrollment, plus our current leaf as the client
    certificate the hub authenticates the renewal with."""
    context = ssl.create_default_context()
    context.load_cert_chain(pki_dir / CERT_FILENAME, pki_dir / KEY_FILENAME)
    return context


async def renew_once(
    settings: CollectorSettings,
    *,
    session_factory: Callable[[Path], aiohttp.ClientSession] | None = None,
) -> datetime:
    """One renewal attempt. Returns the new certificate's `NotAfter`.
    Raises `RenewalError` on any failure, leaving the installed files as
    they were."""
    pki_dir = Path(settings.backend.pki_dir)
    old_not_after = certificate_not_after(pki_dir)
    private_key = _generate_private_key()
    csr_pem = _build_csr_pem(private_key, settings.collector_id, settings.site_id)

    if session_factory is not None:
        session = session_factory(pki_dir)
    else:
        # Loading the key/cert reads files: do it off the loop. The session
        # itself must be built on the loop that will use it.
        try:
            context = await asyncio.to_thread(_client_ssl_context, pki_dir)
        except (OSError, ssl.SSLError) as exc:
            raise RenewalError(
                f"cannot load the current certificate: {type(exc).__name__}", retryable=False
            ) from exc
        session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=context),
            timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_S),
        )
    try:
        cert_pem, ca_pem = await _post_csr(
            session, settings, csr_pem, url=settings.backend.effective_renew_url(),
            send_token=False,
        )
    except _HttpEnrollError as exc:
        raise RenewalError(str(exc), retryable=exc.status in _RETRYABLE_STATUSES) from exc
    except EnrollmentError as exc:  # malformed response
        raise RenewalError(str(exc), retryable=True) from exc
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise RenewalError(f"{type(exc).__name__}: {exc}", retryable=True) from exc
    finally:
        await session.close()

    try:
        _verify_certificate_identity(
            cert_pem, ca_pem, private_key, settings.site_id, settings.collector_id
        )
    except EnrollmentError as exc:
        raise RenewalError(str(exc), retryable=False) from exc
    new_not_after = x509.load_pem_x509_certificate(cert_pem.encode("ascii")).not_valid_after_utc
    if old_not_after is not None and new_not_after <= old_not_after:
        raise RenewalError("renewed certificate does not extend validity", retryable=False)

    key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    await asyncio.to_thread(
        install, pki_dir, key_pem, cert_pem.encode("ascii"), ca_pem.encode("ascii")
    )
    return new_not_after


async def renewal_loop(
    settings: CollectorSettings,
    *,
    stop_event: asyncio.Event,
    on_renewed: Callable[[], None],
    now: Callable[[], datetime] = _utcnow,
    renew: Callable[[CollectorSettings], Awaitable[datetime]] = renew_once,
) -> None:
    """Check at startup and every `renew_check_interval_s`; renew inside the
    window. A retryable failure is retried with capped exponential backoff;
    a refusal waits for the next regular check (the certificate is still
    valid, and an operator may re-enroll the collector meanwhile)."""
    bound = log.bind(collector_id=settings.collector_id, site_id=settings.site_id)
    failures = 0
    while not stop_event.is_set():
        delay = settings.backend.renew_check_interval_s
        if await asyncio.to_thread(needs_renewal, settings, now()):
            attempt = asyncio.ensure_future(renew(settings))
            stopping = asyncio.ensure_future(stop_event.wait())
            await asyncio.wait({attempt, stopping}, return_when=asyncio.FIRST_COMPLETED)
            stopping.cancel()
            if not attempt.done():
                # Shutdown wins over an in-flight renewal; the installed files
                # are untouched until a response has been verified.
                attempt.cancel()
                with contextlib.suppress(asyncio.CancelledError, RenewalError):
                    await attempt
                return
            try:
                not_after = attempt.result()
            except RenewalError as exc:
                failures += 1
                bound.error(
                    "pki.renew.failed", error=str(exc)[:300], retryable=exc.retryable,
                    attempt=failures,
                )
                if exc.retryable:
                    backoff = settings.backend.retry_backoff_s * (2 ** min(failures - 1, 16))
                    delay = min(delay, backoff, _MAX_BACKOFF_S * 12)
            else:
                bound.info("pki.renew.complete", not_after=str(not_after))
                on_renewed()
                return
        else:
            failures = 0
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
