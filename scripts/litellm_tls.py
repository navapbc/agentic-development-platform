"""The certificate LiteLLM serves inside the cluster and the CA its clients verify it with.

A local render issues the leaf from the local CA that scripts.slack_poster_tls keeps. On EKS,
`issue` signs the leaf with the CA in a directory that `inv temporal-certs generate
--internal-name` wrote, the CA that PLATFORM_CA_PEM carries, and `put` checks it and writes it to
the secret store's litellm_tls secret, which LiteLLM's SecretProviderClass mounts. Certificate
material never passes through Terraform. scripts.eks_render writes the CA the sandbox and gate
pods verify with from PLATFORM_CA_PEM.

The platform image trusts PLATFORM_CA_PEM beside the system roots, so the workers verify LiteLLM
with it. The sandbox and gate pods read the CA from the litellm-ca ConfigMap of the tenant's
sandbox namespace.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from services.litellm_ca import LITELLM_CA, LITELLM_CA_KEY
from services.server_tls import LOOPBACK

from scripts.temporal_certs import (
    CA,
    SERVER_AUTH,
    CertificateError,
    _check_leaf,
    issue_server_certificate,
    terraform_output,
)

LITELLM = "litellm"
LITELLM_TLS = "litellm-tls"
CERTIFICATE = "litellm.pem"
KEY = "litellm-key.pem"
STORE_KEY = "litellm_tls"
LOG = "[litellm-certs]"


def service_names(namespace: str) -> list[str]:
    """Return the names a client in the cluster reaches LiteLLM by."""
    return [LITELLM, f"{LITELLM}.{namespace}.svc.cluster.local"]


def local_objects(namespace: str, sandbox_namespace: str) -> tuple[str, list[dict[str, Any]]]:
    """Return the local CA and the objects that serve and trust LiteLLM's local certificate.

    The leaf also names localhost and the loopback address, which the host reaches LiteLLM's
    load balancer on.
    """
    from scripts.k8s_render import config_map, secret
    from scripts.slack_poster_tls import local_material

    material = local_material([*service_names(namespace), "localhost", LOOPBACK], leaf=LITELLM)
    ca_map = config_map(LITELLM_CA, {LITELLM_CA_KEY: material.ca})
    ca_map["metadata"]["namespace"] = sandbox_namespace
    return material.ca, [
        secret(LITELLM_TLS, {"tls.crt": material.certificate, "tls.key": material.key}),
        ca_map,
    ]


def put(directory: Path, secret_arns: dict[str, str] | None, secretsmanager: Any) -> str:
    """Check the LiteLLM certificate in `directory` and write it to its secret."""
    from scripts.eks_render import PLATFORM_NAMESPACE

    arn = (secret_arns or {}).get(STORE_KEY)
    if not arn:
        raise CertificateError(f"The secret_arns output has no {STORE_KEY}. Apply first.")
    directory = directory.expanduser().resolve()
    missing = [name for name in (CA, CERTIFICATE, KEY) if not (directory / name).exists()]
    if missing:
        raise CertificateError(f"{directory} is missing {', '.join(missing)}.")
    server_name = service_names(PLATFORM_NAMESPACE)[1]
    _check_leaf(directory, CERTIFICATE, KEY, (SERVER_AUTH,), server_name)
    secretsmanager.put_secret_value(
        SecretId=arn,
        SecretString=json.dumps(
            {
                "certificate": (directory / CERTIFICATE).read_text(encoding="utf-8"),
                "private_key": (directory / KEY).read_text(encoding="utf-8"),
            }
        ),
    )
    return f"wrote the certificate for {server_name} to {STORE_KEY}"


def main(argv: list[str] | None = None) -> int:
    from scripts.eks_render import PLATFORM_NAMESPACE

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    issue_parser = commands.add_parser("issue", help="Issue the certificate from an existing CA.")
    issue_parser.add_argument("--dir", required=True, type=Path)
    issue_parser.add_argument("--days", type=int, default=397)
    issue_parser.add_argument("--force", action="store_true")
    put_parser = commands.add_parser("put", help="Check the certificate and write its secret.")
    put_parser.add_argument("--dir", required=True, type=Path)
    put_parser.add_argument("--region", default="")
    args = parser.parse_args(argv)
    try:
        if args.command == "issue":
            written = issue_server_certificate(
                args.dir,
                CERTIFICATE,
                KEY,
                service_names(PLATFORM_NAMESPACE)[::-1],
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
        action = put(args.dir, arns or {}, session.client("secretsmanager"))
        print(f"{LOG} {action}")
        print(f"{LOG} the secret store restarts {LITELLM} with it")
        return 0
    except CertificateError as exc:
        print(f"{LOG} {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
