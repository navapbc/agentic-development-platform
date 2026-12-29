"""Generate, check, and store the Temporal TLS certificates.

`generate` issues a self-signed CA with a frontend and an internode certificate, and a UI
certificate on request, into a directory outside the repository. `put` checks a directory,
generated or supplied by the organization's PKI under the same file names, and writes it to the
Secrets Manager secrets the `temporal-control-plane` module creates. With `--import-to-acm` it
also imports the internode certificate into ACM, re-importing into the tracked ARN on rotation,
so ACM reports its expiry. ACM never returns the key of an imported certificate, so the server
always reads the certificates from Secrets Manager. Certificate material never passes through
Terraform.
"""

from __future__ import annotations

import argparse
import datetime
import ipaddress
import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.types import (
    CertificateIssuerPrivateKeyTypes,
    CertificateIssuerPublicKeyTypes,
    CertificatePublicKeyTypes,
)
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from services import process

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSITION_ROOT = REPO_ROOT / "infra" / "terraform" / "examples" / "private-bedrock"

CA = "ca.pem"
CA_KEY = "ca-key.pem"
FRONTEND = "frontend.pem"
FRONTEND_KEY = "frontend-key.pem"
INTERNODE = "internode.pem"
INTERNODE_KEY = "internode-key.pem"
UI = "ui.pem"
UI_KEY = "ui-key.pem"
INTERNAL = "internal.pem"
INTERNAL_KEY = "internal-key.pem"

SERVER_AUTH = "TLS Web Server Authentication"
CLIENT_AUTH = "TLS Web Client Authentication"
_USAGES = {
    SERVER_AUTH: ExtendedKeyUsageOID.SERVER_AUTH,
    CLIENT_AUTH: ExtendedKeyUsageOID.CLIENT_AUTH,
}
_PROFILES = {
    "frontend": (SERVER_AUTH,),
    "ui": (SERVER_AUTH,),
    "internal": (SERVER_AUTH,),
    "internode": (SERVER_AUTH, CLIENT_AUTH),
}
_CHAIN_DEPTH = 10


class CertificateError(Exception):
    """A certificate directory or an operation on it cannot be used."""


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _read_certificates(path: Path) -> list[x509.Certificate]:
    try:
        certificates = x509.load_pem_x509_certificates(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise CertificateError(f"{path.name} holds no readable PEM certificate: {exc}") from exc
    return certificates


def _read_certificate(path: Path) -> x509.Certificate:
    return _read_certificates(path)[0]


def _read_key(path: Path) -> CertificateIssuerPrivateKeyTypes:
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError) as exc:
        raise CertificateError(f"{path.name} holds no readable unencrypted PEM key: {exc}") from exc
    if not isinstance(key, CertificateIssuerPrivateKeyTypes):
        raise CertificateError(f"{path.name} holds a key type that cannot sign certificates.")
    return key


def _new_key(path: Path) -> ec.EllipticCurvePrivateKey:
    key = ec.generate_private_key(ec.SECP384R1())
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return key


def _builder(
    subject: str, issuer: x509.Name, public_key: CertificateIssuerPublicKeyTypes, days: int
) -> x509.CertificateBuilder:
    now = _now()
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .issuer_name(issuer)
        .public_key(public_key)
        .serial_number(int(secrets.token_hex(16), 16) or 1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=days))
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
    )


def _leaf(
    builder: x509.CertificateBuilder,
    usages: tuple[str, ...],
    names: list[str],
    ip_addresses: tuple[str, ...] = (),
) -> x509.CertificateBuilder:
    alternatives: list[x509.GeneralName] = [x509.DNSName(name) for name in names]
    alternatives += [x509.IPAddress(ipaddress.ip_address(a)) for a in ip_addresses]
    return (
        builder.add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_key_usage(certificate_signing=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([_USAGES[u] for u in usages]), critical=False)
        .add_extension(x509.SubjectAlternativeName(alternatives), critical=False)
    )


def _key_usage(*, certificate_signing: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=not certificate_signing,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=certificate_signing,
        crl_sign=certificate_signing,
        encipher_only=False,
        decipher_only=False,
    )


def _write(path: Path, certificate: x509.Certificate) -> None:
    path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))


def _issue_leaf(
    directory: Path,
    cert: str,
    key: str,
    profile: str,
    names: list[str],
    days: int,
    ip_addresses: tuple[str, ...] = (),
) -> None:
    authority = _read_certificate(directory / CA)
    authority_key = _read_key(directory / CA_KEY)
    leaf_key = _new_key(directory / key)
    builder = _leaf(
        _builder(names[0], authority.subject, leaf_key.public_key(), days),
        _PROFILES[profile],
        names,
        ip_addresses,
    ).add_extension(
        x509.AuthorityKeyIdentifier.from_issuer_public_key(authority_key.public_key()),
        critical=False,
    )
    _write(directory / cert, builder.sign(authority_key, hashes.SHA256()))


def generate(
    out: Path,
    *,
    frontend_names: list[str],
    internode_names: list[str],
    days: int = 397,
    ca_days: int = 3650,
    frontend: bool = True,
    ui_names: list[str] | None = None,
    internal_names: list[str] | None = None,
    force: bool = False,
    repo_root: Path = REPO_ROOT,
) -> list[Path]:
    """Issue a CA and the leaf certificates into `out`, refusing to overwrite without `force`."""
    out = out.expanduser().resolve()
    if _inside(out, repo_root.resolve()):
        raise CertificateError(
            f"{out} is inside the repository. Write the certificates to a directory outside it, "
            "such as ~/.agentic-platform/temporal-tls, so no key can be committed."
        )
    leaves = [(INTERNODE, INTERNODE_KEY, "internode", internode_names)]
    if frontend:
        leaves.append((FRONTEND, FRONTEND_KEY, "frontend", frontend_names))
    if ui_names:
        leaves.append((UI, UI_KEY, "ui", ui_names))
    if internal_names:
        leaves.append((INTERNAL, INTERNAL_KEY, "internal", internal_names))
    targets = [out / CA, out / CA_KEY] + [out / name for leaf in leaves for name in leaf[:2]]
    existing = [path.name for path in targets if path.exists()]
    if existing and not force:
        raise CertificateError(
            f"{', '.join(existing)} already exist in {out}. Pass --force to replace them."
        )

    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    previous_umask = os.umask(0o077)
    try:
        _issue_authority(out, ca_days)
        for cert, key, profile, names in leaves:
            _issue_leaf(out, cert, key, profile, names, days)
    finally:
        os.umask(previous_umask)
    for cert, _, _, _ in leaves:
        _verify(out / CA, out / cert)
    return targets


def _issue_authority(out: Path, days: int) -> None:
    key = _new_key(out / CA_KEY)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Temporal CA")])
    certificate = (
        _builder("Temporal CA", name, key.public_key(), days)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(_key_usage(certificate_signing=True), critical=True)
        .sign(key, hashes.SHA256())
    )
    _write(out / CA, certificate)


def issue_server_certificate(
    directory: Path,
    cert: str,
    key: str,
    names: list[str],
    *,
    ip_addresses: tuple[str, ...] = (),
    days: int = 397,
    force: bool = False,
    repo_root: Path = REPO_ROOT,
    profile: str = "internal",
) -> list[Path]:
    """Issue one server certificate for `names` and `ip_addresses` from the CA in `directory`."""
    directory = directory.expanduser().resolve()
    if _inside(directory, repo_root.resolve()):
        raise CertificateError(f"{directory} is inside the repository. Use a directory outside it.")
    missing = [name for name in (CA, CA_KEY) if not (directory / name).exists()]
    if missing:
        raise CertificateError(
            f"{directory} is missing {', '.join(missing)}. Issue from the directory that "
            "inv temporal-certs generate --internal-name wrote, whose CA the clients trust."
        )
    targets = [directory / cert, directory / key]
    existing = [path.name for path in targets if path.exists()]
    if existing and not force:
        raise CertificateError(
            f"{', '.join(existing)} already exist in {directory}. Pass --force to replace them."
        )
    previous_umask = os.umask(0o077)
    try:
        _issue_leaf(directory, cert, key, profile, names, days, ip_addresses)
    finally:
        os.umask(previous_umask)
    _verify(directory / CA, directory / cert)
    return targets


def issue_self_signed(cert_path: Path, key_path: Path, name: str, days: int) -> None:
    """Write a self-signed server certificate for `name` and its new P-384 key."""
    key = _new_key(key_path)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    certificate = _leaf(
        _builder(name, subject, key.public_key(), days), (SERVER_AUTH,), [name]
    ).sign(key, hashes.SHA256())
    _write(cert_path, certificate)


def _verify(ca_path: Path, cert_path: Path) -> None:
    """Refuse a certificate that does not chain to a certificate of the CA file.

    The file's further certificates may serve as intermediates. Any certificate of the CA file
    ends the chain, as it does for the Go and Python TLS clients that trust the file.
    """
    anchors = _read_certificates(ca_path)
    leaf, *intermediates = _read_certificates(cert_path)
    pool = [*anchors, *intermediates]
    current = leaf
    for _ in range(_CHAIN_DEPTH):
        _require_valid(current, cert_path.name)
        if current in anchors:
            return
        issuer = next((c for c in pool if c != current and _issued(current, c)), None)
        if issuer is None:
            raise CertificateError(f"{cert_path.name} does not chain to the CA in {ca_path.name}.")
        constraints = _extension(issuer, x509.BasicConstraints)
        if constraints is None or not constraints.ca:
            raise CertificateError(
                f"{cert_path.name} is issued by {issuer.subject.rfc4514_string()}, which is not "
                "a certificate authority."
            )
        current = issuer
    raise CertificateError(f"{cert_path.name} has a chain longer than {_CHAIN_DEPTH}.")


def _issued(certificate: x509.Certificate, issuer: x509.Certificate) -> bool:
    try:
        certificate.verify_directly_issued_by(issuer)
    except ValueError, TypeError, InvalidSignature:
        return False
    return True


def _require_valid(certificate: x509.Certificate, name: str) -> None:
    now = _now()
    if certificate.not_valid_before_utc > now:
        raise CertificateError(f"{name} is not valid until {certificate.not_valid_before_utc}.")
    if certificate.not_valid_after_utc <= now:
        raise CertificateError(f"{name} has expired.")


def _extension[T: x509.ExtensionType](certificate: x509.Certificate, kind: type[T]) -> T | None:
    try:
        return certificate.extensions.get_extension_for_class(kind).value
    except x509.ExtensionNotFound:
        return None


def extended_key_usages(path: Path) -> set[str]:
    """Return the certificate's extended key usages, as SERVER_AUTH and CLIENT_AUTH name them."""
    usage = _extension(_read_certificate(path), x509.ExtendedKeyUsage)
    held = set(usage) if usage is not None else set()
    return {label for label, oid in _USAGES.items() if oid in held}


def dns_names(path: Path) -> list[str]:
    alternatives = _extension(_read_certificate(path), x509.SubjectAlternativeName)
    return alternatives.get_values_for_type(x509.DNSName) if alternatives is not None else []


def _names_host(certificate: x509.Certificate, host: str) -> bool:
    """Match a host the way a TLS client does, against the DNS names, or the CN without them."""
    alternatives = _extension(certificate, x509.SubjectAlternativeName)
    names = alternatives.get_values_for_type(x509.DNSName) if alternatives is not None else []
    if not names:
        names = [
            str(attribute.value)
            for attribute in certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        ]
    host = host.lower().rstrip(".")
    for name in (n.lower().rstrip(".") for n in names):
        if name == host:
            return True
        label, _, rest = host.partition(".")
        if name.startswith("*.") and rest and label and name[2:] == rest:
            return True
    return False


@dataclass(frozen=True)
class Material:
    ca: str
    internode_certificate: str
    internode_key: str
    frontend_certificate: str = ""
    frontend_key: str = ""
    ui_certificate: str = ""
    ui_key: str = ""


def _public(key: CertificatePublicKeyTypes) -> bytes:
    return key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def _check_leaf(
    directory: Path, cert: str, key: str, usages: tuple[str, ...], name: str = ""
) -> None:
    cert_path, key_path = directory / cert, directory / key
    _verify(directory / CA, cert_path)
    certificate = _read_certificate(cert_path)
    if _public(certificate.public_key()) != _public(_read_key(key_path).public_key()):
        raise CertificateError(f"{key} is not the private key of {cert}.")
    missing = [usage for usage in usages if usage not in extended_key_usages(cert_path)]
    if missing:
        raise CertificateError(f"{cert} lacks the extended key usage {', '.join(missing)}.")
    if name and not _names_host(certificate, name):
        raise CertificateError(
            f"{cert} does not name {name}, the server name private-bedrock configures. Issue "
            "it for that name, or set the matching temporal_*_server_name and apply first."
        )


def load(
    directory: Path,
    *,
    frontend: bool,
    frontend_name: str = "",
    internode_name: str = "",
    ui: bool = False,
    ui_name: str = "",
) -> Material:
    """Read and check a certificate directory, refusing a file the frontend source excludes.

    A non-empty name must be on the matching certificate. With `ui` the directory must hold the
    UI certificate and key.
    """
    directory = directory.expanduser().resolve()
    present = {name for name in (FRONTEND, FRONTEND_KEY) if (directory / name).exists()}
    if not frontend and present:
        raise CertificateError(
            f"{', '.join(sorted(present))} found in {directory}, but the NLB presents the ACM "
            "certificate in temporal_frontend_acm_certificate_arn. Remove the frontend files, or "
            "clear that variable to serve them from Secrets Manager."
        )
    required = [CA, INTERNODE, INTERNODE_KEY] + ([FRONTEND, FRONTEND_KEY] if frontend else [])
    required += [UI, UI_KEY] if ui else []
    missing = [name for name in required if not (directory / name).exists()]
    if missing:
        raise CertificateError(f"{directory} is missing {', '.join(missing)}.{_ui_hint(missing)}")

    _check_leaf(directory, INTERNODE, INTERNODE_KEY, (SERVER_AUTH, CLIENT_AUTH), internode_name)
    if frontend:
        _check_leaf(directory, FRONTEND, FRONTEND_KEY, (SERVER_AUTH,), frontend_name)
    if ui:
        _check_leaf(directory, UI, UI_KEY, (SERVER_AUTH,), ui_name)

    def read(name: str) -> str:
        return (directory / name).read_text(encoding="utf-8")

    return Material(
        ca=read(CA),
        internode_certificate=read(INTERNODE),
        internode_key=read(INTERNODE_KEY),
        frontend_certificate=read(FRONTEND) if frontend else "",
        frontend_key=read(FRONTEND_KEY) if frontend else "",
        ui_certificate=read(UI) if ui else "",
        ui_key=read(UI_KEY) if ui else "",
    )


def _ui_hint(missing: list[str]) -> str:
    if UI not in missing and UI_KEY not in missing:
        return ""
    return (
        " The control plane runs the UI, which serves a certificate from the same CA. Issue it "
        "with inv temporal-certs generate --ui-name NAME, or from the organization's PKI, for "
        "the name in temporal_ui_server_name."
    )


def fingerprint(pem: str) -> str:
    try:
        certificate = x509.load_pem_x509_certificate(pem.encode())
    except ValueError as exc:
        raise CertificateError(f"the certificate is not readable PEM: {exc}") from exc
    return certificate.fingerprint(hashes.SHA256()).hex()


def put(
    directory: Path,
    tls: dict[str, Any],
    secretsmanager: Any,
    acm: Any,
    *,
    import_to_acm: bool = False,
) -> list[str]:
    """Check the directory, sync ACM, then write the secrets with the CA bundle last.

    A failed check writes nothing. A failed write leaves the CA bundle as it was, and the error
    names the secrets already written.
    """
    frontend = tls.get("frontend_certificate_source") == "secrets"
    ui = bool(tls.get("ui_secret_arn"))
    required = ["ca_secret_arn", "internode_secret_arn"] + (
        ["frontend_secret_arn"] if frontend else []
    )
    missing = [name for name in required if not tls.get(name)]
    if missing:
        raise CertificateError(
            f"The temporal_tls output has no {', '.join(missing)}. Set "
            "create_temporal_control_plane = true and apply private-bedrock first."
        )
    material = load(
        directory,
        frontend=frontend,
        frontend_name=tls.get("frontend_server_name") or "",
        internode_name=tls.get("internode_server_name") or "",
        ui=ui,
        ui_name=tls.get("ui_server_name") or "",
    )
    actions: list[str] = []

    tracked = tls.get("internode_acm_certificate_arn") or ""
    if import_to_acm:
        request: dict[str, Any] = {
            "Certificate": material.internode_certificate.encode(),
            "PrivateKey": material.internode_key.encode(),
            "CertificateChain": material.ca.encode(),
        }
        if tracked:
            request["CertificateArn"] = tracked
        imported = acm.import_certificate(**request)["CertificateArn"]
        if tracked:
            actions.append(f"re-imported the internode certificate into {imported}")
        else:
            actions.append(
                f"imported the internode certificate as {imported}. Set "
                f'temporal_internode_acm_certificate_arn = "{imported}" and apply to track it'
            )
    elif tracked:
        in_acm = acm.get_certificate(CertificateArn=tracked)["Certificate"]
        if fingerprint(in_acm) != fingerprint(material.internode_certificate):
            raise CertificateError(
                f"{INTERNODE} is not the certificate ACM tracks in {tracked}. Pass "
                "--import-to-acm to re-import it there, or put the certificate ACM holds."
            )

    writes = [
        (
            "the internode certificate and key",
            tls["internode_secret_arn"],
            {"certificate": material.internode_certificate, "private_key": material.internode_key},
        ),
    ]
    if frontend:
        writes.append(
            (
                "the frontend certificate and key",
                tls["frontend_secret_arn"],
                {
                    "certificate": material.frontend_certificate,
                    "private_key": material.frontend_key,
                },
            )
        )
    if ui:
        writes.append(
            (
                "the UI certificate and key",
                tls["ui_secret_arn"],
                {"certificate": material.ui_certificate, "private_key": material.ui_key},
            )
        )
    written: list[str] = []
    for label, secret_arn, value in [*writes, ("the CA bundle", tls["ca_secret_arn"], material.ca)]:
        try:
            secretsmanager.put_secret_value(
                SecretId=secret_arn,
                SecretString=value if isinstance(value, str) else json.dumps(value),
            )
        except Exception as exc:
            exc.add_note(
                f"temporal-certs put wrote {', '.join(written) or 'nothing'} before the failure, "
                "and the CA bundle is unchanged. Run put again before inv temporal-deploy."
            )
            raise
        written.append(label)
        actions.append(f"wrote {label}")
    return actions


def terraform_output(name: str, env: dict[str, str], error: type[Exception]) -> str:
    result = process.run(
        ["terraform", f"-chdir={COMPOSITION_ROOT}", "output", "-json", name],
        timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        env=env,
    )
    if result.returncode != 0:
        raise error(f"terraform output failed: {result.stderr.strip()}")
    return result.stdout


def _terraform_tls(env: dict[str, str]) -> dict[str, Any]:
    return json.loads(terraform_output("temporal_tls", env, CertificateError))


def _names(values: list[str] | None, default: str) -> list[str]:
    return values or [default]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    generate_parser = commands.add_parser(
        "generate", help="Issue a self-signed CA and certificates."
    )
    generate_parser.add_argument("--out", required=True, type=Path)
    generate_parser.add_argument(
        "--frontend-name", action="append", help="Frontend SAN, repeatable. The first is the CN."
    )
    generate_parser.add_argument(
        "--internode-name", action="append", help="Internode SAN, repeatable. The first is the CN."
    )
    generate_parser.add_argument(
        "--ui-name",
        action="append",
        help="Also issue a UI server certificate with this SAN, repeatable.",
    )
    generate_parser.add_argument(
        "--internal-name",
        action="append",
        help="Also issue an internal load balancer certificate with this SAN, repeatable.",
    )
    generate_parser.add_argument("--days", type=int, default=397)
    generate_parser.add_argument("--no-frontend", action="store_true")
    generate_parser.add_argument("--force", action="store_true")

    issue_ui_parser = commands.add_parser(
        "issue-ui", help="Issue the UI server certificate from the CA already in a directory."
    )
    issue_ui_parser.add_argument("--dir", required=True, type=Path)
    issue_ui_parser.add_argument(
        "--ui-name", action="append", required=True, help="UI SAN, repeatable. The first is the CN."
    )
    issue_ui_parser.add_argument("--days", type=int, default=397)
    issue_ui_parser.add_argument("--force", action="store_true")

    put_parser = commands.add_parser("put", help="Check a directory and write it to the secrets.")
    put_parser.add_argument("--dir", required=True, type=Path)
    put_parser.add_argument("--import-to-acm", action="store_true")
    put_parser.add_argument("--region", default="")

    args = parser.parse_args(argv)
    try:
        if args.command == "generate":
            written = generate(
                args.out,
                frontend_names=_names(args.frontend_name, "frontend.temporal.internal"),
                internode_names=_names(args.internode_name, "internode.temporal.internal"),
                days=args.days,
                frontend=not args.no_frontend,
                ui_names=args.ui_name,
                internal_names=args.internal_name,
                force=args.force,
            )
            names = ", ".join(path.name for path in written)
            print(f"[temporal-certs] wrote {names} to {written[0].parent}")
            return 0
        if args.command == "issue-ui":
            written = issue_server_certificate(
                args.dir, UI, UI_KEY, args.ui_name, days=args.days, force=args.force, profile="ui"
            )
            print(f"[temporal-certs] wrote {', '.join(p.name for p in written)} to {args.dir}")
            return 0

        from scripts.aws_clients import configure_aws_fips
        from scripts.config import get_settings

        settings = get_settings()
        configure_aws_fips(settings)
        import boto3

        session = boto3.Session(region_name=args.region or settings.aws_region)
        tls = _terraform_tls(dict(os.environ))
        for action in put(
            args.dir,
            tls,
            session.client("secretsmanager"),
            session.client("acm"),
            import_to_acm=args.import_to_acm,
        ):
            print(f"[temporal-certs] {action}")
        print("[temporal-certs] run inv temporal-deploy to load the new certificates")
        return 0
    except CertificateError as exc:
        print(f"[temporal-certs] {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
