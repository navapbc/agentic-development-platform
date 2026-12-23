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
  enabled    = var.create_tenant_config_store
  account_id = try(data.aws_caller_identity.current[0].account_id, "")
  partition  = try(data.aws_partition.current[0].partition, "aws")
  region     = try(data.aws_region.current[0].region, "")

  bucket_arn  = try(aws_s3_bucket.this[0].arn, "")
  kms_key_arn = try(aws_kms_key.this[0].arn, "")

  platform_exceptions_key = "platform/image_exceptions.yaml"
  platform_policy_key     = "platform/image_policy.yaml"
  claims_protocol_key     = "platform/claims-protocol.json"
  administrator_registry  = "platform/administrators.json"
  registry_prefix         = "platform/tenants/"
  registry_claims_prefix  = "platform/tenant-claims/"
  tenant_tag_key          = "tenant"

  tenant_tag_keys = {
    reader = "tenant-config-reader"
  }

  # Each tenant's people upload under tenants/<tenant>/uploads/, which only the management plane
  # reads, and EventBridge carries each upload's Object Created event to the uploads queue.
  upload_keys     = "${local.bucket_arn}/tenants/*/uploads/*"
  tenant_objects  = "${local.bucket_arn}/tenants/*"
  s3_via_service  = "s3.${local.region}.amazonaws.com"
  tenant_key_arns = "arn:${local.partition}:kms:${local.region}:${local.account_id}:key/*"
  # An S3 Bucket Key sets the encryption context to the bucket ARN, and an object without one to
  # the object ARN, so a tenant key's context through this bucket is either.
  tenant_object_context   = [local.bucket_arn, local.tenant_objects]
  upload_tag              = { key = "tenant-upload", value = "1" }
  upload_rule_name        = "${var.name_prefix}-tenant-uploads"
  upload_rule_arn         = "arn:${local.partition}:events:${local.region}:${local.account_id}:rule/${local.upload_rule_name}"
  tenant_role_name_prefix = coalesce(var.tenant_role_name_prefix, var.name_prefix)
  # The management plane names each tenant's upload role <role name prefix>-tenant-<tenant>-upload.
  upload_principal_patterns = [
    "arn:${local.partition}:iam::${local.account_id}:role/${local.tenant_role_name_prefix}-tenant-*-upload",
  ]
  upload_queue_arn = try(aws_sqs_queue.uploads[0].arn, "")
}

resource "aws_kms_key" "this" {
  count = local.enabled ? 1 : 0

  description             = "Encrypts the ${var.name_prefix} tenant config bucket."
  policy                  = local.key_policy
  enable_key_rotation     = true
  deletion_window_in_days = 30

  tags = merge(var.tags, { Name = "${var.name_prefix}-tenant-config" })
}

resource "aws_kms_alias" "this" {
  count = local.enabled ? 1 : 0

  name          = "alias/${var.name_prefix}-tenant-config"
  target_key_id = aws_kms_key.this[0].id
}

resource "aws_s3_bucket" "this" {
  count = local.enabled ? 1 : 0

  bucket_prefix = "${var.name_prefix}-tenant-config-"

  tags = merge(var.tags, { Name = "${var.name_prefix}-tenant-config" })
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
    id     = "expire-replaced-config-and-abandoned-uploads"
    status = "Enabled"
    filter {}

    noncurrent_version_expiration {
      noncurrent_days = var.noncurrent_version_retention_days
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  # The management plane deletes each upload once it has read it, so these rules only remove an
  # upload it never processed. The upload tag marks every upload, since a lifecycle prefix cannot
  # match tenants/*/uploads/.
  rule {
    id     = "expire-tenant-uploads"
    status = "Enabled"
    filter {
      tag {
        key   = local.upload_tag.key
        value = local.upload_tag.value
      }
    }

    expiration {
      days = 1
    }

    noncurrent_version_expiration {
      noncurrent_days = 1
    }
  }

  depends_on = [aws_s3_bucket_versioning.this]
}

resource "aws_s3_bucket_server_side_encryption_configuration" "this" {
  count = local.enabled ? 1 : 0

  bucket = aws_s3_bucket.this[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.this[0].arn
    }
    bucket_key_enabled = true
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
  target_prefix = "${var.name_prefix}-tenant-config/"
}

resource "aws_s3_bucket_policy" "this" {
  count = local.enabled ? 1 : 0

  bucket = aws_s3_bucket.this[0].id
  policy = local.bucket_policy

  depends_on = [aws_s3_bucket_public_access_block.this]
}

# The platform exceptions file starts empty. The daily review and the image-exception workflow
# replace it through conditional writes, so a later apply must never write it again.
resource "aws_s3_object" "platform_exceptions" {
  count = local.enabled ? 1 : 0

  bucket                 = aws_s3_bucket.this[0].id
  key                    = local.platform_exceptions_key
  content                = "config_version: 1\nexceptions: []\n"
  content_type           = "application/yaml"
  server_side_encryption = "aws:kms"
  kms_key_id             = aws_kms_key.this[0].arn

  lifecycle {
    ignore_changes = [content, etag]
  }

  depends_on = [
    aws_s3_bucket_versioning.this,
    aws_s3_bucket_server_side_encryption_configuration.this,
    aws_s3_bucket_policy.this,
  ]
}

resource "aws_s3_object" "platform_image_policy" {
  count = local.enabled && var.publish_image_policy ? 1 : 0

  bucket                 = aws_s3_bucket.this[0].id
  key                    = local.platform_policy_key
  content                = var.image_policy
  content_type           = "application/yaml"
  server_side_encryption = "aws:kms"
  kms_key_id             = aws_kms_key.this[0].arn

  depends_on = [
    aws_s3_bucket_versioning.this,
    aws_s3_bucket_server_side_encryption_configuration.this,
    aws_s3_bucket_policy.this,
  ]
}

resource "aws_s3_object" "claims_protocol" {
  count = local.enabled && var.claims_backfilled ? 1 : 0

  bucket                 = aws_s3_bucket.this[0].id
  key                    = local.claims_protocol_key
  content                = jsonencode({ claims_protocol = 1 })
  content_type           = "application/json"
  server_side_encryption = "aws:kms"
  kms_key_id             = aws_kms_key.this[0].arn

  depends_on = [
    aws_s3_bucket_versioning.this,
    aws_s3_bucket_server_side_encryption_configuration.this,
    aws_s3_bucket_policy.this,
  ]
}

resource "aws_iam_policy" "platform_exceptions_read" {
  count = local.enabled ? 1 : 0

  name        = "${var.name_prefix}-platform-exceptions-read"
  description = "Reads the platform image exceptions file, for the tenant broker, which applies it to every image scan it answers."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadThePlatformExceptions"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource = "${local.bucket_arn}/${local.platform_exceptions_key}"
      },
      {
        Sid       = "DecryptThroughS3"
        Effect    = "Allow"
        Action    = "kms:Decrypt"
        Resource  = local.kms_key_arn
        Condition = { StringEquals = { "kms:ViaService" = "s3.${local.region}.amazonaws.com" } }
      },
    ]
  })

  tags = var.tags
}

# Each tenant's bundle is encrypted with the tenant's own key, which carries the tenant tag the
# management plane sets, so a platform service that reads every tenant's bundle
# decrypts any tenant key, and only through S3 for this bucket's tenant objects.
resource "aws_iam_policy" "tenant_bundle_decrypt" {
  count = local.enabled ? 1 : 0

  name        = "${var.name_prefix}-tenant-bundle-decrypt"
  description = "Decrypts each tenant's bundle with the tenant's own key through S3, for the platform services that read every tenant's bundle."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "DecryptTheTenantBundles"
        Effect   = "Allow"
        Action   = "kms:Decrypt"
        Resource = local.tenant_key_arns
        Condition = {
          Null         = { "aws:ResourceTag/${local.tenant_tag_key}" = "false" }
          StringEquals = { "kms:ViaService" = local.s3_via_service }
          StringLike   = { "kms:EncryptionContext:aws:s3:arn" = local.tenant_object_context }
        }
      },
    ]
  })

  tags = var.tags
}

resource "aws_iam_policy" "registry_read" {
  count = local.enabled ? 1 : 0

  name        = "${var.name_prefix}-tenant-registry-read"
  description = "Lists and reads the tenant registry records, for the platform services that serve every tenant."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "ListTheTenantRecords"
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = local.bucket_arn
        Condition = { StringLike = { "s3:prefix" = "${local.registry_prefix}*" } }
      },
      {
        Sid      = "ReadTheTenantRecords"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${local.bucket_arn}/${local.registry_prefix}*"
      },
      {
        Sid       = "DecryptThroughS3"
        Effect    = "Allow"
        Action    = "kms:Decrypt"
        Resource  = local.kms_key_arn
        Condition = { StringEquals = { "kms:ViaService" = "s3.${local.region}.amazonaws.com" } }
      },
    ]
  })

  tags = var.tags
}

resource "aws_sqs_queue" "uploads" {
  count = local.enabled ? 1 : 0

  name                              = "${var.name_prefix}-tenant-uploads"
  message_retention_seconds         = 86400
  visibility_timeout_seconds        = 300
  receive_wait_time_seconds         = 20
  kms_master_key_id                 = aws_kms_key.this[0].arn
  kms_data_key_reuse_period_seconds = 300

  tags = var.tags
}

resource "aws_sqs_queue_policy" "uploads" {
  count = local.enabled ? 1 : 0

  queue_url = aws_sqs_queue.uploads[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "UploadEventsFromTheUploadRule"
        Effect    = "Allow"
        Principal = { Service = "events.amazonaws.com" }
        Action    = "sqs:SendMessage"
        Resource  = local.upload_queue_arn
        Condition = { ArnEquals = { "aws:SourceArn" = local.upload_rule_arn } }
      },
      {
        Sid       = "DenyNonTls"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sqs:*"
        Resource  = local.upload_queue_arn
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
    ]
  })
}

resource "aws_s3_bucket_notification" "this" {
  count = local.enabled ? 1 : 0

  bucket      = aws_s3_bucket.this[0].id
  eventbridge = true
}

resource "aws_cloudwatch_event_rule" "uploads" {
  count = local.enabled ? 1 : 0

  name        = local.upload_rule_name
  description = "Sends each tenant upload to the management plane's uploads queue."
  event_pattern = jsonencode({
    source        = ["aws.s3"]
    "detail-type" = ["Object Created"]
    detail = {
      bucket = { name = [aws_s3_bucket.this[0].id] }
      object = { key = [{ wildcard = "tenants/*/uploads/*" }] }
    }
  })

  tags = var.tags
}

resource "aws_cloudwatch_event_target" "uploads" {
  count = local.enabled ? 1 : 0

  rule      = aws_cloudwatch_event_rule.uploads[0].name
  target_id = "tenant-uploads"
  arn       = aws_sqs_queue.uploads[0].arn
}

resource "aws_iam_policy" "upload_processing" {
  count = local.enabled ? 1 : 0

  name        = "${var.name_prefix}-tenant-upload-processing"
  description = "Receives tenant uploads, reads and deletes them, and writes each tenant's active bundle, encrypted with the tenant's key, and claims, for the management plane."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReceiveTheUploadEvents"
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"]
        Resource = local.upload_queue_arn
      },
      {
        Sid      = "ReadAndDeleteTheUploads"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion", "s3:DeleteObjectVersion"]
        Resource = local.upload_keys
      },
      {
        Sid      = "ListTheBundlesAndClaims"
        Effect   = "Allow"
        Action   = ["s3:ListBucket", "s3:ListBucketVersions"]
        Resource = local.bucket_arn
        Condition = {
          StringLike = { "s3:prefix" = ["tenants/*", "claims/*"] }
        }
      },
      {
        Sid      = "WriteTheActiveBundlesAndClaims"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:PutObjectTagging", "s3:DeleteObject"]
        Resource = ["${local.bucket_arn}/tenants/*", "${local.bucket_arn}/claims/*"]
      },
      {
        Sid      = "ReadTheClaimsProtocol"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${local.bucket_arn}/${local.claims_protocol_key}"
      },
      {
        Sid      = "UseTheConfigKeyThroughS3AndSqs"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = local.kms_key_arn
        Condition = {
          StringEquals = { "kms:ViaService" = ["s3.${local.region}.amazonaws.com", "sqs.${local.region}.amazonaws.com"] }
        }
      },
      # A tenant's uploads and its active bundle are encrypted with the tenant's own key, which
      # carries the tenant tag.
      {
        Sid      = "UseTheTenantKeysThroughS3"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = local.tenant_key_arns
        Condition = {
          Null         = { "aws:ResourceTag/${local.tenant_tag_key}" = "false" }
          StringEquals = { "kms:ViaService" = local.s3_via_service }
          StringLike   = { "kms:EncryptionContext:aws:s3:arn" = local.tenant_object_context }
        }
      },
    ]
  })

  tags = var.tags
}
