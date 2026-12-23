locals {
  enabled = var.create_bucket
}

resource "aws_s3_bucket" "this" {
  count = local.enabled ? 1 : 0

  bucket_prefix = "${var.name_prefix}-sandbox-transfer-"

  tags = merge(var.tags, { Name = "${var.name_prefix}-sandbox-transfer" })
}

resource "aws_s3_bucket_ownership_controls" "this" {
  count = local.enabled ? 1 : 0

  bucket = aws_s3_bucket.this[0].id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# A job archive holds the run's checkout and registry credentials, and the worker deletes it when
# the job ends, so no version is kept and anything a stopped worker left expires the next day.
resource "aws_s3_bucket_lifecycle_configuration" "this" {
  count = local.enabled ? 1 : 0

  bucket = aws_s3_bucket.this[0].id

  rule {
    id     = "expire-job-objects"
    status = "Enabled"
    filter {}

    expiration {
      days = 1
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "this" {
  count = local.enabled ? 1 : 0

  bucket = aws_s3_bucket.this[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = var.kms_key_arn == "" ? "AES256" : "aws:kms"
      kms_master_key_id = var.kms_key_arn == "" ? null : var.kms_key_arn
    }
    bucket_key_enabled = var.kms_key_arn != ""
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
  target_prefix = "${var.name_prefix}-sandbox-transfer/"
}

resource "aws_s3_bucket_policy" "this" {
  count = local.enabled ? 1 : 0

  bucket = aws_s3_bucket.this[0].id
  policy = data.aws_iam_policy_document.bucket[0].json

  depends_on = [aws_s3_bucket_public_access_block.this]
}

data "aws_iam_policy_document" "bucket" {
  count = local.enabled ? 1 : 0

  statement {
    sid     = "DenyNonTls"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.this[0].arn,
      "${aws_s3_bucket.this[0].arn}/*",
    ]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

# A presigned URL acts with the signer's permissions, so the sandbox pods, which hold no AWS
# identity, reach only the objects their tenant's worker may sign for. A worker encrypts each object,
# and signs each result upload to be encrypted, with its own tenant's key, so it never uses the
# bucket's default key. An S3 Bucket Key sets the encryption context to the bucket ARN, and an
# object without one to the object ARN, so the context admits both.
resource "aws_iam_policy" "worker" {
  count = local.enabled ? 1 : 0

  name_prefix = "${var.name_prefix}-sandbox-transfer-"
  description = "Lets a tenant worker sign sandbox job transfer URLs under its own tenant prefix."
  policy      = data.aws_iam_policy_document.worker[0].json

  tags = var.tags
}

data "aws_iam_policy_document" "worker" {
  count = local.enabled ? 1 : 0

  statement {
    sid       = "OwnTenantJobObjects"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.this[0].arn}/tenants/$${aws:PrincipalTag/${var.tenant_tag_key}}/*"]
  }

  statement {
    sid       = "EncryptWithTheOwnTenantKey"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = ["arn:${data.aws_partition.current.partition}:kms:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:key/*"]
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/${var.tenant_key_tag_key}"
      values   = ["$${aws:PrincipalTag/${var.tenant_tag_key}}"]
    }
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${data.aws_region.current.region}.${data.aws_partition.current.dns_suffix}"]
    }
    condition {
      test     = "StringLike"
      variable = "kms:EncryptionContext:aws:s3:arn"
      values = [
        aws_s3_bucket.this[0].arn,
        "${aws_s3_bucket.this[0].arn}/tenants/$${aws:PrincipalTag/${var.tenant_tag_key}}/*",
      ]
    }
  }
}

data "aws_region" "current" {}

data "aws_partition" "current" {}

data "aws_caller_identity" "current" {}
