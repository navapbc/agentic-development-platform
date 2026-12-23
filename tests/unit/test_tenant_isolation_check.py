"""The isolation check reports every platform credential or grant that reaches a tenant."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from scripts import tenant_isolation_check as check
from scripts.tenant_isolation_check import Finding

PLATFORM_SECRET_ARN = (
    "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/generated/"
    "litellm-master-key"
)


def _worker(namespace: str = "tenant-adp", **spec: Any) -> dict[str, Any]:
    container = {"name": "activity-worker", "env": spec.pop("env", [])}
    return {
        "kind": "Deployment",
        "metadata": {"name": "activity-worker", "namespace": namespace},
        "spec": {"template": {"spec": {"containers": [container], **spec}}},
    }


def _render(*documents: dict[str, Any]) -> list[str]:
    return [str(finding) for finding in check.render_findings("render", documents, ["adp"])]


@pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl renders it")
def test_a_platform_key_added_to_a_tenant_worker_fails_with_its_namespace_workload_and_key(
    capsys: pytest.CaptureFixture[str],
) -> None:
    documents = check.aws_render()
    assert check.render_findings("aws-render", documents, ["adp"]) == []
    worker = next(
        d
        for d in documents
        if d["kind"] == "Deployment"
        and d["metadata"] == d["metadata"] | {"name": "activity-worker", "namespace": "tenant-adp"}
    )
    container = worker["spec"]["template"]["spec"]["containers"][0]
    container.setdefault("env", []).append({"name": "LITELLM_MASTER_KEY", "value": "sk-platform"})

    status = check.check(check.render_findings("aws-render", documents, ["adp"]))

    assert status == 1
    assert "aws-render tenant-adp Deployment/activity-worker env LITELLM_MASTER_KEY" in (
        capsys.readouterr().out
    )


def test_a_tenant_provider_naming_a_platform_secret_fails_and_its_own_secret_passes() -> None:
    objects = [
        {"objectName": check._secret_arn("database/platform-app"), "objectAlias": "PGPASSWORD"},
        {
            "objectName": check._secret_arn("tenants/adp/github_token"),
            "objectAlias": "GITHUB_TOKEN",
        },
        {"objectName": check._secret_arn("temporal_ca"), "objectAlias": "TEMPORAL_TLS_CA"},
    ]
    provider = {
        "kind": "SecretProviderClass",
        "metadata": {"name": "activity-worker", "namespace": "tenant-adp"},
        "spec": {"parameters": {"objects": json.dumps(objects)}},
    }

    assert _render(provider) == [
        "render tenant-adp SecretProviderClass/activity-worker secret database/platform-app"
    ]


def test_another_tenants_secret_in_a_tenant_provider_fails() -> None:
    objects = [{"objectName": check._secret_arn("tenants/beta/github_token")}]
    provider = {
        "kind": "SecretProviderClass",
        "metadata": {"name": "activity-worker", "namespace": "tenant-adp"},
        "spec": {"parameters": {"objects": json.dumps(objects)}},
    }

    assert _render(provider) == [
        "render tenant-adp SecretProviderClass/activity-worker secret tenants/beta/github_token"
    ]


def test_a_new_env_key_fails_until_it_is_classified(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = _worker(
        env=[{"name": "NEW_SETTING", "value": "1"}, {"name": "TENANT", "value": "adp"}]
    )

    assert _render(worker) == ["render tenant-adp Deployment/activity-worker env NEW_SETTING"]

    monkeypatch.setattr(
        check, "NON_CREDENTIAL_SETTINGS", check.NON_CREDENTIAL_SETTINGS | {"NEW_SETTING"}
    )
    assert _render(worker) == []


def test_platform_settings_reach_a_tenant_through_env_from_and_secret_volumes() -> None:
    settings = {
        "kind": "Secret",
        "metadata": {"name": "agentic-platform-env", "namespace": "tenant-adp"},
        "stringData": {
            "DATABASE_URL": "postgresql://platform:secret@postgres:5432/agent_platform",
            "GITHUB_TOKEN": "ghp-tenant",
            "LOG_LEVEL": "INFO",
        },
    }
    worker = _worker(
        volumes=[{"name": "aws-credentials", "secret": {"secretName": "aws-credentials"}}]
    )
    worker["spec"]["template"]["spec"]["containers"][0]["envFrom"] = [
        {"secretRef": {"name": "agentic-platform-env"}}
    ]

    assert _render(settings, worker) == [
        "render tenant-adp Deployment/activity-worker env DATABASE_URL with a password",
        "render tenant-adp Deployment/activity-worker volume Secret/aws-credentials outside the "
        "render",
    ]


def test_platform_namespaces_are_not_checked() -> None:
    worker = _worker("agentic-dev-platform", env=[{"name": "LITELLM_MASTER_KEY", "value": "sk"}])

    assert _render(worker) == []


def _terraform(root: Path, files: dict[str, str]) -> list[str]:
    for name, text in files.items():
        path = root / "infra" / "terraform" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return [str(finding) for finding in check.terraform_findings(root)]


def _identity_policy(kind: str, name: str, resource: str, action: str) -> str:
    return f"""
resource "{kind}" "{name}" {{
  policy = jsonencode({{
    Version = "2012-10-17"
    Statement = [{{
      Sid      = "ReadSecrets"
      Effect   = "Allow"
      Action   = ["{action}"]
      Resource = {resource}
    }}]
  }})
}}
"""


@pytest.mark.parametrize(
    ("resource", "findings"),
    [
        ("[for secret in aws_secretsmanager_secret.this : secret.arn]", []),
        (
            f"concat([for secret in aws_secretsmanager_secret.this : secret.arn], "
            f'["{PLATFORM_SECRET_ARN}"])',
            [
                "terraform tenant-boundary aws_iam_policy.worker ReadSecrets grants "
                "secretsmanager:GetSecretValue beyond the tenant's own"
            ],
        ),
    ],
)
def test_a_tenant_role_statement_on_a_platform_secret_fails(
    tmp_path: Path, resource: str, findings: list[str]
) -> None:
    tenant = _identity_policy("aws_iam_policy", "worker", resource, "secretsmanager:GetSecretValue")
    tenant += (
        'resource "aws_secretsmanager_secret" "this" {\n'
        '  name = "agentic-platform/tenants/${var.tenant}/github-token"\n}\n'
    )

    assert _terraform(tmp_path, {"tenant-boundary/main.tf": tenant}) == findings


def test_a_shared_policy_attached_to_tenant_roles_fails_on_an_action_no_tenant_holds(
    tmp_path: Path,
) -> None:
    example = _identity_policy(
        "aws_iam_policy", "image_scan_read", '"*"', "inspector2:ListFindings"
    )
    example += """
locals {
  tenant_policies = { scans = aws_iam_policy.image_scan_read[0].arn }
}

resource "aws_iam_role_policy_attachment" "tenant_worker" {
  for_each   = local.tenant_policies
  role       = module.eks_cluster.pod_identity_role_arns["tenant_${var.tenant}"]
  policy_arn = each.value
}
"""

    assert _terraform(tmp_path, {"examples/private-bedrock/main.tf": example}) == [
        "terraform examples/private-bedrock aws_iam_policy.image_scan_read ReadSecrets grants "
        "inspector2:ListFindings"
    ]


def _attached_decrypt(condition: str) -> str:
    return f"""
resource "aws_iam_policy" "temporal_ca" {{
  policy = jsonencode({{
    Version = "2012-10-17"
    Statement = [{{
      Sid       = "DecryptTheTemporalCa"
      Effect    = "Allow"
      Action    = "kms:Decrypt"
      Resource  = module.temporal_control_plane.tls_kms_key_arn
      Condition = {condition}
    }}]
  }})
}}

resource "aws_iam_role_policy_attachment" "tenant_worker" {{
  role       = module.eks_cluster.pod_identity_role_arns["tenant_${{var.tenant}}"]
  policy_arn = aws_iam_policy.temporal_ca[0].arn
}}
"""


@pytest.mark.parametrize(
    ("condition", "findings"),
    [
        (
            '{ StringEquals = { "kms:ViaService" = "secretsmanager.us-east-1.amazonaws.com" }, '
            'ArnEquals = { "kms:EncryptionContext:SecretARN" = '
            "module.temporal_control_plane.client_ca_secret_arn } }",
            [],
        ),
        (
            '{ StringEquals = { "kms:ViaService" = "secretsmanager.us-east-1.amazonaws.com" } }',
            [
                "terraform examples/private-bedrock aws_iam_policy.temporal_ca "
                "DecryptTheTemporalCa grants kms:Decrypt beyond the tenant's own"
            ],
        ),
        (
            '{ ArnEquals = { "kms:EncryptionContext:SecretARN" = ['
            "module.temporal_control_plane.client_ca_secret_arn, "
            "module.temporal_control_plane.server_key_secret_arn] } }",
            [
                "terraform examples/private-bedrock aws_iam_policy.temporal_ca "
                "DecryptTheTemporalCa grants kms:Decrypt beyond the tenant's own"
            ],
        ),
        (
            '{ ArnNotEquals = { "kms:EncryptionContext:SecretARN" = '
            "module.temporal_control_plane.client_ca_secret_arn } }",
            [
                "terraform examples/private-bedrock aws_iam_policy.temporal_ca "
                "DecryptTheTemporalCa grants kms:Decrypt beyond the tenant's own"
            ],
        ),
    ],
    ids=["ca-secret-only", "any-secret-of-the-key", "a-server-key-too", "negated"],
)
def test_a_platform_key_decrypt_passes_only_when_limited_to_a_secret_the_tenant_may_read(
    tmp_path: Path, condition: str, findings: list[str]
) -> None:
    example = _attached_decrypt(condition)

    assert _terraform(tmp_path, {"examples/private-bedrock/main.tf": example}) == findings


def test_a_tenant_role_may_read_the_lock_configuration_of_a_shared_bucket(tmp_path: Path) -> None:
    tenant = _identity_policy(
        "aws_iam_policy",
        "worker",
        "var.evidence_store.bucket_arn",
        "s3:GetBucketObjectLockConfiguration",
    )
    listing = _identity_policy(
        "aws_iam_policy", "review", "var.evidence_store.bucket_arn", "s3:ListBucket"
    )

    assert _terraform(tmp_path, {"tenant-boundary/main.tf": tenant + listing}) == [
        "terraform tenant-boundary aws_iam_policy.review ReadSecrets grants s3:ListBucket "
        "beyond the tenant's own"
    ]


@pytest.mark.parametrize("namespace", ["tenant-adp", "tenant-${var.tenant}"])
def test_terraform_that_binds_a_tenant_namespace_fails_however_its_role_is_tagged(
    tmp_path: Path, namespace: str
) -> None:
    cluster = """
resource "aws_iam_role" "worker" {
  name = "worker"
  tags = { tenant = "adp" }
}

resource "aws_eks_pod_identity_association" "adp" {
  namespace       = "NAMESPACE"
  service_account = "activity-worker"
  role_arn        = aws_iam_role.worker.arn
}
""".replace("NAMESPACE", namespace)

    assert _terraform(tmp_path, {"eks-cluster/iam.tf": cluster}) == [
        "terraform eks-cluster aws_eks_pod_identity_association.adp binds tenant namespace "
        f"{namespace}, which only the management plane binds"
    ]


def test_terraform_whose_module_workloads_bind_a_tenant_namespace_fails(tmp_path: Path) -> None:
    cluster = """
module "pod_identity" {
  source    = "../pod-identity"
  workloads = { worker = { namespace = "tenant-adp", service_account = "activity-worker" } }
}
"""

    assert _terraform(tmp_path, {"eks-cluster/main.tf": cluster}) == [
        "terraform eks-cluster module.pod_identity binds tenant namespace tenant-adp, which only "
        "the management plane binds"
    ]


def test_the_management_plane_binds_each_tenant_role_in_that_tenant_namespaces() -> None:
    assert check.role_spec_findings() == []


@pytest.mark.parametrize(
    ("namespace", "bound"),
    [
        ("tenant-adp", {"beta": "tenant-adp"}),
        ("tenant-{tenant}-beta", {"adp": "tenant-adp-beta", "beta": "tenant-beta-beta"}),
    ],
)
def test_a_role_spec_that_binds_outside_its_tenant_namespaces_fails(
    namespace: str, bound: dict[str, str]
) -> None:
    from services.tenant_admin.aws import RoleSpec

    spec = RoleSpec("worker", "", "worker", "pod-identity-trust", namespace, "activity-worker")

    assert [str(finding) for finding in check.role_spec_findings({"worker_role": spec})] == [
        f"role-spec ROLE_SPECS[worker_role] binds {each}/activity-worker for tenant {tenant}, "
        "outside that tenant's namespaces"
        for tenant, each in bound.items()
    ]


@pytest.mark.parametrize(
    ("principal", "findings"),
    [
        ("var.webhook_role_arn", []),
        (
            "var.tenant_worker_role_arns",
            [
                "terraform secret-store aws_secretsmanager_secret_policy.this AllowReaders "
                "admits tenant roles"
            ],
        ),
    ],
)
def test_a_platform_secret_policy_that_admits_tenant_roles_fails(
    tmp_path: Path, principal: str, findings: list[str]
) -> None:
    store = f"""
resource "aws_secretsmanager_secret_policy" "this" {{
  policy = jsonencode({{
    Statement = [{{
      Sid       = "AllowReaders"
      Effect    = "Allow"
      Principal = {{ AWS = {principal} }}
      Action    = "secretsmanager:GetSecretValue"
      Resource  = "*"
    }}]
  }})
}}
"""

    assert _terraform(tmp_path, {"secret-store/main.tf": store}) == findings


def test_each_platform_secret_the_secret_store_admits_tenant_roles_to_fails(
    tmp_path: Path,
) -> None:
    store = """
locals {
  generated_secrets = {
    litellm_master_key = { prefix = "sk-" }
  }
  external_secrets = {
    github_token = "GitHub token."
  }
  database_roles = {
    platform_app = "Platform application role."
  }
}
"""
    example = """
locals {
  tenant_platform_secrets = ["litellm_master_key", "temporal_ca"]
  tenant_readers = {
    for key in local.tenant_platform_secrets :
    key => [module.eks_cluster.pod_identity_role_arns["tenant_adp"]]
  }
  platform_readers = {
    database_platform_app = [module.eks_cluster.pod_identity_role_arns["litellm"]]
  }
}

module "secret_store" {
  source         = "../../secret-store"
  secret_readers = merge(local.platform_readers, local.tenant_readers)
}
"""

    assert _terraform(
        tmp_path, {"secret-store/main.tf": store, "examples/private-bedrock/main.tf": example}
    ) == [
        "terraform examples/private-bedrock module.secret_store admits tenant roles to "
        "litellm_master_key"
    ]


def test_a_permission_set_inline_policy_granting_a_platform_secret_fails(tmp_path: Path) -> None:
    example = f"""
resource "aws_ssoadmin_permission_set_inline_policy" "upload" {{
  inline_policy = jsonencode({{
    Statement = [{{
      Sid      = "ReadSecrets"
      Effect   = "Allow"
      Action   = "secretsmanager:GetSecretValue"
      Resource = "{PLATFORM_SECRET_ARN}"
    }}]
  }})
}}
"""

    assert _terraform(tmp_path, {"examples/private-bedrock/sso.tf": example}) == [
        "terraform examples/private-bedrock aws_ssoadmin_permission_set_inline_policy.upload "
        "ReadSecrets grants secretsmanager:GetSecretValue beyond the tenant's own"
    ]


def test_a_policy_document_statement_on_a_tenant_role_is_checked(tmp_path: Path) -> None:
    tenant = """
data "aws_iam_policy_document" "worker" {
  statement {
    sid       = "InvokeModels"
    actions   = ["bedrock:InvokeModel"]
    resources = ["*"]
  }
}

resource "aws_iam_policy" "worker" {
  policy = data.aws_iam_policy_document.worker[0].json
}
"""

    assert _terraform(tmp_path, {"tenant-boundary/main.tf": tenant}) == [
        "terraform tenant-boundary aws_iam_policy.worker InvokeModels grants bedrock:InvokeModel"
    ]


def _migration(root: Path, text: str) -> list[str]:
    versions = root / "database" / "migrations" / "versions"
    versions.mkdir(parents=True)
    (versions / "0099_grants.py").write_text(text)
    return [str(finding) for finding in check.migration_findings(root)]


def test_a_migration_granting_update_on_limit_grants_to_a_tenant_role_fails(
    tmp_path: Path,
) -> None:
    migration = """
from alembic import op

SCHEMA = "agent_platform"
TENANT_RUNTIME = "tenant_runtime"
PLATFORM_SERVICE = "platform_service"
PLATFORM_OWNED = ("limit_grants", "tenant_disables")


def _tables(tables):
    return ", ".join(f"{SCHEMA}.{table}" for table in tables)


def upgrade() -> None:
    op.execute(f"GRANT UPDATE ON {_tables(PLATFORM_OWNED)} TO {PLATFORM_SERVICE}")
    op.execute(f"GRANT UPDATE ON {SCHEMA}.limit_grants TO {TENANT_RUNTIME}")
"""

    assert _migration(tmp_path, migration) == [
        "migration 0099_grants grants UPDATE on agent_platform.limit_grants to tenant_runtime"
    ]


def _management_policy(root: Path, name: str, statements: list[dict[str, Any]]) -> list[str]:
    policies = root / check.MANAGEMENT_PLANE_POLICIES
    policies.mkdir(parents=True, exist_ok=True)
    document = {"Version": "2012-10-17", "Statement": statements}
    (policies / f"{name}.json").write_text(json.dumps(document))
    return [str(finding) for finding in check.management_plane_findings(root)]


def test_a_management_plane_role_template_beyond_the_tenant_own_resources_fails(
    tmp_path: Path,
) -> None:
    statements = [
        {
            "Sid": "ReadTheTenantBundle",
            "Effect": "Allow",
            "Action": "s3:GetObject",
            "Resource": "${config_bucket_arn}/tenants/${tenant}/*",
        },
        {
            "Sid": "ReadThePlatformKey",
            "Effect": "Allow",
            "Action": "secretsmanager:GetSecretValue",
            "Resource": "arn:${partition}:secretsmanager:${region}:${account_id}:secret:"
            "${name_prefix}/generated/litellm-master-key",
        },
        {"Sid": "CreateRoles", "Effect": "Allow", "Action": "iam:CreateRole", "Resource": "*"},
    ]

    found = _management_policy(tmp_path, "worker", statements)

    template = f"{check.MANAGEMENT_PLANE_POLICIES.as_posix()}/worker.json"
    assert found == [
        f"management-plane {template} CreateRoles grants iam:CreateRole",
        f"management-plane {template} ReadThePlatformKey grants secretsmanager:GetSecretValue "
        "beyond the tenant's own",
    ]


def test_the_management_plane_role_templates_reach_only_the_tenant_own_resources() -> None:
    assert check.management_plane_findings() == []


def test_any_finding_fails_the_check(capsys: pytest.CaptureFixture[str]) -> None:
    finding = Finding(
        "terraform", "tenant aws_iam_policy.worker", "ReadSecrets grants s3:PutObject"
    )

    assert check.check([finding]) == 1
    assert f"  {finding}" in capsys.readouterr().out


def test_no_finding_passes_the_check(capsys: pytest.CaptureFixture[str]) -> None:
    assert check.check([]) == 0
    assert "No credential or grant" in capsys.readouterr().out
