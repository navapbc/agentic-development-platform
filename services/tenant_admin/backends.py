"""The resources of a tenant that exist the same way in AWS and in the local stack.

- The database role is the tenant's login role, which the management plane creates, blocks with
  NOLOGIN, and drops through its own tenant_admin login in AWS, authenticated by IAM, or the
  Postgres superuser in the local stack. A tenant role in AWS authenticates through IAM, and a
  local one with the PGPASSWORD of its settings file.
- The Temporal namespace is tenant-<tenant>. A disabled tenant's namespace data carries
  agentic.disabled=true, which the server's authorizer refuses every tenant call on.
- The model team is the tenant's LiteLLM team, which the management plane reaches only through the
  tenant broker.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Any

from database.roles import ROLE_EXISTS, quote_identifier, tenant_login_statements
from scripts.tenant_render import tenant_database_role
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncEngine

from services.integration.litellm_admin import TeamLimits
from services.orchestration.task_queues import tenant_namespace
from services.tenant_admin.broker import ManagementBroker

DISABLED_NAMESPACE_KEY = "agentic.disabled"


class DatabaseRole:
    def __init__(
        self, engine: Callable[[], AsyncEngine], password: Callable[[str], str | None]
    ) -> None:
        self._engine = engine
        self._password = password

    async def ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        role = tenant_database_role(tenant)
        async with self._engine().begin() as conn:
            exists = (await conn.execute(text(ROLE_EXISTS), {"role": role})).first() is not None
            for statement in tenant_login_statements(
                tenant, exists=exists, password=self._password(tenant)
            ):
                await conn.exec_driver_sql(statement)
        return {"role": role}

    async def set_blocked(self, tenant: str, blocked: bool, identifiers: Any) -> None:
        role = quote_identifier(tenant_database_role(tenant))
        async with self._engine().begin() as conn:
            await conn.exec_driver_sql(
                f"ALTER ROLE {role} WITH {'NOLOGIN' if blocked else 'LOGIN'}"
            )

    async def release(self, tenant: str, identifiers: Any) -> None:
        from database.models.schema import tenant_db_roles

        role = tenant_database_role(tenant)
        async with self._engine().begin() as conn:
            await conn.execute(delete(tenant_db_roles).where(tenant_db_roles.c.role_name == role))
            await conn.exec_driver_sql(f"DROP ROLE IF EXISTS {quote_identifier(role)}")


class TemporalNamespace:
    def __init__(self, client: Any, retention: timedelta) -> None:
        self._client = client
        self._retention = retention

    async def ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        from google.protobuf.duration_pb2 import Duration
        from temporalio.api.workflowservice.v1 import RegisterNamespaceRequest
        from temporalio.service import RPCError, RPCStatusCode

        name = tenant_namespace(tenant)
        try:
            await self._client.workflow_service.register_namespace(
                RegisterNamespaceRequest(
                    namespace=name,
                    description=f"Runs of tenant {tenant}.",
                    workflow_execution_retention_period=Duration(
                        seconds=int(self._retention.total_seconds())
                    ),
                )
            )
        except RPCError as exc:
            if exc.status != RPCStatusCode.ALREADY_EXISTS:
                raise
        return {"namespace": name}

    async def set_blocked(self, tenant: str, blocked: bool, identifiers: Any) -> None:
        from temporalio.api.namespace.v1 import UpdateNamespaceInfo
        from temporalio.api.workflowservice.v1 import UpdateNamespaceRequest

        await self._client.workflow_service.update_namespace(
            UpdateNamespaceRequest(
                namespace=tenant_namespace(tenant),
                update_info=UpdateNamespaceInfo(
                    data={DISABLED_NAMESPACE_KEY: "true" if blocked else "false"}
                ),
            )
        )

    async def release(self, tenant: str, identifiers: Any) -> None:
        from temporalio.api.operatorservice.v1 import DeleteNamespaceRequest
        from temporalio.service import RPCError, RPCStatusCode

        try:
            await self._client.operator_service.delete_namespace(
                DeleteNamespaceRequest(namespace=tenant_namespace(tenant))
            )
        except RPCError as exc:
            if exc.status != RPCStatusCode.NOT_FOUND:
                raise


class ModelTeam:
    def __init__(self, broker: ManagementBroker, limits: TeamLimits) -> None:
        self._broker = broker
        self._limits = limits

    async def ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        await self._broker.apply_team_limits(tenant, self._limits)
        return {"team_id": tenant}

    async def set_blocked(self, tenant: str, blocked: bool, identifiers: Any) -> None:
        if blocked:
            await self._broker.block_team(tenant)
        else:
            await self._broker.unblock_team(tenant)

    async def release(self, tenant: str, identifiers: Any) -> None:
        await self._broker.delete_team(tenant)
