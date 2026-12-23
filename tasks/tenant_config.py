"""Validate, publish, upload, and administer tenant config bundles."""

from __future__ import annotations

import shlex

from invoke import task

from tasks._host import HOST_PYTHON, _aws_env, _optional_flags, _tenant


def _tenant_config_flags(tenant: str, bundle_dir: str, extra: dict[str, str]) -> str:
    flags = f" --tenant {shlex.quote(tenant)}" if tenant else ""
    flags += f" --dir {shlex.quote(bundle_dir)}" if bundle_dir else ""
    return flags + _optional_flags(extra)


@task(
    help={
        "tenant": "Tenant name. It may be omitted only when one local tenant exists.",
        "bundle_dir": "Bundle directory (default config/local/tenants/<tenant>).",
        "bucket": "Tenant config bucket the claims probe lists (default TENANT_CONFIG_BUCKET).",
        "platform_dir": "Platform config directory whose replaceable files the bundle may omit.",
    }
)
def tenant_config_validate(c, tenant="", bundle_dir="", bucket="", platform_dir=""):
    """Validate a tenant config bundle against the platform config."""
    from scripts.config import get_settings

    flags = _tenant_config_flags(
        tenant or _tenant(), bundle_dir, {"bucket": bucket, "platform-dir": platform_dir}
    )
    c.run(
        f"{HOST_PYTHON} -m scripts.tenant_config validate{flags}",
        pty=True,
        env=_aws_env(get_settings()),
    )


@task(help={"platform_dir": "Platform config directory to write platform.env and tenants/ into."})
def tenant_config_env(c, platform_dir):
    """Write the deployment's settings into a platform directory for tenant config validation."""
    from scripts.config import get_settings

    c.run(
        f"{HOST_PYTHON} -m scripts.tenant_config_env --platform-dir {shlex.quote(platform_dir)}",
        pty=True,
        env=_aws_env(get_settings()),
    )


@task(
    help={
        "tenant": "Tenant name. It may be omitted only when one local tenant exists.",
        "bundle_dir": "Bundle directory (default config/local/tenants/<tenant>).",
        "bucket": "Tenant config bucket (default TENANT_CONFIG_BUCKET).",
        "platform_dir": "Platform config directory whose replaceable files the bundle may omit.",
        "kms_key_arn": (
            "The tenant's key ARN, which encrypts every bundle file and which the config bucket "
            "in AWS requires."
        ),
    }
)
def tenant_config_publish(c, tenant="", bundle_dir="", bucket="", platform_dir="", kms_key_arn=""):
    """Validate a tenant config bundle and publish it to the tenant config bucket."""
    from scripts.config import get_settings

    flags = _tenant_config_flags(
        tenant or _tenant(),
        bundle_dir,
        {"bucket": bucket, "platform-dir": platform_dir, "kms-key-arn": kms_key_arn},
    )
    c.run(
        f"{HOST_PYTHON} -m scripts.tenant_config publish{flags}",
        pty=True,
        env=_aws_env(get_settings()),
    )


@task(
    help={
        "tenant": "Tenant name. It may be omitted only when one local tenant exists.",
        "bundle_dir": "Bundle directory (default config/local/tenants/<tenant>).",
        "secrets": "Secrets file to upload with the bundle, such as a tenant .env file.",
        "bucket": "Tenant config bucket (default TENANT_CONFIG_BUCKET).",
        "kms_key_arn": "The tenant's key ARN (default TENANT_UPLOAD_KMS_KEY_ARN of the tenant).",
        "role_arn": "Tenant upload role to assume (default TENANT_UPLOAD_ROLE_ARN of the tenant).",
        "source_identity": "Source identity of the upload (default the caller's own name).",
    }
)
def tenant_config_upload(
    c,
    tenant="",
    bundle_dir="",
    secrets="",
    bucket="",
    kms_key_arn="",
    role_arn="",
    source_identity="",
):
    """Upload a tenant config bundle and secrets file under the tenant's upload role."""
    from scripts.config import get_settings

    flags = _tenant_config_flags(
        tenant or _tenant(),
        bundle_dir,
        {
            "secrets": secrets,
            "bucket": bucket,
            "kms-key-arn": kms_key_arn,
            "role-arn": role_arn,
            "source-identity": source_identity,
        },
    )
    c.run(
        f"{HOST_PYTHON} -m scripts.tenant_config upload{flags}",
        pty=True,
        env={"AWS_REGION": get_settings().aws_region},
    )


@task(
    help={
        "command": "backfill, report, release, or sweep.",
        "tenant": "Tenant whose claim release removes, for release.",
        "kind": (
            "Claim kind, slack-channel, slack-own-channel, slack-app, jira-project, or "
            "registry-username."
        ),
        "value": "Claim value, a Slack ID, or a Jira site, project key, and intake label.",
        "bucket": "Tenant config bucket (default TENANT_CONFIG_BUCKET).",
        "platform_dir": "Platform config directory whose replaceable files the bundles may omit.",
    }
)
def tenant_config_claims(c, command, tenant="", kind="", value="", bucket="", platform_dir=""):
    """Backfill, report, release, or sweep the claims of published tenant bundles, as an admin."""
    from scripts.config import get_settings

    if command not in ("backfill", "report", "release", "sweep"):
        raise SystemExit("command must be backfill, report, release, or sweep")
    flags = _tenant_config_flags(
        tenant,
        "",
        {"kind": kind, "value": value, "bucket": bucket, "platform-dir": platform_dir},
    )
    c.run(
        f"{HOST_PYTHON} -m scripts.tenant_config claims-{command}{flags}",
        pty=True,
        env=_aws_env(get_settings()),
    )
