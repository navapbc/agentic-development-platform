locals {
  s3_via_service = "s3.${local.region}.amazonaws.com"

  # The key administrators keep every administrative action and none that encrypts or decrypts.
  # kms:CreateGrant is left out because a grant would let a principal decrypt.
  key_administration_actions = [
    "kms:CancelKeyDeletion",
    "kms:CreateAlias",
    "kms:DeleteAlias",
    "kms:DescribeKey",
    "kms:DisableKey",
    "kms:DisableKeyRotation",
    "kms:EnableKey",
    "kms:EnableKeyRotation",
    "kms:GetKeyPolicy",
    "kms:GetKeyRotationStatus",
    "kms:ListAliases",
    "kms:ListGrants",
    "kms:ListKeyPolicies",
    "kms:ListKeyRotations",
    "kms:ListResourceTags",
    "kms:PutKeyPolicy",
    "kms:RevokeGrant",
    "kms:RotateKeyOnDemand",
    "kms:ScheduleKeyDeletion",
    "kms:TagResource",
    "kms:UntagResource",
    "kms:UpdateAlias",
    "kms:UpdateKeyDescription",
  ]

  ticket_role_conditions = {
    "kms:CallerAccount"                      = local.account_id
    "kms:ViaService"                         = local.s3_via_service
    "aws:PrincipalTag/${local.role_tag_key}" = local.ticket_role_class
  }

  # Without a Bucket Key, S3 passes each object's ARN as the encryption context, so a tenant role
  # decrypts and encrypts only the objects under tenants/<its tenant tag>/.
  key_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "AdministerTheKey"
        Effect    = "Allow"
        Principal = { AWS = "arn:${local.partition}:iam::${local.account_id}:root" }
        Action    = local.key_administration_actions
        Resource  = "*"
      },
      {
        Sid       = "DecryptTheOwnTenantFolder"
        Effect    = "Allow"
        Principal = { AWS = "*" }
        Action    = "kms:Decrypt"
        Resource  = "*"
        Condition = {
          StringEquals = local.ticket_role_conditions
          ArnLike      = { "aws:PrincipalArn" = local.ticket_readers }
          StringLike   = { "kms:EncryptionContext:aws:s3:arn" = local.own_tenant_objects }
        }
      },
      {
        Sid       = "EncryptTheOwnTenantFolder"
        Effect    = "Allow"
        Principal = { AWS = "*" }
        Action    = "kms:GenerateDataKey"
        Resource  = "*"
        Condition = {
          StringEquals = local.ticket_role_conditions
          ArnLike      = { "aws:PrincipalArn" = local.ticket_writers }
          StringLike   = { "kms:EncryptionContext:aws:s3:arn" = local.own_tenant_objects }
        }
      },
    ]
  })

  object_reads  = ["s3:GetObject*", "s3:RestoreObject", "s3:ListMultipartUploadParts"]
  object_writes = ["s3:PutObject*", "s3:AbortMultipartUpload"]

  bucket_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyNonTls"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.bucket_arn, "${local.bucket_arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        Sid       = "DenyTlsBelow12"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.bucket_arn, "${local.bucket_arn}/*"]
        Condition = { NumericLessThan = { "s3:TlsVersion" = "1.2" } }
      },
      # Administrators and the management plane list the bucket and delete tenant folders, and
      # read no object.
      {
        Sid       = "DenyObjectReadsOutsideTheTicketRoles"
        Effect    = "Deny"
        Principal = "*"
        Action    = local.object_reads
        Resource  = "${local.bucket_arn}/*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.ticket_readers } }
      },
      {
        Sid       = "DenyObjectWritesOutsideTheTicketWriters"
        Effect    = "Deny"
        Principal = "*"
        Action    = local.object_writes
        Resource  = "${local.bucket_arn}/*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.ticket_writers } }
      },
      {
        Sid       = "DenyDeletesByTheReaders"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:DeleteObject*"
        Resource  = "${local.bucket_arn}/*"
        Condition = { ArnLike = { "aws:PrincipalArn" = "${local.tenant_roles}-tickets-reader" } }
      },
      # A listing without a prefix, HeadBucket among them, is denied to tenant roles as well.
      {
        Sid       = "DenyTenantListingsOutsideTheOwnFolder"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:ListBucket", "s3:ListBucketVersions"]
        Resource  = local.bucket_arn
        Condition = {
          ArnLike       = { "aws:PrincipalArn" = local.tenant_roles }
          StringNotLike = { "s3:prefix" = local.own_tenant_folder }
        }
      },
      # s3:ListBucketMultipartUploads takes no s3:prefix condition and lists the uploads of every
      # folder, so tenant roles are denied it outright.
      {
        Sid       = "DenyTenantMultipartUploadListings"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:ListBucketMultipartUploads"
        Resource  = local.bucket_arn
        Condition = { ArnLike = { "aws:PrincipalArn" = local.tenant_roles } }
      },
      # An IfExists operator matches when the header is absent, so each deny pairs a Null check
      # with the comparison to deny only a request that names another encryption. The helper
      # sends no encryption header, so the bucket default applies.
      {
        Sid       = "DenyEncryptionOtherThanKms"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${local.bucket_arn}/*"
        Condition = {
          Null            = { "s3:x-amz-server-side-encryption" = "false" }
          StringNotEquals = { "s3:x-amz-server-side-encryption" = "aws:kms" }
        }
      },
      {
        Sid       = "DenyAnotherKmsKey"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${local.bucket_arn}/*"
        Condition = {
          Null            = { "s3:x-amz-server-side-encryption-aws-kms-key-id" = "false" }
          StringNotEquals = { "s3:x-amz-server-side-encryption-aws-kms-key-id" = local.kms_key_arn }
        }
      },
    ]
  })
}
