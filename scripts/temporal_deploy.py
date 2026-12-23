"""Deploy the Temporal control plane: schema, server, namespace, then UI.

Terraform registers the task definitions and leaves the server service at its current task
definition and count. This runs the admin-tools schema task to completion, replaces the server
tasks with tasks of the task definition Terraform last registered at the configured count, waits
for them to settle, runs the namespace task, which registers the platform namespace through the
server's internal frontend, and replaces a running UI task. A schema task that does not exit 0
stops the deploy before the server changes, so a server never starts against a schema older than
it needs. The server and the UI read the TLS secrets only when a task starts, so the replacement
also loads certificates that `inv temporal-certs put` wrote. The UI runs only while
`inv temporal-ui` holds it open, so a UI service at zero tasks is left as it is.
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from scripts.temporal_certs import terraform_output

TASK_WAIT = {"Delay": 10, "MaxAttempts": 90}
SERVICE_WAIT = {"Delay": 15, "MaxAttempts": 80}


class DeployError(Exception):
    """A deploy step failed, and the server was left as it was before that step."""


def run_admin_tools(ecs: Any, deploy: dict[str, Any], action: str) -> None:
    """Run the admin-tools task with `action` and wait for it to exit 0."""
    started = ecs.run_task(
        cluster=deploy["cluster"],
        taskDefinition=deploy["admin_tools_task_definition"],
        capacityProviderStrategy=[{"capacityProvider": "FARGATE", "weight": 1}],
        networkConfiguration={
            "awsvpcConfiguration": {
                "subnets": deploy["admin_tools_subnets"],
                "securityGroups": deploy["admin_tools_security_groups"],
                "assignPublicIp": "DISABLED",
            }
        },
        overrides={"containerOverrides": [{"name": "admin-tools", "command": [action]}]},
        startedBy="temporal-deploy",
    )
    if started.get("failures"):
        raise DeployError(f"the {action} task did not start: {started['failures']}")
    task_arn = started["tasks"][0]["taskArn"]
    print(f"[temporal-deploy] running the {action} task {task_arn.rsplit('/', 1)[-1]}")
    ecs.get_waiter("tasks_stopped").wait(
        cluster=deploy["cluster"], tasks=[task_arn], WaiterConfig=TASK_WAIT
    )
    task = ecs.describe_tasks(cluster=deploy["cluster"], tasks=[task_arn])["tasks"][0]
    container = next(c for c in task["containers"] if c["name"] == "admin-tools")
    exit_code = container.get("exitCode")
    if exit_code != 0:
        raise DeployError(
            f"the {action} task exited with {exit_code} "
            f"({task.get('stoppedReason', 'no reason')}). "
            "Its output is in the admin-tools log group."
        )


def roll_server(ecs: Any, deploy: dict[str, Any]) -> None:
    """Move the server to the task definition and the load balancers Terraform last set.

    The load balancers name container ports of the task definition, so both change in one update.
    """
    ecs.update_service(
        cluster=deploy["cluster"],
        service=deploy["server_service"],
        taskDefinition=deploy["server_task_definition"],
        desiredCount=deploy["server_count"],
        loadBalancers=[
            {
                "targetGroupArn": balancer["target_group_arn"],
                "containerName": balancer["container_name"],
                "containerPort": balancer["container_port"],
            }
            for balancer in deploy["server_load_balancers"]
        ],
        forceNewDeployment=True,
    )
    print(
        f"[temporal-deploy] moved {deploy['server_service']} to "
        f"{deploy['server_task_definition'].rsplit('/', 1)[-1]} at {deploy['server_count']} task(s)"
    )
    ecs.get_waiter("services_stable").wait(
        cluster=deploy["cluster"], services=[deploy["server_service"]], WaiterConfig=SERVICE_WAIT
    )


def restart_ui(ecs: Any, deploy: dict[str, Any]) -> None:
    described = ecs.describe_services(cluster=deploy["cluster"], services=[deploy["ui_service"]])
    if not described["services"][0]["desiredCount"]:
        print(f"[temporal-deploy] {deploy['ui_service']} runs no task, so none is replaced")
        return
    ecs.update_service(
        cluster=deploy["cluster"], service=deploy["ui_service"], forceNewDeployment=True
    )
    print(f"[temporal-deploy] replacing the {deploy['ui_service']} tasks")
    ecs.get_waiter("services_stable").wait(
        cluster=deploy["cluster"], services=[deploy["ui_service"]], WaiterConfig=SERVICE_WAIT
    )


def deploy(ecs: Any, settings: dict[str, Any]) -> None:
    if not settings:
        raise DeployError(
            "The control plane has no task to deploy. Set create_temporal_control_plane, "
            "temporal_server_image, and temporal_admin_tools_image, and apply private-bedrock."
        )
    run_admin_tools(ecs, settings, "schema")
    roll_server(ecs, settings)
    run_admin_tools(ecs, settings, "namespace")
    if settings.get("ui_service"):
        restart_ui(ecs, settings)


def _terraform_deploy(env: dict[str, str]) -> dict[str, Any]:
    return json.loads(terraform_output("temporal_deploy", env, DeployError)) or {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", default="")
    args = parser.parse_args(argv)

    from scripts.aws_clients import configure_aws_fips
    from scripts.config import get_settings

    settings = get_settings()
    configure_aws_fips(settings)
    import boto3

    from scripts import deployed_images

    session = boto3.Session(region_name=args.region or settings.aws_region)
    ecs = session.client("ecs")
    deploy_output = _terraform_deploy(dict(os.environ))
    try:
        deploy(ecs, deploy_output)
    except DeployError as exc:
        print(f"[temporal-deploy] {exc}")
        return 1
    definitions = list(deployed_images.task_definitions_in(deploy_output))
    if deploy_output.get("ui_service"):
        ui = ecs.describe_services(
            cluster=deploy_output["cluster"], services=[deploy_output["ui_service"]]
        )["services"]
        definitions += [service["taskDefinition"] for service in ui]
    deployed_images.protect(
        session.client("ecr"),
        deployed_images.task_definition_images(ecs, definitions),
        "[temporal-deploy]",
    )
    print(
        "[temporal-deploy] the server runs the current task definition and the platform "
        "namespace exists"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
