"""The CA and the server certificate of the Slack posting service in a local cluster.

The local render serves the posting service a leaf issued by a CA the tenant workers trust. The CA
and the leaf are written once to a per-user state directory outside the repository and reused on
every render. The leaf is issued again when it is within RENEW_BEFORE of its expiry or names other
hosts than the render asks for, so the posting service rolls only when its certificate changes.
"""

from __future__ import annotations

import datetime
import ipaddress
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

REPO_ROOT = Path(__file__).resolve().parent.parent
CA_VALIDITY = datetime.timedelta(days=3650)
LEAF_VALIDITY = datetime.timedelta(days=397)
RENEW_BEFORE = datetime.timedelta(days=30)
CA_CERTIFICATE = "ca.pem"
CA_KEY = "ca-key.pem"
CERTIFICATE = "slack-poster.pem"
KEY = "slack-poster-key.pem"
SLACK_POSTER_LEAF = "slack-poster"


class TlsStateError(Exception):
    """The state directory cannot hold the posting service's certificates."""


@dataclass(frozen=True)
class Material:
    ca: str
    certificate: str
    key: str


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "agentic-dev-platform" / "slack-poster-tls"


def _pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


def new_ca(
    common_name: str = "Agentic Dev Platform local Slack posting CA",
    *,
    now: datetime.datetime | None = None,
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    now = now or datetime.datetime.now(datetime.UTC)
    key = ec.generate_private_key(ec.SECP384R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + CA_VALIDITY)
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
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return key, certificate


def _san(name: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(name))
    except ValueError:
        return x509.DNSName(name)


def _usages(client_auth: bool) -> list[x509.ObjectIdentifier]:
    return [ExtendedKeyUsageOID.SERVER_AUTH, *([ExtendedKeyUsageOID.CLIENT_AUTH] * client_auth)]


def issue_leaf(
    ca_key: ec.EllipticCurvePrivateKey,
    ca: x509.Certificate,
    names: Sequence[str],
    *,
    now: datetime.datetime | None = None,
    validity: datetime.timedelta = LEAF_VALIDITY,
    client_auth: bool = False,
) -> tuple[str, str]:
    """Return the PEM certificate and key of a server leaf for the DNS names and IP addresses,
    which also authenticates as a client when client_auth is set."""
    now = now or datetime.datetime.now(datetime.UTC)
    key = ec.generate_private_key(ec.SECP384R1())
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])]))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + validity)
        .add_extension(x509.SubjectAlternativeName([_san(name) for name in names]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage(_usages(client_auth)), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM).decode(), _pem(key).decode()


def _names(certificate: x509.Certificate) -> list[str]:
    sans = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return [str(entry.value) for entry in sans]


def leaf_files(leaf: str) -> tuple[str, str]:
    """Return the certificate and key file names the state directory keeps the leaf under."""
    return f"{leaf}.pem", f"{leaf}-key.pem"


def _current_leaf(
    directory: Path,
    ca: x509.Certificate,
    names: Sequence[str],
    now: datetime.datetime,
    leaf: str,
    client_auth: bool = False,
) -> Material | None:
    certificate_file, key_file = leaf_files(leaf)
    try:
        text = (directory / certificate_file).read_text(encoding="utf-8")
        key = (directory / key_file).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    certificate = x509.load_pem_x509_certificate(text.encode())
    usages = certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    if (
        certificate.issuer != ca.subject
        or sorted(_names(certificate)) != sorted(names)
        or list(usages) != _usages(client_auth)
        or certificate.not_valid_after_utc - now <= RENEW_BEFORE
    ):
        return None
    return Material(ca.public_bytes(serialization.Encoding.PEM).decode(), text, key)


def _write(path: Path, data: str, mode: int) -> None:
    path.touch(mode=mode, exist_ok=True)
    path.chmod(mode)
    path.write_text(data, encoding="utf-8")


def local_ca(
    *,
    directory: Path | None = None,
    repo_root: Path = REPO_ROOT,
    now: datetime.datetime | None = None,
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    """Return the local CA's key and certificate, issuing the CA only when it is missing."""
    directory = (directory or state_dir()).expanduser().resolve()
    if directory.is_relative_to(repo_root.resolve()):
        raise TlsStateError(
            f"{directory} is inside the repository. Keep the posting service's CA key outside it."
        )
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        ca = x509.load_pem_x509_certificate((directory / CA_CERTIFICATE).read_bytes())
        ca_key = serialization.load_pem_private_key((directory / CA_KEY).read_bytes(), None)
    except FileNotFoundError:
        ca_key, ca = new_ca(now=now)
        _write(directory / CA_KEY, _pem(ca_key).decode(), 0o600)
        _write(
            directory / CA_CERTIFICATE, ca.public_bytes(serialization.Encoding.PEM).decode(), 0o644
        )
    if not isinstance(ca_key, ec.EllipticCurvePrivateKey):
        raise TlsStateError(f"{directory / CA_KEY} is not an EC private key")
    return ca_key, ca


def current_leaf(
    directory: Path,
    ca: x509.Certificate,
    names: Sequence[str],
    *,
    leaf: str,
    now: datetime.datetime | None = None,
    client_auth: bool = False,
) -> Material | None:
    """Return the named leaf in directory when the CA issued it for the names and usages and it is
    not due for renewal, or else None."""
    now = now or datetime.datetime.now(datetime.UTC)
    return _current_leaf(directory, ca, names, now, leaf, client_auth)


def local_material(
    names: Sequence[str],
    *,
    directory: Path | None = None,
    repo_root: Path = REPO_ROOT,
    now: datetime.datetime | None = None,
    leaf: str = SLACK_POSTER_LEAF,
    leaf_directory: Path | None = None,
    client_auth: bool = False,
) -> Material:
    """Return the local CA and the named leaf for the names, issuing either only when it is
    missing or the leaf is due for renewal or names other hosts. The leaf is kept in
    leaf_directory, or else beside the CA."""
    now = now or datetime.datetime.now(datetime.UTC)
    ca_key, ca = local_ca(directory=directory, repo_root=repo_root, now=now)
    target = leaf_directory or (directory or state_dir()).expanduser().resolve()
    current = _current_leaf(target, ca, names, now, leaf, client_auth)
    if current is not None:
        return current
    certificate, key = issue_leaf(ca_key, ca, names, now=now, client_auth=client_auth)
    certificate_file, key_file = leaf_files(leaf)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write(target / key_file, key, 0o600)
    _write(target / certificate_file, certificate, 0o644)
    return Material(ca.public_bytes(serialization.Encoding.PEM).decode(), certificate, key)
