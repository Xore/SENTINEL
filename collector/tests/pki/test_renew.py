"""Tests for collector.pki.renew — certificate auto-renewal (#34)."""
from __future__ import annotations

import asyncio
import os
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiohttp import web
from collector.config import load_settings
from collector.pki import renew as renew_module
from collector.pki.enroll import CA_FILENAME, CERT_FILENAME, KEY_FILENAME
from collector.pki.renew import (
    RenewalError,
    certificate_not_after,
    install,
    needs_renewal,
    recover_pending,
    renew_once,
    renewal_loop,
)
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

NOW = datetime.now(UTC)
SPIFFE = "spiffe://sentinel.local/sites/site-a/collectors/node-1"


# ------------------------------------------------------------------ a tiny CA


class _CA:
    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test collector CA")])
        self.cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(self.key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(NOW - timedelta(days=1))
            .not_valid_after(NOW + timedelta(days=400))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False, content_commitment=False, key_encipherment=False,
                    data_encipherment=False, key_agreement=False, key_cert_sign=True,
                    crl_sign=True, encipher_only=False, decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(self.key.public_key()), critical=False
            )
            .sign(self.key, hashes.SHA256())
        )

    @property
    def pem(self) -> bytes:
        return self.cert.public_bytes(serialization.Encoding.PEM)

    def sign(self, public_key, *, days: float, uri: str = SPIFFE, server: bool = False) -> bytes:
        builder = (
            x509.CertificateBuilder()
            .subject_name(
                x509.Name(
                    [
                        x509.NameAttribute(NameOID.COMMON_NAME, "node-1"),
                        x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "site-a"),
                    ]
                )
            )
            .issuer_name(self.cert.subject)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(NOW - timedelta(minutes=5))
            .not_valid_after(NOW + timedelta(days=days))
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()),
                critical=False,
            )
        )
        if server:
            import ipaddress  # pylint: disable=import-outside-toplevel

            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                critical=False,
            ).add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
            )
        else:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.UniformResourceIdentifier(uri)]), critical=False
            ).add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False
            )
        return builder.sign(self.key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)

    def sign_csr(self, csr_pem: str, *, days: float = 90, uri: str = SPIFFE) -> bytes:
        csr = x509.load_pem_x509_csr(csr_pem.encode("ascii"))
        return self.sign(csr.public_key(), days=days, uri=uri)


def _key_pem(key) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


@pytest.fixture(name="ca")
def _ca():
    return _CA()


def _settings(tmp_path, **backend):
    values = {"pki_dir": str(tmp_path / "pki"), "retry_backoff_s": 0.001}
    values.update(backend)
    return load_settings(collector_id="node-1", site_id="site-a", backend=values)


def _enrolled(tmp_path, ca: _CA, *, days: float) -> Path:
    pki = tmp_path / "pki"
    pki.mkdir(exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    (pki / KEY_FILENAME).write_bytes(_key_pem(key))
    (pki / CERT_FILENAME).write_bytes(ca.sign(key.public_key(), days=days))
    (pki / CA_FILENAME).write_bytes(ca.pem)
    return pki


def _snapshot(pki: Path) -> dict[str, bytes]:
    return {name: (pki / name).read_bytes() for name in (KEY_FILENAME, CERT_FILENAME, CA_FILENAME)}


# ------------------------------------------------------------------ fakes


class _Response:
    def __init__(self, status: int, body: object = None) -> None:
        self.status = status
        self._body = body
        self.headers: dict[str, str] = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self._body

    async def text(self):
        return "server says no"


class _Session:
    def __init__(self, reply) -> None:
        self._reply = reply
        self.calls: list[dict] = []
        self.closed = False

    def post(self, url, json, headers):
        self.calls.append({"url": url, "json": json, "headers": headers})
        if isinstance(self._reply, BaseException):
            raise self._reply
        return self._reply(json)

    async def close(self):
        self.closed = True


def _issuing(ca: _CA, **kwargs):
    def reply(payload):
        cert = ca.sign_csr(payload["csr_pem"], **kwargs).decode("ascii")
        return _Response(200, {"certificate_pem": cert, "ca_certificate_pem": ca.pem.decode()})

    return reply


# ------------------------------------------------------------------ window


def test_renewal_window(tmp_path, ca):
    settings = _settings(tmp_path)
    _enrolled(tmp_path, ca, days=20)
    assert needs_renewal(settings) is False
    assert needs_renewal(settings, NOW + timedelta(days=7)) is True


def test_missing_certificate_is_left_to_enrollment(tmp_path):
    assert needs_renewal(_settings(tmp_path)) is False
    assert certificate_not_after(tmp_path / "nowhere") is None


def test_renew_url_defaults_beside_the_enroll_url():
    settings = load_settings(
        collector_id="node-1", backend={"enroll_url": "https://localhost:8443/api/pki/enroll"}
    )
    assert settings.backend.effective_renew_url() == "https://localhost:8443/api/pki/renew"
    explicit = load_settings(collector_id="node-1", backend={"renew_url": "https://h/renew"})
    assert explicit.backend.effective_renew_url() == "https://h/renew"


# ------------------------------------------------------------------ renew_once


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission semantics required")
async def test_renew_installs_a_new_key_and_certificate(tmp_path, ca):
    settings = _settings(tmp_path)
    pki = _enrolled(tmp_path, ca, days=5)
    before = _snapshot(pki)
    session = _Session(_issuing(ca))

    not_after = await renew_once(settings, session_factory=lambda _d: session)

    after = _snapshot(pki)
    assert after[KEY_FILENAME] != before[KEY_FILENAME]
    assert after[CERT_FILENAME] != before[CERT_FILENAME]
    assert not_after == certificate_not_after(pki)
    assert not_after > NOW + timedelta(days=80)
    assert (pki / KEY_FILENAME).stat().st_mode & 0o777 == 0o600
    assert not list(pki.glob("*.new"))
    assert session.closed


async def test_renew_uses_the_renew_url_and_never_the_bootstrap_token(tmp_path, ca):
    settings = _settings(tmp_path, bootstrap_token="one-time-secret")
    _enrolled(tmp_path, ca, days=5)
    session = _Session(_issuing(ca))

    await renew_once(settings, session_factory=lambda _d: session)

    [call] = session.calls
    assert call["url"] == settings.backend.effective_renew_url()
    assert "Authorization" not in call["headers"]
    assert call["json"]["site_id"] == "site-a"
    assert call["json"]["collector_id"] == "node-1"


@pytest.mark.parametrize(
    ("reply", "retryable"),
    [
        (lambda _p: _Response(401), False),
        (lambda _p: _Response(422), False),
        (lambda _p: _Response(503), True),
        (lambda _p: _Response(429), True),
        (lambda _p: _Response(200, {"unexpected": True}), True),
    ],
)
async def test_failed_renewal_leaves_files_untouched(tmp_path, ca, reply, retryable):
    settings = _settings(tmp_path)
    pki = _enrolled(tmp_path, ca, days=5)
    before = _snapshot(pki)

    with pytest.raises(RenewalError) as exc_info:
        await renew_once(settings, session_factory=lambda _d: _Session(reply))

    assert exc_info.value.retryable is retryable
    assert _snapshot(pki) == before
    assert not list(pki.glob("*.new"))


async def test_network_error_is_retryable(tmp_path, ca):
    import aiohttp  # pylint: disable=import-outside-toplevel

    settings = _settings(tmp_path)
    _enrolled(tmp_path, ca, days=5)
    with pytest.raises(RenewalError) as exc_info:
        await renew_once(
            settings,
            session_factory=lambda _d: _Session(aiohttp.ClientConnectionError("refused")),
        )
    assert exc_info.value.retryable


async def test_certificate_for_another_identity_is_refused(tmp_path, ca):
    settings = _settings(tmp_path)
    pki = _enrolled(tmp_path, ca, days=5)
    before = _snapshot(pki)
    other = "spiffe://sentinel.local/sites/site-a/collectors/someone-else"

    with pytest.raises(RenewalError) as exc_info:
        await renew_once(settings, session_factory=lambda _d: _Session(_issuing(ca, uri=other)))
    assert not exc_info.value.retryable
    assert _snapshot(pki) == before


async def test_certificate_that_does_not_extend_validity_is_refused(tmp_path, ca):
    settings = _settings(tmp_path)
    pki = _enrolled(tmp_path, ca, days=5)
    before = _snapshot(pki)

    with pytest.raises(RenewalError):
        await renew_once(settings, session_factory=lambda _d: _Session(_issuing(ca, days=3)))
    assert _snapshot(pki) == before


async def test_unloadable_current_certificate_is_not_retryable(tmp_path, ca):
    settings = _settings(tmp_path)
    pki = _enrolled(tmp_path, ca, days=5)
    (pki / KEY_FILENAME).write_text("garbage")
    with pytest.raises(RenewalError) as exc_info:
        await renew_once(settings)
    assert not exc_info.value.retryable


async def test_renewal_over_real_mutual_tls(tmp_path, ca, monkeypatch):
    """The production SSL context presents the current leaf; a server that
    requires a client certificate from the collector CA accepts it."""
    pki = _enrolled(tmp_path, ca, days=5)
    old_cert = x509.load_pem_x509_certificate((pki / CERT_FILENAME).read_bytes())
    server_key = ec.generate_private_key(ec.SECP256R1())
    (tmp_path / "server.key").write_bytes(_key_pem(server_key))
    (tmp_path / "server.crt").write_bytes(ca.sign(server_key.public_key(), days=1, server=True))
    (tmp_path / "ca.pem").write_bytes(ca.pem)
    # The client trusts the server through the same default store as
    # enrollment; point that store at the test CA.
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))

    seen_peer: list[dict] = []

    async def handle(request: web.Request) -> web.Response:
        assert request.transport is not None
        seen_peer.append(request.transport.get_extra_info("peercert"))
        payload = await request.json()
        cert = ca.sign_csr(payload["csr_pem"]).decode()
        return web.json_response({"certificate_pem": cert, "ca_certificate_pem": ca.pem.decode()})

    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server_ctx.load_cert_chain(tmp_path / "server.crt", tmp_path / "server.key")
    server_ctx.load_verify_locations(tmp_path / "ca.pem")
    server_ctx.verify_mode = ssl.CERT_REQUIRED
    app = web.Application()
    app.router.add_post("/api/pki/renew", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server_ctx)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # pylint: disable=protected-access
    try:
        settings = _settings(tmp_path, renew_url=f"https://127.0.0.1:{port}/api/pki/renew")
        await renew_once(settings)
    finally:
        await runner.cleanup()

    [peer] = seen_peer
    assert peer is not None, "the server saw no client certificate"
    assert int(peer["serialNumber"], 16) == old_cert.serial_number
    new_cert = x509.load_pem_x509_certificate((pki / CERT_FILENAME).read_bytes())
    assert new_cert.serial_number != old_cert.serial_number


# ------------------------------------------------------------------ crash safety


def _pending(pki: Path, ca: _CA, *, key_installed: bool) -> bytes:
    """Stage a swap as `install` would and stop part-way."""
    key = ec.generate_private_key(ec.SECP256R1())
    cert = ca.sign(key.public_key(), days=90)
    (pki / (KEY_FILENAME + ".new")).write_bytes(_key_pem(key))
    (pki / (CERT_FILENAME + ".new")).write_bytes(cert)
    (pki / (CA_FILENAME + ".new")).write_bytes(ca.pem)
    if key_installed:
        (pki / (KEY_FILENAME + ".new")).replace(pki / KEY_FILENAME)
    return cert


@pytest.mark.parametrize("key_installed", [False, True])
def test_recover_completes_an_interrupted_swap(tmp_path, ca, key_installed):
    pki = _enrolled(tmp_path, ca, days=5)
    cert = _pending(pki, ca, key_installed=key_installed)

    assert recover_pending(pki) == "completed"

    assert (pki / CERT_FILENAME).read_bytes() == cert
    assert renew_module._key_matches_cert(  # pylint: disable=protected-access
        (pki / KEY_FILENAME).read_bytes(), (pki / CERT_FILENAME).read_bytes()
    )
    assert not list(pki.glob("*.new"))


def test_recover_discards_a_mismatched_pending_certificate(tmp_path, ca):
    pki = _enrolled(tmp_path, ca, days=5)
    before = _snapshot(pki)
    stranger = ec.generate_private_key(ec.SECP256R1())
    (pki / (CERT_FILENAME + ".new")).write_bytes(ca.sign(stranger.public_key(), days=90))

    assert recover_pending(pki) == "discarded"
    assert _snapshot(pki) == before
    assert not list(pki.glob("*.new"))


def test_recover_discards_a_half_written_swap(tmp_path, ca):
    pki = _enrolled(tmp_path, ca, days=5)
    before = _snapshot(pki)
    (pki / (KEY_FILENAME + ".new")).write_bytes(b"partial")

    assert recover_pending(pki) == "discarded"
    assert _snapshot(pki) == before


def test_recover_with_nothing_pending(tmp_path, ca):
    assert recover_pending(_enrolled(tmp_path, ca, days=5)) == "none"
    assert recover_pending(tmp_path / "not-yet-created") == "none"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission semantics required")
def test_install_writes_matching_files(tmp_path, ca):
    pki = _enrolled(tmp_path, ca, days=5)
    key = ec.generate_private_key(ec.SECP256R1())
    cert = ca.sign(key.public_key(), days=90)

    install(pki, _key_pem(key), cert, ca.pem)

    assert (pki / CERT_FILENAME).read_bytes() == cert
    assert (pki / KEY_FILENAME).stat().st_mode & 0o777 == 0o600
    assert (pki / CERT_FILENAME).stat().st_mode & 0o777 == 0o644


# ------------------------------------------------------------------ loop


async def test_loop_renews_inside_the_window_and_requests_restart(tmp_path, ca):
    settings = _settings(tmp_path)
    _enrolled(tmp_path, ca, days=5)
    renewed: list[bool] = []

    async def fake_renew(_settings):
        return NOW + timedelta(days=90)

    await asyncio.wait_for(
        renewal_loop(
            settings,
            stop_event=asyncio.Event(),
            on_renewed=lambda: renewed.append(True),
            renew=fake_renew,
        ),
        2,
    )
    assert renewed == [True]


async def test_loop_retries_a_retryable_failure_with_backoff(tmp_path, ca):
    settings = _settings(tmp_path)
    _enrolled(tmp_path, ca, days=5)
    attempts: list[int] = []
    renewed: list[bool] = []

    async def flaky(_settings):
        attempts.append(1)
        if len(attempts) < 3:
            raise RenewalError("hub down", retryable=True)
        return NOW + timedelta(days=90)

    await asyncio.wait_for(
        renewal_loop(
            settings, stop_event=asyncio.Event(), on_renewed=lambda: renewed.append(True),
            renew=flaky,
        ),
        2,
    )
    assert len(attempts) == 3
    assert renewed == [True]


async def test_loop_waits_for_the_next_check_after_a_refusal(tmp_path, ca):
    settings = _settings(tmp_path, renew_check_interval_s=3600)
    _enrolled(tmp_path, ca, days=5)
    attempts: list[int] = []
    stop = asyncio.Event()

    async def refused(_settings):
        attempts.append(1)
        raise RenewalError("401", retryable=False)

    task = asyncio.create_task(
        renewal_loop(settings, stop_event=stop, on_renewed=lambda: None, renew=refused)
    )
    await asyncio.sleep(0.1)
    stop.set()
    await asyncio.wait_for(task, 1)
    assert len(attempts) == 1


async def test_loop_does_nothing_outside_the_window(tmp_path, ca):
    settings = _settings(tmp_path)
    _enrolled(tmp_path, ca, days=60)
    stop = asyncio.Event()

    async def must_not_run(_settings):
        raise AssertionError("renewed outside the window")

    task = asyncio.create_task(
        renewal_loop(settings, stop_event=stop, on_renewed=lambda: None, renew=must_not_run)
    )
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, 1)


async def test_shutdown_interrupts_an_in_flight_renewal(tmp_path, ca):
    settings = _settings(tmp_path)
    pki = _enrolled(tmp_path, ca, days=5)
    before = _snapshot(pki)
    stop = asyncio.Event()
    started = asyncio.Event()

    async def hangs(_settings):
        started.set()
        await asyncio.sleep(3600)

    task = asyncio.create_task(
        renewal_loop(settings, stop_event=stop, on_renewed=lambda: None, renew=hangs)
    )
    await asyncio.wait_for(started.wait(), 1)
    stop.set()
    await asyncio.wait_for(task, 1)
    assert _snapshot(pki) == before
