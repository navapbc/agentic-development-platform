data "aws_region" "current" {
  count = local.enabled ? 1 : 0
}

locals {
  enabled         = var.create_github_image_publisher
  region          = try(data.aws_region.current[0].region, "")
  publisher_name  = "${var.name_prefix}-github-image-publisher"
  signer_name     = "${var.name_prefix}-provenance-signer"
  create_provider = local.enabled && var.oidc_provider_arn == ""
  issuer          = "token.actions.githubusercontent.com"
  provider_arn    = local.create_provider ? aws_iam_openid_connect_provider.github[0].arn : var.oidc_provider_arn
  owner           = split("/", var.github_repository)[0]
  repository_name = split("/", var.github_repository)[1]
  subject_prefix = (
    var.github_repository_ids == null
    ? "repo:${var.github_repository}"
    : "repo:${local.owner}@${var.github_repository_ids.owner_id}/${local.repository_name}@${var.github_repository_ids.repository_id}"
  )
  # A repository whose OIDC subject template includes repo, context, job_workflow_ref, and
  # runner_environment issues the default subject followed by these claims.
  customized_claims = ":job_workflow_ref:*:runner_environment:*"
  default_subjects  = [for ref in var.allowed_refs : "${local.subject_prefix}:ref:${ref}"]
  subjects          = concat(local.default_subjects, [for subject in local.default_subjects : "${subject}${local.customized_claims}"])

  provenance_provider_arn = var.provenance_oidc_provider_arn == "" ? local.provider_arn : var.provenance_oidc_provider_arn
  provenance_issuer       = var.provenance_oidc_provider_arn == "" ? local.issuer : regex("^arn:[^:]+:iam::[0-9]{12}:oidc-provider/(.+)$", var.provenance_oidc_provider_arn)[0]
  provenance_workflow     = "${var.github_repository}/.github/workflows/sign-provenance.yml"
  provenance_context      = var.provenance_environment == "" ? "ref:refs/tags/v*" : "environment:${var.provenance_environment}"
  provenance_subject      = "${local.subject_prefix}:${local.provenance_context}:job_workflow_ref:${local.provenance_workflow}@refs/tags/v*:runner_environment:${var.provenance_runner_environment}"

  push_actions = [
    "ecr:BatchCheckLayerAvailability",
    "ecr:BatchGetImage",
    "ecr:CompleteLayerUpload",
    "ecr:DescribeImages",
    "ecr:GetDownloadUrlForLayer",
    "ecr:InitiateLayerUpload",
    "ecr:ListImages",
    "ecr:PutImage",
    "ecr:UploadLayerPart",
  ]

  exceptions_enabled     = local.enabled && var.config_store != null
  exception_subject      = "${local.subject_prefix}:environment:${var.exception_environment}"
  config_bucket_arn      = try(var.config_store.bucket_arn, "")
  config_kms_key_arn     = try(var.config_store.kms_key_arn, "")
  config_region          = try(split(":", var.config_store.kms_key_arn)[3], "")
  platform_exceptions    = "${local.config_bucket_arn}/platform/image_exceptions.yaml"
  platform_policy        = "${local.config_bucket_arn}/platform/image_policy.yaml"
  config_key_through_s3  = { StringEquals = { "kms:ViaService" = "s3.${local.config_region}.amazonaws.com" } }
  exception_pull_actions = ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]

  # The daily review prunes the platform exceptions and reports every tenant's.
  review_statements = [for statement in [
    {
      Sid      = "PruneThePlatformExceptions"
      Effect   = "Allow"
      Action   = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"]
      Resource = local.platform_exceptions
    },
    {
      Sid      = "ReadTheImagePolicyAndTheTenantExceptions"
      Effect   = "Allow"
      Action   = ["s3:GetObject", "s3:GetObjectVersion"]
      Resource = [local.platform_policy, "${local.config_bucket_arn}/tenants/*/image_exceptions.yaml"]
    },
    {
      Sid       = "ListTheTenantPrefixes"
      Effect    = "Allow"
      Action    = "s3:ListBucket"
      Resource  = local.config_bucket_arn
      Condition = { StringLike = { "s3:prefix" = ["tenants/*"] } }
    },
    {
      Sid       = "UseTheConfigKeyThroughS3"
      Effect    = "Allow"
      Action    = ["kms:Decrypt", "kms:GenerateDataKey"]
      Resource  = local.config_kms_key_arn
      Condition = local.config_key_through_s3
    },
  ] : statement if local.exceptions_enabled]
}

resource "aws_iam_openid_connect_provider" "github" {
  count = local.create_provider ? 1 : 0

  url            = "https://${local.issuer}"
  client_id_list = ["sts.amazonaws.com"]
  tags           = merge(var.tags, { Name = "${var.name_prefix}-github-oidc" })
}

resource "aws_iam_role" "publisher" {
  count = local.enabled ? 1 : 0

  name        = local.publisher_name
  description = "Assumed by the publish-images workflow of ${var.github_repository} to push the platform images."
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "GitHubWorkflowsOfOneRepositoryAndRef"
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = local.provider_arn }
      Condition = {
        StringEquals = { "${local.issuer}:aud" = "sts.amazonaws.com" }
        StringLike   = { "${local.issuer}:sub" = local.subjects }
      }
    }]
  })
  max_session_duration = 3600
  tags                 = var.tags

  lifecycle {
    precondition {
      condition     = length(var.repository_arns) > 0
      error_message = "The image publisher needs the platform ECR repository ARNs. Enable create_container_services."
    }
  }
}

resource "aws_iam_role_policy" "push" {
  count = local.enabled ? 1 : 0

  name = "push-platform-images"
  role = aws_iam_role.publisher[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid      = "PushThePlatformImages"
        Effect   = "Allow"
        Action   = local.push_actions
        Resource = var.repository_arns
      },
      ],
      var.signing_profile_arn == "" ? [] : [{
        Sid      = "SignThePlatformImages"
        Effect   = "Allow"
        Action   = ["signer:SignPayload", "signer:GetSigningProfile"]
        Resource = var.signing_profile_arn
      }],
      local.review_statements,
    )
  })
}

# AWS authorizes these actions only on the * resource, so they stay out of the policy that names
# the config objects.
resource "aws_iam_role_policy" "push_account_actions" {
  count = local.enabled ? 1 : 0

  name = "sign-in-to-ecr-and-scan"
  role = aws_iam_role.publisher[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "EcrAuthorization"
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*"
      },
      {
        Sid       = "OnlyInTheDeploymentRegion"
        Effect    = "Deny"
        Action    = ["ecr:GetAuthorizationToken", "inspector-scan:ScanSbom", "inspector2:ListFindings"]
        Resource  = "*"
        Condition = { StringNotEquals = { "aws:RequestedRegion" = local.region } }
      },
      {
        Sid      = "ScanImagesBeforeThePush"
        Effect   = "Allow"
        Action   = "inspector-scan:ScanSbom"
        Resource = "*"
      },
      {
        Sid      = "ReadThePublishedImageFindings"
        Effect   = "Allow"
        Action   = "inspector2:ListFindings"
        Resource = "*"
      },
    ]
  })
}

resource "aws_iam_role" "exception" {
  count = local.exceptions_enabled ? 1 : 0

  name        = "${var.name_prefix}-github-image-exception"
  description = "Assumed by the image-exception workflow of ${var.github_repository} in the ${var.exception_environment} environment on ${var.exception_ref} to accept a finding in a platform image."
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "GitHubWorkflowsOfOneRepositoryEnvironmentAndRef"
        Effect    = "Allow"
        Action    = "sts:AssumeRoleWithWebIdentity"
        Principal = { Federated = local.provider_arn }
        Condition = {
          StringEquals = {
            "${local.issuer}:aud" = "sts.amazonaws.com"
            "${local.issuer}:sub" = local.exception_subject
            "${local.issuer}:ref" = var.exception_ref
          }
        }
      },
      {
        Sid       = "CustomizedSubjectOfTheRepositoryEnvironmentAndRef"
        Effect    = "Allow"
        Action    = "sts:AssumeRoleWithWebIdentity"
        Principal = { Federated = local.provider_arn }
        Condition = {
          StringEquals = {
            "${local.issuer}:aud" = "sts.amazonaws.com"
            "${local.issuer}:ref" = var.exception_ref
          }
          StringLike = { "${local.issuer}:sub" = "${local.exception_subject}${local.customized_claims}" }
        }
      },
    ]
  })
  max_session_duration = 3600
  tags                 = var.tags
}

resource "aws_iam_role_policy" "exception" {
  count = local.exceptions_enabled ? 1 : 0

  name = "write-platform-exceptions"
  role = aws_iam_role.exception[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "PullThePlatformImages"
        Effect   = "Allow"
        Action   = local.exception_pull_actions
        Resource = concat(var.repository_arns, var.pull_repository_arns)
      },
      {
        Sid      = "WriteThePlatformExceptions"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"]
        Resource = local.platform_exceptions
      },
      {
        Sid      = "ReadTheImagePolicy"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource = local.platform_policy
      },
      {
        Sid       = "UseTheConfigKeyThroughS3"
        Effect    = "Allow"
        Action    = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource  = local.config_kms_key_arn
        Condition = local.config_key_through_s3
      },
    ]
  })
}

# AWS authorizes these actions only on the * resource, so they stay out of the policy that names
# the config objects.
resource "aws_iam_role_policy" "exception_account_actions" {
  count = local.exceptions_enabled ? 1 : 0

  name = "sign-in-to-ecr-and-scan"
  role = aws_iam_role.exception[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "EcrAuthorization"
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*"
      },
      {
        Sid       = "OnlyInTheDeploymentRegion"
        Effect    = "Deny"
        Action    = ["ecr:GetAuthorizationToken", "inspector-scan:ScanSbom"]
        Resource  = "*"
        Condition = { StringNotEquals = { "aws:RequestedRegion" = local.region } }
      },
      {
        Sid      = "ScanTheImage"
        Effect   = "Allow"
        Action   = "inspector-scan:ScanSbom"
        Resource = "*"
      },
    ]
  })
}

# Signer cancels a destroyed profile and never frees its name, so the name is generated.
resource "aws_signer_signing_profile" "production" {
  count = local.enabled ? 1 : 0

  name_prefix = "${replace(var.name_prefix, "/[^0-9A-Za-z_]/", "_")}_production_"
  platform_id = "Notation-OCI-SHA384-ECDSA"

  tags = var.tags
}

# AWS evaluates no GitHub claim key besides aud and sub for an issuer other than github.com, so the
# workflow, its tag, and the runner type are pinned through the customized subject.
resource "aws_iam_role" "provenance_signer" {
  count = local.enabled ? 1 : 0

  name        = local.signer_name
  description = "Assumed by the sign-provenance workflow of ${var.github_repository} on a v tag to sign catalog image provenance with the production profile."
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "TheReleaseWorkflowOnAVTag"
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = local.provenance_provider_arn }
      Condition = {
        StringEquals = { "${local.provenance_issuer}:aud" = "sts.amazonaws.com" }
        StringLike   = { "${local.provenance_issuer}:sub" = [local.provenance_subject] }
      }
    }]
  })
  max_session_duration = 3600
  tags                 = var.tags
}

resource "aws_iam_role_policy" "provenance_signer" {
  count = local.enabled ? 1 : 0

  name = "sign-catalog-provenance"
  role = aws_iam_role.provenance_signer[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "PushTheCatalogImages"
        Effect   = "Allow"
        Action   = local.push_actions
        Resource = var.repository_arns
      },
      {
        Sid      = "SignWithTheProductionProfile"
        Effect   = "Allow"
        Action   = ["signer:SignPayload", "signer:GetSigningProfile"]
        Resource = aws_signer_signing_profile.production[0].arn
      },
    ]
  })
}

# ECR authorizes GetAuthorizationToken only on the * resource, so it stays out of the policy that
# names the catalog repositories.
resource "aws_iam_role_policy" "provenance_signer_account_actions" {
  count = local.enabled ? 1 : 0

  name = "sign-in-to-ecr"
  role = aws_iam_role.provenance_signer[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "EcrAuthorization"
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*"
      },
      {
        Sid       = "OnlyInTheDeploymentRegion"
        Effect    = "Deny"
        Action    = "ecr:GetAuthorizationToken"
        Resource  = "*"
        Condition = { StringNotEquals = { "aws:RequestedRegion" = local.region } }
      },
    ]
  })
}
