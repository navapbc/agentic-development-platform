# The tenant-admin management plane onboards every tenant and creates its roles, secrets, and
# workspace. This configuration holds only the platform resources those tenants share.
locals {
  tenants_enabled         = local.eks_enabled
  tenant_role_name_prefix = "${var.name_prefix}-eks"
  tenant_role_arn_pattern = "arn:${data.aws_partition.current.partition}:iam::${data.aws_caller_identity.current.account_id}:role/${local.tenant_role_name_prefix}-tenant-*"

  tenant_worker_policy_arns = merge(
    { for policy in aws_iam_policy.eks_sandbox_image_pull : "sandbox-image-pull" => policy.arn },
    { for policy in aws_iam_policy.eks_temporal_ca : "temporal-ca" => policy.arn },
    local.sandbox_transfer_enabled ? { "sandbox-transfer" = module.sandbox_transfer_store.worker_policy_arn } : {},
    { for policy in aws_iam_policy.tenant_evidence_write : "evidence-write" => policy.arn },
  )
  # The review worker starts the tenant's gate and scanner pods as the activity worker does, so it
  # holds the same shared policies. It makes its model calls through LiteLLM with the run's key and
  # holds no Bedrock grant.
  tenant_review_policy_arns = local.tenant_worker_policy_arns
}

resource "terraform_data" "tenants_guard" {
  count = local.tenants_enabled ? 1 : 0

  lifecycle {
    precondition {
      condition     = var.create_container_services && var.create_secret_store
      error_message = "Tenants need create_container_services for their workspaces and images and create_secret_store for the platform secrets they read."
    }
  }
}

module "tenant_boundary" {
  source = "../../tenant-boundary"

  create_tenant_boundary = local.tenants_enabled
  name_prefix            = var.name_prefix
  database_resource_id   = local.secret_store_database ? module.aurora_postgresql.cluster_resource_id : "*"
  tags                   = var.tags
}

module "tenant_config_store" {
  source = "../../tenant-config-store"

  create_tenant_config_store     = local.tenants_enabled
  name_prefix                    = var.name_prefix
  access_log_bucket              = var.access_log_bucket
  admin_principals               = compact(concat(var.tenant_config_admin_principals, [module.container_services.tenant_admin_role_arn]))
  administrator_registry_writers = var.tenant_config_admin_principals
  exception_reviewers            = var.create_github_image_publisher ? ["arn:${data.aws_partition.current.partition}:iam::${data.aws_caller_identity.current.account_id}:role/${var.name_prefix}-github-image-publisher"] : []
  publish_image_policy           = local.image_governance
  image_policy                   = local.image_governance ? yamlencode(local.image_policy) : ""
  shared_readers = concat(
    try(module.container_services.repository_intelligence_roles.task_role_arns, []),
    local.tenants_enabled ? [module.eks_cluster.pod_identity_role_arns["inbound_webhook"]] : [],
    local.slack_shared_app_enabled ? [module.eks_cluster.pod_identity_role_arns["slack_poster"]] : [],
    local.tenants_enabled ? [module.eks_cluster.pod_identity_role_arns["sandbox_template_writer"]] : [],
  )
  enforce_claims_protocol = var.tenant_config_enforce_claims_protocol
  claims_backfilled       = var.tenant_config_claims_backfilled
  tenant_role_name_prefix = module.eks_cluster.cluster_name
  tags                    = var.tags
}

resource "aws_iam_role_policy_attachment" "tenant_admin_upload_processing" {
  count = local.tenant_admin_enabled ? 1 : 0

  role       = element(split("/", module.container_services.tenant_admin_role_arn), 1)
  policy_arn = module.tenant_config_store.upload_processing_policy_arn
}

locals {
  sandbox_transfer_enabled = local.eks_enabled && local.tenants_enabled
}

module "sandbox_transfer_store" {
  source = "../../sandbox-transfer-store"

  create_bucket     = local.sandbox_transfer_enabled
  name_prefix       = var.name_prefix
  kms_key_arn       = var.kms_key_arn
  tenant_tag_key    = module.tenant_config_store.tenant_principal_tag_keys.reader
  access_log_bucket = var.access_log_bucket
  tags              = var.tags
}

# The platform services that serve every tenant read the tenant registry at runtime, so a tenant
# change reaches them without a deploy. Tenant principals carry the tenant tag, which the bucket
# policy denies every registry read.
locals {
  registry_reader_roles = local.tenants_enabled ? merge(
    {
      for name in concat(["inbound_webhook", "deployment_validate", "sandbox_template_writer"], local.slack_shared_app_enabled ? ["slack_poster"] : []) :
      name => module.eks_cluster.pod_identity_role_arns[name]
    },
    local.eks_deployer_enabled ? { eks_deployer = module.eks_deployer.task_role_arn } : {},
    {
      for name in ["workflow-worker", "schedule-bootstrap", "repo-intelligence", "repo-index-worker"] :
      name => module.container_services.task_role_arns[name] if contains(keys(module.container_services.task_role_arns), name)
    },
  ) : {}
}

resource "aws_iam_role_policy_attachment" "tenant_registry_read" {
  for_each = local.registry_reader_roles

  role       = element(split("/", each.value), 1)
  policy_arn = module.tenant_config_store.registry_read_policy_arn

  depends_on = [module.eks_cluster]
}

# The deployer computes the secrets a deploy omits from the platform and tenant secrets that hold no
# value yet, so it describes them without reading them.
resource "aws_iam_role_policy" "eks_deployer_tenant_secrets" {
  count = local.tenants_enabled && local.eks_deployer_enabled ? 1 : 0

  name = "describe-tenant-secrets"
  role = element(split("/", module.eks_deployer.task_role_arn), 1)
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "DescribeTheTenantSecrets"
        Effect   = "Allow"
        Action   = "secretsmanager:DescribeSecret"
        Resource = "arn:${data.aws_partition.current.partition}:secretsmanager:${var.region}:${data.aws_caller_identity.current.account_id}:secret:${var.name_prefix}/tenants/*"
      },
      {
        Sid      = "DescribeThePlatformSecrets"
        Effect   = "Allow"
        Action   = "secretsmanager:DescribeSecret"
        Resource = compact(values(merge(module.secret_store.secret_arns, { temporal_ca = coalesce(module.temporal_control_plane.client_ca_secret_arn, "") })))
      },
    ]
  })
}
