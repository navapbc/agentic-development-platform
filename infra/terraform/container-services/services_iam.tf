locals {
  role_labels = {
    workflow-worker    = "workflow"
    repo-intelligence  = "repo-intel"
    repo-index-worker  = "repo-index"
    db-migrate         = "db-migrate"
    schedule-bootstrap = "schedule"
    tenant-admin       = "tenant-admin"
    clickhouse         = "clickhouse"
    clickhouse-migrate = "ch-migrate"
    langfuse-web       = "lf-web"
    langfuse-worker    = "lf-worker"
    otel-collector     = "otel"
  }

  workload_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { Service = "ecs-tasks.amazonaws.com" }
        Action    = "sts:AssumeRole"
        Condition = {
          ArnLike      = { "aws:SourceArn" = "arn:${local.partition}:ecs:${local.region}:${local.account_id}:*" }
          StringEquals = { "aws:SourceAccount" = local.account_id }
        }
      },
    ]
  })

  workload_secret_names = {
    for name, spec in local.all_workloads : name => distinct(
      [for reference in concat(values(spec.secrets), values(try(spec.setup_secrets, {}))) : split(":", reference)[0]],
    )
  }
  workload_secret_arns = {
    for name, spec in local.all_workloads : name => distinct(concat(
      spec.database && !contains(local.iam_database_workloads, name) ? [name == "db-migrate" ? var.database_migrator_secret_arn : var.database_app_secret_arn] : [],
      spec.temporal && local.ca_secret != null ? [local.ca_secret] : [],
      [for key in local.workload_secret_names[name] : lookup(local.secret_arn_lookup, key, "")],
    ))
  }
  workload_secret_keys = {
    for name, spec in local.all_workloads : name => compact(distinct(concat(
      spec.database && !contains(local.iam_database_workloads, name) ? [var.secret_kms_key_arn] : [],
      [for key in local.workload_secret_names[name] : lookup(local.secret_kms_keys, key, "")],
      spec.temporal && local.ca_secret != null ? [try(var.temporal.ca_kms_key_arn, "")] : [],
    )))
  }

  # Repository intelligence reads each tenant's current and previous token at runtime, so a
  # rotation never refuses a worker that still holds the previous token. The name and alias
  # patterns admit every tenant the management plane onboards, whose token and key follow the
  # <name_prefix>/tenants/<tenant>/repo-intelligence-token and alias/<name_prefix>-tenant-<tenant>
  # names.
  tenant_token_pattern = "arn:${local.partition}:secretsmanager:${local.region}:${local.account_id}:secret:${var.name_prefix}/tenants/*/repo-intelligence-token-??????"
  tenant_token_statements = {
    repo-intelligence = concat(
      [
        {
          Sid      = "ReadTheTenantTokensByName"
          Effect   = "Allow"
          Action   = "secretsmanager:GetSecretValue"
          Resource = local.tenant_token_pattern
        },
        {
          Sid      = "DecryptTheTenantTokensByAlias"
          Effect   = "Allow"
          Action   = "kms:Decrypt"
          Resource = "arn:${local.partition}:kms:${local.region}:${local.account_id}:key/*"
          Condition = {
            StringEquals             = { "kms:ViaService" = "secretsmanager.${local.region}.amazonaws.com" }
            StringLike               = { "kms:EncryptionContext:SecretARN" = local.tenant_token_pattern }
            "ForAnyValue:StringLike" = { "kms:ResourceAliases" = "alias/${var.name_prefix}-tenant-*" }
          }
        },
      ],
    )
  }

  evidence_bucket_arn = var.evidence_store == null ? "" : "arn:${local.partition}:s3:::${var.evidence_store.bucket}"
  audit_evidence_statements = var.evidence_store == null ? [] : concat(
    [
      {
        Sid      = "CheckTheEvidenceBucket"
        Effect   = "Allow"
        Action   = ["s3:ListBucket", "s3:GetBucketObjectLockConfiguration"]
        Resource = local.evidence_bucket_arn
      },
      {
        Sid      = "WriteTheEvidence"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:PutObjectRetention", "s3:GetObject", "s3:GetObjectRetention"]
        Resource = "${local.evidence_bucket_arn}/*"
      },
    ],
    try(var.evidence_store.kms_key_arn, "") == "" ? [] : [
      {
        Sid      = "EncryptTheEvidence"
        Effect   = "Allow"
        Action   = ["kms:GenerateDataKey", "kms:Decrypt"]
        Resource = var.evidence_store.kms_key_arn
      },
    ],
  )

  tenant_config_statements = concat(
    var.tenant_config_bucket_arn == "" ? [] : [
      {
        Sid       = "ListTheTenantBundles"
        Effect    = "Allow"
        Action    = ["s3:ListBucket", "s3:ListBucketVersions"]
        Resource  = var.tenant_config_bucket_arn
        Condition = { StringLike = { "s3:prefix" = ["tenants/*"] } }
      },
    ],
    var.tenant_config_bucket_arn == "" ? [] : [
      {
        Sid      = "ReadTheTenantBundles"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource = "${var.tenant_config_bucket_arn}/tenants/*"
      },
    ],
    # The management plane encrypts each tenant's bundle with the tenant's own key, which carries
    # the tenant tag. An S3 Bucket Key sets the encryption context to the bucket ARN, and an object
    # without one to the object ARN, so the context admits both.
    var.tenant_config_bucket_arn == "" ? [] : [
      {
        Sid      = "DecryptTheTenantBundles"
        Effect   = "Allow"
        Action   = "kms:Decrypt"
        Resource = "arn:${local.partition}:kms:${local.region}:${local.account_id}:key/*"
        Condition = {
          Null         = { "aws:ResourceTag/tenant" = "false" }
          StringEquals = { "kms:ViaService" = "s3.${local.region}.amazonaws.com" }
          StringLike   = { "kms:EncryptionContext:aws:s3:arn" = [var.tenant_config_bucket_arn, "${var.tenant_config_bucket_arn}/tenants/*"] }
        }
      },
    ],
  )

  workload_execution_policies = {
    for name, spec in local.all_workloads : name => jsonencode({
      Version = "2012-10-17"
      Statement = concat([
        {
          Sid      = "AuthenticateToEcr"
          Effect   = "Allow"
          Action   = "ecr:GetAuthorizationToken"
          Resource = "*"
        },
        {
          Sid      = "PullTheImage"
          Effect   = "Allow"
          Action   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"]
          Resource = [for repository in local.workload_repositories[name] : local.repository_arns[repository]]
        },
        {
          Sid      = "WriteTheLogs"
          Effect   = "Allow"
          Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
          Resource = "${aws_cloudwatch_log_group.workload[name].arn}:*"
        },
        ], length(local.workload_secret_arns[name]) == 0 ? [] : [
        {
          Sid      = "ReadTheInjectedSecrets"
          Effect   = "Allow"
          Action   = "secretsmanager:GetSecretValue"
          Resource = local.workload_secret_arns[name]
        },
        {
          Sid      = "DecryptTheInjectedSecrets"
          Effect   = "Allow"
          Action   = "kms:Decrypt"
          Resource = local.workload_secret_keys[name]
        },
      ])
    })
  }

  workload_task_policies = {
    for name, spec in local.all_workloads : name => jsonencode({
      Version = "2012-10-17"
      Statement = concat(
        [for mount in spec.mounts : {
          Sid      = "Mount${title(mount.volume)}"
          Effect   = "Allow"
          Action   = mount.read_only ? ["elasticfilesystem:ClientMount"] : ["elasticfilesystem:ClientMount", "elasticfilesystem:ClientWrite"]
          Resource = aws_efs_file_system.workspace[0].arn
          Condition = {
            StringEquals = { "elasticfilesystem:AccessPointArn" = aws_efs_access_point.workspace[mount.volume].arn }
          }
        }],
        [for statement in local.tenant_config_statements : statement if contains(local.tenant_config_readers, name)],
        lookup(local.extra_task_statements, name, []),
        lookup(local.tenant_token_statements, name, []),
        [for statement in concat(local.audit_evidence_statements, local.tenant_admin_statements) : statement if contains(keys(local.tenant_admin_specs), name)],
      )
    })
  }
}

resource "aws_iam_role" "workload_execution" {
  for_each = local.all_workloads

  name_prefix        = substr("${var.name_prefix}-${local.role_labels[each.key]}-exec-", 0, 38)
  description        = "Pulls the ${each.key} image, writes its logs, and injects its secrets."
  assume_role_policy = local.workload_trust

  tags = var.tags
}

resource "aws_iam_role_policy" "workload_execution" {
  for_each = local.all_workloads

  name   = "execution"
  role   = aws_iam_role.workload_execution[each.key].id
  policy = local.workload_execution_policies[each.key]
}

resource "aws_iam_role" "workload_task" {
  for_each = local.all_workloads

  name_prefix        = substr("${var.name_prefix}-${local.role_labels[each.key]}-task-", 0, 38)
  description        = "AWS actions the ${each.key} task calls itself."
  assume_role_policy = local.workload_trust

  tags = var.tags
}

resource "aws_iam_role_policy" "workload_task" {
  for_each = {
    for name, spec in local.all_workloads : name => spec
    if length(spec.mounts) > 0 || length(lookup(local.extra_task_statements, name, [])) > 0 || length(lookup(local.tenant_token_statements, name, [])) > 0
  }

  name   = "task"
  role   = aws_iam_role.workload_task[each.key].id
  policy = local.workload_task_policies[each.key]
}

resource "aws_iam_role_policy_attachment" "workload_exec" {
  for_each = { for name, spec in local.all_workloads : name => spec if var.enable_execute_command }

  role       = aws_iam_role.workload_task[each.key].name
  policy_arn = var.exec_task_policy_arn
}
