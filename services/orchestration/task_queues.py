"""The Temporal namespaces and task queues each tenant's runs use.

Every run of a tenant runs in the tenant's own namespace, tenant-<tenant>, on the queue
agent-platform-<tenant>, the base queue TEMPORAL_TASK_QUEUE with the tenant appended. Platform
governance runs in the platform namespace on the base queue. The shared workflow worker runs one
worker in the platform namespace and one in the namespace of every tenant that TENANTS lists or
the tenant registry holds as active or disabled, so a parked run of a disabled tenant still takes
its signals. Each tenant's activity worker polls its own queue only, so a run's activities, which
default to its workflow's queue, reach only its tenant's worker. A run's review-stage activities
run on agent-platform-review-<tenant>, the base REVIEW_TASK_QUEUE with the tenant appended, which
only that tenant's review worker polls.

The Temporal server admits a tenant's identity only to its own namespace, and refuses it the
signal and update names PLATFORM_ONLY_MESSAGES holds, which docker/temporal-server/authorizer.go
lists too.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from services.orchestration.suspension import RESUME_LIMIT_PARK_UPDATE, TENANT_LIFECYCLE_SIGNAL
from services.tenant_admin import APPROVAL_SIGNAL

TENANT_NAME = re.compile(r"^(?!default$)[a-z][a-z0-9]{1,15}$")
PLATFORM_NAMESPACE = "platform"
TENANT_NAMESPACE_PREFIX = "tenant-"
REVIEW_VERIFICATION_UPDATE = "apply_review_verification"
PLATFORM_ONLY_MESSAGES = frozenset(
    {TENANT_LIFECYCLE_SIGNAL, RESUME_LIMIT_PARK_UPDATE, REVIEW_VERIFICATION_UPDATE, APPROVAL_SIGNAL}
)


def tenant_namespace(tenant: str) -> str:
    return f"{TENANT_NAMESPACE_PREFIX}{tenant}"


def process_namespace(settings: Any) -> str:
    """Return the namespace of this process's tenant, or the platform namespace without one."""
    return tenant_namespace(settings.tenant) if settings.tenant else PLATFORM_NAMESPACE


def tenant_names(settings: Any) -> list[str]:
    return [name.strip() for name in settings.tenants.split(",") if name.strip()]


def tenant_task_queue(settings: Any, tenant: str) -> str:
    return f"{settings.temporal_task_queue}-{tenant}"


def run_task_queue(settings: Any) -> str:
    """Return the queue this process's tenant runs on, or the base queue without a tenant."""
    if not settings.tenant:
        return settings.temporal_task_queue
    return tenant_task_queue(settings, settings.tenant)


def review_task_queue(settings: Any, tenant: str) -> str:
    return f"{settings.review_task_queue}-{tenant}"


def run_review_task_queue(settings: Any) -> str:
    """Return the review queue of this process's tenant, or the base review queue without one."""
    if not settings.tenant:
        return settings.review_task_queue
    return review_task_queue(settings, settings.tenant)


def workflow_namespaces(settings: Any, tenants: Iterable[str] | None = None) -> dict[str, str]:
    """Map the platform namespace and each tenant's namespace to its workflow queue.

    The tenants are by default each one TENANTS lists.
    """
    listed = tenant_names(settings) if tenants is None else tenants
    namespaces = {PLATFORM_NAMESPACE: settings.temporal_task_queue}
    for tenant in listed:
        namespaces[tenant_namespace(tenant)] = tenant_task_queue(settings, tenant)
    return namespaces


class WorkflowNamespaces:
    """The workflow worker's namespaces, which follow the tenants the registry lists."""

    def __init__(self, settings: Any) -> None:
        from services.integration.registry_tenants import RegistryTenants

        self._settings = settings
        self._tenants = RegistryTenants(settings, tenant_names(settings))

    def current(self) -> dict[str, str]:
        """Map the platform namespace and each active or disabled tenant's to its queue."""
        from services.integration.registry_tenants import LISTED

        return workflow_namespaces(self._settings, self._tenants.tenants(LISTED))


def tenant_schedule_id(base: str, settings: Any) -> str:
    """Return a schedule's id for this process's tenant, which owns the schedule."""
    return f"{base}-{settings.tenant}" if settings.tenant else base
