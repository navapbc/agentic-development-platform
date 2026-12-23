"""The claims and slack groups of `inv tenant-verify-aws`, which tenant_verify_aws.verify runs.

Their pod probes, poster-tls, action-key-fingerprint, and action-key-fingerprints, stay in
tenant_verify_aws.py, because a probe runs that file's source inside the pod.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from scripts.tenant_verify_aws import (
    ABSENT,
    ALLOWED,
    DENIED,
    FAIL,
    PASS,
    PLATFORM_NAMESPACE,
    PRESENT,
    WORKER,
    Aws,
    Check,
    CommandError,
    Deployment,
    Kube,
    Principal,
    Request,
    compare,
    failed,
    simulated,
    skipped,
)

LEAF_DAYS = 30
SAMPLE_CHANNEL = "C0TENANTVERIFY"
SAMPLE_UPLOAD = "tenant-verify"
MATCHES = "matches"
TRUST_ACTIONS = frozenset({"sts:AssumeRole", "sts:SetSourceIdentity"})
SOURCE_IDENTITY_KEY = "sts:SourceIdentity"
IDENTITY_CENTER_PATH = "aws-reserved/sso.amazonaws.com/"
UPLOAD_PRINCIPAL = re.compile(
    r"^arn:aws[a-z-]*:iam::\d{12}:(?:role|user)/((?:[\w+=,.@-]+/)*)[\w+=,.@-]+$"
)


@dataclass(frozen=True)
class _BucketPolicy:
    """The config bucket's policy, and the request context every simulated S3 call carries."""

    bucket_arn: str
    policy: str
    owner: str

    def request(self, action: str, resource: str, **context: tuple[str, str]) -> Request:
        tls = {"aws:SecureTransport": ("true", "boolean")}
        return Request(action, resource, self.policy, self.owner, {**tls, **context})


def sample_claim_prefix() -> str:
    from services.integration.tenant_claims import SLACK_CHANNEL, Claim

    return Claim(SLACK_CHANNEL, SAMPLE_CHANNEL).prefix


def claims_checks(deployment: Deployment, aws: Aws) -> list[Check]:
    """Check each tenant's upload role, then the reads of the claims protocol object."""
    from services.integration.tenant_claims import CLAIMS_PROTOCOL_KEY

    if not deployment.config_bucket:
        return [skipped("claims", "config bucket", "claims", "the outputs name no bucket")]
    try:
        policy = aws.bucket_policy(deployment.config_bucket)
    except CommandError as exc:
        return [failed("claims", "config bucket", "bucket policy", PRESENT, str(exc))]
    bucket = _BucketPolicy(
        f"arn:{deployment.partition}:s3:::{deployment.config_bucket}",
        policy,
        deployment.account_root,
    )
    checks: list[Check] = []
    for tenant in deployment.tenants.values():
        checks += upload_role_checks(deployment, aws, tenant.name, bucket)
    readers = [
        Principal(workload, deployment.pod_roles[workload])
        for workload in ("inbound_webhook", "slack_poster")
        if workload in deployment.pod_roles
    ]
    read = bucket.request("s3:GetObject", f"{bucket.bucket_arn}/{CLAIMS_PROTOCOL_KEY}")
    checks += simulated(
        aws, CLAIMS_PROTOCOL_KEY, read, [(r, ALLOWED) for r in readers], group="claims"
    )
    try:
        exists = aws.object_exists(deployment.config_bucket, CLAIMS_PROTOCOL_KEY)
    except CommandError as exc:
        checks.append(failed("claims", CLAIMS_PROTOCOL_KEY, "object", PRESENT, str(exc)))
    else:
        checks.append(
            compare("claims", CLAIMS_PROTOCOL_KEY, "object", PRESENT, PRESENT if exists else ABSENT)
        )
    return checks


def _listed(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [str(entry) for entry in value] if isinstance(value, list) else []


def trust_report(trust: Mapping[str, Any]) -> dict[str, list[str]]:
    """Return the principals, the refused admissions, and the source identities of a trust.

    A refused admission is any principal other than a named IAM user or role, or any action
    other than sts:AssumeRole and sts:SetSourceIdentity.
    """
    principals: set[str] = set()
    refused: set[str] = set()
    sources: set[str] = set()
    statements = trust.get("Statement") or []
    for statement in statements if isinstance(statements, list) else [statements]:
        if statement.get("Effect") != "Allow":
            continue
        refused.update(set(_listed(statement.get("Action"))) - TRUST_ACTIONS)
        named = statement.get("Principal")
        if not isinstance(named, Mapping):
            refused.add(f"Principal {named}")
            continue
        for kind, values in named.items():
            if kind != "AWS":
                refused.update(f"{kind} {value}" for value in _listed(values))
                continue
            for arn in _listed(values):
                matched = UPLOAD_PRINCIPAL.match(arn)
                if matched is None or matched.group(1).startswith(IDENTITY_CENTER_PATH):
                    refused.add(arn)
                else:
                    principals.add(arn)
        condition = (statement.get("Condition") or {}).get("StringEquals") or {}
        sources.update(_listed(condition.get(SOURCE_IDENTITY_KEY)))
    return {
        "principals": sorted(principals),
        "refused": sorted(refused),
        "sources": sorted(sources),
    }


def upload_role_checks(
    deployment: Deployment, aws: Aws, tenant: str, bucket: _BucketPolicy
) -> list[Check]:
    """Check the tenant's upload role trust, tags, and the bucket writes and reads it holds."""
    from services.tenant_admin.upload_identity import UPLOAD_ROLE_CLASS
    from services.tenant_admin.uploads import UPLOAD_TAG, upload_key

    subject = f"{tenant}/upload role"
    upload = deployment.uploads.get(tenant)
    if upload is None:
        return [compare("claims", subject, "upload role", PRESENT, ABSENT)]
    try:
        report = trust_report(aws.role_trust(upload.arn))
        tags = aws.role_tags(upload.arn)
    except CommandError as exc:
        return [failed("claims", subject, "trust policy", "named principals", str(exc))]
    checks = [
        compare(
            "claims",
            subject,
            "trusted principals",
            ",".join(sorted(upload.principal_arns)) or "none",
            ",".join(report["principals"]) or "none",
        ),
        compare(
            "claims", subject, "other admissions", "none", ",".join(report["refused"]) or "none"
        ),
        compare(
            "claims",
            subject,
            "source identities",
            ",".join(sorted(upload.source_identities)) or "none",
            ",".join(report["sources"]) or "none",
        ),
        compare("claims", subject, "tenant tag", tenant, tags.get("tenant", "")),
        compare(
            "claims", subject, "tenant-role tag", UPLOAD_ROLE_CLASS, tags.get("tenant-role", "")
        ),
    ]
    role = Principal(f"{tenant} upload role", upload.arn)
    tag_key, _, tag_value = UPLOAD_TAG.partition("=")
    keys = {record.name: record.kms_key_arn for record in deployment.tenants.values()}

    def put(key: str, owner: str) -> Request:
        return bucket.request(
            "s3:PutObject",
            f"{bucket.bucket_arn}/{key}",
            **{
                f"s3:RequestObjectTag/{tag_key}": (tag_value, "string"),
                "s3:x-amz-server-side-encryption": ("aws:kms", "string"),
                "s3:x-amz-server-side-encryption-aws-kms-key-id": (keys[owner], "string"),
            },
        )

    own_upload = upload_key(tenant, SAMPLE_UPLOAD)
    bundle = f"tenants/{tenant}/escalation.yaml"
    requests = [
        (f"{subject} upload", put(own_upload, tenant), ALLOWED),
        (f"{subject} bundle write", put(bundle, tenant), DENIED),
        (
            f"{subject} upload read",
            bucket.request("s3:GetObject", f"{bucket.bucket_arn}/{own_upload}"),
            DENIED,
        ),
        (
            f"{subject} bundle read",
            bucket.request("s3:GetObject", f"{bucket.bucket_arn}/{bundle}"),
            DENIED,
        ),
        (
            f"{subject} claim marker",
            bucket.request("s3:PutObject", f"{bucket.bucket_arn}/{sample_claim_prefix()}{tenant}"),
            DENIED,
        ),
        *(
            (
                f"{subject} {other.name} upload",
                put(upload_key(other.name, SAMPLE_UPLOAD), other.name),
                DENIED,
            )
            for other in deployment.others(tenant)
        ),
    ]
    for name, request, expected in requests:
        checks += simulated(aws, name, request, [(role, expected)], group="claims")
    return checks


def slack_checks(deployment: Deployment, kube: Kube) -> list[Check]:
    """Check the posting service is ready and each tenant worker verifies its certificate."""
    from scripts.webhook_eks_render import SLACK_POSTER

    try:
        platform = {d["metadata"]["name"]: d for d in kube.deployments(PLATFORM_NAMESPACE)}
    except CommandError as exc:
        return [failed("slack", PLATFORM_NAMESPACE, "deployments", "a list", str(exc))]
    poster = platform.get(SLACK_POSTER)
    if poster is None:
        return [skipped("slack", SLACK_POSTER, "posting service", "no shared Slack app deployed")]
    ready = int((poster.get("status") or {}).get("readyReplicas") or 0)
    checks = [compare("slack", SLACK_POSTER, "ready replicas", "1", str(min(ready, 1)))]
    for tenant in deployment.tenants.values():
        subject = f"{tenant.namespace}/{WORKER}"
        try:
            report = kube.probe(tenant.namespace, WORKER, WORKER, ["poster-tls"], entrypoint=True)
        except CommandError as exc:
            checks.append(
                failed("slack", subject, "posting service TLS", "a probe result", str(exc))
            )
            continue
        if report.get("error"):
            checks.append(failed("slack", subject, "verified /ready", "200", str(report["error"])))
            continue
        checks.append(compare("slack", subject, "verified /ready", "200", str(report.get("ready"))))
        days = int(report.get("days_left") or 0)
        status = PASS if days >= LEAF_DAYS else FAIL
        checks.append(
            Check("slack", subject, "certificate days left", f">= {LEAF_DAYS}", str(days), status)
        )
    return checks + fingerprint_checks(deployment, kube)


def fingerprint_checks(deployment: Deployment, kube: Kube) -> list[Check]:
    """Check that the posting service holds each tenant's action key fingerprint, so it refuses
    the tenants that share a key as the webhook does."""
    from scripts.webhook_eks_render import SLACK_POSTER

    try:
        held = kube.probe(
            PLATFORM_NAMESPACE,
            SLACK_POSTER,
            SLACK_POSTER,
            ["action-key-fingerprints"],
            entrypoint=True,
        )
    except CommandError as exc:
        return [
            failed("slack", SLACK_POSTER, "action key fingerprints", "a probe result", str(exc))
        ]
    checks = []
    for tenant in deployment.tenants.values():
        subject = f"{tenant.namespace}/{WORKER}"
        try:
            report = kube.probe(
                tenant.namespace, WORKER, WORKER, ["action-key-fingerprint"], entrypoint=True
            )
        except CommandError as exc:
            checks.append(
                failed("slack", subject, "action key fingerprint", "a probe result", str(exc))
            )
            continue
        if report.get("error"):
            checks.append(
                failed("slack", subject, "action key fingerprint", MATCHES, str(report["error"]))
            )
            continue
        expected = held.get(tenant.name)
        if expected is None:
            observed = "absent from the posting service"
        elif expected == report.get("fingerprint"):
            observed = MATCHES
        else:
            observed = "differs, so raise the tenant's escalation_action_key_version"
        checks.append(compare("slack", subject, "action key fingerprint", MATCHES, observed))
    return checks
