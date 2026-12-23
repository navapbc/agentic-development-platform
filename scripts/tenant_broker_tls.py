"""Issue and store the tenant broker's server certificate for EKS.

`issue` signs a server certificate for the broker's in-cluster names, the name the management
plane reaches it by through the internal load balancer, tenant-broker.<internal domain>, and the
loopback address its health probe connects to, with the CA in a directory that
`inv temporal-certs generate --internal-name` wrote, the CA the platform's PLATFORM_CA_PEM carries,
which the tenant pods and the management plane trust. `put` checks the certificate against that
CA, its key, both names, and its expiry, and writes the certificate and key to the secret store's
tenant_broker_tls secret, which the broker's SecretProviderClass mounts. Certificate material
never passes through Terraform.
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

TENANT_BROKER = "tenant-broker"
CERTIFICATE = "tenant-broker.pem"
KEY = "tenant-broker-key.pem"
STORE_KEY = "tenant_broker_tls"
LOG = "[tenant-broker-certs]"


def cluster_names() -> list[str]:
    return [f"{TENANT_BROKER}.{PLATFORM_NAMESPACE}.svc.cluster.local", TENANT_BROKER]


def put(
    directory: Path,
    load_balancer_name: str,
    secret_arns: dict[str, str] | None,
    secretsmanager: Any,
) -> str:
    """Check the broker certificate in `directory` and write it to its secret."""
    arn = (secret_arns or {}).get(STORE_KEY)
    if not arn:
        raise CertificateError(f"The secret_arns output has no {STORE_KEY}. Apply first.")
    directory = directory.expanduser().resolve()
    missing = [name for name in (CA, CERTIFICATE, KEY) if not (directory / name).exists()]
    if missing:
        raise CertificateError(f"{directory} is missing {', '.join(missing)}.")
    for name in (cluster_names()[0], load_balancer_name):
        _check_leaf(directory, CERTIFICATE, KEY, (SERVER_AUTH,), name)
    secretsmanager.put_secret_value(
        SecretId=arn,
        SecretString=json.dumps(
            {
                "certificate": (directory / CERTIFICATE).read_text(encoding="utf-8"),
                "private_key": (directory / KEY).read_text(encoding="utf-8"),
            }
        ),
    )
    return f"wrote the certificate for {load_balancer_name} to {STORE_KEY}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("issue", "Issue the certificate from an existing CA."),
        ("put", "Check the certificate and write its secret."),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--dir", required=True, type=Path)
        command.add_argument(
            "--name",
            required=True,
            help="The name the management plane reaches the broker by, the tenant_broker_url "
            "host of the container-services module.",
        )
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
                [args.name, *cluster_names()],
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
        print(f"{LOG} {put(args.dir, args.name, arns or {}, session.client('secretsmanager'))}")
        print(f"{LOG} the secret store restarts {TENANT_BROKER} with it")
        return 0
    except CertificateError as exc:
        print(f"{LOG} {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
