# One key encrypts every platform image repository. Each repository's policy and the pushers' and
# pullers' IAM policies decide who reaches its images, and ECR uses the key on their behalf, so a
# key per repository adds no boundary. Each tenant's repositories keep the tenant's own key.
locals {
  platform_image_key = var.create_container_services || var.create_temporal_control_plane || var.create_ecr_repository
}

resource "aws_kms_key" "platform_images" {
  count = local.platform_image_key ? 1 : 0

  description         = "Encrypts the ${var.name_prefix} platform image repositories."
  enable_key_rotation = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "EnableAccountKeyAdministration"
      Effect    = "Allow"
      Principal = { AWS = "arn:${data.aws_partition.current.partition}:iam::${data.aws_caller_identity.current.account_id}:root" }
      Action    = "kms:*"
      Resource  = "*"
    }]
  })

  tags = merge(var.tags, { Name = "${var.name_prefix}-platform-images" })
}

resource "aws_kms_alias" "platform_images" {
  count = local.platform_image_key ? 1 : 0

  name          = "alias/${var.name_prefix}-platform-images"
  target_key_id = aws_kms_key.platform_images[0].key_id
}
