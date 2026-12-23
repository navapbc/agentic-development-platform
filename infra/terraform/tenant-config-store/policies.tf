locals {
  # IAM grants each tenant's worker the key through the S3 service, so the key policy names no
  # tenant principal and holds no role that may not exist yet. EventBridge encrypts the upload
  # events it sends to the uploads queue with this key.
  key_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "EnableAccountKeyAdministration"
        Effect    = "Allow"
        Principal = { AWS = "arn:${local.partition}:iam::${local.account_id}:root" }
        Action    = "kms:*"
        Resource  = "*"
      },
      {
        Sid       = "EncryptUploadEventsForTheUploadsQueue"
        Effect    = "Allow"
        Principal = { Service = "events.amazonaws.com" }
        Action    = ["kms:GenerateDataKey", "kms:Decrypt"]
        Resource  = "*"
        Condition = { ArnEquals = { "aws:SourceArn" = local.upload_rule_arn } }
      },
    ]
  })

  # A tenant's principals carry its name in a principal tag, so fixed statements isolate every
  # tenant prefix and the policy does not grow with the tenant count. A NotResource entry whose tag
  # the principal lacks matches no object, so an untagged principal is denied every tenant prefix.
  # Keys outside tenants/, claims/, and platform/ fall under the denies too, and the bucket admits
  # no object there. Only the administrators, the management plane among them, write a tenant's
  # active bundle and claims, and a tenant's people write only its uploads.
  tenant_reader_prefix = "${local.bucket_arn}/tenants/$${aws:PrincipalTag/${local.tenant_tag_keys.reader}}/*"
  tenant_write_exempt  = var.admin_principals
  tenant_read_exempt   = distinct(concat(var.shared_readers, var.exception_reviewers, var.admin_principals))

  # A claim is the empty marker claims/<kind>/<digest>/<tenant>, and the management plane keeps
  # each tenant's index claims/_owners/<tenant>.json.
  claim_kinds                = ["slack-channel", "slack-own-channel", "slack-app", "jira-project", "registry-username", "github-repository"]
  claim_markers              = [for kind in local.claim_kinds : "${local.bucket_arn}/claims/${kind}/*"]
  claim_marker_keys          = [for kind in local.claim_kinds : "${local.bucket_arn}/claims/${kind}/*/*"]
  claim_digest_list_prefixes = [for kind in local.claim_kinds : "claims/${kind}/*/"]
  claims_protocol_tag        = { key = "claims-protocol", value = "1" }

  # The tenant registry, one record per tenant and the markers that keep unique values unique.
  # Records and markers outlive a removed tenant as its tombstone, so no principal deletes them.
  registry_keys = ["${local.bucket_arn}/${local.registry_prefix}*", "${local.bucket_arn}/${local.registry_claims_prefix}*"]

  tenant_statements = [
    merge(
      {
        Sid         = "DenyTenantWritesOutsideTheUploads"
        Effect      = "Deny"
        Principal   = "*"
        Action      = ["s3:PutObject*", "s3:DeleteObject*", "s3:RestoreObject", "s3:AbortMultipartUpload"]
        NotResource = [local.upload_keys, "${local.bucket_arn}/platform/*"]
      },
      length(local.tenant_write_exempt) == 0 ? {} : { Condition = { ArnNotLike = { "aws:PrincipalArn" = local.tenant_write_exempt } } },
    ),
    merge(
      {
        Sid         = "DenyTenantReadsOutsideThePrincipalTenant"
        Effect      = "Deny"
        Principal   = "*"
        Action      = ["s3:GetObject*", "s3:ListMultipartUploadParts"]
        NotResource = [local.tenant_reader_prefix, "${local.bucket_arn}/platform/*"]
      },
      length(local.tenant_read_exempt) == 0 ? {} : { Condition = { ArnNotLike = { "aws:PrincipalArn" = local.tenant_read_exempt } } },
    ),
  ]

  # Every tenant object is encrypted with the tenant's own key, an upload by the tenant's upload
  # role, whose identity policy grants that key alone, and an active bundle file by the management
  # plane, which names the key the tenant registry records. These denies hold for every principal,
  # so a tenant object names a key of this account other than the config key, which only the
  # platform keys keep. A negated operator also matches a request that names no key, which the
  # config key would encrypt, so the first deny refuses that write too.
  tenant_key_statements = [
    {
      Sid       = "DenyTenantObjectsWithoutAKeyOfTheAccount"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:PutObject"
      Resource  = local.tenant_objects
      Condition = { StringNotLike = { "s3:x-amz-server-side-encryption-aws-kms-key-id" = "arn:${local.partition}:kms:${local.region}:${local.account_id}:key/*" } }
    },
    {
      Sid       = "DenyTenantObjectsWithTheConfigKey"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:PutObject"
      Resource  = local.tenant_objects
      Condition = { StringEquals = { "s3:x-amz-server-side-encryption-aws-kms-key-id" = local.kms_key_arn } }
    },
  ]

  # Each tenant's upload role writes only under its own uploads, which its identity policy grants
  # with the tenant's key. These denies hold for every principal, so an upload is one of a tenant
  # upload role, carries the upload tag the lifecycle rule expires, and is read only by the
  # administrators.
  upload_statements = [
    merge(
      {
        Sid       = "DenyUploadReadsOutsideThePlatformAdministrator"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:GetObject*", "s3:ListMultipartUploadParts"]
        Resource  = local.upload_keys
      },
      length(var.admin_principals) == 0 ? {} : { Condition = { ArnNotLike = { "aws:PrincipalArn" = var.admin_principals } } },
    ),
    {
      Sid       = "DenyUploadsByPrincipalsOtherThanTheTenantUploadRoles"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["s3:PutObject*"]
      Resource  = local.upload_keys
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.upload_principal_patterns } }
    },
    {
      Sid       = "DenyUploadsWithoutTheUploadTag"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:PutObject"
      Resource  = local.upload_keys
      Condition = { StringNotEquals = { "s3:RequestObjectTag/${local.upload_tag.key}" = local.upload_tag.value } }
    },
  ]

  registry_statements = [
    merge(
      {
        Sid       = "DenyRegistryWritesOutsideThePlatformAdministrator"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:PutObject*", "s3:RestoreObject", "s3:AbortMultipartUpload"]
        Resource  = local.registry_keys
      },
      length(var.admin_principals) == 0 ? {} : { Condition = { ArnNotLike = { "aws:PrincipalArn" = var.admin_principals } } },
    ),
    {
      Sid       = "DenyRegistryDeletes"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
      Resource  = local.registry_keys
    },
    {
      Sid       = "DenyRegistryReadsByTenantPrincipals"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["s3:GetObject*"]
      Resource  = local.registry_keys
      Condition = { Null = { "aws:PrincipalTag/${local.tenant_tag_key}" = "false" } }
    },
    # The management plane reads the administrator registry and never writes it, so it cannot
    # change who its administrators are.
    merge(
      {
        Sid       = "DenyAdministratorRegistryWritesOutsideItsWriters"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:PutObject*", "s3:RestoreObject", "s3:AbortMultipartUpload", "s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = "${local.bucket_arn}/${local.administrator_registry}"
      },
      length(var.administrator_registry_writers) == 0 ? {} : { Condition = { ArnNotLike = { "aws:PrincipalArn" = var.administrator_registry_writers } } },
    ),
  ]

  claim_statements = concat(
    [
      {
        Sid       = "DenyClaimMarkerCreatesWithoutIfNoneMatch"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = local.claim_markers
        Condition = { Null = { "s3:if-none-match" = "true" } }
      },
      # A policy wildcard also matches a slash, so the claim key patterns admit keys with more
      # than four segments unless this deny refuses them.
      {
        Sid       = "DenyClaimKeysWithExtraSegments"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:PutObject*"]
        Resource  = "${local.bucket_arn}/claims/*/*/*/*"
      },
      # A negated operator also matches a request without a prefix, so a list must name a tenant
      # or platform prefix or exactly one claim digest, and a caller learns the owners of a claim
      # only for a value it already knows.
      {
        Sid       = "DenyClaimListsBeyondOneDigest"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:ListBucket", "s3:ListBucketVersions"]
        Resource  = local.bucket_arn
        Condition = merge(
          { StringNotLike = { "s3:prefix" = concat(local.claim_digest_list_prefixes, ["tenants/*", "platform/*"]) } },
          length(var.admin_principals) == 0 ? {} : { ArnNotLike = { "aws:PrincipalArn" = var.admin_principals } },
        )
      },
    ],
    var.enforce_claims_protocol ? [
      {
        Sid       = "DenyBundleUploadsWithoutTheClaimsProtocolTag"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${local.bucket_arn}/tenants/*"
        Condition = {
          StringNotEquals = { "s3:RequestObjectTag/${local.claims_protocol_tag.key}" = local.claims_protocol_tag.value }
          ArnNotLike      = { "aws:PrincipalArn" = local.upload_principal_patterns }
        }
      },
    ] : [],
  )

  # The exception reviewers pass the tenant read deny above, so this deny keeps them to the
  # exceptions files and the platform keys.
  reviewer_statements = length(var.exception_reviewers) == 0 ? [] : [
    {
      Sid       = "DenyExceptionReviewersOtherObjects"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["s3:GetObject*", "s3:ListMultipartUploadParts"]
      NotResource = [
        "${local.bucket_arn}/tenants/*/image_exceptions.yaml",
        "${local.bucket_arn}/platform/*",
      ]
      Condition = { ArnLike = { "aws:PrincipalArn" = var.exception_reviewers } }
    },
  ]

  bucket_policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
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
        {
          Sid       = "DenyObjectsOutsideTheTenantClaimAndPlatformKeys"
          Effect    = "Deny"
          Principal = "*"
          Action    = ["s3:PutObject*"]
          NotResource = concat(
            ["${local.bucket_arn}/tenants/*"],
            local.claim_marker_keys,
            local.registry_keys,
            [
              "${local.bucket_arn}/claims/_owners/*.json",
              "${local.bucket_arn}/${local.platform_exceptions_key}",
              "${local.bucket_arn}/${local.platform_policy_key}",
              "${local.bucket_arn}/${local.claims_protocol_key}",
              "${local.bucket_arn}/${local.administrator_registry}",
            ],
          )
        },
        # An IfExists operator matches when the header is absent, so each deny pairs a Null check
        # with the comparison to deny only a request that names another encryption.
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
          Sid         = "DenyAnotherKmsKey"
          Effect      = "Deny"
          Principal   = "*"
          Action      = "s3:PutObject"
          NotResource = [local.tenant_objects]
          Condition = {
            Null            = { "s3:x-amz-server-side-encryption-aws-kms-key-id" = "false" }
            StringNotEquals = { "s3:x-amz-server-side-encryption-aws-kms-key-id" = local.kms_key_arn }
          }
        },
      ],
      local.tenant_statements,
      local.tenant_key_statements,
      local.upload_statements,
      local.registry_statements,
      local.claim_statements,
      local.reviewer_statements,
    )
  })
}
