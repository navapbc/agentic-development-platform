"""Entrypoint of the tenant-admin management plane, `python -m services.tenant_admin.worker`.

It runs the tenant lifecycle workflows, the limit grant decision workflows, the tenant upload
workflows, the CI binding decision workflows, and their activities on the platform namespace's
tenant-admin queue, and alerts the administrators of each limit increase a tenant requests. It
posts to Slack through the posting service's management listener at SLACK_POSTING_URL, and reads
the administrator registry beside the tenant registry. With TENANT_ADMIN_AWS, which Terraform
writes on ECS, it creates each tenant's AWS resources, keeps the registry in the tenant config
bucket, and starts an upload workflow for each upload the TENANT_UPLOAD_QUEUE_URL queue names,
binding the repositories an activated bundle opts in to the tenant's CI roles. Without it, in the
local stack, the registry lives under TENANT_ADMIN_REGISTRY_ROOT, the AWS-only resources are local
stand-ins, and no upload reaches it.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import timedelta
from pathlib import Path
from typing import Any

from scripts.config import configured_log_level, get_settings
from scripts.tenant_registry import Platform, RegistryStore

from services.tenant_admin import TASK_QUEUE, model

log = logging.getLogger("tenant-admin")

LOCAL_REGISTRY_BUCKET = "local"
LOCAL_NAMESPACE_RETENTION = timedelta(hours=24)
LOCAL_ACCOUNT_ID = "000000000000"
LOCAL_PLATFORM = Platform(
    name_prefix="agentic-platform",
    cluster_name="local",
    mcp_gateway_domain="",
    secret_store_keys=frozenset(),
    github_oidc_provider_arn="",
)


async def main() -> None:
    from database.engine import shared_platform_engine
    from scripts.aws_clients import configure_aws_fips
    from temporalio.worker import Worker

    from services import temporal_client
    from services.identity.local_issuer import ISSUER_KEY_SETTING
    from services.integration.litellm_admin import tenant_team_limits
    from services.orchestration.task_queues import PLATFORM_NAMESPACE
    from services.orchestration.temporal_activities.persistence import record_audit_event
    from services.tenant_admin.activities import TenantAdminActivities
    from services.tenant_admin.administrators import AdministratorActivities, AdministratorRegistry
    from services.tenant_admin.backends import DatabaseRole, ModelTeam, TemporalNamespace
    from services.tenant_admin.broker import management_broker
    from services.tenant_admin.limit_grants import (
        LimitGrantActivities,
        LimitGrantDecisions,
        LimitRequestAlerts,
        PlatformLimitGrants,
        apply_granted_team_limits,
    )
    from services.tenant_admin.runtime import (
        EksDeployer,
        PlatformOperations,
        admin_email,
        grant_resumption,
        pinned_run_limit,
    )
    from services.tenant_admin.slack import ManagementSlack
    from services.tenant_admin.uploads import UPLOAD_WORKFLOWS, UploadActivities, UploadConsumer
    from services.tenant_admin.workflows import WORKFLOWS

    logging.basicConfig(level=configured_log_level())
    settings = get_settings()
    configure_aws_fips(settings)
    local_key = os.environ.get(ISSUER_KEY_SETTING, "").strip()
    client = await temporal_client.connect(
        settings.temporal_host, settings, namespace=PLATFORM_NAMESPACE
    )
    broker = management_broker(settings, local_key)
    limits = tenant_team_limits(settings)
    slack = ManagementSlack.from_settings(settings, local_key)
    backends: dict[str, Any]
    uploads: UploadActivities | None = None
    consumer: UploadConsumer | None = None
    ci_activities: list[Any] = []
    if settings.tenant_admin_aws:
        from services.integration.tenant_claims import ClaimStore
        from services.tenant_admin.aws import AwsBackends, AwsFacts, boto3_clients
        from services.tenant_admin.ci_bindings import CiBindingActivities, CiBindings
        from services.tenant_admin.upload_identity import UploadAccess

        facts = AwsFacts.from_settings(settings.tenant_admin_aws)
        clients = boto3_clients(facts.region)
        registry = RegistryStore.from_settings(settings)
        platform = facts.platform()
        account_id = facts.account_id
        backends = AwsBackends(facts, clients).backends()
        backends[model.UPLOAD_ACCESS] = UploadAccess(facts, clients)
        ci = CiBindings(
            facts=facts,
            clients=clients,
            registry=registry,
            claims=ClaimStore(clients("s3"), settings.tenant_config_bucket),
            slack=slack,
            action_key=settings.slack_platform_action_key,
        )
        backends[model.CI_BINDINGS] = ci
        ci_activities = CiBindingActivities(ci).all()
        deployer: EksDeployer | None = EksDeployer(facts.deployer, clients)
        uploads = UploadActivities(
            registry=registry,
            settings=settings,
            bucket=settings.tenant_config_bucket,
            s3=clients("s3"),
            secrets=clients("secretsmanager"),
            poster=slack or UnpostedUploadResults(),
            ci=ci,
        )
        if settings.tenant_upload_queue_url:
            consumer = UploadConsumer(
                sqs=clients("sqs"),
                queue_url=settings.tenant_upload_queue_url,
                temporal=client,
                bucket=settings.tenant_config_bucket,
            )
        retention = facts.namespace_retention

        def password(tenant: str) -> str | None:
            return None
    else:
        from scripts.env_file import CHECKOUT_ROOT, TENANTS_DIRECTORY

        from services.tenant_admin.local import DirectoryObjects, local_password, local_stand_ins

        if not settings.tenant_admin_registry_root:
            raise SystemExit(
                "the local management plane keeps the registry under TENANT_ADMIN_REGISTRY_ROOT"
            )
        registry = RegistryStore(
            DirectoryObjects(Path(settings.tenant_admin_registry_root)), LOCAL_REGISTRY_BUCKET
        )
        platform = LOCAL_PLATFORM
        account_id = LOCAL_ACCOUNT_ID
        backends = local_stand_ins()
        deployer = None
        retention = LOCAL_NAMESPACE_RETENTION
        password = local_password((CHECKOUT_ROOT / TENANTS_DIRECTORY).parent)

    grants = PlatformLimitGrants()

    async def team_limits(tenant: str) -> None:
        await apply_granted_team_limits(broker, limits, grants, tenant)

    backends |= {
        model.DATABASE_ROLE: DatabaseRole(shared_platform_engine, password),
        model.TEMPORAL_NAMESPACE: TemporalNamespace(client, retention),
        model.MODEL_TEAM: ModelTeam(broker, limits),
    }
    activities = TenantAdminActivities(
        registry=registry,
        platform=platform,
        account_id=account_id,
        backends=backends,
        operations=PlatformOperations(
            settings=settings,
            temporal=client,
            engine=shared_platform_engine,
            broker=broker,
            limits=limits,
            deployer=deployer,
            team_limits=team_limits,
            slack=slack,
        ),
        approvers=settings.tenant_destruction_approvers,
    )
    pinned_limit = pinned_run_limit(client)
    decisions = LimitGrantDecisions(
        settings=settings,
        store=grants,
        audit=record_audit_event,
        posts=slack,
        resume=grant_resumption(client),
        team_limits=team_limits,
        pinned_limit=pinned_limit,
    )
    administrators = AdministratorActivities(
        AdministratorRegistry(registry.client, registry.bucket)
    )
    worker = Worker(
        client,
        task_queue=TASK_QUEUE,
        workflows=[*WORKFLOWS, *UPLOAD_WORKFLOWS],
        activities=[
            *activities.all(),
            *LimitGrantActivities(decisions, team_limits).all(),
            *administrators.all(),
            *(uploads.all() if uploads is not None else []),
            *ci_activities,
        ],
    )
    alerts = LimitRequestAlerts(
        settings=settings,
        store=grants,
        slack=slack,
        email=admin_email(settings),
        pinned_limit=pinned_limit,
    )
    alert_task = asyncio.create_task(keep_alerting(alerts))
    upload_task = asyncio.create_task(consumer.run()) if consumer is not None else None
    heartbeat_task = None
    if settings.health_heartbeat_file:
        from services.healthcheck import heartbeat

        heartbeat_task = asyncio.create_task(
            heartbeat(
                Path(settings.health_heartbeat_file),
                interval=settings.health_heartbeat_interval_seconds,
                alive=lambda: worker.is_running,
            )
        )
    log.info(
        "tenant-admin polls %s in %s, removal and purge need %d administrators",
        TASK_QUEUE,
        PLATFORM_NAMESPACE,
        settings.tenant_destruction_approvers,
    )
    try:
        await worker.run()
    finally:
        alert_task.cancel()
        if upload_task is not None:
            upload_task.cancel()
        if heartbeat_task is not None:
            heartbeat_task.cancel()


class UnpostedUploadResults:
    """Log each upload result, which names keys and never values, when no SLACK_POSTING_URL names
    the posting service."""

    async def post(self, tenant: str, text: str) -> None:
        log.warning("tenant-admin posts no upload result without SLACK_POSTING_URL: %s", text)


async def keep_alerting(alerts: Any) -> None:
    from services.tenant_admin.limit_grants import SWEEP_SECONDS

    while True:
        try:
            await alerts.sweep()
        except Exception as exc:  # noqa: BLE001
            log.error("the limit request alert sweep failed with %s", type(exc).__name__)
        await asyncio.sleep(SWEEP_SECONDS)


if __name__ == "__main__":
    asyncio.run(main())
