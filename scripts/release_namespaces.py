"""The Temporal namespaces a release check reads, the platform namespace and each tenant's.

The tenants are those the registry has not removed, so a disabled tenant's parked runs count. A
tenant namespace the server does not hold yet holds no runs, so a check skips it.
"""

from __future__ import annotations

from services.orchestration.task_queues import PLATFORM_NAMESPACE, workflow_namespaces
from temporalio.service import RPCError, RPCStatusCode

from scripts.config import Settings


def registry_tenants(settings: Settings) -> list[str]:
    from services.integration.registry_tenants import RegistryTenants
    from services.repository_intelligence.tenants import served_tenants

    return [tenant.name for tenant in RegistryTenants(settings, served_tenants(settings)).merged()]


def release_namespaces(settings: Settings) -> list[str]:
    return list(workflow_namespaces(settings, registry_tenants(settings)))


def missing_tenant_namespace(exc: BaseException, namespace: str) -> bool:
    return (
        isinstance(exc, RPCError)
        and exc.status == RPCStatusCode.NOT_FOUND
        and namespace != PLATFORM_NAMESPACE
    )
