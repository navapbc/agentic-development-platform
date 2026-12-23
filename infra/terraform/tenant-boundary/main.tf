data "aws_caller_identity" "current" {
  count = local.enabled ? 1 : 0
}

data "aws_partition" "current" {
  count = local.enabled ? 1 : 0
}

data "aws_region" "current" {
  count = local.enabled ? 1 : 0
}

locals {
  enabled    = var.create_tenant_boundary
  account_id = try(data.aws_caller_identity.current[0].account_id, "")
  partition  = try(data.aws_partition.current[0].partition, "aws")
  region     = try(data.aws_region.current[0].region, "")

  tag_keys = {
    tenant = "tenant"
    role   = "tenant-role"
  }
  role_classes = ["worker", "review", "gateway", "verifier", "upload", "image-creation", "ticket-store", "ci"]

  # The config bucket admits a principal to a tenant prefix by these tags, so they are as
  # sensitive as the tenant tag itself.
  protected_tag_keys    = concat(values(local.tag_keys), ["tenant-config-reader"])
  secret_reader_classes = ["worker", "review"]
  # The MCP gateway mounts its own token and the worker's GitHub, Jira, and repository
  # intelligence credentials, which eks_render.GATEWAY_WORKER_SECRETS names, and no other secret.
  gateway_secret_names = ["mcp-gateway-token", "github-token", "jira-api-token", "jira-pat", "repo-intelligence-token"]
  # Each tenant's login role in the platform database is tenant_<tenant>.
  database_user_prefix     = "tenant_"
  database_connect_classes = ["worker", "review", "gateway"]

  boundary_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "AllowWhatTheIdentityPoliciesGrant"
        Effect   = "Allow"
        Action   = "*"
        Resource = "*"
      },
      {
        Sid      = "DenyIam"
        Effect   = "Deny"
        Action   = "iam:*"
        Resource = "*"
      },
      # A session tag overrides the role tag of the same key, so a tenant principal may not pass
      # one of these keys when it assumes another role.
      {
        Sid       = "DenyTenantTagChanges"
        Effect    = "Deny"
        Action    = ["iam:TagRole", "iam:UntagRole", "sts:TagSession"]
        Resource  = "*"
        Condition = { "ForAnyValue:StringEquals" = { "aws:TagKeys" = local.protected_tag_keys } }
      },
    ]
  })

  abac_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadTheOwnTenantSecrets"
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
        Resource = "arn:${local.partition}:secretsmanager:${local.region}:${local.account_id}:secret:${var.name_prefix}/tenants/*"
        Condition = {
          StringEquals = {
            "aws:ResourceTag/${local.tag_keys.tenant}" = "$${aws:PrincipalTag/${local.tag_keys.tenant}}"
            "aws:PrincipalTag/${local.tag_keys.role}"  = local.secret_reader_classes
          }
        }
      },
      {
        Sid      = "ReadTheGatewaySecretsOfTheOwnTenant"
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
        Resource = [for name in local.gateway_secret_names : "arn:${local.partition}:secretsmanager:${local.region}:${local.account_id}:secret:${var.name_prefix}/tenants/*/${name}-??????"]
        Condition = {
          StringEquals = {
            "aws:ResourceTag/${local.tag_keys.tenant}" = "$${aws:PrincipalTag/${local.tag_keys.tenant}}"
            "aws:PrincipalTag/${local.tag_keys.role}"  = "gateway"
          }
        }
      },
      {
        Sid      = "DecryptTheOwnTenantSecrets"
        Effect   = "Allow"
        Action   = "kms:Decrypt"
        Resource = "arn:${local.partition}:kms:${local.region}:${local.account_id}:key/*"
        Condition = {
          StringEquals = {
            "aws:ResourceTag/${local.tag_keys.tenant}" = "$${aws:PrincipalTag/${local.tag_keys.tenant}}"
            "aws:PrincipalTag/${local.tag_keys.role}"  = concat(local.secret_reader_classes, ["gateway"])
            "kms:ViaService"                           = "secretsmanager.${local.region}.amazonaws.com"
          }
        }
      },
      {
        Sid      = "PublishToTheOwnTenantAlertTopic"
        Effect   = "Allow"
        Action   = ["sns:Publish", "sns:ListSubscriptionsByTopic"]
        Resource = "arn:${local.partition}:sns:${local.region}:${local.account_id}:${var.name_prefix}-tenant-*-alerts"
        Condition = {
          StringEquals = {
            "aws:ResourceTag/${local.tag_keys.tenant}" = "$${aws:PrincipalTag/${local.tag_keys.tenant}}"
            "aws:PrincipalTag/${local.tag_keys.role}"  = "worker"
          }
        }
      },
    ]
  })

  database_connect_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "ConnectAsTheOwnTenantDatabaseUser"
      Effect    = "Allow"
      Action    = "rds-db:connect"
      Resource  = "arn:${local.partition}:rds-db:${local.region}:${local.account_id}:dbuser:${var.database_resource_id}/${local.database_user_prefix}$${aws:PrincipalTag/${local.tag_keys.tenant}}"
      Condition = { StringEquals = { "aws:PrincipalTag/${local.tag_keys.role}" = local.database_connect_classes } }
    }]
  })
}

resource "aws_iam_policy" "boundary" {
  count = local.enabled ? 1 : 0

  name        = "${var.name_prefix}-tenant-boundary"
  description = "Permissions boundary of every tenant role. Denies IAM actions and any change to the tenant, tenant-role, and tenant config tags."
  policy      = local.boundary_policy

  tags = var.tags
}

resource "aws_iam_policy" "abac" {
  count = local.enabled ? 1 : 0

  name        = "${var.name_prefix}-tenant-abac"
  description = "Lets a tenant worker or review worker read the secrets and decrypt with the keys tagged with its own tenant."
  policy      = local.abac_policy

  tags = var.tags
}

resource "aws_iam_policy" "database_connect" {
  count = local.enabled ? 1 : 0

  name        = "${var.name_prefix}-tenant-database-connect"
  description = "Lets a tenant worker, review worker, or MCP gateway connect to the platform database through IAM only as its own tenant's login role."
  policy      = local.database_connect_policy

  tags = var.tags
}
