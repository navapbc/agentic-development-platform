# The tenant-admin management plane and the internal load balancers it reaches the tenant broker and
# the Slack posting service's management listener through, the broker's shared with the workflow
# worker. Both services run on EKS, and their TargetGroupBindings register their pods in the target
# groups, so only the named task groups reach them from outside the cluster. The operator one-shot
# runs the same image under the management plane's roles with its entry point fixed to the operator
# command, so an operator who runs it names only the command's arguments.

locals {
  tenant_admin_enabled       = local.services_enabled && var.tenant_admin != null
  tenant_admin_database_user = "tenant_admin"
  tenant_broker_port         = 8170
  tenant_broker_host         = "tenant-broker.${var.internal_domain}"
  tenant_broker_url          = "https://${local.tenant_broker_host}:${local.tenant_broker_port}"
  tenant_broker_audience     = "tenant-broker"
  tenant_broker_clients      = local.tenant_admin_enabled ? toset(["tenant-admin", "workflow-worker"]) : toset([])
  slack_poster_port          = 8161
  slack_poster_host          = "slack-poster.${var.internal_domain}"
  slack_poster_url           = "https://${local.slack_poster_host}:${local.slack_poster_port}"
  administrator_registry_key = "platform/administrators.json"

  # The workflow worker reads a run's budget from the broker with a web identity token.
  workflow_broker_statements = [
    {
      Sid       = "RequestTenantBrokerTokens"
      Effect    = "Allow"
      Action    = "sts:GetWebIdentityToken"
      Resource  = "*"
      Condition = { "ForAllValues:StringEquals" = { "sts:IdentityTokenAudience" = [local.tenant_broker_audience] } }
    },
  ]

  tenant_cluster_name     = try(var.tenant_admin.cluster_name, "")
  tenant_role_arn_pattern = "arn:${local.partition}:iam::${local.account_id}:role/${local.tenant_cluster_name}-tenant-*"
  tenant_secret_pattern   = "arn:${local.partition}:secretsmanager:${local.region}:${local.account_id}:secret:${var.name_prefix}/tenants/*"
  tenant_github_tokens    = "arn:${local.partition}:secretsmanager:${local.region}:${local.account_id}:secret:${var.name_prefix}/tenants/*/github-token-??????"
  tenant_alert_topics     = "arn:${local.partition}:sns:${local.region}:${local.account_id}:${var.name_prefix}-tenant-*-alerts"
  tenant_ci_role_pattern  = "arn:${local.partition}:iam::${local.account_id}:role/${local.tenant_cluster_name}-tenant-*-ci*"
  tenant_ticket_bucket    = try(var.tenant_admin.ticket_bucket_arn, "")
  tenant_signing_profiles = "arn:${local.partition}:signer:${local.region}:${local.account_id}:/signing-profiles/${replace(var.name_prefix, "/[^0-9A-Za-z_]/", "_")}_tenant_*"
  shared_role_policy_arns = distinct(flatten(values(try(var.tenant_admin.role_policy_arns, {}))))
  tenant_boundary         = try(var.tenant_admin.boundary_policy_arn, "")
  tenant_cluster_arn      = try(var.tenant_admin.cluster_arn, "")
  tenant_database         = try(var.tenant_admin.database_resource_id, "")
  web_identity_audiences  = try(var.tenant_admin.web_identity_audiences, [])
  deployer_cluster        = try(var.tenant_admin.deployer.cluster, "")
  deployer_roles          = try([var.tenant_admin.deployer.execution_role_arn, var.tenant_admin.deployer.task_role_arn], [])
  deployer_log_group      = try(var.tenant_admin.deployer.log_group, "")
  deployer_family         = try(var.tenant_admin.deployer.family, "")
  deployer_cluster_name   = try(element(split("/", var.tenant_admin.deployer.cluster), 1), "")

  module_tenant_secret_readers = var.tenant_admin == null ? {} : {
    github_token            = [aws_iam_role.workload_task["tenant-admin"].arn]
    repo_intelligence_token = compact([try(aws_iam_role.workload_task["repo-intelligence"].arn, "")])
  }
  tenant_secret_readers = var.tenant_admin == null ? {} : {
    for key in distinct(concat(keys(local.module_tenant_secret_readers), keys(var.tenant_admin.secret_readers))) :
    key => sort(distinct(concat(lookup(local.module_tenant_secret_readers, key, []), lookup(var.tenant_admin.secret_readers, key, []))))
  }

  # TENANT_ADMIN_AWS, the facts the management plane creates each tenant's resources against.
  tenant_admin_aws = var.tenant_admin == null ? "" : jsonencode({
    name_prefix                 = var.name_prefix
    cluster_name                = var.tenant_admin.cluster_name
    cluster_arn                 = var.tenant_admin.cluster_arn
    account_id                  = local.account_id
    partition                   = local.partition
    region                      = local.region
    boundary_policy_arn         = var.tenant_admin.boundary_policy_arn
    config_bucket_arn           = var.tenant_config_bucket_arn
    role_policy_arns            = var.tenant_admin.role_policy_arns
    file_system_id              = try(aws_efs_file_system.workspace[0].id, "")
    ticket_bucket_arn           = var.tenant_admin.ticket_bucket_arn
    ticket_kms_key_arn          = var.tenant_admin.ticket_kms_key_arn
    secret_recovery_window_days = var.secret_recovery_window_days
    mcp_gateway_domain          = var.tenant_admin.mcp_gateway_domain
    github_oidc_provider_arn    = var.tenant_admin.github_oidc_provider_arn
    secret_store_keys           = sort(keys(var.secret_arns))
    management_role_arn         = aws_iam_role.workload_task["tenant-admin"].arn
    secret_readers              = local.tenant_secret_readers
    deployer = {
      cluster      = var.tenant_admin.deployer.cluster
      task_subnets = var.tenant_admin.deployer.task_subnets
      log_group    = var.tenant_admin.deployer.log_group
      tasks = {
        eks-deployer = {
          task_definition = var.tenant_admin.deployer.family
          container       = var.tenant_admin.deployer.container
          security_groups = var.tenant_admin.deployer.security_groups
        }
      }
    }
  })

  tenant_admin_statements = [for statement in concat(
    [
      # Every role the management plane creates carries the tenant permissions boundary, which
      # denies the role every IAM action and any change to its tenant tags.
      {
        Sid       = "CreateTenantRolesUnderTheBoundary"
        Effect    = "Allow"
        Action    = ["iam:CreateRole", "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:DetachRolePolicy"]
        Resource  = local.tenant_role_arn_pattern
        Condition = { StringEquals = { "iam:PermissionsBoundary" = local.tenant_boundary } }
      },
      {
        Sid      = "ReadTagAndDeleteTenantRoles"
        Effect   = "Allow"
        Action   = ["iam:GetRole", "iam:ListAttachedRolePolicies", "iam:ListRolePolicies", "iam:TagRole", "iam:DeleteRole"]
        Resource = local.tenant_role_arn_pattern
      },
      # A tenant's CI roles, its image publishing roles and its ticket sync role, trust the
      # repositories its bundle binds, so the management plane rewrites their trust, and no other
      # tenant role's.
      {
        Sid       = "RewriteTheTrustOfTenantCiRoles"
        Effect    = "Allow"
        Action    = "iam:UpdateAssumeRolePolicy"
        Resource  = local.tenant_ci_role_pattern
        Condition = { StringEquals = { "aws:ResourceTag/tenant-role" = ["ci", "ticket-store"] } }
      },
      {
        Sid      = "KeepTheBoundaryOnEveryRole"
        Effect   = "Deny"
        Action   = ["iam:DeleteRolePermissionsBoundary", "iam:PutRolePermissionsBoundary"]
        Resource = "*"
      },
      {
        Sid       = "PassTenantRolesToPodIdentityAndEcr"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = local.tenant_role_arn_pattern
        Condition = { StringEquals = { "iam:PassedToService" = ["pods.eks.amazonaws.com", "ecr.amazonaws.com"] } }
      },
      {
        Sid       = "CreateTenantKeys"
        Effect    = "Allow"
        Action    = ["kms:CreateKey", "kms:TagResource"]
        Resource  = "*"
        Condition = { Null = { "aws:RequestTag/tenant" = "false" } }
      },
      {
        Sid       = "ManageTenantKeys"
        Effect    = "Allow"
        Action    = ["kms:DescribeKey", "kms:EnableKeyRotation", "kms:ScheduleKeyDeletion", "kms:CreateAlias", "kms:DeleteAlias", "kms:GenerateDataKey", "kms:Encrypt", "kms:Decrypt"]
        Resource  = "arn:${local.partition}:kms:${local.region}:${local.account_id}:key/*"
        Condition = { Null = { "aws:ResourceTag/tenant" = "false" } }
      },
      {
        Sid      = "NameTenantKeys"
        Effect   = "Allow"
        Action   = ["kms:CreateAlias", "kms:DeleteAlias"]
        Resource = "arn:${local.partition}:kms:${local.region}:${local.account_id}:alias/${var.name_prefix}-tenant-*"
      },
      {
        Sid      = "ManageTenantSecretsWithoutReadingThem"
        Effect   = "Allow"
        Action   = ["secretsmanager:CreateSecret", "secretsmanager:DescribeSecret", "secretsmanager:PutSecretValue", "secretsmanager:PutResourcePolicy", "secretsmanager:DeleteSecret", "secretsmanager:TagResource"]
        Resource = local.tenant_secret_pattern
      },
      # The management plane confirms with the tenant's own GitHub token that the tenant may push
      # to each repository its CI role trusts, and reads no other tenant secret.
      {
        Sid      = "ReadTenantGitHubTokensToVerifyCiRepositories"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = local.tenant_github_tokens
      },
      {
        Sid    = "ManageTenantAlertTopics"
        Effect = "Allow"
        Action = [
          "sns:CreateTopic",
          "sns:DeleteTopic",
          "sns:TagResource",
          "sns:GetTopicAttributes",
          "sns:SetTopicAttributes",
          "sns:Subscribe",
          "sns:Unsubscribe",
          "sns:ListSubscriptionsByTopic",
        ]
        Resource = [local.tenant_alert_topics, "${local.tenant_alert_topics}:*"]
      },
      {
        Sid      = "ManageTenantImageTemplates"
        Effect   = "Allow"
        Action   = ["ecr:CreateRepositoryCreationTemplate", "ecr:DeleteRepositoryCreationTemplate", "ecr:DescribeRepositoryCreationTemplates"]
        Resource = "*"
      },
      # ECR requires of the principal that creates a creation template the actions the template
      # performs, and checks ecr:CreateRepository and ecr:PutLifecyclePolicy on resource * without
      # the template's tags, so neither Allow can name a repository. ecr:CreateRepository creates
      # empty repositories and changes no existing one. The Deny keeps ecr:PutLifecyclePolicy off
      # every repository without a tenant tag, and its repository ARN pattern never matches *.
      {
        Sid      = "CreateRepositoriesThroughTemplates"
        Effect   = "Allow"
        Action   = ["ecr:CreateRepository", "ecr:PutLifecyclePolicy"]
        Resource = "*"
      },
      {
        Sid       = "SetLifecyclePoliciesOfTenantRepositoriesOnly"
        Effect    = "Deny"
        Action    = "ecr:PutLifecyclePolicy"
        Resource  = "arn:${local.partition}:ecr:*:*:repository/*"
        Condition = { Null = { "aws:ResourceTag/tenant" = "true" } }
      },
      {
        Sid      = "ManageTenantSigningProfiles"
        Effect   = "Allow"
        Action   = ["signer:PutSigningProfile", "signer:GetSigningProfile", "signer:CancelSigningProfile", "signer:TagResource"]
        Resource = local.tenant_signing_profiles
      },
      {
        Sid      = "ListSigningProfiles"
        Effect   = "Allow"
        Action   = "signer:ListSigningProfiles"
        Resource = "*"
      },
      {
        Sid       = "CreateTenantAccessPoints"
        Effect    = "Allow"
        Action    = ["elasticfilesystem:CreateAccessPoint", "elasticfilesystem:TagResource"]
        Resource  = try(aws_efs_file_system.workspace[0].arn, "")
        Condition = { Null = { "aws:RequestTag/tenant" = "false" } }
      },
      {
        Sid       = "DeleteTenantAccessPoints"
        Effect    = "Allow"
        Action    = "elasticfilesystem:DeleteAccessPoint"
        Resource  = "arn:${local.partition}:elasticfilesystem:${local.region}:${local.account_id}:access-point/*"
        Condition = { Null = { "aws:ResourceTag/tenant" = "false" } }
      },
      {
        Sid    = "ManageTenantPodIdentities"
        Effect = "Allow"
        Action = ["eks:CreatePodIdentityAssociation", "eks:ListPodIdentityAssociations", "eks:DeletePodIdentityAssociation", "eks:TagResource"]
        Resource = [
          local.tenant_cluster_arn,
          "arn:${local.partition}:eks:${local.region}:${local.account_id}:podidentityassociation/${local.tenant_cluster_name}/*",
        ]
      },
      {
        Sid       = "RunTheEksDeployer"
        Effect    = "Allow"
        Action    = "ecs:RunTask"
        Resource  = "arn:${local.partition}:ecs:${local.region}:${local.account_id}:task-definition/${local.deployer_family}:*"
        Condition = { ArnEquals = { "ecs:cluster" = local.deployer_cluster } }
      },
      {
        Sid      = "WatchTheEksDeployer"
        Effect   = "Allow"
        Action   = "ecs:DescribeTasks"
        Resource = "arn:${local.partition}:ecs:${local.region}:${local.account_id}:task/${local.deployer_cluster_name}/*"
      },
      {
        Sid       = "PassTheEksDeployerRoles"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = local.deployer_roles
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
      {
        Sid      = "ReadTheEksDeployerLog"
        Effect   = "Allow"
        Action   = "logs:GetLogEvents"
        Resource = "arn:${local.partition}:logs:${local.region}:${local.account_id}:log-group:${local.deployer_log_group}:*"
      },
      {
        Sid       = "RequestWebIdentityTokens"
        Effect    = "Allow"
        Action    = "sts:GetWebIdentityToken"
        Resource  = "*"
        Condition = { "ForAllValues:StringEquals" = { "sts:IdentityTokenAudience" = local.web_identity_audiences } }
      },
      {
        Sid      = "ConnectAsPlatformAdmin"
        Effect   = "Allow"
        Action   = "rds-db:connect"
        Resource = "arn:${local.partition}:rds-db:${local.region}:${local.account_id}:dbuser:${local.tenant_database}/${local.tenant_admin_database_user}"
      },
    ],
    # A purge deletes every object version under the tenant's folder of the platform ticket
    # bucket. The management plane reads no ticket object and holds no use of the ticket key.
    [
      for statement in [
        {
          Sid       = "ListTenantTicketFolders"
          Effect    = "Allow"
          Action    = ["s3:ListBucket", "s3:ListBucketVersions"]
          Resource  = local.tenant_ticket_bucket
          Condition = { StringLike = { "s3:prefix" = ["tenants/*"] } }
        },
        {
          Sid      = "DeleteTenantTicketFolders"
          Effect   = "Allow"
          Action   = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
          Resource = "${local.tenant_ticket_bucket}/tenants/*"
        },
      ] : statement if local.tenant_ticket_bucket != ""
    ],
    [
      for statement in [
        {
          Sid      = "AttachOnlyTheSharedTenantPolicies"
          Effect   = "Allow"
          Action   = "iam:AttachRolePolicy"
          Resource = local.tenant_role_arn_pattern
          Condition = {
            StringEquals = { "iam:PermissionsBoundary" = local.tenant_boundary }
            ArnEquals    = { "iam:PolicyARN" = local.shared_role_policy_arns }
          }
        },
      ] : statement if length(local.shared_role_policy_arns) > 0
    ],
    [
      for statement in [
        {
          Sid       = "ListTheTenantRegistry"
          Effect    = "Allow"
          Action    = "s3:ListBucket"
          Resource  = var.tenant_config_bucket_arn
          Condition = { StringLike = { "s3:prefix" = ["platform/tenants/*"] } }
        },
        {
          Sid      = "WriteTheTenantRegistry"
          Effect   = "Allow"
          Action   = ["s3:GetObject", "s3:PutObject"]
          Resource = ["${var.tenant_config_bucket_arn}/platform/tenants/*", "${var.tenant_config_bucket_arn}/platform/tenant-claims/*"]
        },
        {
          Sid      = "ReadTheAdministratorRegistry"
          Effect   = "Allow"
          Action   = "s3:GetObject"
          Resource = "${var.tenant_config_bucket_arn}/${local.administrator_registry_key}"
        },
        # Bundle validation checks the platform exceptions file and warns when it cannot read it.
        {
          Sid      = "ReadThePlatformExceptions"
          Effect   = "Allow"
          Action   = "s3:GetObject"
          Resource = "${var.tenant_config_bucket_arn}/platform/image_exceptions.yaml"
        },
      ] : statement if var.tenant_config_bucket_arn != ""
    ],
    [
      for statement in [
        {
          Sid       = "EncryptTheTenantRegistry"
          Effect    = "Allow"
          Action    = ["kms:Decrypt", "kms:GenerateDataKey"]
          Resource  = var.tenant_config_kms_key_arn
          Condition = { StringEquals = { "kms:ViaService" = "s3.${local.region}.amazonaws.com" } }
        },
      ] : statement if var.tenant_config_bucket_arn != "" && var.tenant_config_kms_key_arn != ""
    ],
  ) : statement if var.tenant_admin != null]
}

resource "aws_security_group" "tenant_broker_lb" {
  count = local.tenant_admin_enabled ? 1 : 0

  name_prefix = "${var.name_prefix}-tenant-broker-lb-"
  description = "Internal load balancer of the tenant broker. Admits the tenant-admin and workflow worker tasks only."
  vpc_id      = var.vpc_id

  tags = merge(var.tags, { Name = "${var.name_prefix}-tenant-broker-lb" })

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_vpc_security_group_ingress_rule" "tenant_broker_lb_from_clients" {
  for_each = local.tenant_broker_clients

  security_group_id            = aws_security_group.tenant_broker_lb[0].id
  description                  = "TLS from the ${each.key} tasks"
  from_port                    = local.tenant_broker_port
  to_port                      = local.tenant_broker_port
  ip_protocol                  = "tcp"
  referenced_security_group_id = aws_security_group.workload[each.key].id
}

resource "aws_vpc_security_group_egress_rule" "clients_to_tenant_broker_lb" {
  for_each = local.tenant_broker_clients

  security_group_id            = aws_security_group.workload[each.key].id
  description                  = "TLS to the load balancer of the tenant broker"
  from_port                    = local.tenant_broker_port
  to_port                      = local.tenant_broker_port
  ip_protocol                  = "tcp"
  referenced_security_group_id = aws_security_group.tenant_broker_lb[0].id
}

resource "aws_vpc_security_group_egress_rule" "tenant_broker_lb_to_pods" {
  for_each = local.tenant_admin_enabled ? toset(var.tenant_admin.broker_target_security_group_ids) : toset([])

  security_group_id            = aws_security_group.tenant_broker_lb[0].id
  description                  = "TLS to the tenant broker pods"
  from_port                    = local.tenant_broker_port
  to_port                      = local.tenant_broker_port
  ip_protocol                  = "tcp"
  referenced_security_group_id = each.value
}

resource "aws_vpc_security_group_ingress_rule" "tenant_broker_pods_from_lb" {
  for_each = local.tenant_admin_enabled ? toset(var.tenant_admin.broker_target_security_group_ids) : toset([])

  security_group_id            = each.value
  description                  = "TLS to the tenant broker pods from their load balancer"
  from_port                    = local.tenant_broker_port
  to_port                      = local.tenant_broker_port
  ip_protocol                  = "tcp"
  referenced_security_group_id = aws_security_group.tenant_broker_lb[0].id
}

# TLS passes through to the broker, which serves the tenant_broker_tls certificate, so the load
# balancer holds no certificate and the management plane verifies the broker itself.
resource "aws_lb" "tenant_broker" {
  count = local.tenant_admin_enabled ? 1 : 0

  name               = substr("${var.name_prefix}-tenant-broker", 0, 32)
  internal           = true
  load_balancer_type = "network"
  subnets            = var.application_subnet_ids
  security_groups    = [aws_security_group.tenant_broker_lb[0].id]

  access_logs {
    bucket  = aws_s3_bucket.lb_logs[0].id
    prefix  = "tenant-broker"
    enabled = true
  }

  tags = var.tags

  depends_on = [aws_s3_bucket_policy.lb_logs]
}

resource "aws_lb_target_group" "tenant_broker" {
  count = local.tenant_admin_enabled ? 1 : 0

  name                 = substr("${var.name_prefix}-tenant-broker", 0, 32)
  port                 = local.tenant_broker_port
  protocol             = "TCP"
  target_type          = "ip"
  vpc_id               = var.vpc_id
  deregistration_delay = 30

  health_check {
    protocol            = "TCP"
    healthy_threshold   = 2
    unhealthy_threshold = 3
    interval            = 15
  }

  tags = var.tags
}

resource "aws_lb_listener" "tenant_broker" {
  count = local.tenant_admin_enabled ? 1 : 0

  load_balancer_arn = aws_lb.tenant_broker[0].arn
  port              = local.tenant_broker_port
  protocol          = "TCP"

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.tenant_broker[0].arn
  }

  tags = var.tags
}

resource "aws_route53_record" "tenant_broker" {
  count = local.tenant_admin_enabled ? 1 : 0

  zone_id = aws_route53_zone.internal[0].zone_id
  name    = local.tenant_broker_host
  type    = "A"

  alias {
    name                   = aws_lb.tenant_broker[0].dns_name
    zone_id                = aws_lb.tenant_broker[0].zone_id
    evaluate_target_health = false
  }
}

resource "aws_security_group" "slack_poster_lb" {
  count = local.tenant_admin_enabled ? 1 : 0

  name_prefix = "${var.name_prefix}-slack-poster-lb-"
  description = "Internal load balancer of the management listener of the Slack posting service. Admits the tenant-admin tasks only."
  vpc_id      = var.vpc_id

  tags = merge(var.tags, { Name = "${var.name_prefix}-slack-poster-lb" })

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_vpc_security_group_ingress_rule" "slack_poster_lb_from_tenant_admin" {
  count = local.tenant_admin_enabled ? 1 : 0

  security_group_id            = aws_security_group.slack_poster_lb[0].id
  description                  = "TLS from the tenant-admin tasks"
  from_port                    = local.slack_poster_port
  to_port                      = local.slack_poster_port
  ip_protocol                  = "tcp"
  referenced_security_group_id = aws_security_group.workload["tenant-admin"].id
}

resource "aws_vpc_security_group_egress_rule" "tenant_admin_to_slack_poster_lb" {
  count = local.tenant_admin_enabled ? 1 : 0

  security_group_id            = aws_security_group.workload["tenant-admin"].id
  description                  = "TLS to the load balancer of the Slack posting service"
  from_port                    = local.slack_poster_port
  to_port                      = local.slack_poster_port
  ip_protocol                  = "tcp"
  referenced_security_group_id = aws_security_group.slack_poster_lb[0].id
}

# The management plane creates IAM roles, and IAM has no VPC endpoint. It also calls SQS, KMS, ECS,
# EKS, EFS, ECR, and Signer, whose endpoints the VPC does not carry, so those requests leave through
# the VPC's egress path, or the organization's proxy, and DNS Firewall limits the names the task
# resolves.
resource "aws_vpc_security_group_egress_rule" "tenant_admin_to_aws_apis" {
  count = local.tenant_admin_enabled ? 1 : 0

  security_group_id = aws_security_group.workload["tenant-admin"].id
  description       = "HTTPS to the AWS APIs without a VPC endpoint through the VPC egress path"
  from_port         = 443
  to_port           = 443
  ip_protocol       = "tcp"
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_egress_rule" "slack_poster_lb_to_pods" {
  for_each = local.tenant_admin_enabled ? toset(var.tenant_admin.broker_target_security_group_ids) : toset([])

  security_group_id            = aws_security_group.slack_poster_lb[0].id
  description                  = "TLS to the Slack posting service pods"
  from_port                    = local.slack_poster_port
  to_port                      = local.slack_poster_port
  ip_protocol                  = "tcp"
  referenced_security_group_id = each.value
}

resource "aws_vpc_security_group_ingress_rule" "slack_poster_pods_from_lb" {
  for_each = local.tenant_admin_enabled ? toset(var.tenant_admin.broker_target_security_group_ids) : toset([])

  security_group_id            = each.value
  description                  = "TLS to the Slack posting service pods from their load balancer"
  from_port                    = local.slack_poster_port
  to_port                      = local.slack_poster_port
  ip_protocol                  = "tcp"
  referenced_security_group_id = aws_security_group.slack_poster_lb[0].id
}

# TLS passes through to the posting service, whose slack_poster_tls certificate must name
# slack_poster_host, so the management plane verifies the service itself.
resource "aws_lb" "slack_poster" {
  count = local.tenant_admin_enabled ? 1 : 0

  name               = substr("${var.name_prefix}-slack-poster", 0, 32)
  internal           = true
  load_balancer_type = "network"
  subnets            = var.application_subnet_ids
  security_groups    = [aws_security_group.slack_poster_lb[0].id]

  access_logs {
    bucket  = aws_s3_bucket.lb_logs[0].id
    prefix  = "slack-poster"
    enabled = true
  }

  tags = var.tags

  depends_on = [aws_s3_bucket_policy.lb_logs]
}

resource "aws_lb_target_group" "slack_poster" {
  count = local.tenant_admin_enabled ? 1 : 0

  name                 = substr("${var.name_prefix}-slack-poster", 0, 32)
  port                 = local.slack_poster_port
  protocol             = "TCP"
  target_type          = "ip"
  vpc_id               = var.vpc_id
  deregistration_delay = 30

  health_check {
    protocol            = "TCP"
    healthy_threshold   = 2
    unhealthy_threshold = 3
    interval            = 15
  }

  tags = var.tags
}

resource "aws_lb_listener" "slack_poster" {
  count = local.tenant_admin_enabled ? 1 : 0

  load_balancer_arn = aws_lb.slack_poster[0].arn
  port              = local.slack_poster_port
  protocol          = "TCP"

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.slack_poster[0].arn
  }

  tags = var.tags
}

resource "aws_route53_record" "slack_poster" {
  count = local.tenant_admin_enabled ? 1 : 0

  zone_id = aws_route53_zone.internal[0].zone_id
  name    = local.slack_poster_host
  type    = "A"

  alias {
    name                   = aws_lb.slack_poster[0].dns_name
    zone_id                = aws_lb.slack_poster[0].zone_id
    evaluate_target_health = false
  }
}

resource "aws_ecs_task_definition" "tenant_admin_operator" {
  count = local.tenant_admin_enabled ? 1 : 0

  family                   = "${var.name_prefix}-tenant-admin-operator"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.workload_execution["tenant-admin"].arn
  task_role_arn            = aws_iam_role.workload_task["tenant-admin"].arn

  runtime_platform {
    cpu_architecture        = "ARM64"
    operating_system_family = "LINUX"
  }

  volume {
    name = local.runtime_volume
  }

  container_definitions = jsonencode([
    {
      name                   = "tenant-admin"
      image                  = var.platform_image
      essential              = true
      entryPoint             = ["python", "-m", "services.tenant_admin.operator"]
      command                = []
      readonlyRootFilesystem = true
      environment            = local.workload_environment["tenant-admin"]
      secrets                = local.workload_secrets["tenant-admin"]
      mountPoints            = [{ sourceVolume = local.runtime_volume, containerPath = "/tmp" }]
      logConfiguration       = local.log_settings["tenant-admin"]
    },
  ])

  tags = var.tags

  depends_on = [aws_cloudwatch_log_group.workload]
}
