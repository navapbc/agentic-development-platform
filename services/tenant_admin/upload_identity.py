"""Who may upload a tenant's configuration and secrets, and the role the management plane creates
for them.

Onboarding records the tenant's upload identity in its registry record as upload_identity. Its one
mode, trusted_principals, creates the IAM role <cluster>-tenant-<tenant>-upload, tagged with the
tenant and tenant-role=upload and carrying the tenant permissions boundary, under the management
plane's boundary-conditioned iam:CreateRole permission. upload_trust_policy alone decides which
principals the role admits.

The role carries the upload policy under policies/identity, which writes only under
tenants/<tenant>/uploads/ with the tenant's key, pushes the tenant's images, signs with the
tenant's Signer profile, and reads nothing.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict
from typing import Any

from botocore.exceptions import ClientError
from scripts.tenant_registry import error_code
from temporalio.exceptions import ApplicationError

from services.tenant_admin import model
from services.tenant_admin.aws import IDENTITY_POLICIES, AwsFacts, render_policy

TRUSTED_PRINCIPALS = "trusted_principals"
MODES = (TRUSTED_PRINCIPALS,)
UPLOAD_IDENTITY = "upload_identity"
UPLOAD_ACCESS = model.UPLOAD_ACCESS
UPLOAD_ROLE_CLASS = "upload"
UPLOAD_ROLE_SUFFIX = "-upload"
UPLOAD_POLICY = IDENTITY_POLICIES / "upload.json"
# IAM's default limit on the size of a role trust policy.
TRUST_POLICY_LIMIT = 2048
UPLOAD_SESSION_SECONDS = 3600
_ROLE_POLICY = "tenant"
_NAME = r"[\w+=,.@-]+"
_PRINCIPAL = re.compile(
    rf"^arn:aws[a-z-]*:iam::(\d{{12}}):(?:(root)|(role|user)/((?:{_NAME}/)*)({_NAME}))$"
)
_SOURCE_IDENTITY = re.compile(r"^[\w+=,.@-]{2,64}$")
_IDENTITY_CENTER_PATH = "aws-reserved/sso.amazonaws.com/"


class UploadIdentityError(ValueError):
    """The upload identity admits someone other than named people of the tenant."""


def _compact(document: Mapping[str, Any]) -> str:
    return json.dumps(document, separators=(",", ":"))


def upload_trust_policy(
    identity: model.UploadIdentity, *, name_prefix: str, account_id: str
) -> dict[str, Any]:
    """Return the trust policy of the tenant's upload role, or refuse the identity.

    The trust names each principal by its ARN. It admits IAM users and roles of the platform's
    account and roles of another account, and requires a principal of another account to set one
    of the identity's source identities, which names the person. Source identities given for the
    platform's account bind its principals too. It refuses any other mode, a wildcard, an account
    root, a user of another account, an Identity Center role, a principal in the platform's own
    namespace, and a trust over IAM's size limit.
    """
    if identity.mode not in MODES:
        raise UploadIdentityError(
            f"the upload identity mode {identity.mode!r} is not {' or '.join(MODES)}"
        )
    sources = list(identity.source_identities)
    for source in sources:
        if "*" in source or "?" in source:
            raise UploadIdentityError(f"the source identity {source} names a wildcard")
        if not _SOURCE_IDENTITY.match(source):
            raise UploadIdentityError(f"{source!r} is not a source identity")
    if not identity.principal_arns:
        raise UploadIdentityError("the upload identity names no principal")
    same_account: list[str] = []
    other_accounts: list[str] = []
    for arn in identity.principal_arns:
        if "*" in arn or "?" in arn:
            raise UploadIdentityError(f"the principal {arn} names a wildcard")
        matched = _PRINCIPAL.match(arn)
        if matched is None:
            raise UploadIdentityError(f"{arn} is not the ARN of an IAM role or user")
        account, root, kind, path, name = matched.groups()
        if root:
            raise UploadIdentityError(
                f"the account root {arn} admits every principal of its account. Name the roles "
                "or users that upload"
            )
        if path.startswith(_IDENTITY_CENTER_PATH):
            raise UploadIdentityError(
                f"{arn} is an IAM Identity Center role, which an account principal and a "
                "permission set grant from the organization admit, and the platform relies on "
                "neither. Name a role or user the tenant controls"
            )
        if name.startswith(name_prefix):
            raise UploadIdentityError(
                f"{arn} is a principal of the platform, which a tenant never uses"
            )
        if account == account_id:
            same_account.append(arn)
        elif kind == "user":
            raise UploadIdentityError(
                f"{arn} is a user of another account. Name a role of that account"
            )
        else:
            other_accounts.append(arn)
    if other_accounts and not sources:
        raise UploadIdentityError(
            f"{', '.join(other_accounts)} belong to another account, so the upload identity "
            "needs the source identities that name the people who upload"
        )
    statements: list[dict[str, Any]] = []
    for sid, principals in (
        ("PrincipalsOfThePlatformAccount", same_account),
        ("PrincipalsOfOtherAccounts", other_accounts),
    ):
        if not principals:
            continue
        statement: dict[str, Any] = {
            "Sid": sid,
            "Effect": "Allow",
            "Principal": {"AWS": principals},
            "Action": ["sts:AssumeRole", "sts:SetSourceIdentity"] if sources else "sts:AssumeRole",
        }
        if sources:
            statement["Condition"] = {"StringEquals": {"sts:SourceIdentity": sources}}
        statements.append(statement)
    document = {"Version": "2012-10-17", "Statement": statements}
    size = len(_compact(document))
    if size > TRUST_POLICY_LIMIT:
        raise UploadIdentityError(
            f"the upload role's trust policy would be {size} characters, over the "
            f"{TRUST_POLICY_LIMIT} IAM allows. Name fewer principals or source identities"
        )
    return document


def upload_identity_record(identity: model.UploadIdentity) -> dict[str, Any]:
    """The registry record's form of the upload identity."""
    return {
        key: list(value) if isinstance(value, tuple) else value
        for key, value in asdict(identity).items()
    }


def recorded_upload_identity(recorded: Mapping[str, Any]) -> model.UploadIdentity:
    raw = recorded.get(UPLOAD_IDENTITY)
    if not isinstance(raw, Mapping):
        raise UploadIdentityError("onboarding recorded no upload identity for the tenant")
    return model.UploadIdentity(
        mode=str(raw.get("mode", "")),
        principal_arns=tuple(raw.get("principal_arns") or ()),
        source_identities=tuple(raw.get("source_identities") or ()),
    )


def upload_policy(facts: AwsFacts, tenant: str, recorded: Mapping[str, Any]) -> str:
    return render_policy(
        UPLOAD_POLICY,
        facts.values(
            tenant,
            tenant_kms_key_arn=str(recorded[model.KMS_KEY]["arn"]),
            tenant_signing_profile_arn=str(recorded[model.SIGNING_PROFILE]),
        ),
    )


class UploadAccess:
    """The onboarding resource that creates the tenant's upload role from its recorded identity."""

    def __init__(self, facts: AwsFacts, clients: Callable[[str], Any]) -> None:
        self.facts = facts
        self._clients = clients

    def _ensure(self, tenant: str, trust: Mapping[str, Any], policy: str) -> dict[str, str]:
        iam = self._clients("iam")
        name = self.facts.role_name(tenant, UPLOAD_ROLE_SUFFIX)
        try:
            role = iam.get_role(RoleName=name)["Role"]
        except ClientError as exc:
            if error_code(exc) != "NoSuchEntity":
                raise
            role = iam.create_role(
                RoleName=name,
                Description=f"Uploads the configuration and secrets of the {tenant} tenant.",
                AssumeRolePolicyDocument=_compact(trust),
                PermissionsBoundary=self.facts.boundary_policy_arn,
                MaxSessionDuration=UPLOAD_SESSION_SECONDS,
                Tags=[
                    {"Key": "tenant", "Value": tenant},
                    {"Key": "tenant-role", "Value": UPLOAD_ROLE_CLASS},
                ],
            )["Role"]
        iam.put_role_policy(RoleName=name, PolicyName=_ROLE_POLICY, PolicyDocument=policy)
        return {"mode": TRUSTED_PRINCIPALS, "role_arn": role["Arn"], "role_name": name}

    def _release(self, identifiers: Mapping[str, Any]) -> None:
        iam = self._clients("iam")
        name = identifiers["role_name"]
        try:
            for page in iam.get_paginator("list_role_policies").paginate(RoleName=name):
                for policy in page.get("PolicyNames", []):
                    iam.delete_role_policy(RoleName=name, PolicyName=policy)
            iam.delete_role(RoleName=name)
        except ClientError as exc:
            if error_code(exc) != "NoSuchEntity":
                raise

    async def ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        try:
            trust = upload_trust_policy(
                recorded_upload_identity(recorded),
                name_prefix=self.facts.name_prefix,
                account_id=self.facts.account_id,
            )
        except UploadIdentityError as exc:
            raise ApplicationError(
                f"tenant {tenant}: {exc}", type=model.REFUSED, non_retryable=True
            ) from exc
        policy = upload_policy(self.facts, tenant, recorded)
        return await asyncio.to_thread(self._ensure, tenant, trust, policy)

    async def release(self, tenant: str, identifiers: Any) -> None:
        await asyncio.to_thread(self._release, identifiers)
