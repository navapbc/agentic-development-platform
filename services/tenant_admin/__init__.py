"""The platform management plane, which onboards, updates, disables, enables, removes, and purges
tenants.

It runs on ECS as the tenant-admin service, a Temporal worker on the platform namespace's
tenant-admin queue, and in the local stack as a Compose service. Each lifecycle operation is a
workflow whose activities act on one resource each under platform identities, record what they
created in the tenant's registry record, and are safe to run again. A removal or purge waits for
TENANT_DESTRUCTION_APPROVERS distinct administrators, whose approvals arrive as the platform-only
approve_tenant_destruction signal.
"""

from services.tenant_broker import MANAGEMENT_WORKLOAD

TASK_QUEUE = "tenant-admin"
WORKLOAD = MANAGEMENT_WORKLOAD
APPROVAL_SIGNAL = "approve_tenant_destruction"
