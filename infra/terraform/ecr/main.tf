data "aws_caller_identity" "current" {}

locals {
  enabled        = var.create_repository
  create_kms_key = local.enabled && var.create_kms_key
  kms_key_arn    = local.create_kms_key ? aws_kms_key.this[0].arn : var.kms_key_arn

  architectures = ["arm64", "amd64"]
  tagged_retention = concat(
    [{
      description = "Keep the referrers indexes that protect the signatures of the retained images."
      pattern     = "sha256-*"
      count       = var.retained_signature_index_count
    }],
    # ECR never expires an image a higher rule matches, so a deployed image outlasts any number of
    # newer publishes. The deploys tag each image they run deployed-<tag>.
    [{
      description = "Keep the newest images a deploy ran."
      pattern     = "deployed-*"
      count       = var.retained_deployed_image_count
    }],
    [for architecture in local.architectures : {
      description = "Keep the newest ${architecture} images."
      pattern     = "*-${architecture}"
      count       = var.retained_image_count
    }],
    [{
      description = "Keep the newest images with any other tag."
      pattern     = "*"
      count       = var.retained_image_count
    }],
  )
}

data "aws_iam_policy_document" "kms" {
  count = local.create_kms_key ? 1 : 0

  statement {
    sid       = "EnableAccountKeyAdministration"
    actions   = ["kms:*"]
    resources = ["*"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"]
    }
  }
}

resource "aws_kms_key" "this" {
  count = local.create_kms_key ? 1 : 0

  description         = "Encrypts the ${var.repository_name} ECR repository."
  policy              = data.aws_iam_policy_document.kms[0].json
  enable_key_rotation = true

  tags = merge(var.tags, { Name = "${var.name_prefix}-${replace(var.repository_name, "/", "-")}-ecr-kms" })
}

resource "aws_ecr_repository" "this" {
  count = local.enabled ? 1 : 0

  name                 = var.repository_name
  image_tag_mutability = "IMMUTABLE"
  force_delete         = var.force_delete

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "KMS"
    kms_key         = local.kms_key_arn
  }

  tags = merge(var.tags, { Name = "${var.name_prefix}-${replace(var.repository_name, "/", "-")}" })
}

# Every push, a signature, or a provenance artifact comes from a principal allowed to sign, so a
# published tag always names an image one of them chose.
resource "aws_ecr_repository_policy" "push" {
  count = local.enabled && var.push_principal_arns != null ? 1 : 0

  repository = aws_ecr_repository.this[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "PushOnlyByTheSigningPrincipals"
      Effect    = "Deny"
      Principal = "*"
      Action = [
        "ecr:CompleteLayerUpload",
        "ecr:InitiateLayerUpload",
        "ecr:PutImage",
        "ecr:UploadLayerPart",
      ]
      Condition = { ArnNotLike = { "aws:PrincipalArn" = var.push_principal_arns } }
    }]
  })

  # Deleting a repository deletes its policies, and a replacement keeps the same name, so the
  # policies follow the repository or the new repository would have none.
  lifecycle {
    replace_triggered_by = [aws_ecr_repository.this[0]]
  }
}

resource "aws_ecr_lifecycle_policy" "this" {
  count = local.enabled ? 1 : 0

  repository = aws_ecr_repository.this[0].name
  policy = jsonencode({
    rules = concat(
      [for index, retention in local.tagged_retention : {
        rulePriority = index + 1
        description  = retention.description
        selection = {
          tagStatus      = "tagged"
          tagPatternList = [retention.pattern]
          countType      = "imageCountMoreThan"
          countNumber    = retention.count
        }
        action = { type = "expire" }
      }],
      [{
        rulePriority = length(local.tagged_retention) + 1
        description  = "Expire untagged images."
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = var.untagged_expiry_days
        }
        action = { type = "expire" }
      }],
    )
  })

  lifecycle {
    replace_triggered_by = [aws_ecr_repository.this[0]]
  }
}
