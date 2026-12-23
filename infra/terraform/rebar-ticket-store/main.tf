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
  enabled = var.create_rebar_ticket_store

  account_id = try(data.aws_caller_identity.current[0].account_id, "")
  partition  = try(data.aws_partition.current[0].partition, "aws")
  region     = try(data.aws_region.current[0].region, "")

  bucket_name = var.bucket_name != "" ? var.bucket_name : "${var.name_prefix}-tickets-${local.account_id}"
  bucket_arn  = "arn:${local.partition}:s3:::${local.bucket_name}"
  kms_key_arn = try(aws_kms_key.this[0].arn, "")

  # The tag keys and role class the tenant-boundary module defines and the management plane sets
  # on each tenant role. The boundary denies a tenant role any change to them.
  tenant_tag_key    = "tenant"
  role_tag_key      = "tenant-role"
  ticket_role_class = "ticket-store"

  tenant_prefix      = "tenants/"
  tenant_roles       = "arn:${local.partition}:iam::${local.account_id}:role/${var.tenant_role_name_prefix}-tenant-*"
  ticket_readers     = ["${local.tenant_roles}-tickets-reader", "${local.tenant_roles}-tickets-writer", "${local.tenant_roles}-ci-tickets"]
  ticket_writers     = ["${local.tenant_roles}-tickets-writer", "${local.tenant_roles}-ci-tickets"]
  own_tenant_folder  = "${local.tenant_prefix}$${aws:PrincipalTag/${local.tenant_tag_key}}/*"
  own_tenant_objects = "${local.bucket_arn}/${local.own_tenant_folder}"
}

resource "aws_kms_key" "this" {
  count = local.enabled ? 1 : 0

  description             = "Encrypts the ${var.name_prefix} platform ticket bucket, which holds each tenant's rebar ticket store."
  policy                  = local.key_policy
  enable_key_rotation     = true
  deletion_window_in_days = 30

  tags = merge(var.tags, { Name = "${var.name_prefix}-tickets" })
}

resource "aws_kms_alias" "this" {
  count = local.enabled ? 1 : 0

  name          = "alias/${var.name_prefix}-tickets"
  target_key_id = aws_kms_key.this[0].id
}

resource "aws_s3_bucket" "this" {
  count = local.enabled ? 1 : 0

  bucket = local.bucket_name

  tags = merge(var.tags, { Name = "${var.name_prefix}-tickets" })

  lifecycle {
    prevent_destroy = true

    precondition {
      condition     = length(local.bucket_name) <= 63
      error_message = "The bucket name ${local.bucket_name} is longer than the 63 characters S3 allows. Set a shorter bucket_name."
    }
  }
}

resource "aws_s3_bucket_ownership_controls" "this" {
  count = local.enabled ? 1 : 0

  bucket = aws_s3_bucket.this[0].id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "this" {
  count = local.enabled ? 1 : 0

  bucket = aws_s3_bucket.this[0].id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "this" {
  count = local.enabled ? 1 : 0

  bucket = aws_s3_bucket.this[0].id

  rule {
    id     = "expire-replaced-bundles-and-abandoned-uploads"
    status = "Enabled"
    filter {}

    noncurrent_version_expiration {
      noncurrent_days = var.noncurrent_version_retention_days
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  depends_on = [aws_s3_bucket_versioning.this]
}

# An S3 Bucket Key sets the encryption context of every object to the bucket ARN, and the key
# policy admits a tenant role only for objects whose ARN lies under its own tenant folder, so
# turning Bucket Keys on refuses every ticket store read and write.
resource "aws_s3_bucket_server_side_encryption_configuration" "this" {
  count = local.enabled ? 1 : 0

  bucket = aws_s3_bucket.this[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.this[0].arn
    }
    bucket_key_enabled = false
  }
}

resource "aws_s3_bucket_public_access_block" "this" {
  count = local.enabled ? 1 : 0

  bucket                  = aws_s3_bucket.this[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_logging" "this" {
  count = local.enabled ? 1 : 0

  bucket        = aws_s3_bucket.this[0].id
  target_bucket = var.access_log_bucket
  target_prefix = "${var.name_prefix}-tickets/"
}

resource "aws_s3_bucket_policy" "this" {
  count = local.enabled ? 1 : 0

  bucket = aws_s3_bucket.this[0].id
  policy = local.bucket_policy

  depends_on = [aws_s3_bucket_public_access_block.this]
}
