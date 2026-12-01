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
the services log in. A root without that output, or with no function in it, creates no role. The
bootstrap function refuses while a rotation is in progress on a role secret, which stops the
release before the platform deploy.

The preflight and the EKS deploy also check the release from the new platform image. A parked run
that build cannot replay stops the release unless --accept-unreplayable keeps it on its build's
drain slot, and a release floor lower than the outgoing build's stops it unless
--accept-lower-floor allows the rollback.

The release refuses to start, and to deploy after the apply, while the off-hours sleep is due
within the hour, since the sleep would stop the workloads it deploys. The check after the apply
reads the schedule the apply wrote. --allow-sleep-window skips both checks.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from services import process

from scripts.publish_platform_images import IMAGES_FILE, TFVARS_KEYS

LOG = "[aws-release]"
ROOT = IMAGES_FILE.parent
PLAN = "release.tfplan"
NO_CHANGES, CHANGES = 0, 2
ROLE_BOOTSTRAP_OUTPUT = "role_bootstrap_function_name"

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
    sleep_refusal: Callable[[], str] = lambda: "",
) -> int:
    if refusal := sleep_refusal():
        raise ReleaseError(f"The release does not start, because {refusal}")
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
            if refusal := sleep_refusal():
                raise ReleaseError(
                    f"The apply finished and the deploy does not start, because {refusal} "
                    "Run inv aws-release again after the wake, which deploys the applied root."
                )
        else:
            print(f"{LOG} the composition root already matches, nothing to apply")
    finally:
        (ROOT / PLAN).unlink(missing_ok=True)
    return deploy()


def deployed_sleep_refusal(run: Runner = process.run) -> str:
    """Why the deployed off-hours sleep keeps a release from running now, or an empty string."""
    from datetime import UTC, datetime

    import boto3

    from scripts.sleep_window import read_sleep_schedule, sleep_window_refusal

    off_hours = root_outputs(run).get("off_hours")
    if not off_hours:
        return ""
    schedule = read_sleep_schedule(off_hours, boto3.client("scheduler"))
    return sleep_window_refusal(schedule, datetime.now(UTC))


def root_outputs(run: Runner = process.run) -> dict[str, Any]:
    """Return the value of each output of the composition root."""
    result = run(
        ["terraform", f"-chdir={ROOT}", "output", "-json"],
        timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ReleaseError(f"terraform output failed: {result.stderr.strip()}")
    return {name: entry.get("value") for name, entry in json.loads(result.stdout or "{}").items()}


def bootstrap_roles(deploy_args: list[str], run: Runner = process.run) -> int:
    from scripts import db_bootstrap_roles

    function_name = root_outputs(run).get(ROLE_BOOTSTRAP_OUTPUT)
    if not function_name:
        print(f"{LOG} the composition root has no role bootstrap function, so no role is created")
        return 0
    return db_bootstrap_roles.main(["--function-name", function_name, *deploy_args])


def deploy(deploy_args: list[str], release_flags: list[str] | None = None) -> int:
    from scripts.eks_deploy import main as eks_deploy
    from scripts.platform_deploy import main as platform_deploy

    flags = release_flags or []
    return (
        eks_deploy([*deploy_args, "preflight", *flags])
        or bootstrap_roles(deploy_args)
        or platform_deploy(deploy_args)
        or eks_deploy([*deploy_args, *(["deploy", *flags] if flags else [])])
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--var-file", default="greenfield.tfvars", help="In the composition root.")
    parser.add_argument(
        "--region", default="", help="Region for the deploy. Defaults to AWS_REGION."
    )
    parser.add_argument("--yes", action="store_true", help="Apply without asking.")
    parser.add_argument(
        "--allow-sleep-window",
        action="store_true",
        help="Release even when the off-hours sleep runs within the hour.",
    )
    parser.add_argument(
        "--accept-unreplayable",
        action="store_true",
        help="Release although parked runs cannot replay, keeping them on their build's drain.",
    )
    parser.add_argument(
        "--accept-lower-floor",
        action="store_true",
        help="Release a build whose release floor is lower than the build it replaces.",
    )
    args = parser.parse_args(argv)
    release_flags = [
        flag
        for flag, given in (
            ("--accept-unreplayable", args.accept_unreplayable),
            ("--accept-lower-floor", args.accept_lower_floor),
        )
        if given
    ]

    def confirm() -> bool:
        if args.yes:
            return True
        return input(f"{LOG} apply this plan? [y/N] ").strip().lower() == "y"

    deploy_args = ["--region", args.region] if args.region else []
    try:
        return release(
            ROOT / args.var_file,
            confirm=confirm,
            deploy=lambda: deploy(deploy_args, release_flags),
            sleep_refusal=(lambda: "") if args.allow_sleep_window else deployed_sleep_refusal,
        )
    except ReleaseError as exc:
        print(f"{LOG} {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
