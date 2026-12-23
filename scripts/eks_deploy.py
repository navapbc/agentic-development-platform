"""Run the eks-deployer task, which deploys the EKS workloads from inside the VPC.

The workstation needs no kubectl, helm, or route to the private Kubernetes API. This reads the
`eks` output of the composition root, checks which platform secrets the overlay mounts hold a
current value, and starts the eks-deployer one-shot task on the platform ECS cluster with the
`deploy` command and the platform secrets to leave out. A pod whose SecretProviderClass names a
secret without a value never starts, so a workload runs without an external secret its environment
has not set yet. The task reads the tenants from the tenant registry and leaves out their secrets
without a value itself. The task's log is printed once it stops.

The tenants come from the tenant registry in the bucket the output names as
`tenant_config_bucket`. With an MCP gateway zone, the deploy first checks that the gateway
certificate covers the host each tenant record names, and after the task succeeds it points each
host in the gateway zone at the load balancer the AWS Load Balancer Controller created for that
tenant's gateway Ingress. A removed tenant has no host. The task has no route to the Route 53 API,
so the workstation credentials write the records.

`teardown-tenant <tenant>` runs the task's teardown of a removed tenant, then deletes the record of
the tenant's gateway host from the gateway zone.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from scripts.eks_render import RenderError, require_platform_escalation
from scripts.temporal_certs import terraform_output
from scripts.tenant_registry import RegistryStore, TenantRecord
from scripts.tenant_render import GATEWAY_INGRESS_GROUP

REPO_ROOT = Path(__file__).resolve().parent.parent
TASK = "eks-deployer"
# A deploy can wait through a worker's 2460-second termination grace while its activities finish.
TASK_WAIT = {"Delay": 10, "MaxAttempts": 540}
LOG = "[eks-deploy]"
CLUSTER_TAG = "elbv2.k8s.aws/cluster"
INGRESS_STACK_TAG = "ingress.k8s.aws/stack"


class DeployError(Exception):
    """The eks-deployer task could not run or did not succeed."""


def run_deployer(ecs: Any, logs: Any, deployer: dict[str, Any], command: list[str]) -> int:
    task = deployer["tasks"][TASK]
    started = ecs.run_task(
        cluster=deployer["cluster"],
        taskDefinition=task["task_definition"],
        capacityProviderStrategy=[{"capacityProvider": "FARGATE", "weight": 1}],
        networkConfiguration={
            "awsvpcConfiguration": {
                "subnets": deployer["task_subnets"],
                "securityGroups": task["security_groups"],
                "assignPublicIp": "DISABLED",
            }
        },
        overrides={"containerOverrides": [{"name": task["container"], "command": command}]},
        startedBy="eks-deploy",
    )
    if started.get("failures"):
        raise DeployError(f"the eks-deployer task did not start: {started['failures']}")
    task_arn = started["tasks"][0]["taskArn"]
    task_id = task_arn.rsplit("/", 1)[-1]
    print(f"{LOG} running {' '.join(command)} as task {task_id}")
    ecs.get_waiter("tasks_stopped").wait(
        cluster=deployer["cluster"], tasks=[task_arn], WaiterConfig=TASK_WAIT
    )
    stopped = ecs.describe_tasks(cluster=deployer["cluster"], tasks=[task_arn])["tasks"][0]
    container = next(c for c in stopped["containers"] if c["name"] == task["container"])
    print_log(logs, deployer["log_group"], f"{task['container']}/{task['container']}/{task_id}")
    exit_code = container.get("exitCode")
    if exit_code != 0:
        raise DeployError(
            f"the eks-deployer task exited with {exit_code} "
            f"({stopped.get('stoppedReason', 'no reason')})"
        )
    return exit_code


def print_log(logs: Any, group: str, stream: str) -> None:
    """Print the task's log stream with logs:GetLogEvents, the one read the management plane holds
    on the deployer log group."""
    request: dict[str, Any] = {
        "logGroupName": group,
        "logStreamName": stream,
        "startFromHead": True,
    }
    try:
        while True:
            page = logs.get_log_events(**request)
            for event in page["events"]:
                print(event["message"])
            if page["nextForwardToken"] == request.get("nextToken"):
                return
            request["nextToken"] = page["nextForwardToken"]
    except logs.exceptions.ResourceNotFoundException:
        print(f"{LOG} the task wrote no log to {group}")


def _terraform_eks(env: dict[str, str]) -> dict[str, Any] | None:
    return json.loads(terraform_output("eks", env, DeployError) or "null")


def certificate_covers(names: Iterable[str], host: str) -> bool:
    """Return whether a certificate for `names` covers `host`. A wildcard covers one label."""
    host = host.lower().rstrip(".")
    parent = host.partition(".")[2]
    return any(
        name in (host, f"*.{parent}") if parent else name == host
        for name in (name.lower().rstrip(".") for name in names)
    )


def check_gateway_certificate(acm: Any, arn: str, hosts: Mapping[str, str]) -> None:
    """Refuse a gateway certificate that does not cover each tenant's gateway host."""
    certificate = acm.describe_certificate(CertificateArn=arn)["Certificate"]
    names = [certificate["DomainName"], *certificate.get("SubjectAlternativeNames", [])]
    uncovered = sorted(host for host in hosts.values() if not certificate_covers(names, host))
    if uncovered:
        raise DeployError(
            f"the MCP gateway certificate {arn} covers {', '.join(sorted(set(names)))} "
            f"and not {', '.join(uncovered)}"
        )


def gateway_load_balancers(
    elbv2: Any, cluster: str, vpc_id: str, tenants: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """Return the load balancer of each tenant's gateway Ingress, by tenant.

    Every gateway Ingress joins one IngressGroup, so the controller tags the one load balancer
    they share with the group name, and each tenant maps to it.
    """
    balancers = [
        balancer
        for page in elbv2.get_paginator("describe_load_balancers").paginate()
        for balancer in page["LoadBalancers"]
        if balancer.get("VpcId") == vpc_id
    ]
    for start in range(0, len(balancers), 20):
        by_arn = {b["LoadBalancerArn"]: b for b in balancers[start : start + 20]}
        for description in elbv2.describe_tags(ResourceArns=list(by_arn))["TagDescriptions"]:
            tags = {tag["Key"]: tag["Value"] for tag in description.get("Tags", [])}
            if tags.get(CLUSTER_TAG) == cluster and tags.get(INGRESS_STACK_TAG) == (
                GATEWAY_INGRESS_GROUP
            ):
                return {tenant: by_arn[description["ResourceArn"]] for tenant in tenants}
    return {}


def publish_gateway_hosts(
    route53: Any,
    zone_id: str,
    hosts: Mapping[str, str],
    balancers: Mapping[str, Mapping[str, Any]],
) -> None:
    """Point each tenant's gateway host at its load balancer with an alias record."""
    missing = sorted(set(hosts) - set(balancers))
    if missing:
        raise DeployError(f"no load balancer serves the MCP gateway of {', '.join(missing)}")
    route53.change_resource_record_sets(
        HostedZoneId=zone_id,
        ChangeBatch={
            "Comment": "MCP gateway load balancer of each tenant",
            "Changes": [
                {
                    "Action": "UPSERT",
                    "ResourceRecordSet": {
                        "Name": hosts[tenant],
                        "Type": "A",
                        "AliasTarget": {
                            "HostedZoneId": balancers[tenant]["CanonicalHostedZoneId"],
                            "DNSName": balancers[tenant]["DNSName"],
                            "EvaluateTargetHealth": False,
                        },
                    },
                }
                for tenant in sorted(hosts)
            ],
        },
    )
    for tenant in sorted(hosts):
        print(f"{LOG} {hosts[tenant]} names the {tenant} MCP gateway load balancer")


def registry_records(session: Any, eks: Mapping[str, Any]) -> list[TenantRecord]:
    """Return each tenant record of the registry that is not removed."""
    bucket = eks.get("tenant_config_bucket") or ""
    if not bucket:
        return []
    return RegistryStore(session.client("s3"), bucket).live_records()


def gateway_hosts(session: Any, eks: Mapping[str, Any]) -> dict[str, str]:
    """Return the gateway host of each tenant the registry records, with a gateway zone."""
    if not eks.get("mcp_gateway_zone_id"):
        return {}
    return {
        record.name: record.mcp_gateway_host
        for record in registry_records(session, eks)
        if record.mcp_gateway_host
    }


def tenant_gateway_host(session: Any, eks: Mapping[str, Any], tenant: str) -> str:
    """Return the gateway host of a tenant, a removed one included."""
    bucket = eks.get("tenant_config_bucket") or ""
    stored = RegistryStore(session.client("s3"), bucket).read(tenant) if bucket else None
    return stored.record.mcp_gateway_host if stored is not None else ""


def remove_gateway_host(route53: Any, zone_id: str, tenant: str, host: str) -> None:
    """Delete the alias record of the tenant's gateway host, when the zone holds one."""
    listed = route53.list_resource_record_sets(
        HostedZoneId=zone_id, StartRecordName=host, StartRecordType="A", MaxItems="1"
    )["ResourceRecordSets"]
    records = [
        record
        for record in listed
        if record["Type"] == "A" and record["Name"].rstrip(".").lower() == host.lower()
    ]
    if not records:
        print(f"{LOG} the gateway zone holds no record of {host}")
        return
    route53.change_resource_record_sets(
        HostedZoneId=zone_id,
        ChangeBatch={
            "Comment": f"MCP gateway of removed tenant {tenant}",
            "Changes": [{"Action": "DELETE", "ResourceRecordSet": records[0]}],
        },
    )
    print(f"{LOG} {host} no longer names the {tenant} MCP gateway")


def teardown(session: Any, eks: dict[str, Any], tenant: str) -> int:
    zone_id = eks.get("mcp_gateway_zone_id") or ""
    host = tenant_gateway_host(session, eks, tenant) if zone_id else ""
    exit_code = run_deployer(
        session.client("ecs"), session.client("logs"), eks["deployer"], ["teardown-tenant", tenant]
    )
    if host:
        remove_gateway_host(session.client("route53"), zone_id, tenant, host)
    return exit_code


def deploy(session: Any, eks: dict[str, Any] | None, command: list[str]) -> int:
    if not eks or not eks.get("deployer"):
        print(f"{LOG} the composition root has no EKS cluster or eks-deployer image, skipping")
        return 0
    if command[0] == "teardown-tenant":
        if len(command) != 2:
            raise DeployError("teardown-tenant names one tenant")
        return teardown(session, eks, command[1])
    hosts = gateway_hosts(session, eks) if command[0] == "deploy" else {}
    if hosts:
        check_gateway_certificate(session.client("acm"), eks["mcp_gateway_certificate_arn"], hosts)
    if command[0] == "deploy":
        try:
            require_platform_escalation(eks.get("environment_config") or {})
        except RenderError as exc:
            raise DeployError(str(exc)) from None
    exit_code = run_deployer(
        session.client("ecs"), session.client("logs"), eks["deployer"], command
    )
    if hosts:
        balancers = gateway_load_balancers(
            session.client("elbv2"), eks["cluster_name"], eks["vpc_id"], hosts
        )
        publish_gateway_hosts(
            session.client("route53"), eks["mcp_gateway_zone_id"], hosts, balancers
        )
    if command[0] == "deploy":
        from scripts import deployed_images

        task_definition = eks["deployer"]["tasks"][TASK]["task_definition"]
        images = deployed_images.task_definition_images(session.client("ecs"), [task_definition])
        deployed_images.protect(session.client("ecr"), images, LOG)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", default="")
    parser.add_argument(
        "command",
        nargs="*",
        default=["deploy"],
        help=(
            "deploy, check-policies, teardown-tenant TENANT, or restart DEPLOYMENT... "
            "(namespace/name, tenant-workers, tenant-review-workers, mcp-gateway, or a tenant "
            "secret name)"
        ),
    )
    args, flags = parser.parse_known_args(argv)

    from scripts.aws_clients import configure_aws_fips
    from scripts.config import get_settings

    settings = get_settings()
    configure_aws_fips(settings)
    import boto3

    session = boto3.Session(region_name=args.region or settings.aws_region)
    try:
        command = [*(args.command or ["deploy"]), *flags]
        return deploy(session, _terraform_eks(dict(os.environ)), command)
    except DeployError as exc:
        print(f"{LOG} {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
