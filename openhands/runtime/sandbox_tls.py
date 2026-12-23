"""The CA a worker process issues its sandboxes' certificates from, and the trust it adds for it.

A sandbox lives inside the one run_implementation call that provisions it, so the process that
issues a sandbox's certificate is the only client of that sandbox. Each process holds one CA per
sandbox namespace in memory, constrained to that namespace's service names, and adds it to the
bundle SSL_CERT_FILE and REQUESTS_CA_BUNDLE name. The OpenHands SDK's HTTP and WebSocket clients
take no TLS settings of their own and read that bundle, so they verify the sandbox's name and
chain before they send its session key.
"""

from __future__ import annotations

import datetime
import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

SIDECAR = "tls-sidecar"
TLS_PORT = 8443
CERTIFICATE_ENV = "TLS_SIDECAR_CERTIFICATE"
KEY_ENV = "TLS_SIDECAR_KEY"
CLUSTER_DOMAIN = "svc.cluster.local"
CA_VALIDITY = datetime.timedelta(days=397)
CLOCK_SKEW = datetime.timedelta(minutes=5)


def service_name(claim: str, namespace: str) -> str:
    """Return the name the claim's headless Service gives its sandbox pod."""
    return f"{claim}.{namespace}.{CLUSTER_DOMAIN}"


def sandbox_url(claim: str, namespace: str) -> str:
    return f"https://{service_name(claim, namespace)}:{TLS_PORT}"


def _pem(certificate: x509.Certificate) -> str:
    return certificate.public_bytes(serialization.Encoding.PEM).decode()


@dataclass(frozen=True)
class SandboxCertificate:
    certificate_pem: str
    key_pem: str

    def sidecar_env(self) -> dict[str, str]:
        return {CERTIFICATE_ENV: self.certificate_pem, KEY_ENV: self.key_pem}


@dataclass
class SandboxAuthority:
    """A CA that signs only names under one sandbox namespace's services."""

    namespace: str
    now: datetime.datetime = field(default_factory=lambda: datetime.datetime.now(datetime.UTC))

    def __post_init__(self) -> None:
        self._key = ec.generate_private_key(ec.SECP384R1())
        subject = x509.Name(
            [
                x509.NameAttribute(NameOID.COMMON_NAME, "agentic-dev-platform sandbox CA"),
                x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, self.namespace),
            ]
        )
        domain = f"{self.namespace}.{CLUSTER_DOMAIN}"
        self.certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(self._key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(self.now - CLOCK_SKEW)
            .not_valid_after(self.now + CA_VALIDITY)
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.NameConstraints(
                    permitted_subtrees=[x509.DNSName(domain)], excluded_subtrees=None
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(self._key.public_key()), critical=False
            )
            .sign(self._key, hashes.SHA384())
        )

    @property
    def certificate_pem(self) -> str:
        return _pem(self.certificate)

    def issue(self, claim: str, not_after: datetime.datetime) -> SandboxCertificate:
        """Return a certificate and key for the claim's service name, valid until not_after."""
        name = service_name(claim, self.namespace)
        key = ec.generate_private_key(ec.SECP384R1())
        now = datetime.datetime.now(datetime.UTC)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, claim)]))
            .issuer_name(self.certificate.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - CLOCK_SKEW)
            .not_valid_after(min(not_after + CLOCK_SKEW, self.certificate.not_valid_after_utc))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self._key.public_key()),
                critical=False,
            )
            .sign(self._key, hashes.SHA384())
        )
        key_pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        return SandboxCertificate(_pem(certificate), key_pem)


_authorities: dict[str, SandboxAuthority] = {}
_lock = threading.Lock()


def trusted_authority(namespace: str) -> SandboxAuthority:
    """Return this process's CA for the namespace, adding it to the process trust on first use."""
    with _lock:
        if namespace not in _authorities:
            created = SandboxAuthority(namespace)
            _trust(created.certificate_pem)
            _authorities[namespace] = created
        return _authorities[namespace]


def _trust(ca_pem: str) -> None:
    import certifi

    base = Path(os.environ.get("SSL_CERT_FILE") or certifi.where()).read_text(encoding="utf-8")
    descriptor, path = tempfile.mkstemp(prefix="sandbox-trust-", suffix=".pem")
    with os.fdopen(descriptor, "w", encoding="utf-8") as bundle:
        bundle.write(base.rstrip("\n") + "\n" + ca_pem)
    os.environ["SSL_CERT_FILE"] = path
    os.environ["REQUESTS_CA_BUNDLE"] = path
