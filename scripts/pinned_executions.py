"""Report the running executions pinned to one build of the worker deployment.

Exits 0 when none are pinned and PINNED_EXIT_CODE when some are, printing their ids, so a deploy
that runs this as a one-shot task can tell whether the build's workers may stop.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable

from services import temporal_client
from services.orchestration.task_queues import PLATFORM_NAMESPACE, tenant_namespace
from services.orchestration.worker_versioning import pinned_execution_queues
from temporalio.service import RPCError, RPCStatusCode

from scripts.config import Settings, get_settings, to_host_hostport

PINNED_EXIT_CODE = 3
SETTLE_POLL_SECONDS = 5.0
SETTLE_LIMIT_SECONDS = 60.0


async def settled(
    query: Callable[[], Awaitable[list[str]]],
    *,
    poll_seconds: float = SETTLE_POLL_SECONDS,
    limit_seconds: float = SETTLE_LIMIT_SECONDS,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> list[str]:
    """Return the pinned executions that two consecutive checks agree on.

    Scheduled runs such as intake start every minute pinned to the current build and finish in a
    second or two, so a single check can catch one that needs no drained worker. Past the limit,
    the executions the last check shares with the one before it are returned. When the two share
    none, the last check's executions are returned, because each of them may be a run that
    started during the last poll and will outlive the drain.
    """
    previous = await query()
    waited = 0.0
    while previous and waited < limit_seconds:
        await sleep(poll_seconds)
        waited += poll_seconds
        latest = await query()
        if set(latest) == set(previous):
            return latest
        previous = [workflow_id for workflow_id in latest if workflow_id in previous] or latest
    return previous


def _tenants(settings: Settings) -> list[str]:
    """The tenants the registry has not removed, whose namespaces can hold pinned runs."""
    from services.integration.registry_tenants import RegistryTenants
    from services.repository_intelligence.tenants import served_tenants

    return [tenant.name for tenant in RegistryTenants(settings, served_tenants(settings)).merged()]


async def _pinned(build_id: str) -> list[str]:
    """Return each settled pinned execution as ``<workflow id> <task queue>``.

    Runs live in the platform namespace and in each tenant's namespace, and a run's task queue
    names its tenant, so the entries keep the format the deployer reads.
    """
    settings = get_settings()
    host = to_host_hostport(settings.temporal_host)
    namespaces = [PLATFORM_NAMESPACE, *(tenant_namespace(t) for t in _tenants(settings))]
    print(f"[pinned-executions] checking the namespaces {', '.join(namespaces)}")
    clients = {
        namespace: await temporal_client.connect(host, settings, namespace=namespace)
        for namespace in namespaces
    }

    async def entries() -> list[str]:
        found: list[str] = []
        for namespace, client in list(clients.items()):
            try:
                queues = await pinned_execution_queues(
                    client, settings.worker_deployment_name, build_id
                )
            except RPCError as exc:
                if exc.status != RPCStatusCode.NOT_FOUND or namespace == PLATFORM_NAMESPACE:
                    raise
                print(
                    f"[pinned-executions] skipping the namespace {namespace}, "
                    "which does not exist yet"
                )
                del clients[namespace]
                continue
            found.extend(f"{workflow_id} {queue}" for workflow_id, queue in queues.items())
        return found

    return await settled(entries)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build_id")
    args = parser.parse_args(argv)
    pinned = asyncio.run(_pinned(args.build_id))
    if not pinned:
        print(f"[pinned-executions] no running execution is pinned to {args.build_id}")
        return 0
    print(f"[pinned-executions] {len(pinned)} running execution(s) pinned to {args.build_id}:")
    for workflow_id in pinned:
        print(f"  {workflow_id}")
    return PINNED_EXIT_CODE


if __name__ == "__main__":
    temporal_client.exit_without_finalization(main())
