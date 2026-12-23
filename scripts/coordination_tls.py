"""Issue and store the coordination service's server certificate for EKS.

`issue` signs a server certificate for the service's in-cluster names and the loopback address its
health probe connects to, with the CA in a directory that `inv temporal-certs generate
--internal-name` wrote, the CA the platform's PLATFORM_CA_PEM carries, which the tenant pods
trust. `put` checks the certificate against that CA, its key, the cluster name, and its expiry,
and writes the certificate and key to the secret store's coordination_tls secret, which the
coordination SecretProviderClass mounts. Certificate material never passes through Terraform.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from services.server_tls import LOOPBACK

from scripts.eks_render import PLATFORM_NAMESPACE
from scripts.temporal_certs import (
    CA,
    SERVER_AUTH,
    CertificateError,
    _check_leaf,
    issue_server_certificate,
    terraform_output,
)

COORDINATION = "coordination"
CERTIFICATE = "coordination.pem"
KEY = "coordination-key.pem"
STORE_KEY = "coordination_tls"
LOG = "[coordination-certs]"


def cluster_names() -> list[str]:
    return [f"{COORDINATION}.{PLATFORM_NAMESPACE}.svc.cluster.local", COORDINATION]


def put(directory: Path, secret_arns: dict[str, str] | None, secretsmanager: Any) -> str:
    """Check the coordination certificate in `directory` and write it to its secret."""
    arn = (secret_arns or {}).get(STORE_KEY)
    if not arn:
        raise CertificateError(f"The secret_arns output has no {STORE_KEY}. Apply first.")
    directory = directory.expanduser().resolve()
    missing = [name for name in (CA, CERTIFICATE, KEY) if not (directory / name).exists()]
    if missing:
        raise CertificateError(f"{directory} is missing {', '.join(missing)}.")
    _check_leaf(directory, CERTIFICATE, KEY, (SERVER_AUTH,), cluster_names()[0])
    secretsmanager.put_secret_value(
        SecretId=arn,
        SecretString=json.dumps(
            {
                "certificate": (directory / CERTIFICATE).read_text(encoding="utf-8"),
                "private_key": (directory / KEY).read_text(encoding="utf-8"),
            }
        ),
    )
    return f"wrote the certificate for {cluster_names()[0]} to {STORE_KEY}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("issue", "Issue the certificate from an existing CA."),
        ("put", "Check the certificate and write its secret."),
    ):
        commands.add_parser(name, help=text).add_argument("--dir", required=True, type=Path)
    commands.choices["issue"].add_argument("--days", type=int, default=397)
    commands.choices["issue"].add_argument("--force", action="store_true")
    commands.choices["put"].add_argument("--region", default="")
    args = parser.parse_args(argv)
    try:
        if args.command == "issue":
            written = issue_server_certificate(
                args.dir,
                CERTIFICATE,
                KEY,
                cluster_names(),
                ip_addresses=(LOOPBACK,),
                days=args.days,
                force=args.force,
            )
            print(f"{LOG} wrote {CERTIFICATE} and {KEY} to {written[0].parent}")
            return 0

        from scripts.aws_clients import configure_aws_fips
        from scripts.config import get_settings

        settings = get_settings()
        configure_aws_fips(settings)
        import boto3

        session = boto3.Session(region_name=args.region or settings.aws_region)
        arns = json.loads(terraform_output("secret_arns", dict(os.environ), CertificateError))
        print(f"{LOG} {put(args.dir, arns or {}, session.client('secretsmanager'))}")
        print(f"{LOG} the secret store restarts {COORDINATION} with it")
        return 0
    except CertificateError as exc:
        print(f"{LOG} {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
