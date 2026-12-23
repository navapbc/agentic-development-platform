"""A worker process's sandbox CA, the certificates it issues, and the trust it installs."""

from __future__ import annotations

import datetime
import os
import socket
import ssl
import threading
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from openhands.runtime.sandbox_tls import SandboxAuthority, SandboxCertificate, service_name
from openhands.runtime.sandbox_tls import _trust as install_trust

NAMESPACE = "tenant-adp-sandbox"
# A claim name at the 63-character limit of pod_name_for, whose service name exceeds the
# 64-character limit X.509 sets on a common name.
CLAIM = "agent-sandbox-intake-a560d7a0-" + "x" * 33


def _later() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)


def _handshake(tmp_path: Path, served: SandboxCertificate, trusted_ca: str, name: str) -> None:
    """Serve the certificate on loopback and connect verifying `name` against the trusted CA."""
    (tmp_path / "leaf.pem").write_text(served.certificate_pem)
    (tmp_path / "leaf-key.pem").write_text(served.key_pem)
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(tmp_path / "leaf.pem", tmp_path / "leaf-key.pem")
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        connection, _ = listener.accept()
        try:
            with server_context.wrap_socket(connection, server_side=True):
                pass
        except ssl.SSLError, OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    client = ssl.create_default_context(cadata=trusted_ca)
    try:
        with (
            socket.create_connection(listener.getsockname(), timeout=5) as raw,
            client.wrap_socket(raw, server_hostname=name),
        ):
            pass
    finally:
        listener.close()
        thread.join(timeout=5)


def test_a_client_trusting_the_ca_verifies_the_sandbox_by_its_service_name(tmp_path) -> None:
    authority = SandboxAuthority(NAMESPACE)

    _handshake(
        tmp_path,
        authority.issue(CLAIM, _later()),
        authority.certificate_pem,
        service_name(CLAIM, NAMESPACE),
    )


def test_another_sandbox_name_or_another_process_ca_is_refused(tmp_path) -> None:
    authority = SandboxAuthority(NAMESPACE)
    other = SandboxAuthority(NAMESPACE)

    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(
            tmp_path,
            authority.issue(CLAIM, _later()),
            authority.certificate_pem,
            service_name("agent-sandbox-exec-2", NAMESPACE),
        )
    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(
            tmp_path,
            other.issue(CLAIM, _later()),
            authority.certificate_pem,
            service_name(CLAIM, NAMESPACE),
        )


def test_the_ca_cannot_vouch_for_a_name_outside_its_sandbox_namespace(tmp_path) -> None:
    authority = SandboxAuthority(NAMESPACE)
    outside = "litellm.agentic-dev-platform.svc.cluster.local"
    key = ec.generate_private_key(ec.SECP384R1())
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, outside)]))
        .issuer_name(authority.certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(_later())
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(outside)]), critical=False)
        .sign(authority._key, hashes.SHA384())
    )
    forged = SandboxCertificate(
        certificate.public_bytes(serialization.Encoding.PEM).decode(),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
    )

    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(tmp_path, forged, authority.certificate_pem, outside)


def test_the_installed_trust_keeps_the_existing_roots_and_adds_the_ca(
    tmp_path, monkeypatch
) -> None:
    roots = tmp_path / "roots.pem"
    roots.write_text("existing roots\n")
    monkeypatch.setenv("SSL_CERT_FILE", str(roots))
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    authority = SandboxAuthority(NAMESPACE)

    install_trust(authority.certificate_pem)

    bundle = Path(os.environ["SSL_CERT_FILE"])
    assert bundle != roots
    assert bundle.read_text() == "existing roots\n" + authority.certificate_pem
    assert os.environ["REQUESTS_CA_BUNDLE"] == str(bundle)
    bundle.unlink()
