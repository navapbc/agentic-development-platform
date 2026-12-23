"""The platform administrator registry, which maps each administrator to the identities they act as.

The registry is the object platform/administrators.json in the tenant config bucket, a prefix only
platform principals write. In the local stack it is that key under TENANT_ADMIN_REGISTRY_ROOT. It
reads:

    {"administrators": [
        {"id": "alice", "slack_user_ids": ["U0ALICE"],
         "principal_arns": ["arn:aws:sts::111111111111:assumed-role/AWSReservedSSO_Admin_0/alice"],
         "local_users": ["alice"]}
    ]}

Only the management plane and its operator one-shot read it. An approval or an operator command
names the principal that acted, and the registry answers the administrator ID of that principal,
so approvals count by person whichever channel they came through. A principal the registry does
not name is no administrator.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from temporalio import activity

from services.tenant_admin import model

REGISTRY_KEY = "platform/administrators.json"
RESOLVE_APPROVAL = "resolve_approval"
SLACK_PREFIX = "slack:"
LOCAL_PREFIX = "local:"
ADMINISTRATOR_ID = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")


class RegistryUnreadable(Exception):
    """The administrator registry is missing or does not parse."""


@dataclass(frozen=True)
class Administrator:
    id: str
    slack_user_ids: tuple[str, ...] = ()
    principal_arns: tuple[str, ...] = ()
    local_users: tuple[str, ...] = ()


def slack_principal(organization: str, user: str) -> str:
    return f"{SLACK_PREFIX}{organization}/{user}"


def local_principal(user: str) -> str:
    return f"{LOCAL_PREFIX}{user}"


def _strings(entry: Mapping[str, Any], field: str, identifier: str) -> tuple[str, ...]:
    value = entry.get(field) or []
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise RegistryUnreadable(f"administrator {identifier} {field} is not a list of strings")
    return tuple(value)


def parse_administrators(raw: Any) -> tuple[Administrator, ...]:
    entries = raw.get("administrators") if isinstance(raw, Mapping) else None
    if not isinstance(entries, list):
        raise RegistryUnreadable(f"{REGISTRY_KEY} has no administrators list")
    administrators: list[Administrator] = []
    claimed: dict[str, str] = {}
    for entry in entries:
        identifier = entry.get("id") if isinstance(entry, Mapping) else None
        if not isinstance(identifier, str) or not ADMINISTRATOR_ID.match(identifier):
            raise RegistryUnreadable(f"{REGISTRY_KEY} holds an administrator without a valid id")
        administrator = Administrator(
            id=identifier,
            slack_user_ids=_strings(entry, "slack_user_ids", identifier),
            principal_arns=_strings(entry, "principal_arns", identifier),
            local_users=_strings(entry, "local_users", identifier),
        )
        for principal in (
            *administrator.slack_user_ids,
            *administrator.principal_arns,
            *(local_principal(user) for user in administrator.local_users),
        ):
            owner = claimed.setdefault(principal, identifier)
            if owner != identifier:
                raise RegistryUnreadable(
                    f"{principal} belongs to administrators {owner} and {identifier}"
                )
        if identifier in {admin.id for admin in administrators}:
            raise RegistryUnreadable(f"{REGISTRY_KEY} names administrator {identifier} twice")
        administrators.append(administrator)
    return tuple(administrators)


class AdministratorRegistry:
    """Read the registry from the object store on every lookup, so an edit applies at once."""

    def __init__(self, objects: Any, bucket: str) -> None:
        self._objects = objects
        self._bucket = bucket

    def administrators(self) -> tuple[Administrator, ...]:
        from botocore.exceptions import ClientError

        try:
            body = self._objects.get_object(Bucket=self._bucket, Key=REGISTRY_KEY)["Body"].read()
        except ClientError as exc:
            raise RegistryUnreadable(f"{REGISTRY_KEY} could not be read: {exc}") from exc
        try:
            raw = json.loads(body)
        except ValueError as exc:
            raise RegistryUnreadable(f"{REGISTRY_KEY} is not JSON") from exc
        return parse_administrators(raw)

    def by_principal(self, principal: str) -> Administrator | None:
        return administrator_of(self.administrators(), principal)


def administrator_of(
    administrators: Sequence[Administrator], principal: str
) -> Administrator | None:
    """Return the administrator a principal acts as. A Slack principal matches on its user ID,
    an AWS principal on the exact ARN, and a local principal on the local user name."""
    for administrator in administrators:
        if principal.startswith(SLACK_PREFIX):
            user = principal.rpartition("/")[2]
            if user and user in administrator.slack_user_ids:
                return administrator
        elif principal.startswith(LOCAL_PREFIX):
            if principal.removeprefix(LOCAL_PREFIX) in administrator.local_users:
                return administrator
        elif principal in administrator.principal_arns:
            return administrator
    return None


class AdministratorActivities:
    def __init__(self, registry: AdministratorRegistry) -> None:
        self._registry = registry

    def all(self) -> list[Callable[..., Any]]:
        return [self.resolve_approval]

    @activity.defn(name=RESOLVE_APPROVAL)
    async def resolve_approval(self, approval: model.Approval) -> model.Approval:
        """Answer the approval with the administrator ID of its principal, empty for a principal
        the registry does not name."""
        administrator = await asyncio.to_thread(self._registry.by_principal, approval.principal)
        if administrator is None:
            activity.logger.warning(
                "an approval from a principal the administrator registry does not name counts "
                "for nobody"
            )
            return model.Approval(administrator="", principal=approval.principal)
        return model.Approval(
            administrator=administrator.id, principal=approval.principal, channel=approval.channel
        )
