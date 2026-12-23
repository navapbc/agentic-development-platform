locals {
  # One policy covers every tenant, so the inbound webhook role holds one managed policy whatever
  # the tenant count. The secret patterns match only the secrets the management plane names
  # <name_prefix>/tenants/<tenant>/<key>, and the tenant keys decrypt them by alias. Every tenant
  # has these four webhook secrets, so the patterns do not depend on the tenant list.
  tenant_webhook_secret_keys = ["escalation_action_key", "github_webhook_secret", "jira_webhook_secret", "slack_signing_secret"]
  tenant_webhook_secret_patterns = [
    for key in local.tenant_webhook_secret_keys :
    "arn:${data.aws_partition.current.partition}:secretsmanager:${var.region}:${data.aws_caller_identity.current.account_id}:secret:${var.name_prefix}/tenants/*/${replace(key, "_", "-")}-??????"
  ]
  tenant_key_resource      = "arn:${data.aws_partition.current.partition}:kms:${var.region}:${data.aws_caller_identity.current.account_id}:key/*"
  tenant_key_alias_pattern = "alias/${var.name_prefix}-tenant-*"
  tenant_webhook_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadTheTenantWebhookSecrets"
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
        Resource = local.tenant_webhook_secret_patterns
      },
      {
        Sid      = "DecryptTheTenantWebhookSecretsByAlias"
        Effect   = "Allow"
        Action   = "kms:Decrypt"
        Resource = local.tenant_key_resource
        Condition = {
          StringEquals             = { "kms:ViaService" = "secretsmanager.${var.region}.amazonaws.com" }
          StringLike               = { "kms:EncryptionContext:SecretARN" = local.tenant_webhook_secret_patterns }
          "ForAnyValue:StringLike" = { "kms:ResourceAliases" = local.tenant_key_alias_pattern }
        }
      },
      {
        Sid       = "ListTheTenantBundles"
        Effect    = "Allow"
        Action    = ["s3:ListBucket", "s3:ListBucketVersions"]
        Resource  = module.tenant_config_store.bucket_arn
        Condition = { StringLike = { "s3:prefix" = ["tenants/*/*", "claims/*/*/"] } }
      },
      {
        Sid      = "ReadTheTenantBundles"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource = "${module.tenant_config_store.bucket_arn}/tenants/*"
      },
      {
        Sid      = "ReadTheClaimsProtocol"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${module.tenant_config_store.bucket_arn}/${module.tenant_config_store.claims_protocol_key}"
      },
      {
        Sid       = "DecryptTheTenantBundles"
        Effect    = "Allow"
        Action    = "kms:Decrypt"
        Resource  = module.tenant_config_store.kms_key_arn
        Condition = { StringEquals = { "kms:ViaService" = "s3.${var.region}.amazonaws.com" } }
      },
    ]
  })
}

resource "aws_iam_policy" "tenant_webhook" {
  count = local.tenants_enabled ? 1 : 0

  name_prefix = "${var.name_prefix}-tenant-webhooks-"
  description = "Lets the platform's inbound webhook read every tenant's webhook signing secrets and config bundle."
  policy      = local.tenant_webhook_policy

  tags = var.tags

  lifecycle {
    precondition {
      condition     = length(local.tenant_webhook_policy) <= 6144
      error_message = "The inbound webhook policy exceeds the 6144 character limit of a managed policy."
    }
  }
}

resource "aws_iam_role_policy_attachment" "tenant_webhook" {
  count = local.tenants_enabled ? 1 : 0

  role       = element(split("/", module.eks_cluster.pod_identity_role_arns["inbound_webhook"]), 1)
  policy_arn = aws_iam_policy.tenant_webhook[0].arn

  depends_on = [module.eks_cluster]
}
