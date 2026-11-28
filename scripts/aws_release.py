"""Apply the composition root with the published image references, then deploy the services.

`inv publish-platform-images`, or the `publish-images` workflow artifact, writes the references
to `images.auto.tfvars.json` in the composition root, which Terraform loads with no flag. This
plans the root, applies the plan after confirmation, and runs `inv platform-deploy`, which rolls
the services onto the task definitions the apply registered, then `inv eks-deploy` when the root
has an EKS cluster.

Before `inv platform-deploy`, the eks-deployer runs its `preflight`, which decides the worker
slots of each tenant's EKS workers for the new build without changing them. A preflight that
finds no slot, because both slots hold builds with pinned runs, stops the release before the ECS
workflow worker makes the new build current.

After the preflight, the release runs `inv db-bootstrap-roles` with the root's
role_bootstrap_function_name, so a database role the apply added exists before `db-migrate` and
the services log in. The bootstrap resets each role's password to the AWSCURRENT value of its
secret, so a release that finds a rotation in progress on one of them stops before the bootstrap.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from services import process

from scripts.publish_platform_images import IMAGES_FILE, TFVARS_KEYS

LOG = "[aws-release]"
ROOT = IMAGES_FILE.parent
PLAN = "release.tfplan"
NO_CHANGES, CHANGES = 0, 2
ROLE_BOOTSTRAP_OUTPUT = "role_bootstrap_function_name"
ROLE_SECRETS_OUTPUT = "database_secret_arns"
AWSCURRENT, AWSPENDING = "AWSCURRENT", "AWSPENDING"

Runner = Callable[..., process.CompletedProcess[Any]]


class ReleaseError(Exception):
    """The release cannot proceed."""


def read_images(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise ReleaseError(
            f"{path} is missing. Run inv publish-platform-images, or download the images "
            "artifact of a publish-images workflow run into the composition root."
        )
    images = json.loads(path.read_text(encoding="utf-8"))
    missing = sorted(set(TFVARS_KEYS.values()) - set(images))
    if missing:
        raise ReleaseError(f"{path} names no {', '.join(missing)}. Publish every image first.")
    return images


def shadowing_variables(var_file: Path, images: dict[str, str]) -> list[str]:
    """Return the image variables the var file also sets, whose values would win over the file.

    Terraform applies a -var-file after the *.auto.tfvars.json files, so an image variable left
    in the var file silently replaces the published reference.
    """
    text = var_file.read_text(encoding="utf-8")
    return sorted(
        name
        for name in images
        if any(line.split("=", 1)[0].strip() == name for line in text.splitlines())
    )


def plan(var_file: Path, run: Runner = process.run) -> int:
    result = run(
        [
            "terraform",
            f"-chdir={ROOT}",
            "plan",
            "-input=false",
            "-detailed-exitcode",
            f"-var-file={var_file.name}",
            f"-out={PLAN}",
        ],
        timeout=process.LONG_COMMAND_TIMEOUT_SECONDS,
    )
    if result.returncode not in (NO_CHANGES, CHANGES):
        raise ReleaseError(f"terraform plan exited {result.returncode}")
    return result.returncode


def apply(run: Runner = process.run) -> None:
    run(
        ["terraform", f"-chdir={ROOT}", "apply", "-input=false", PLAN],
        timeout=process.LONG_COMMAND_TIMEOUT_SECONDS,
        check=True,
    )


def release(
    var_file: Path,
    *,
    confirm: Callable[[], bool],
    deploy: Callable[[], int],
    run: Runner = process.run,
) -> int:
    images = read_images(IMAGES_FILE)
    shadowed = shadowing_variables(var_file, images)
    if shadowed:
        raise ReleaseError(
            f"{var_file.name} sets {', '.join(shadowed)}, which would replace the published "
            f"references in {IMAGES_FILE.name}. Remove them from {var_file.name}."
        )
    try:
        if plan(var_file, run) == CHANGES:
            if not confirm():
                print(f"{LOG} not applied")
                return 1
            apply(run)
        else:
            print(f"{LOG} the composition root already matches, nothing to apply")
    finally:
        (ROOT / PLAN).unlink(missing_ok=True)
    return deploy()


def rotating_secrets(arns: Iterable[str], describe: Callable[..., dict[str, Any]]) -> list[str]:
    """Return the secrets that hold an AWSPENDING version not yet promoted to AWSCURRENT."""
    rotating: list[str] = []
    for arn in arns:
        stages = describe(SecretId=arn).get("VersionIdsToStages") or {}
        if any(AWSPENDING in names and AWSCURRENT not in names for names in stages.values()):
            rotating.append(arn)
    return rotating


def _secret_name(arn: str) -> str:
    return arn.split(":secret:", 1)[-1]


def _secrets_client(deploy_args: list[str]) -> Any:
    from scripts.aws_clients import configure_aws_fips
    from scripts.config import get_settings

    settings = get_settings()
    configure_aws_fips(settings)
    import boto3

    region = deploy_args[deploy_args.index("--region") + 1] if "--region" in deploy_args else ""
    return boto3.client("secretsmanager", region_name=region or settings.aws_region)


def bootstrap_roles(deploy_args: list[str]) -> int:
    from scripts import db_bootstrap_roles
    from scripts.temporal_certs import terraform_output

    env = dict(os.environ)
    function_name = json.loads(terraform_output(ROLE_BOOTSTRAP_OUTPUT, env, ReleaseError) or "null")
    if not function_name:
        print(f"{LOG} the composition root has no role bootstrap function, so no role is created")
        return 0
    arns = json.loads(terraform_output(ROLE_SECRETS_OUTPUT, env, ReleaseError) or "null") or {}
    rotating = rotating_secrets(arns.values(), _secrets_client(deploy_args).describe_secret)
    if rotating:
        names = ", ".join(_secret_name(arn) for arn in rotating)
        raise ReleaseError(
            f"A rotation is in progress on {names}, and the role bootstrap would reset each "
            "rotating password to its outgoing value. Run inv aws-release again once the rotation "
            "finishes."
        )
    return db_bootstrap_roles.main(["--function-name", function_name, *deploy_args])


def deploy(deploy_args: list[str]) -> int:
    from scripts.eks_deploy import main as eks_deploy
    from scripts.platform_deploy import main as platform_deploy

    return (
        eks_deploy([*deploy_args, "preflight"])
        or bootstrap_roles(deploy_args)
        or platform_deploy(deploy_args)
        or eks_deploy(deploy_args)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--var-file", default="greenfield.tfvars", help="In the composition root.")
    parser.add_argument(
        "--region", default="", help="Region for the deploy. Defaults to AWS_REGION."
    )
    parser.add_argument("--yes", action="store_true", help="Apply without asking.")
    args = parser.parse_args(argv)

    def confirm() -> bool:
        if args.yes:
            return True
        return input(f"{LOG} apply this plan? [y/N] ").strip().lower() == "y"

    deploy_args = ["--region", args.region] if args.region else []
    try:
        return release(
            ROOT / args.var_file,
            confirm=confirm,
            deploy=lambda: deploy(deploy_args),
        )
    except ReleaseError as exc:
        print(f"{LOG} {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
