"""Check that every ECS service of the platform cluster runs what the last release deployed.

After `inv aws-release`, each service of the cluster the `container_deploy` output names must run
as many tasks as it wants on one completed deployment. A service outside the platform's versioned
slots must also run the newest revision of its task definition family, so a deployment the
circuit breaker rolled back fails the check. A versioned slot may run an older build while it
drains, so only its task count and rollout are checked. The check exits 1 naming each service that
fails, and 0 when every service passes.
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Iterable, Mapping
from typing import Any

LOG = "[aws-services-check]"
DESCRIBE_BATCH = 10


def _services(ecs: Any, cluster: str) -> list[dict[str, Any]]:
    arns: list[str] = []
    for page in ecs.get_paginator("list_services").paginate(cluster=cluster):
        arns += page.get("serviceArns") or []
    described: list[dict[str, Any]] = []
    for start in range(0, len(arns), DESCRIBE_BATCH):
        batch = arns[start : start + DESCRIBE_BATCH]
        described += ecs.describe_services(cluster=cluster, services=batch)["services"]
    return described


def _newest_revision(ecs: Any, task_definition: str) -> str:
    family = task_definition.rsplit("/", 1)[-1].rsplit(":", 1)[0]
    return ecs.describe_task_definition(taskDefinition=family)["taskDefinition"][
        "taskDefinitionArn"
    ]


def service_problems(ecs: Any, cluster: str, slots: Iterable[str] = ()) -> list[str]:
    """Return why each service of the cluster does not run what the last release deployed."""
    slotted = set(slots)
    problems = []
    for service in _services(ecs, cluster):
        name = service["serviceName"]
        desired, running = service.get("desiredCount", 0), service.get("runningCount", 0)
        deployments = service.get("deployments") or []
        primary = next((d for d in deployments if d.get("status") == "PRIMARY"), {})
        rollout = primary.get("rolloutState", "")
        if rollout == "FAILED":
            reason = primary.get("rolloutStateReason") or "no reason recorded"
            problems.append(f"{name}: the deployment failed ({reason})")
        elif rollout == "IN_PROGRESS" or len(deployments) > 1:
            problems.append(f"{name}: a deployment is still rolling out")
        if running < desired:
            problems.append(f"{name}: runs {running} of {desired} tasks")
        if name in slotted or desired == 0:
            continue
        current = service["taskDefinition"]
        newest = _newest_revision(ecs, current)
        if current != newest:
            problems.append(
                f"{name}: runs {current.rsplit('/', 1)[-1]}, not the newest revision "
                f"{newest.rsplit('/', 1)[-1]}, so its deployment was rolled back"
            )
    return problems


def slot_services(deploy: Mapping[str, Any]) -> list[str]:
    """Return the service names of every versioned slot the container_deploy output lists."""
    return [
        name
        for versioned in (deploy.get("versioned_services") or {}).values()
        for name in (versioned.get("slots") or {}).values()
    ]


def main(argv: list[str] | None = None, ecs: Any = None, deploy: Mapping | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--region", default="")
    args = parser.parse_args(argv)

    from botocore.exceptions import BotoCoreError, ClientError

    from scripts.config import get_settings
    from scripts.platform_deploy import DeployError

    settings = get_settings()
    try:
        if deploy is None:
            from scripts.temporal_certs import terraform_output

            deploy = json.loads(terraform_output("container_deploy", dict(os.environ), DeployError))
        if ecs is None:
            import boto3

            from scripts.aws_clients import configure_aws_fips

            configure_aws_fips(settings)
            ecs = boto3.Session(region_name=args.region or settings.aws_region).client("ecs")
        if not deploy:
            print(f"{LOG} the composition root deploys no ECS services")
            return 0
        problems = service_problems(ecs, deploy["cluster"], slot_services(deploy))
    except (BotoCoreError, ClientError, DeployError, KeyError, ValueError) as exc:
        print(f"{LOG} the services could not be read: {exc}")
        return 1
    for problem in problems:
        print(f"{LOG} {problem}")
    if problems:
        return 1
    print(f"{LOG} every service of {deploy['cluster']} runs what the last release deployed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
