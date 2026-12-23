"""Operator fallback of the administrators' Slack actions, which start the management plane's
workflows.

In AWS each command signs sts:GetCallerIdentity for its arguments with the operator's credentials
and runs the tenant-admin-operator one-shot ECS task, which verifies that identity against the
administrator registry before acting. With --local it starts the same workflows against local
Temporal as the operator's OS account.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from invoke import Exit, task

from tasks._host import HOST_PYTHON

OPERATOR_OUTPUT = "tenant_admin_operator"
_LOCAL_HELP = "Start the workflow against the local stack's Temporal."


def _local(c: Any, argv: Sequence[str]) -> None:
    import shlex

    from scripts.operator_identity import local_operator

    command = [HOST_PYTHON, "-m", "services.tenant_admin.operator"]
    command += ["--local-user", local_operator(), *argv]
    result = c.run(" ".join(shlex.quote(part) for part in command), pty=True, warn=True)
    if result.exited != 0:
        raise Exit(code=result.exited)


def run_one_shot(
    argv: Sequence[str], *, ecs: Any, logs: Any, operator: dict[str, Any], identity: str
) -> int:
    """Run the one-shot with ``argv`` and the presigned ``identity``, and return its exit code."""
    from scripts.eks_deploy import print_log

    started = ecs.run_task(
        cluster=operator["cluster"],
        taskDefinition=operator["task_definition"],
        capacityProviderStrategy=[{"capacityProvider": "FARGATE", "weight": 1}],
        networkConfiguration={
            "awsvpcConfiguration": {
                "subnets": operator["subnets"],
                "securityGroups": operator["security_groups"],
                "assignPublicIp": "DISABLED",
            }
        },
        overrides={
            "containerOverrides": [
                {
                    "name": operator["container"],
                    "command": list(argv),
                    "environment": [{"name": "OPERATOR_IDENTITY", "value": identity}],
                }
            ]
        },
        startedBy="tenant-admin-operator",
    )
    if started.get("failures") or not started.get("tasks"):
        raise Exit(f"the tenant-admin-operator task did not start: {started.get('failures')}")
    task_arn = started["tasks"][0]["taskArn"]
    task_id = task_arn.rsplit("/", 1)[-1]
    ecs.get_waiter("tasks_stopped").wait(cluster=operator["cluster"], tasks=[task_arn])
    stopped = ecs.describe_tasks(cluster=operator["cluster"], tasks=[task_arn])["tasks"][0]
    container = next(
        item for item in stopped["containers"] if item["name"] == operator["container"]
    )
    print_log(
        logs, operator["log_group"], f"{operator['container']}/{operator['container']}/{task_id}"
    )
    return int(container.get("exitCode") if container.get("exitCode") is not None else 1)


def _aws(argv: Sequence[str]) -> None:
    import os

    import boto3
    from scripts.config import get_settings
    from scripts.temporal_certs import terraform_output
    from services.tenant_admin.operator import presign_identity

    from tasks._host import _aws_env

    settings = get_settings()
    env = {**os.environ, **_aws_env(settings)}
    operator = json.loads(terraform_output(OPERATOR_OUTPUT, env, Exit) or "null")
    if not operator:
        raise Exit(
            f"the {OPERATOR_OUTPUT} output is empty, so the deployment runs no management plane"
        )
    session = boto3.Session(profile_name=env.get("AWS_PROFILE"), region_name=operator["region"])
    credentials = session.get_credentials()
    if credentials is None:
        raise Exit("no AWS credentials sign the operator's identity. Run inv aws-login first")
    identity = presign_identity(credentials.get_frozen_credentials(), operator["region"], argv)
    code = run_one_shot(
        argv,
        ecs=session.client("ecs"),
        logs=session.client("logs"),
        operator=operator,
        identity=identity,
    )
    if code != 0:
        raise Exit(code=code)


def platform_command(c: Any, argv: Sequence[str], *, local: bool) -> None:
    """Start the management plane's workflow for ``argv``, in AWS or with ``local`` locally."""
    if local:
        _local(c, argv)
    else:
        _aws(argv)


@task(
    iterable=["principal_arn", "source_identity", "setting"],
    help={
        "tenant": "The new tenant's name.",
        "principal_arn": (
            "An IAM principal ARN whose holders upload the tenant's configuration. Repeat for more."
        ),
        "source_identity": (
            "A source identity that narrows the principals. Repeat for more. Required for a "
            "principal in another AWS account."
        ),
        "setting": (
            "A tenant setting as NAME=VALUE the record starts with, such as TICKET_BACKEND=rebar, "
            "which the first bundle upload validates against. Repeat for more."
        ),
        "local": _LOCAL_HELP,
    },
)
def tenant_onboard(c, tenant, principal_arn, source_identity, setting=None, local=False):
    """Onboard a tenant, as /adp-tenant onboard does in the administrators' Slack channel."""
    if not principal_arn:
        raise Exit("name at least one --principal-arn")
    argv = ["onboard", "--tenant", tenant]
    for arn in principal_arn:
        argv += ["--principal-arn", arn]
    for source in source_identity:
        argv += ["--source-identity", source]
    for pair in setting or []:
        argv += ["--setting", pair]
    platform_command(c, argv, local=local)


@task(
    iterable=["setting"],
    help={
        "tenant": "The tenant whose settings to update.",
        "setting": (
            "A tenant setting as NAME=VALUE, where an empty VALUE unsets it. Repeat for more. "
            "Only the tenant settings are accepted."
        ),
        "local": _LOCAL_HELP,
    },
)
def tenant_update(c, tenant, setting, local=False):
    """Update a tenant's settings, as /adp-tenant update does."""
    if not setting:
        raise Exit("name at least one --setting NAME=VALUE")
    argv = ["update", "--tenant", tenant]
    for pair in setting:
        argv += ["--setting", pair]
    platform_command(c, argv, local=local)


@task(help={"tenant": "The tenant whose lease to break.", "local": _LOCAL_HELP})
def tenant_break_lease(c, tenant, local=False):
    """Clear the lease a stopped or cancelled operation left on a tenant, and audit the break."""
    platform_command(c, ["break-lease", "--tenant", tenant], local=local)


@task(help={"tenant": "The tenant to disable.", "local": _LOCAL_HELP})
def tenant_disable(c, tenant, local=False):
    """Disable a tenant, as /adp-tenant disable does."""
    platform_command(c, ["disable", "--tenant", tenant], local=local)


@task(help={"tenant": "The tenant to enable.", "local": _LOCAL_HELP})
def tenant_enable(c, tenant, local=False):
    """Enable a disabled tenant, as /adp-tenant enable does."""
    platform_command(c, ["enable", "--tenant", tenant], local=local)


@task(help={"tenant": "The tenant to remove.", "local": _LOCAL_HELP})
def tenant_remove(c, tenant, local=False):
    """Approve removing a tenant, which runs once enough distinct administrators approve."""
    platform_command(c, ["remove", "--tenant", tenant], local=local)


@task(help={"tenant": "The removed tenant to purge.", "local": _LOCAL_HELP})
def tenant_purge(c, tenant, local=False):
    """Approve purging a removed tenant, which runs once enough distinct administrators approve."""
    platform_command(c, ["purge", "--tenant", tenant], local=local)


@task(
    help={
        "tenant": "The tenant whose removal or purge to approve.",
        "operation": "remove or purge.",
        "local": _LOCAL_HELP,
    }
)
def tenant_approve(c, tenant, operation, local=False):
    """Approve a pending removal or purge of a tenant."""
    if operation not in ("remove", "purge"):
        raise Exit("--operation is remove or purge")
    platform_command(c, [operation, "--tenant", tenant], local=local)


@task(
    help={
        "tenant": "The tenant whose repository binding to decide.",
        "repository_id": "The numeric GitHub repository ID the administrators' alert names.",
        "approve": "Bind the repository to an overflow CI role of the tenant.",
        "deny": "Refuse the binding.",
        "local": _LOCAL_HELP,
    }
)
def ci_binding(c, tenant, repository_id, approve=False, deny=False, local=False):
    """Approve or deny a CI repository binding beyond the automatic ones, as the Approve and Deny
    buttons of its administrators' alert do."""
    if approve == deny:
        raise Exit("pass exactly one of --approve or --deny")
    argv = ["ci-binding", "--tenant", tenant, "--repository-id", repository_id]
    platform_command(c, [*argv, "--approve" if approve else "--deny"], local=local)
